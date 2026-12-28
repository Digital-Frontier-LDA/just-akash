#!/usr/bin/env python3
"""
Multi-step Akash deployment orchestrator.

Workflow:
1. Read SDL file
2. Create deployment via Console API
3. Collect bids for one bounded equal-opportunity window (default 60 seconds),
   then use the shared auction core to choose cheapest preferred or, when no
   preferred provider bid, cheapest eligible fallback.
4. Create lease with the selected provider.
5. Return deployment DSEQ and lease details.
"""

import base64
import hashlib
import json
import logging
import math
import os
import re
import sys
import time
import uuid
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn, TypedDict, cast

import yaml
from akash_lease_core import Auction, AuctionPolicy, AuctionStatus, BidObservation
from akash_lease_core.auction import PreferredSelection
from akash_lease_core.capacity import ProviderCapacity, ResourceProfile

from . import chain
from . import charter as charter_mod
from ._confidential import (
    CREATE_ALREADY_EXISTS_UNRESOLVED,
    RECEIPT_CREATE_ALREADY_EXISTS,
    SEALED_ENV_CONFLICT,
    SEALED_FOR_OTHER_SDL,
    SEALED_NAME_UNLISTED,
    SEALED_NAMES_REQUIRED,
    SEALED_NOT_A_JWE,
    WithheldError,
    active,
    canonical_dseq,
    diagnostic_context,
    display,
    error_text,
    protect_content,
    sdl_operation,
)
from ._diagnostics import Code, enabled
from ._diagnostics import emit as _raw_emit
from .address import is_canonical_akash_address
from .api import (
    AkashAPIError,
    AkashConsoleAPI,
    _extract_bid_price,
    _extract_dseq,
    _extract_gseq,
    _extract_owner,
    _extract_provider,
    _raw_bid_price,
)
from .charter import Charter
from .deployment_receipt import (
    CREATE_CONFLICT_MARKER,
    DeploymentReceipt,
    artifact_identity,
    create_refused_line,
    credential_binding_for,
    mark_create_response_received,
    mark_create_unresolved,
    mark_submitting,
    outcome_complete_line,
    prepare_receipt,
)
from .orphan_detect import MIN_CONFIRMATIONS
from .owned_providers import OWNED_PROVIDERS, is_owned_provider
from .provenance import (
    CHARTER_ID_RE,
    CHARTER_SEPARATOR,
    OURS_PREFIXES,
    PLACEMENT_PREFIX,
    SIBLING_REAPED_PREFIX,
    canonical_json_document,
    placement_keys,
    run_id_of,
    stamp_charter,
    stamp_run,
    uncharted_key,
)
from .provider_capacity import capacity_by_provider
from .request_profile import attach_profile, derive_resource_profiles, observed_gseq
from .sdl_validate import SDLValidationError, validate_sdl
from .smoke_providers import BID_PRICE_REFUSAL, _probe_age_seconds

logger = logging.getLogger("akash.deploy")

# One per PROCESS, not per call: a single `deploy` run may create an order, fail, and
# re-create (the issue-#19 re-deploy round), and both are the same run's residue. Hex so
# it survives `_KEY_RE`'s charset and reads back through provenance.run_id_of.
_RUN_ID = uuid.uuid4().hex[:12]

# After an upstream timeout on create (#266): the least and the most we wait before reading
# back whether it landed. A shorter retry_after does not shorten the wait: it says when to
# retry, not that the create has settled, and one still in flight is in no listing yet.
READ_BACK_DEFAULT_WAIT_S = 120
READ_BACK_MAX_WAIT_S = 180
# A DSEQ comes from the Console's clock, not ours. A deployment dated this much before the
# request is still looked at, so a slow Console clock cannot hide a create that landed.
READ_BACK_CLOCK_SKEW_S = 300
# A chain source counts as CURRENT for the absence decision only when its latest block is
# newer than the END of the read-back wait, less this grace. Blocks come every few seconds,
# and an LCD can still be serving an older one at the end of the wait: a source inside the
# grace may not have seen a commit yet, so it cannot help prove absence. A source whose
# latest block time cannot be read never counts; with fewer than MIN_CONFIRMATIONS
# current sources the decision fails closed and nothing is re-sent.
READ_BACK_BLOCK_GRACE_S = 15


def emit(code, level, message, **context):
    if active():
        message = "credential-bearing operation diagnostic (details withheld)"
        context = cast(dict[str, Any], diagnostic_context(context))
    _raw_emit(code, level, message, **context)


def _private_create_identity(dseq: object) -> None:
    if active() and not canonical_dseq(dseq):
        emit(Code.NO_DSEQ_RETURNED, "error", "private create response identity was not verified")
        raise RuntimeError(
            "NON-RETRYABLE CREATE OUTCOME AMBIGUOUS: private create response identity "
            "was not verified; reconcile the submitting receipt/owner before any retry"
        )


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_window_deadline(deadline_epoch: float) -> str:
    """Format the absolute deadline of the equal-opportunity bid window.

    Surfaces a wall-clock UTC timestamp so the operator sees *when the window
    will close*, not just *how long the wait has been*. Without this, the
    poll output reads as "still waiting, still waiting" — silence that
    operators interpret as "nothing is happening" (C5 review item 3,
    just-akash tracking issue #178). The deadline is shown in the same UTC
    format as the rest of the deploy log so a CI run that scrapes the log
    can correlate the deadline with the orchestrator's clock.
    """
    return datetime.fromtimestamp(deadline_epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_window_progress_bar(elapsed: int, total: int, width: int = 20) -> str:
    """A 20-char ASCII progress bar for the bid collection window.

    Cheap, terminal-safe (no Unicode box-drawing), and color-free — the
    output has to land in the same log as the rest of the deploy
    diagnostics, which CI pipelines grep without ANSI handling. The bar is
    informational only; it does not gate the actual selection deadline
    (that lives in `collection_deadline = start_time + bid_wait`). The width
    is fixed so successive log lines align.
    """
    total = max(total, 1)
    fraction = min(max(elapsed / total, 0.0), 1.0)
    filled = int(fraction * width)
    return "[" + "#" * filled + "-" * (width - filled) + "]"


def _fmt_window_status_line(
    *,
    elapsed: int,
    total: int,
    deadline_iso: str,
    poll_count: int,
    bid_count: int,
    bar: str,
) -> str:
    """Format the per-poll status line for the bid collection window.

    Single source of truth for the format string so a future change lands in
    one place. Shows:

      - elapsed/total seconds and percent,
      - the absolute UTC deadline,
      - the ASCII progress bar,
      - the number of bids received so far,
      - the poll counter.

    Replaces the prior "Waiting for bids... {elapsed}s (poll #{poll_count})"
    line that read as silence during the window (C5 review item 3).
    """
    pct = min(int(elapsed * 100 / max(total, 1)), 100)
    return (
        f"  {bar} {elapsed:>3}/{total}s ({pct:>3}%)  "
        f"deadline={deadline_iso}  "
        f"bids={bid_count}  poll=#{poll_count}"
    )


def _log(level: int, msg: str):
    logger.log(level, f"[{_ts()}] {msg}")
    if level >= logging.INFO:
        print(f"[{_ts()}] {msg}", flush=True)


def _close_proven_orphan(client, dseq: str, key: str) -> bool:
    """Close a deployment proven to be this call's, reporting honestly either way.

    Only reached when the on-chain placement key carries THIS process's run id, so the
    deployment cannot belong to a sibling repo or to a concurrent run of our own. The
    create that produced it already raised, so nothing will ever claim it.

    Returns False on any failure, and the caller then reports the dseq the old way — a
    close we did not achieve must never be reported as one, which is the same rule
    runner-teardown.yml applies to its own destroy.
    """
    try:
        client.close_deployment(str(dseq))
    except Exception as exc:  # noqa: BLE001 — an error path must not raise a second error
        _log(
            logging.WARNING,
            f"could not close orphan {display(dseq, 'dseq')} "
            f"({display(key, 'withheld')}): {error_text(exc)}",
        )
        return False
    _log(
        logging.ERROR,
        f"ORPHAN CLOSED: deployment {display(dseq, 'dseq')} "
        f"carried this run's provenance ({display(key, 'withheld')}) and no "
        f"lease. The create reported failure but the transaction had committed, so it was "
        f"holding escrow under a dseq nobody would have known to look for. Closed "
        f"automatically; no action needed.",
    )
    emit(
        Code.DEPLOY_CREATE_ORPHAN_SUSPECTED,
        "error",
        f"deployment {display(dseq, 'dseq')} was created by a failed create and has been closed",
        dseq=str(dseq),
        provenance=[key],
        owned=True,
        closed=True,
    )
    return True


# ── stale-deployment recovery: guards, each covering what the others cannot ──
#
# ⛔ THE RECOVERY CLOSED ON ONE SIGNAL, FROM A LISTING THAT CANNOT SCOPE.
# It called `client.list_deployments(active_only=True)` and closed EVERY
# lease-less row. Three things were wrong at once, and this file already
# documents every one of them for a NEIGHBOURING function:
#
#   * `list_deployments` does not scope by API key. cleanup_stale.py:391 records
#     the measurement — three DISTINCT keys for three DISTINCT accounts returned
#     byte-identical bodies, and the same key returned 44/27/0 minutes apart.
#     `_report_suspected_orphans` tolerates that because it only NAMES; a path
#     that CLOSES cannot.
#   * No provenance. The shared wallet hosts other repos — a live read found six
#     `dfci-infra-runner` among eleven active.
#   * No age floor. `_report_suspected_orphans` says it outright: a concurrent
#     run of THIS repo "is also leaseless mid-create, and lands in the same
#     window". That is the collision ci.yml:150-155 attributes to this very
#     function, and ci.yml's per-ref concurrency key does not prevent it across
#     two PRs.
#
# The path that merely NAMES strangers was guarded with three signals; the path
# that DESTROYS them had one. These guards are deliberately independent, so the
# recovery is safe on its own merits rather than because a mutex happens to hold
# (just-akash#267): a wider mutex would serialise the fleet's CI and still leave
# a cross-ACCOUNT close reachable.
STALE_RETRY_MIN_AGE_SECONDS = 15 * 60


def report_create_refused(operation_id: str | None, error: BaseException) -> None:
    """Say, bound to this operation, that the Console refused the create (Sentinel cbht79).

    Only an AkashAPIError that is not an upstream timeout is the Console's own answer to
    this request; a connection error, an unreadable response or a proxy timeout says
    nothing about whether the create was refused, so it prints nothing and its caller
    fails rather than skips.
    """
    if operation_id and isinstance(error, AkashAPIError) and not error.is_upstream_timeout():
        print(create_refused_line(operation_id, error.status), flush=True)


def report_outcome_complete(operation_id: str | None, exit_code: int) -> None:
    """The deploy CLI's last act in receipt mode: say it finished, and how (#545).

    Callers reconcile a "submitting" receipt by census only after seeing this line, so a
    child killed by a signal -- which never reaches it -- leaves its receipt pending.
    """
    if operation_id:
        print(outcome_complete_line(operation_id, exit_code), flush=True)


def _stale_recovery_refusal(*, quiet_wallet: bool | None) -> str | None:
    """Why the prefix-based recovery may not run here, or None (ROOT3 review of #546).

    The recovery selects by group prefix, which is not exact authority. It is kept for a
    human at a terminal on a wallet of their own: never CI, an agent, or a shared wallet.
    """
    from .bulk_close import NON_HUMAN_ENV

    for name in NON_HUMAN_ENV:
        if os.environ.get(name, "").strip():
            return f"{name} is set: the prefix-based recovery never runs in CI or from an agent"
    quiet_env = os.environ.get("AKASH_QUIET_WALLET", "").strip().lower()
    quiet_requested = quiet_wallet or (
        quiet_wallet is None and quiet_env not in {"", "0", "false", "no", "off"}
    )
    # The same key configuration wallet selection reads (AKASH_API_KEYS + AKASH_API_KEY).
    from .wallet_pool import configured_api_keys

    if len(configured_api_keys()) > 1 or quiet_requested:
        return (
            "a wallet pool is configured: the prefix-based recovery never runs on a shared wallet"
        )
    try:
        interactive = sys.stdin.isatty()
    except (AttributeError, ValueError):
        interactive = False
    if not interactive:
        return "stdin is not a terminal: the prefix-based recovery is human-only"
    return None


STALE_RETRY_MAX_CLOSE = 5


def _close_stale_for_retry(client, *, now: float | None = None) -> list[str]:
    """Close OUR OWN abandoned, lease-less deployments so a create can retry.

    Returns the dseqs closed. Never raises: this runs on an error path and must
    not replace the caller's real failure with its own.

    ⚠ IT FAILS TOWARDS NOT CLOSING. A leftover younger than the age floor is
    left alone and the retry may fail — a recoverable outcome. Destroying a
    concurrent run's in-flight deployment is not recoverable, and that is the
    one this function used to produce.
    """

    now = time.time() if now is None else now
    try:
        owner = client.account_address()
    except Exception as exc:  # noqa: BLE001 — never mask the caller's error
        _log(
            logging.WARNING,
            f"Stale recovery: could not resolve the account ({error_text(exc)}) — skipped",
        )
        return []

    # GUARD 1 — enumerate from the CHAIN, owner-scoped and authoritative.
    # ⛔ None IS NOT []. "Could not ask the chain" must never be swept as "holds
    # nothing": that collapse is how a broken enumeration reads as a clean account.
    # ⛔ TWO FAILURE MODES, NOT ONE. An earlier cut handled only the one that
    # RETURNS — `None`, "could not ask the chain" — and left the one that RAISES
    # bare. `list_active_deployments` calls `rest_urls()` outside any try, and
    # `rest_url()` raises RuntimeError on a bad or empty AKASH_REST_URL. It was
    # the ONLY unwrapped external call of five, in a function whose docstring
    # promises it never raises.
    #
    # ⚠ SEVERITY, STATED ACCURATELY. The single current caller ALSO wraps this
    # function in `except Exception`, so a raise did NOT reach the operator in
    # place of the create failure — it was logged as "Stale deployment cleanup
    # failed" and the retry proceeded. The defect was that this function was safe
    # only because something downstream covered it, while its own docstring
    # claimed the guarantee. A contract that holds by luck is one refactor from
    # not holding, and the next caller inherits a promise that was never true.
    try:
        active = chain.list_active_deployments(owner)
    except Exception as exc:  # noqa: BLE001 — never mask the caller's error
        _log(
            logging.WARNING,
            f"Stale recovery: chain enumeration raised ({error_text(exc)}) — skipped",
        )
        return []
    if active is None:
        _log(logging.WARNING, "Stale recovery: chain enumeration failed — closing nothing")
        return []

    candidates: list[tuple[float, str]] = []
    for dep in active:
        dseq = _extract_dseq(dep)
        if not dseq:
            continue
        age = _probe_age_seconds(dseq, now)
        # GUARD 2 — age floor. An unreadable age is NOT old enough: unknown must
        # never be read as safe to destroy.
        if age is None or age < STALE_RETRY_MIN_AGE_SECONDS:
            continue
        # GUARD 3 — no lease. A deployment holding a lease is somebody's live
        # workload. Per-DSEQ Console reads are unaffected by the listing defect.
        try:
            detail = client.get_deployment(str(dseq))
        except Exception as exc:  # noqa: BLE001 — unreadable is not closable
            # DEBUG, matching _report_suspected_orphans: a skipped dseq must not
            # appear in human-facing output, but a silent skip is untraceable.
            _log(
                logging.DEBUG,
                f"  stale recovery: {display(dseq, 'dseq')} "
                f"unreadable ({error_text(exc)}) — left alone",
            )
            continue
        if (detail or {}).get("leases") or (detail or {}).get("lease"):
            continue
        # GUARD 4 — provenance, read from chain. Repo-level is enough HERE only
        # because the age floor has already excluded our own concurrent runs;
        # on its own it is not, and _report_suspected_orphans says so.
        try:
            names = chain.deployment_group_names(owner, str(dseq))
        except Exception as exc:  # noqa: BLE001 — unreadable provenance is unproven
            _log(
                logging.DEBUG,
                f"  stale recovery: {display(dseq, 'dseq')} "
                f"provenance unreadable ({error_text(exc)})",
            )
            continue
        if not any(n.startswith(PLACEMENT_PREFIX) for n in names):
            continue
        candidates.append((age, str(dseq)))

    # GUARD 5 — cap, oldest first. Needing to close more than a handful to
    # unblock ONE create means something else is wrong and wants looking at,
    # not bulldozing.
    candidates.sort(reverse=True)
    closed: list[str] = []
    for _age, dseq in candidates[:STALE_RETRY_MAX_CLOSE]:
        try:
            client.close_deployment(dseq)
            closed.append(dseq)
            _log(logging.INFO, f"Closed stale deployment {display(dseq, 'dseq')}")
        except Exception as exc:  # noqa: BLE001 — keep going; report at the end
            _log(
                logging.WARNING,
                f"Could not close stale deployment {display(dseq, 'dseq')}: {error_text(exc)}",
            )
    if len(candidates) > STALE_RETRY_MAX_CLOSE:
        _log(
            logging.WARNING,
            f"Stale recovery: {len(candidates)} eligible, closed the "
            f"{len(closed)} oldest (cap {STALE_RETRY_MAX_CLOSE}).",
        )
    return closed


def _report_suspected_orphans(client, since_epoch_s: float, run_id: str = "") -> list[str]:
    """Name deployments a FAILED create may nonetheless have brought into existence.

    A create that raises is not proof that nothing was created. `POST /v1/deployments`
    writes on-chain state, so a gateway 500, a proxy timeout or a dropped connection can
    land *after* the transaction committed — measured shape: HTTP 500 returned 103
    SECONDS into the request. The deployment then exists, holds its deposit in escrow
    against the same grant every later run spends from, carries no tag, and nobody knows
    its dseq. That is the most expensive kind of leak precisely because nothing reports
    it: the next run's funding failure looks like a market outage.

    Attribution uses three signals now, and the third changes who gets named:
      * the dseq, which just-akash mints as a ms-epoch timestamp, is at or after the
        moment this create was issued — so it cannot be a pre-existing workload;
      * the deployment holds NO lease — one that won a lease is somebody's live
        workload, not the residue of a request that failed before returning a dseq;
      * its on-chain ``group_spec.name`` carries this repo's provenance prefix.

    THE THIRD SIGNAL REMOVES STRANGERS FROM THE REPORT. The shared Console wallet hosts
    other repos' deployments — a live read found six ``dfci-infra-runner`` among eleven
    active — and those are created concurrently, leaseless for a moment, inside exactly
    this window. Without provenance they were named as POSSIBLE ORPHAN, which sends an
    operator to destroy a sibling repo's live deployment. Naming the innocent is not a
    lesser failure than missing the guilty; it is the one that loses data.

    It suppresses only on POSITIVE foreign attribution — a known other-repo prefix — and
    never on "does not carry ours". This command deploys ARBITRARY caller SDLs: a user's
    own file may declare any placement key, and ``provenance.py``'s guard covers this
    repo's ``sdl/`` only. Reading "not our prefix" as "not our problem" would silently
    drop exactly the orphan whose SDL we never controlled.

    IT CLOSES WHAT IT CAN PROVE, AND ONLY THAT. The placement key is run-scoped, so a
    deployment carrying THIS process's run id was created by this very call — not by a
    sibling repo, and not by a concurrent run of our own. That create already raised, so
    the caller is abandoning it: a deployment we cannot return is by definition
    unclaimed, and leaving it open means escrow held against the grant every later run
    spends from, under a dseq nobody knows.

    Everything short of that proof is still REPORT ONLY. Repo-level provenance cannot
    single out one create's residue — a concurrent run of *this* repo stamps the same
    prefix, is also leaseless mid-create, and lands in the same window — so closing on it
    would destroy a healthy in-flight deploy. Naming the dseq makes cleanup a single
    command; guessing makes it a data-loss bug.

    Unreadable provenance keeps a deployment IN the report, marked unverified. Every LCD
    may have failed, and a leak we cannot attribute is still a leak — silence there would
    trade the loud failure for the expensive one.

    Never raises: this runs on an error path, and a failure to reconcile must not replace
    the original error with its own.
    """
    since_ms = int(since_epoch_s * 1000)
    try:
        active = client.list_deployments(active_only=True)
    except Exception as exc:  # noqa: BLE001 — diagnosis must never mask the real failure
        _log(logging.WARNING, f"Could not check for an orphaned deployment: {error_text(exc)}")
        return []

    suspects: list[str] = []
    for dep in active or []:
        if dep.get("leases") or dep.get("lease"):
            continue
        dseq = dep.get("dseq") or (dep.get("deployment") or {}).get("dseq")
        try:
            created_ms = int(dseq)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            # A dseq we cannot date is not evidence either way. Staying silent about it
            # is right: this path exists to name what we can prove, not to raise alarms.
            continue
        # Compared in WHOLE MILLISECONDS, on purpose. `time.time()` carries sub-ms
        # precision while a dseq is floored to its millisecond, so dividing the dseq
        # back to seconds made a deployment minted in the SAME millisecond as the
        # request compare as OLDER than it — i.e. the tightest true orphan, the one
        # created by this very call, was the one most likely to be missed.
        if created_ms >= since_ms:
            suspects.append(str(dseq))

    if not suspects:
        return []

    # The owner is needed to read provenance. Without it every suspect is unverified,
    # which is the honest degradation — never a reason to drop the report.
    try:
        owner = client.account_address()
    except Exception:  # noqa: BLE001 — diagnosis must never mask the real failure
        owner = ""

    reported: list[str] = []
    for dseq in suspects:
        try:
            names = chain.deployment_group_names(owner, dseq) if owner else []
        except Exception:  # noqa: BLE001 — this function is documented as never raising
            # An unreadable provenance must weaken the CLAIM, never replace the create
            # failure with a lookup failure. The caller is already handling a real error.
            names = []
        ours = any(n.startswith(PLACEMENT_PREFIX) for n in names)
        foreign = (
            bool(names) and not ours and all(n.startswith(SIBLING_REAPED_PREFIX) for n in names)
        )
        if foreign:
            # Positively somebody else's. Do not name it: an operator handed this dseq
            # would run `destroy` on a live deployment belonging to another repo.
            # DEBUG, not INFO: _log prints to stdout at INFO and above, and the whole
            # point of suppressing this deployment is that its dseq must not appear in
            # human-facing output next to `destroy` instructions. The trace stays
            # available for diagnosing a wrong suppression.
            _log(
                logging.DEBUG,
                f"  deployment {display(dseq, 'dseq')} was "
                f"created in this window but belongs to another "
                f"repo (group_spec.name={display(names, 'withheld')}) — suppressed",
            )
            continue

        # The NAME THAT MATCHED, not names[0]. A deployment may carry several groups,
        # and reporting the first one can print a foreign key beside a "this run" claim
        # — the one line an operator reads to decide whether the tool is right.
        mine_key = next((n for n in names if run_id and run_id_of(n) == run_id), "")
        our_key = next((n for n in names if n.startswith(PLACEMENT_PREFIX)), "")
        if mine_key:
            # PROVEN to be this call's residue. Close it rather than describing it.
            if _close_proven_orphan(client, dseq, mine_key):
                continue
            headline = (
                f"ORPHAN (this run, group_spec.name={display(mine_key, 'withheld')}) "
                "— COULD NOT CLOSE"
            )
            proof = (
                "Its provenance carries THIS run's id, so this call created it, and the "
                "automatic close failed"
            )
        elif our_key:
            headline = f"ORPHAN (confirmed ours, group_spec.name={display(our_key, 'withheld')})"
            proof = "Its on-chain provenance carries this repo's prefix"
        elif names:
            headline = (
                f"POSSIBLE ORPHAN (unattributed, group_spec.name={display(names[0], 'withheld')})"
            )
            proof = (
                "Its provenance names no repo we recognise — it may be from a caller "
                "SDL of ours, or another tenant's; check before destroying"
            )
        else:
            headline = "POSSIBLE ORPHAN (ownership unverified)"
            proof = (
                "Its provenance could not be read, so this may belong to another repo "
                "on the shared wallet — check before destroying"
            )
        _log(
            logging.ERROR,
            f"{headline}: deployment {display(dseq, 'dseq')} "
            f"was created during the failed request and "
            f"holds no lease. The create reported failure, but the transaction may still "
            f"have committed — it is holding escrow against the grant the next run spends "
            f"from. {display(proof, 'withheld')}. Verify and close: just-akash "
            f"status --dseq {display(dseq, 'dseq')} && "
            f"just-akash destroy --dseq {display(dseq, 'dseq')} -y",
        )
        emit(
            Code.DEPLOY_CREATE_ORPHAN_SUSPECTED,
            "error",
            f"deployment {display(dseq, 'dseq')} may have "
            f"been created by a create that reported failure",
            dseq=dseq,
            provenance=names or None,
            owned=ours,
        )
        reported.append(dseq)
    return reported


def _read_back_timed_out_create(
    client,
    error: AkashAPIError,
    *,
    since_epoch_s: float,
    sdl_content: str,
    receipt: DeploymentReceipt | None,
) -> str | None:
    """What a create that ended in an upstream timeout left behind (#266).

    Returns the DSEQ of the one deployment proven to be this create's, or None when the
    account provably holds nothing that could be. RAISES for everything in between, so a
    caller cannot mistake "could not tell" for "nothing there" and pay twice. Closes nothing.

    The chain's sources and the Console are all read, and a deployment any of them lists is
    looked at. It is not this create's only when its group names, fixed at create, are
    readable and differ from the submitted SDL's. It is this create's only when those names
    match, carry THIS process's run id, it is no older than the request, and it holds no
    lease; with a receipt, two chain sources must also agree on its groups.

    Seeing nothing is weaker than seeing something: a chain source can lag, and the Console
    can answer an empty page or another account's listing. So None also needs MIN_CONFIRMATIONS
    chain sources whose latest block is newer than the end of the read-back wait, less a
    small block-time grace (a source whose block time cannot be read never counts, and the
    decision fails closed without one), and a Console that lists exactly the deployments
    they list. With AKASH_REST_URL pinned there is one source, so absence cannot be proven.
    """
    expected = sorted(str(group["name"]) for group in artifact_identity(sdl_content)[0])
    wait = min(max(error.retry_after or 0, READ_BACK_DEFAULT_WAIT_S), READ_BACK_MAX_WAIT_S)
    _log(
        logging.WARNING,
        f"The create got an upstream timeout ({error_text(error)}). It may have landed: "
        f"reading back in {wait}s, before anything else is sent.",
    )
    time.sleep(wait)
    # The absence decision is made at the END of the wait, not at the timeout: a listing
    # whose latest block is older than that, less the block-time grace, may not show a
    # commit the origin made while we waited.
    fresh_from = time.time() - READ_BACK_BLOCK_GRACE_S

    owner = receipt["expected_owner"] if receipt is not None else client.account_address()
    if not is_canonical_akash_address(owner):
        raise RuntimeError("the creating account could not be read")
    leased: set[str] = set()

    def dseqs_of(rows: list[dict]) -> set[str]:
        dseqs: set[str] = set()
        for row in rows:
            if _extract_owner(row) not in (None, owner):
                continue
            dseq = str(_extract_dseq(row))
            if not canonical_dseq(dseq):
                raise RuntimeError("a listed deployment has no readable identity")
            dseqs.add(dseq)
            if row.get("leases") or row.get("lease"):
                leased.add(dseq)
        return dseqs

    on_chain = [
        (dseqs_of(rows), block_time)
        for rows, block_time in chain.active_deployments_by_source(owner)
    ]
    if not on_chain:
        raise RuntimeError("the chain listing could not be read")
    console_rows = client.list_deployments(active_only=True)
    on_console = dseqs_of(console_rows)
    since_ms = int(since_epoch_s * 1000)
    recent = {
        dseq
        for dseq in on_console.union(*(dseqs for dseqs, _ in on_chain))
        if int(dseq) >= since_ms - READ_BACK_CLOCK_SKEW_S * 1000
    }

    matches: list[str] = []
    unattributed = 0
    for dseq in sorted(recent):
        names = chain.deployment_group_names(owner, dseq)
        if not names:
            unattributed += 1
        elif sorted(names) == expected:
            matches.append(dseq)
    if not matches and not unattributed:
        current = [
            dseqs
            for dseqs, block_time in on_chain
            if block_time is not None and block_time.timestamp() > fresh_from
        ]
        if len(current) < MIN_CONFIRMATIONS:
            raise RuntimeError(
                f"nothing of ours is listed, but only {len(current)} of the "
                f"{MIN_CONFIRMATIONS} chain sources needed to prove that are up to date"
            )
        if console_rows and not on_console:
            raise RuntimeError("the Console listed only another account's deployments")
        if any(dseqs != on_console for dseqs in current):
            raise RuntimeError("the Console and the chain do not list the same deployments")
        return None
    if len(matches) != 1:
        raise RuntimeError(
            f"{len(matches)} recent deployments match this SDL and {unattributed} could not "
            "be attributed"
        )
    (match,) = matches
    if (
        not any(run_id_of(name) == _RUN_ID for name in expected)
        or int(match) < since_ms
        or match in leased
        or (
            receipt is not None
            and chain.corroborated_deployment_group_population(
                owner, match, receipt["group_population"]
            )
            != receipt["group_population"]
        )
    ):
        raise RuntimeError("one recent deployment matches this SDL but is not proven to be ours")
    return match


def _fmt_price(bid) -> str:
    amount, denom = _extract_bid_price(bid)
    return f"{amount} {display(denom, 'denom')}"


def _bid_within_ceiling(bid: dict[str, Any], ceiling: int) -> bool:
    price = _raw_bid_price(bid)
    if not isinstance(price, dict) or price.get("denom") != "uact":
        return False
    raw = price.get("amount")
    # JSON integers are exact. A decoded float may already have lost precision.
    if not isinstance(raw, (str, int)) or isinstance(raw, bool):
        return False
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return False
    return amount.is_finite() and 0 <= amount <= ceiling


def _bid_state(b) -> str:
    """Extract a bid's state, tolerating both flat and nested API shapes."""
    if not isinstance(b, dict):
        return "?"
    nested = b.get("bid", {})
    nested_state = nested.get("state", "?") if isinstance(nested, dict) else "?"
    return b.get("state", nested_state)


def _redeploy_poll_window() -> tuple[float, float, float]:
    """Fast-poll window for the issue-#19 re-deploy round: (total_wait,
    backup_courtesy, poll_interval) in seconds.

    Intentionally short — the phased patience of the normal selection path is
    exactly what aged the first round's bid past its ~5-min expiry, so the
    re-created order is leased aggressively (preferred wins instantly; backup
    only after the courtesy window). Override via JUST_AKASH_REDEPLOY_WAIT_S,
    JUST_AKASH_REDEPLOY_BACKUP_COURTESY_S, and JUST_AKASH_REDEPLOY_POLL_INTERVAL_S.
    """

    def _f(name: str, default: str) -> float:
        try:
            return float(os.environ.get(name, default))
        except ValueError:
            return float(default)

    return (
        _f("JUST_AKASH_REDEPLOY_WAIT_S", "75"),
        _f("JUST_AKASH_REDEPLOY_BACKUP_COURTESY_S", "20"),
        _f("JUST_AKASH_REDEPLOY_POLL_INTERVAL_S", "5"),
    )


def _is_open_bid(b) -> bool:
    """Whether a bid is still leasable.

    The Console API keeps returning bids after they expire (state flips away
    from `open`), and leasing a non-open bid is a guaranteed HTTP 400
    ("The selected bid is no longer open") — issue #14. Bids with no state
    field at all ("?") are treated as open so older/partial API shapes keep
    working.
    """
    return _bid_state(b) in ("open", "?")


def _classify_bid(provider: str | None, preferred: list[str], backup: list[str]) -> str:
    """Tag a bid by tier. With no allowlist set, every bid is ACCEPTED.
    Accepts None (a malformed bid with no provider field) — classified as
    FOREIGN when an allowlist is configured, ACCEPTED otherwise.
    """
    if not preferred and not backup:
        return "ACCEPTED"
    if provider and provider in preferred:
        return "PREFERRED"
    if provider and provider in backup:
        return "BACKUP"
    return "FOREIGN"


class _SelectionKwarg(TypedDict, total=False):
    """The single optional keyword handed to AuctionPolicy.

    ⛔ A TypedDict, NOT `dict[str, PreferredSelection]`. Pyright reads `**dict[str, V]`
    as "may supply ANY keyword with a value of type V", so it then reports the value as
    incompatible with every other field on the policy — measured here against
    `excluded_providers` and `required_proofs`, both `frozenset[str]`. `total=False`
    says exactly what is true: this mapping carries `preferred_selection` or nothing.
    """

    preferred_selection: "PreferredSelection"


def _selection_kwarg(selection: "PreferredSelection | None") -> _SelectionKwarg:
    """`{'preferred_selection': ...}` when asked for, `{}` otherwise.

    Keeping this a separate function is what lets the type narrow: the caller holds an
    Optional, the policy field does not, and an empty mapping carries no key at all.
    """
    if selection is None:
        return {}
    return {"preferred_selection": selection}


def _resolve_selection(select: str) -> "PreferredSelection":
    """Map the CLI's `--select` to the auction's mode.

    ⛔ AN UNKNOWN VALUE RAISES. Falling back to cheapest on a typo would be the worst
    outcome: the operator asked for a different placement policy, got the default, and
    nothing said so. A typo must be loud.
    """
    table = {
        "cheapest": PreferredSelection.CHEAPEST,
        "emptiest": PreferredSelection.EMPTIEST,
    }
    key = (select or "cheapest").strip().lower()
    if key not in table:
        raise ValueError(f"unknown --select {select!r}; expected one of {sorted(table)}")
    return table[key]


class _GroupKwarg(TypedDict):
    """The bid's group and that group's request, spread into `BidObservation`.

    ⛔ A TypedDict for the same reason as `_SelectionKwarg`: Pyright reads `**dict[str, V]`
    as V for every parameter. It is spread rather than written as `gseq=<name>,` because
    tests/test_lease_uses_winning_group.py mutates the FIRST such line in this file and
    must reach create_lease's argument, not this observation.
    """

    gseq: int | None
    resource_profile: "ResourceProfile | None"


def _count_gseqless(bids: list) -> int:
    """Bids in this round that do not say which group they are for (see observed_gseq)."""
    return sum(1 for bid in bids if isinstance(bid, dict) and _extract_gseq(bid) is None)


def _select_auction_bid(
    bids: list,
    *,
    preferred: list[str],
    backup: list[str],
    collection_window_seconds: float,
    fallback_window_seconds: float = 0,
    evaluated_at: float | None = None,
    observed_at_by_provider: dict[str, float] | None = None,
    capacity_by_provider: dict[str, "ProviderCapacity"] | None = None,
    preferred_selection: "PreferredSelection | None" = None,
    already_selected: frozenset[str] | None = None,
    resource_profiles: "dict[int, ResourceProfile] | None" = None,
    placement_group_count: int | None = None,
):
    """Normalize Console bids and delegate the decision to the shared core.

    `resource_profiles` maps gseq → the aggregate request derived from the SUBMITTED SDL
    (just_akash.request_profile). A bid receives its own group's profile only when it
    names a gseq: the core rejects a profiled bid with no group as unbound.

    The caller owns polling and clocks.  This adapter owns only translation
    between Console's response shape and the transport-neutral auction schema.
    """
    has_allowlist = bool(preferred or backup)
    eligible = frozenset(preferred + backup) if has_allowlist else None
    auction = Auction(
        AuctionPolicy(
            collection_window_seconds=collection_window_seconds,
            fallback_window_seconds=fallback_window_seconds,
            preferred_providers=frozenset(preferred),
            eligible_providers=eligible,
            # ⚠ DEFAULT IS UNCHANGED. An absent selection leaves AuctionPolicy on its
            # OWN default rather than restating it here — passing CHEAPEST explicitly
            # would pin just-akash to today's library default and silently diverge if
            # akash-lease-core ever changes it. So the key is omitted, not defaulted.
            #
            # ⛔ Built as a narrowed dict rather than `**({...} if x else {})`: inside
            # the `is not None` branch the value is a PreferredSelection, which is what
            # the field declares. The inline-conditional form leaves the type as
            # `PreferredSelection | None` at the call site and Pyright rejects it.
            **_selection_kwarg(preferred_selection),
        ),
        started_at=0,
    )
    raw_by_key = {}
    for index, raw_bid in enumerate(bids):
        if not isinstance(raw_bid, dict):
            continue
        provider = _extract_provider(raw_bid)
        if not provider:
            continue
        amount, denom = _extract_bid_price(raw_bid)
        bid_key = f"{provider}:{index}"
        bid_gseq = observed_gseq(_extract_gseq(raw_bid), resource_profiles, placement_group_count)
        group: _GroupKwarg = {
            "gseq": bid_gseq,
            "resource_profile": attach_profile(resource_profiles, bid_gseq),
        }
        try:
            observation = BidObservation(
                bid_key=bid_key,
                provider=provider,
                price=amount,
                denom=denom or "uakt",
                observed_at=(observed_at_by_provider or {}).get(
                    provider, collection_window_seconds
                ),
                # Console's legacy/partial bid shape omits state.  This adapter
                # has always treated that shape as leasable; normalize the
                # transport quirk here rather than teaching the core about it.
                state="open" if _is_open_bid(raw_bid) else _bid_state(raw_bid),
                # ⛔ THE LINK THAT WAS MISSING. `PreferredSelection.EMPTIEST` has shipped
                # since v0.8.0 and ranked on a capacity that nothing ever supplied, so it
                # was selectable and inert — it silently degraded to cheapest and said so
                # in `selection_reason`.
                # ⚠ `None` here means UNMEASURED, and the core treats it as unrankable
                # rather than as full. A provider whose /status could not be read must not
                # sort last for being unreachable.
                # ⚠ The FETCH stays with the caller. This adapter translates Console's
                # response shape and nothing else; putting an HTTP call per bid inside a
                # bid loop is the hot-path cost that kept the funding primitive off the
                # deploy path for weeks.
                capacity=(capacity_by_provider or {}).get(provider),
                # The GROUP this bid is for. An order split into groups lets a provider
                # bid on the subset it can actually host, and the core needs the group to
                # tell two bids from one provider apart. None = the shape did not say.
                **group,
            )
        except (TypeError, ValueError):
            continue
        auction.observe(observation)
        raw_by_key[bid_key] = raw_bid

    # ⭐ ANTI-AFFINITY. `already_selected` names the providers this DEPLOYMENT ROUND has
    # already placed on, so an N-region placement spreads across N distinct providers
    # instead of stacking on whichever one is cheapest N times over.
    #
    # ⛔ IT CHANGES THE ORDER, NEVER THE ELIGIBILITY — akash-lease-core's own words. If an
    # already-used provider is the ONLY bidder, it is still taken, because "taking it beats
    # failing to place". That is the correct trade at the measured ~93% provider fullness:
    # a soft spread wins placements, a hard exclusion loses them.
    #
    # ⚠ `None` and `frozenset()` are the same thing to the core (no spread requested), so a
    # caller that does not track placements is unaffected.
    #
    # ⛔⛔ AND IT ONLY ENGAGES UNDER `--select emptiest` WITH READABLE CAPACITY — measured,
    # against the assumption. The `taken` term lives INSIDE the core's `if emptiest and
    # readable:` branch; the else-branch is a plain `min(pool, key=price)` with no spread term.
    # So `already_selected` passed under CHEAPEST is silently INERT. The 2026-08-25 handoff
    # recorded the opposite ("needs NO capacity data ... the half that works today"); that is
    # false for v0.9.0. EMPTIEST is a PREREQUISITE for the spread, not a parallel lever.
    result = auction.evaluate(
        now=collection_window_seconds if evaluated_at is None else evaluated_at,
        already_selected=already_selected,
    )
    if result.status is not AuctionStatus.DECIDED or result.selected is None:
        return None, result
    return raw_by_key[result.selected.bid_key], result


def _cheapest_bid(pool: list, exclude: frozenset[str] = frozenset()):
    """Cheapest bid in ``pool`` whose provider is named and not in ``exclude``.

    Returns None when nothing qualifies, so a caller can widen the pool (retry
    with a smaller ``exclude``) rather than lease a bid it meant to skip. Bids
    with no provider are never returned — the caller could not lease them.
    """
    eligible = [b for b in pool if (p := _extract_provider(b)) and p not in exclude]
    if not eligible:
        return None
    return min(eligible, key=lambda b: _extract_bid_price(b)[0])


def _log_bid_table(
    bids: list,
    label: str,
    preferred: list[str] | None = None,
    backup: list[str] | None = None,
):
    preferred = preferred or []
    backup = backup or []
    has_allowlist = bool(preferred or backup)
    if not bids:
        _log(logging.INFO, f"  {label}: (none)")
        return
    _log(logging.INFO, f"  {label}: {len(bids)} bid(s)")
    for i, b in enumerate(bids):
        if not isinstance(b, dict):
            _log(logging.INFO, f"    [{i + 1}] (invalid bid entry)")
            continue
        provider = _extract_provider(b) or "unknown"
        state = _bid_state(b)
        suffix = ""
        if has_allowlist:
            suffix = f"  [{_classify_bid(provider, preferred, backup)}]"
        _log(
            logging.INFO,
            f"    [{i + 1}] provider={display(provider, 'address')}  "
            f"price={_fmt_price(b)}  state={display(state, 'state')}{suffix}",
        )


def _inject_env_into_sdl(sdl_content: str, env_vars: list[str]) -> str:
    if not env_vars:
        return sdl_content
    override_keys = {v.split("=", 1)[0] for v in env_vars}
    env_match = re.search(r"^(\s+)env:\s*\n", sdl_content, re.MULTILINE)
    if env_match:
        indent = env_match.group(1)
        entry_indent = indent + "  "
        block_start = env_match.end()
        remaining = sdl_content[block_start:]
        lines = remaining.splitlines(keepends=True)
        kept = []
        consumed = 0
        for line in lines:
            stripped = line.rstrip("\n")
            if stripped and not stripped.startswith(entry_indent):
                break
            consumed += len(line)
            if any(re.match(r"\s*- " + re.escape(key) + r"=", line) for key in override_keys):
                continue
            kept.append(line)
        new_entries = "".join(f"{entry_indent}- {var}\n" for var in env_vars)
        return sdl_content[:block_start] + new_entries + "".join(kept) + remaining[consumed:]
    expose_match = re.search(r"^(\s+)expose:\s*\n", sdl_content, re.MULTILINE)
    if expose_match:
        indent = expose_match.group(1)
        new_block = f"{indent}env:\n"
        for var in env_vars:
            new_block += f"{indent}  - {var}\n"
        return (
            sdl_content[: expose_match.start()] + new_block + sdl_content[expose_match.start() :]
        )
    return sdl_content


#: Flynn's Console wallets (OpenMix app/settings/config.py lease_owner_wallets). A deploy from one
#: of them NEVER runs without a provider allowlist (openmix-zgt4r PR-B, TEAMLEAD-flynn
#: 2026-10-22): with none, deploy takes ANY bid, which is how Flynn fleet leases landed on
#: third-party providers (9 leases, 2026-10-05..08).
FLYNN_WALLETS = frozenset(
    {
        "akash1cklqag0e0v794msgqkr6uwf7sr6zyy42gm78f0",  # console-1
        "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee",  # console-2
        "akash14n4rkmz64rn0tey0r5g07l8q5x0fh2h4hu44kt",  # console-3
    }
)
#: Flynn's own providers, named in the refusal. GPU lanes: h4i, h6i; 0-GPU lanes may add
#: hetzner_hel (ours per akash-providers-IaC clusters/hetzner_hel/vat-provider-sts-patch.yaml:98).
#: hetzner_hel: a public on-chain provider address, not a key (detect-secrets reads entropy)
_HETZNER_HEL = "akash1z9nr23cgweu45g2jktfx95v7g2xp8qlsa3ys2x"  # pragma: allowlist secret
FLYNN_OWN_PROVIDERS = {
    "h4i": "akash1hgulk6aekakqzc0v6wukrd3dy9n90f5gkl4ezk",
    "h6i": "akash1aaul837r7en7hpk9wv2svg8u78fdq0t2j2e82z",
    "hetzner_hel (CPU lanes only)": _HETZNER_HEL,
}


def _is_account(value) -> bool:
    """A canonical (checksummed bech32) akash1 address; anything else -- an empty string, a
    non-str, a prefix-only "akash1invalid" -- is no account at all, so it can never pass as
    "someone else's" wallet and open the auction (CodeRabbit, #477)."""
    return is_canonical_akash_address(value)


def _wallet_account(wallet, client) -> str | None:
    """The account a create will spend from: the pool's choice, else the API key's own (its
    JWT). None when it cannot be determined."""
    pooled = getattr(wallet, "account", None)
    if _is_account(pooled):
        return pooled
    try:
        account = client.account_address()
    except Exception as exc:
        # Not swallowed: an unknown account is treated as Flynn's (the caller fails closed),
        # and the reason is said out loud.
        _log(
            logging.WARNING,
            f"wallet account could not be resolved ({type(exc).__name__}); "
            "treated as a Flynn wallet: a provider allowlist is required",
        )
        return None
    if not _is_account(account):
        # Fail closed out loud (CodeRabbit, #477), naming the shape, never the raw value.
        size = len(account) if isinstance(account, str) else "-"
        _log(
            logging.WARNING,
            f"wallet account from the API key is not a canonical akash address "
            f"({type(account).__name__}, length {size}); "
            "treated as a Flynn wallet: a provider allowlist is required",
        )
        return None
    return account


def _refuse_open_auction(wallet, client) -> None:
    """With no provider allowlist, refuse a Flynn wallet -- or one we cannot identify (fail
    closed) -- BEFORE anything is created: it never deploys into an open auction."""
    account = _wallet_account(wallet, client)
    if account is not None and account not in FLYNN_WALLETS:
        return
    allowed = ", ".join(f"{name} {addr}" for name, addr in FLYNN_OWN_PROVIDERS.items())
    who = "could not be determined" if account is None else account
    raise RuntimeError(
        "No provider allowlist: AKASH_PROVIDERS (or --provider) is not set, and the "
        f"wallet ({who}) is Flynn's or unknown. Set AKASH_PROVIDERS to Flynn's "
        f"providers: {allowed}. A third-party provider needs a reviewed exception "
        "(inference-benchmark ops/leases/provider_policy.py PROVIDER_EXCEPTIONS) and "
        "is then named explicitly."
    )


def _eligible_bidders(bids: list, preferred: list[str], backup: list[str]) -> list[str]:
    """Distinct providers among `bids` (bid dicts or addresses) that the allowlist admits, in
    first-seen order. Every capacity probe goes through this, so a provider the policy
    excluded (FOREIGN) is never contacted (just-akash-nke, N6)."""
    seen: list[str] = []
    for b in bids:
        pr = _extract_provider(b) if isinstance(b, dict) else b
        if pr and pr not in seen and _classify_bid(pr, preferred, backup) != "FOREIGN":
            seen.append(pr)
    return seen


def _shorten_provider(address: str) -> str:
    """'akash1abcd…wxyz': first 10 and last 4 characters (GA D-20261223-126).

    Names which candidate to fix without writing the full address into a
    message, a log line or a diagnostic context."""
    if len(address) < 15:
        return address
    return f"{address[:10]}…{address[-4:]}"


def _enforce_owned_providers(
    preferred: list[str], backup: list[str]
) -> tuple[list[str], list[str]]:
    """Owned-only (just-akash-nke, GA D-20261222-111/113/244), checked BEFORE create.

    Every preferred and backup provider must be one of OWNED_PROVIDERS. With no allowlist the
    auction is restricted to OWNED_PROVIDERS. There is no opt-out (deploy() refuses
    --allow-third-party-providers until just-akash-at3).
    """
    named = list(dict.fromkeys(preferred + backup))
    bad = [p for p in named if not is_owned_provider(p)]
    if bad:
        # No full address in the message or the diagnostic (public repo, GA D-20261223-126):
        # the count, the position of the first refused one in the input list, and a
        # shortened form say which candidate to fix without writing the address down.
        first_position = named.index(bad[0]) + 1
        short = _shorten_provider(bad[0])
        why = (
            f"{len(bad)} provider(s) not one of our own providers "
            "(just_akash/owned_providers.OWNED_PROVIDERS); first refused at position "
            f"{first_position} of the input list ({short}); refusing before anything is created."
        )
        # Typed, like the opt-out refusal above: a policy refusal is a config error, never a
        # market/capacity condition (reader N5 on 27b39cd4). The context names the first
        # refused candidate in shortened form, so the run says which one to fix (GA on 19:35Z).
        emit(Code.CONFIG_ERROR, "error", why, provider=short, refused_providers=len(bad))
        raise RuntimeError(why)
    if not named:
        _log(
            logging.INFO,
            "No provider allowlist: restricted to our own providers (OWNED_PROVIDERS)",
        )
        return list(OWNED_PROVIDERS), []
    return preferred, backup


def _resolve_tier(arg_value: list[str] | None, env_name: str) -> list[str]:
    """CLI args (when not None) override env var; trim & drop empties."""
    if arg_value is not None:
        return [p.strip() for p in arg_value if p and p.strip()]
    raw = os.environ.get(env_name, "")
    return [a.strip() for a in raw.split(",") if a.strip()]


def _resolve_sdl_path(sdl_path: str, gpu: bool) -> str:
    """When ``gpu`` is set, prefer a ``<stem>-gpu<suffix>`` sibling SDL.

    Returns the GPU variant path if it exists next to ``sdl_path``, otherwise
    the original path (with a warning). This makes the ``--gpu`` flag honest:
    "use the GPU variant SDL if available".
    """
    if not gpu:
        return sdl_path
    p = Path(sdl_path)
    variant = p.with_name(f"{p.stem}-gpu{p.suffix}")
    if variant.exists():
        _log(logging.INFO, f"GPU mode: using GPU SDL variant {variant}")
        return str(variant)
    _log(logging.WARNING, f"--gpu set but no GPU variant found at {variant}; using {sdl_path}")
    return sdl_path


@sdl_operation
def _prepare_sdl_content(
    sdl_path: str,
    image: str | None = None,
    env_vars: list[str] | None = None,
    run_id: str | None = _RUN_ID,
    read_into: list[str] | None = None,
) -> str:
    """Read, validate, and apply image/SSH-key/env overrides to an SDL file.

    Shared by deploy() and update() so both paths transform the SDL identically.
    Returns the final SDL string ready to send to the Console API.

    ``run_id`` stamps the ``just-akash-*`` placement keys (this process's run by default).
    update() passes None: the run that matters is the one already on chain, which
    ``_restamp_run_for_update`` reads back. Stamping THIS process's fresh id there named a
    group the chain never had (openmix-me5w).

    ``read_into``, if given, is filled with the text as read from the file, before any
    transform, so the caller can check it against the text that gets submitted.
    """
    _log(logging.INFO, f"Reading SDL from {sdl_path}")
    sdl_path_obj = Path(sdl_path)
    if not sdl_path_obj.exists():
        raise RuntimeError(f"SDL file not found: {sdl_path}")

    with open(sdl_path_obj) as f:
        sdl_content = f.read()
    if read_into is not None:
        read_into.append(sdl_content)
    protect_content(sdl_content)
    _log(logging.DEBUG, f"SDL content length: {len(sdl_content)} bytes")

    # RUN-SCOPE THE PROVENANCE KEY. The repo prefix proves which repo created a
    # deployment; this makes it prove which RUN. That is the difference between
    # reporting a suspected orphan and being able to close it: a concurrent run of THIS
    # repo also stamps `just-akash-*`, is also leaseless mid-create, and also lands in
    # the same window, so repo-level provenance can never single out one create's
    # residue. See _report_suspected_orphans.
    #
    # Stamped BEFORE validation so a bad rewrite fails here, against our own validator,
    # rather than as an opaque rejection from the Console API.
    sdl_content, _run_keys = _stamp_run_or_refuse(sdl_content, run_id or "")
    if _run_keys:
        _log(logging.DEBUG, f"provenance keys for this run: {_run_keys}")

    try:
        validate_sdl(sdl_content)
    except SDLValidationError as e:
        _log(logging.ERROR, error_text(e))
        raise RuntimeError(error_text(e)) from e
    _log(logging.INFO, "SDL validation OK")

    if image:
        # Anchor to the YAML `image:` key at line start (after indentation) so a
        # comment that merely mentions "image:" can't be hijacked as the target.
        sdl_content, n_subs = re.subn(
            r"(?m)^(?P<indent>[ \t]*)image:[ \t]+\S[^\n]*",
            lambda m: f"{m.group('indent')}image: {image}",
            sdl_content,
            count=1,
        )
        if n_subs:
            _log(logging.INFO, f"Overrode image to: {image}")
        else:
            _log(logging.WARNING, f"--image {image} set but no 'image:' key found to override")

    if "PLACEHOLDER_SSH_PUBKEY_B64" in sdl_content:
        ssh_pubkey = os.environ.get("SSH_PUBKEY", "")
        if not ssh_pubkey:
            raise RuntimeError(
                "SDL requires SSH_PUBKEY but it's not set. "
                "Add your public key to .env or export SSH_PUBKEY."
            )
        encoded = base64.b64encode(ssh_pubkey.encode()).decode()
        sdl_content = sdl_content.replace("PLACEHOLDER_SSH_PUBKEY_B64", encoded)
        _log(logging.INFO, "Injected SSH public key (base64) into SDL")

    if env_vars:
        # Reject malformed entries before they become a broken SDL env line
        # (mirrors the `inject` command's validation).
        for position, var in enumerate(env_vars, start=1):
            key, sep, _ = var.partition("=")
            if not sep or not key:
                # Name the position and the expected shape only, never the value or a
                # piece of it: a bare secret (or an empty-key pair) passed on the CLI
                # would otherwise reach the exception and any traceback.
                raise RuntimeError(f"Invalid --env #{position}: expected KEY=VALUE")
        sdl_content = _inject_env_into_sdl(sdl_content, env_vars)
        _log(logging.INFO, f"Injected {len(env_vars)} env var(s) into SDL (provider-visible)")

    return sdl_content


# ── The canonical-form boundary (CodeRabbit #583; GA D-757) ─────────────────
# Every malformed input — unparseable, unsafe to parse, over a limit, or past the
# walk's node budget — is refused by _refuse_unparsed_sdl: one emit, one message, and
# no quote of the document, which can carry secrets. The limits below are checked on
# the RAW TEXT, before yaml.safe_load is even called, so a bad document never reaches
# a parser or a serialiser.

# The byte cap for one SDL text, checked on the raw text before anything is parsed.
# The largest SDL in this repo is 5.5KB (sdl/github-runner-probe.yaml); a real-world
# SDL is a few KB even with many services. 1_000_000 is ~200x the largest in this repo:
# parsing 1MB of YAML takes milliseconds, and the cap bounds the canonical text's
# memory (a document's JSON is O(n) in its text for any sane document). Beyond it is
# not an SDL this tool should canonicalise — and the refusal is the cheapest possible:
# a length check, no parse.
MAX_CANONICAL_SDL_BYTES = 1_000_000

# The nesting-depth cap for one SDL text, measured on the raw text without parsing
# (_max_sdl_depth). Real SDLs are ≤ ~10 levels (version/profiles/compute/<name>/
# resources/<kind>/<field>); 100 is 10x that. Its real job: stay far below the nesting
# at which PyYAML's own constructor overflows a default-limit interpreter (~300-450
# levels) — a text that PASSES the tripwire is guaranteed to parse without a
# RecursionError at the default limit; the parse-boundary catch below is only the
# backstop for non-default limits.
MAX_CANONICAL_SDL_DEPTH = 100

# The traversal budget of the document walk: every node of the parsed document's
# LOGICAL tree is billed — each alias expansion counted as a fresh visit — and the
# walk's own depth is billed against the same number. 10_000 is ~100x the largest SDL
# in this repo and ~500x any real one: a document that needs more visits to walk is
# already megabytes of YAML, and its alias-expanded canonical JSON is far larger
# still. The 12-level anchor bomb (~340B of YAML, ~24.5K logical nodes, 21MB of JSON
# at 16 levels) is refused on the 10_000th visit — microseconds, before json.dumps
# has materialised a byte of it. The depth half refuses what the visit count cannot:
# a shallow alias CHAIN (a16 wraps a15 wraps ...), whose visit count is small but
# whose depth would overflow any recursive consumer (the encoder, the read-back).
CANONICAL_NODE_BUDGET = 10_000

# The serialisation boundary's overflow set (GA D-757): a depth or an encode failure
# past what the interpreter can carry is the one fixed refusal, never a raw traceback.
_BOUNDARY_OVERRUNS = (RecursionError, OverflowError, UnicodeEncodeError)

# What yaml.safe_load can raise on bad TEXT (the parse boundary, GA D-757): YAMLError,
# and the built-ins PyYAML's scalar constructors raise raw (UnicodeDecodeError is a
# ValueError; AttributeError is `!!timestamp nope`, whose regex match is None).
_PARSE_FAILURES = (
    yaml.YAMLError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    IndexError,
    RecursionError,
    OverflowError,
)


class _NodeBudgetExceeded(ValueError):
    """The document walk exceeded CANONICAL_NODE_BUDGET (visits or depth): alias
    expansion would materialise far more JSON than an SDL before json.dumps could."""


def _refuse_unparsed_sdl() -> NoReturn:
    """The ONE fixed refusal for any SDL the canonical form cannot process: a document
    that does not parse (or does not parse safely — a bad explicit scalar raises raw
    ValueError, deep nesting a RecursionError), that is not UTF-8 encodable, that
    overflows the byte/depth tripwire or the walk's node budget, or whose
    serialisation/read-back overflows the interpreter's recursion. Every site emits
    the same SDL_ERROR and raises the same message: none may quote the document, and
    a caller never has to tell which refusal fired.
    """
    emit(
        Code.SDL_ERROR,
        "error",
        "the SDL could not be parsed for the canonical opt-out submission",
    )
    raise RuntimeError(
        "the SDL could not be parsed for the canonical opt-out submission ("
        "--allow-third-party-providers); nothing was created"
    ) from None


def _max_sdl_depth(text: str) -> int:
    """A cheap raw-text nesting estimate — no parsing. The deepest block indent (every
    space is at most one nesting level: YAML allows 1-space indents, so the max indent
    is an UPPER bound on block depth) plus the peak flow-bracket balance carried across
    lines (counted naively: a bracket inside a quoted string or a comment can only
    inflate the estimate, which is the safe direction for a tripwire). Blank and
    comment-only lines carry no structure and are skipped.
    """
    max_indent = 0
    max_flow = 0
    flow = 0
    for line in text.splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent > max_indent:
            max_indent = indent
        for ch in stripped:
            if ch in "[{":
                flow += 1
                if flow > max_flow:
                    max_flow = flow
            elif ch in "]}":
                flow -= 1
    return max_indent + max_flow


def _has_proto_key(node: object) -> bool:
    """True when a `__proto__` key sits anywhere in the parsed document, at any depth.

    An ITERATIVE walk — its recursive predecessor raised RecursionError on a deep
    alias chain instead of finishing — that bills every node it enters, each alias
    expansion included, against CANONICAL_NODE_BUDGET (in visits) and the budget
    again in the walk's own depth, so a document whose logical tree is far larger or
    far deeper than its text is refused before json.dumps would materialise it. A
    container met a second time on the CURRENT path (a self-referencing anchor,
    ``a: &a [*a]``) is a cycle and raises ValueError; one met in a different branch
    (``p: &s {x: 1}`` with ``q: *s``) is an ordinary repeated alias and stays
    allowed, just billed twice.
    """
    on_path: set[int] = set()
    visits = 0

    # A frame is [node, child_iterator] — the iterator is empty for a scalar.
    # Entering a container puts its id on the path; leaving it drops the id, so an
    # alias shared by sibling branches is not a cycle.
    def enter(n: object) -> list:
        nonlocal visits
        visits += 1
        # Depth = the ancestors already on the stack + the node being entered.
        if visits > CANONICAL_NODE_BUDGET or len(stack) + 1 > CANONICAL_NODE_BUDGET:
            raise _NodeBudgetExceeded(
                f"the parsed SDL exceeds the canonical node budget ({CANONICAL_NODE_BUDGET})"
            )
        if isinstance(n, (dict, list)):
            if id(n) in on_path:
                raise ValueError("the parsed SDL contains a cyclic structure")
            on_path.add(id(n))
            return [n, iter(n.values()) if isinstance(n, dict) else iter(n)]
        return [n, iter(())]

    stack: list = []
    frame = enter(node)
    while True:
        n = frame[0]
        if isinstance(n, dict) and "__proto__" in n:
            return True
        try:
            child = next(frame[1])
        except StopIteration:
            if isinstance(n, (dict, list)):
                on_path.discard(id(n))
            if not stack:
                return False
            frame = stack.pop()
            continue
        stack.append(frame)
        frame = enter(child)


def _canonical_sdl_text(sdl_content: str) -> str:
    """The canonical submission form of an SDL for the opt-out (just-akash-at3, GA
    D-20261222-233, option b): one parse decides both.

    Parse the run-stamped SDL exactly once, count the GPUs from that parsed document, and return
    the ASCII-escaped JSON of the same document — valid YAML with none of the ambiguity PyYAML
    and the Console's js-yaml disagree on (duplicate keys, merge keys, anchors/aliases, tags,
    a second document). The Console would deploy exactly what was counted. The placement-key
    line scanners do not read the canonical form: it is not reachable through deploy()
    (GA D-20261225-521), so they never see it, and a JSON SDL is not special-cased for them.

    In place for the opt-out, not reachable through deploy(): GA D-20261225-521 keeps the
    third-party flag refusing, so this function and its direct tests
    (tests/test_deploy_canonical_sdl.py) stand alone until the opt-out is restored.
    An SDL whose GPU count cannot be read (DerivedProfiles.unavailable_reason set) is NOT
    refused here: it is only logged, and the log does not carry the reason, which can quote
    SDL values. Whoever wires the opt-out must refuse on unavailable_reason.
    Fails closed, before anything is created: a
    document that is not UTF-8 encodable, that overflows the raw-text byte or depth
    limit (checked BEFORE parsing), that does not parse — or does not parse safely, a
    bad explicit scalar (`!!int nope`) raising raw ValueError and deep nesting a
    RecursionError — that is not a mapping, that carries a `__proto__` key at any
    depth, whose logical tree overflows the walk's node budget (alias expansion, the
    anchor bomb, or a deep alias chain), or whose values no JSON can carry (a
    timestamp, binary, NaN) — or whose re-serialisation would not read back as exactly
    the counted document — is refused. Every one of these is the ONE fixed refusal
    (the parse message, SDL_ERROR): none quotes the document, and a RecursionError or
    a raw ValueError never reaches a caller.
    """
    # A leading BOM is not structure the two parsers read the same: strip it. The canonical
    # form (JSON) never carries one back, so the Console never sees one.
    text = sdl_content.lstrip("\ufeff")
    # GA D-757(b): the size and depth limits are checked on the RAW TEXT, before
    # yaml.safe_load is even called: text that is not UTF-8 encodable (a lone
    # surrogate — the only in-process shape of non-UTF-8 bytes) cannot round-trip
    # through the Console, and text over the byte or depth limit is not an SDL. The
    # one fixed refusal — and the cheapest possible: no parser is involved.
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        _refuse_unparsed_sdl()
    if size > MAX_CANONICAL_SDL_BYTES:
        _refuse_unparsed_sdl()
    if _max_sdl_depth(text) > MAX_CANONICAL_SDL_DEPTH:
        _refuse_unparsed_sdl()
    try:
        doc = yaml.safe_load(text)
    except _PARSE_FAILURES:
        # PyYAML's constructors raise assorted built-ins for bad input, not only YAMLError:
        # ValueError for `v: !!int nope` or a bad !!float, AttributeError for
        # `!!timestamp nope`, RecursionError for nesting past the interpreter's budget.
        # Each means "could not be parsed": the one fixed refusal, never the raw error
        # (GA D-757). Named, not a broad except: the unmeasured-green ratchet (R1) and the
        # rule that a bug of ours must not read as bad input.
        _refuse_unparsed_sdl()
    if not isinstance(doc, dict):
        emit(
            Code.SDL_ERROR,
            "error",
            "the SDL root is not a mapping for the canonical opt-out submission",
        )
        raise RuntimeError(
            "the SDL root must be a mapping for the canonical opt-out submission "
            "(--allow-third-party-providers); nothing was created"
        )
    # A `__proto__` key at any depth: a YAML reader that assigns keys plainly (the Console's
    # js-yaml) would set the containing object's prototype instead of a value, and the GPUs
    # would not be counted as submitted. PyYAML reads it as an ordinary key, so the round
    # trip below cannot see it: the refusal walks the document itself.
    try:
        has_proto_key = _has_proto_key(doc)
    except _NodeBudgetExceeded:
        # Alias expansion past the node budget (the anchor bomb) or a logical depth
        # past it (a deep alias chain): the canonical JSON would be far larger than
        # an SDL. Refused before json.dumps has materialised a byte of it — the one
        # fixed refusal.
        _refuse_unparsed_sdl()
    except ValueError:
        # A self-referencing anchor (a: &a [*a]) is a cycle: the walk raises ValueError
        # when it meets the container twice on the current path — refuse it as the
        # typed SDL_ERROR.
        emit(
            Code.SDL_ERROR,
            "error",
            "the SDL carries a cyclic structure the canonical opt-out submission refuses",
        )
        raise RuntimeError(
            "the SDL carries a cyclic structure: the canonical opt-out submission's "
            "walk cannot finish it (--allow-third-party-providers); nothing was created"
        ) from None
    if has_proto_key:
        emit(
            Code.SDL_ERROR,
            "error",
            "the SDL carries a __proto__ key the canonical opt-out submission refuses",
        )
        raise RuntimeError(
            "the SDL carries a __proto__ key: the Console's YAML reader may set an "
            "object's prototype instead of the value, so the GPUs would not be counted "
            "as submitted (--allow-third-party-providers); nothing was created"
        )
    try:
        canonical = canonical_json_document(doc)
    except (TypeError, ValueError):
        emit(
            Code.SDL_ERROR,
            "error",
            "the SDL carries a value no JSON can hold for the canonical opt-out submission",
        )
        raise RuntimeError(
            "the SDL carries a value no JSON can hold (a timestamp, binary or non-finite "
            "number) for the canonical opt-out submission (--allow-third-party-providers); "
            "nothing was created"
        ) from None
    except _BOUNDARY_OVERRUNS:
        # A logical depth (a shallow alias chain) that overflowed the recursive encoder
        # rather than a value: the one fixed refusal, never a raw traceback.
        _refuse_unparsed_sdl()
    # The text must read back as EXACTLY the document counted: a re-serialisation that changes
    # a key's type or a float's class is not the same document, and would re-open the
    # PyYAML-vs-js-yaml disagreement this exists to close. A read-back that does not even
    # parse is the same refusal, not a raw YAMLError.
    try:
        read_back = yaml.safe_load(canonical)
    except yaml.YAMLError:
        emit(
            Code.SDL_ERROR,
            "error",
            "the SDL's canonical re-serialisation cannot be read back as the counted document",
        )
        raise RuntimeError(
            "the SDL's canonical re-serialisation cannot be read back as the counted document "
            "(--allow-third-party-providers); nothing was created"
        ) from None
    except _BOUNDARY_OVERRUNS:
        _refuse_unparsed_sdl()
    try:
        same_document = read_back == doc
    except _BOUNDARY_OVERRUNS:
        _refuse_unparsed_sdl()
    if not same_document:
        emit(
            Code.SDL_ERROR,
            "error",
            "the SDL's canonical re-serialisation would not read back as the counted document",
        )
        raise RuntimeError(
            "the SDL's canonical re-serialisation would not read back as the counted document "
            "(--allow-third-party-providers); nothing was created"
        )
    # The GPUs counted, from the very document that is submitted: the round-trip above proves
    # this text parses to exactly `doc`, so the count and the submission cannot diverge.
    try:
        profiles = derive_resource_profiles(canonical)
    except _BOUNDARY_OVERRUNS:
        _refuse_unparsed_sdl()
    if profiles.unavailable_reason is not None:
        # The reason can quote SDL values into a log, so it is not logged: an uncountable
        # SDL is only logged here, and whoever wires the opt-out must refuse on
        # unavailable_reason (see the docstring).
        detail = (
            "GPU count unavailable (reason not logged; the opt-out wiring must refuse "
            "on unavailable_reason)"
        )
    else:
        detail = profiles.describe()
    _log(
        logging.INFO,
        "OPT_OUT canonical SDL (one parse decides the count and the submission): " + detail,
    )
    return canonical


def _check_wallet_credit(client: AkashConsoleAPI, deposit: float) -> None:
    """Pre-deploy wallet probe: emit a structured ``WALLET_*`` diagnostic so a caller
    can tell "out of deploy credit" from "provider capacity outage" (the two failures
    that otherwise look identical). Reads the Console DepositAuthorization credit
    straight from the chain via ``chain.deploy_credit``.

    Warn-only — NEVER raises. A failed probe (no creds, LCD down) emits
    ``WALLET_CREDIT_QUERY_FAILED`` and returns; the deploy proceeds regardless. The
    caller decides whether to act (e.g. pre-fail a CI job); just-akash does not abort.
    """
    if not enabled():
        # Skip the JWT-mint + LCD round-trip entirely when diagnostics are silent
        # (e.g. an interactive terminal) — the probe is only useful to a consumer.
        return
    from . import chain  # lazy: chain.py queries the public LCD only for this probe

    try:
        address = client.account_address()
    except RuntimeError as e:
        emit(
            Code.WALLET_CREDIT_QUERY_FAILED,
            "warning",
            f"could not resolve account address for credit check: {error_text(e)}",
        )
        return
    try:
        credit = chain.deploy_credit(address)  # {denom: micro_units}
    except RuntimeError as e:
        emit(
            Code.WALLET_CREDIT_QUERY_FAILED,
            "warning",
            f"deploy-credit query failed (LCD unreachable?): {error_text(e)}",
            account=address,
        )
        return

    # uact (Akash Credit Token, USD-pegged, 1e6 = $1) is the Console deploy currency.
    uact = credit.get("uact", 0)
    low_threshold_uact = int(max(deposit * 2, 1.0) * 1_000_000)  # cover >= 2 deposits
    if uact <= 0:
        emit(
            Code.WALLET_INSUFFICIENT_CREDIT,
            "error",
            "no deploy credit (DepositAuthorization spend_limits is empty/zero) — "
            "deploy will likely fail with HTTP 402",
            account=address,
            deploy_credit_uact=uact,
            deposit_usd=deposit,
        )
    elif uact < low_threshold_uact:
        emit(
            Code.WALLET_LOW_CREDIT,
            "warning",
            f"deploy credit is low ({uact / 1e6:.2f} ACT ≈ ${uact / 1e6:.2f}) — "
            "may not survive a long run",
            account=address,
            deploy_credit_uact=uact,
            deposit_usd=deposit,
            low_threshold_uact=low_threshold_uact,
        )


def _yaml_placement_keys(text: str) -> list[str]:
    """``profiles.placement`` keys as YAML reads them; [] when the text does not parse (a
    templated SDL) or has no such mapping."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError:
        return []
    profiles = doc.get("profiles") if isinstance(doc, dict) else None
    placement = profiles.get("placement") if isinstance(profiles, dict) else None
    return [str(k) for k in placement] if isinstance(placement, dict) else []


def _sdl_placement_keys(sdl_path: str, gpu: bool) -> tuple[list[str], list[str]]:
    """(placement keys, the ones of ours only YAML sees) of the SDL deploy() will read, for
    the charter gate. An unreadable file yields none: Step 1 raises on it anyway, and still
    before anything is spent.

    ⛔ THE LINE SCANNER IS NOT THE ONLY READER. ``placement_keys`` (which stamp_charter
    rewrites by) reads only the canonical layout: ``  placement:`` at 2 spaces with nothing
    after it, unquoted keys at 4. A valid SDL with a 4-space indent, a trailing comment or a
    quoted key yields nothing there, and the gate would let a placement of ours out with no
    charter and no CHARTER_MISSING. So YAML is asked too, and every key of ours it alone
    sees is returned in the second list: gated like any other, and refused when a charter
    would have to stamp it."""
    p = Path(sdl_path)
    if gpu:
        variant = p.with_name(f"{p.stem}-gpu{p.suffix}")
        if variant.exists():
            p = variant
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return [], []
    keys = placement_keys(text)
    unscanned = [
        k for k in _yaml_placement_keys(text) if k not in keys and charter_mod.is_ours_placement(k)
    ]
    return keys + unscanned, unscanned


def _stamp_run_or_refuse(sdl_content: str, run_id: str) -> tuple[str, list[str]]:
    """stamp_run, with its ValueError (a deployment reference left naming no placement group,
    just-akash-mj9) turned into the RuntimeError every entry point reports, and a typed
    SDL_ERROR. Raised before anything is created or updated."""
    try:
        return stamp_run(sdl_content, run_id)
    except ValueError as e:
        emit(Code.SDL_ERROR, "error", error_text(e))
        raise RuntimeError(error_text(e)) from e


def _stamp_charter_or_refuse(sdl_content: str, charter_id: str) -> tuple[str, list[str]]:
    """stamp_charter, with its ValueError (a placement-group clash, a malformed charter id)
    turned into the RuntimeError every entry point reports, and a typed SDL_ERROR."""
    try:
        return stamp_charter(sdl_content, charter_id)
    except ValueError as e:
        emit(Code.SDL_ERROR, "error", error_text(e))
        raise RuntimeError(error_text(e)) from e


def _charter_wallet_label(charter: Charter, wallet, client) -> str:
    """The bind label of the wallet the pool SELECTED — checked against it, not assumed."""
    address = wallet.account
    # The address is only needed to read the label map; one key and a charter label needs
    # no Console round-trip.
    if not address and (not charter.wallet_label or os.environ.get(charter_mod.WALLET_LABELS_ENV)):
        address = client.account_address()
    return charter_mod.wallet_label_for(
        charter, address, configured_keys=getattr(wallet, "configured_keys", 1) or 1
    )


def _post_charter(charter: Charter) -> tuple[charter_mod.FlynnCharterClient, str]:
    """Write the charter to Flynn. Any failure refuses the deploy: nothing is created yet."""
    try:
        flynn = charter_mod.FlynnCharterClient()
        charter_id = flynn.post(charter)
    except charter_mod.CharterError as e:
        _log(logging.ERROR, f"CHARTER not accepted: {error_text(e)} — nothing created")
        emit(
            Code.CHARTER_POST_FAILED,
            "error",
            f"lease charter not accepted: {error_text(e)}",
            bead=charter.bead,
        )
        raise
    return flynn, charter_id


def _close_refused_deployment(client, dseq: str) -> bool:
    """Best-effort close after a refusal. True only when the close call returned:
    a caller must never report "closed" for a deployment that may still be live."""
    try:
        client.close_deployment(dseq)
    except Exception as cleanup_err:
        _log(
            logging.ERROR,
            f"Cleanup of {display(dseq, 'dseq')} also failed: {error_text(cleanup_err)}",
        )
        return False
    return True


def _fund_charter_lease(
    client, charter: Charter, dseq: str, price_amount, price_denom: str
) -> float:
    """Top the minimum-deposit order up to the charter's lifetime, then switch auto top-up
    OFF (ON when prod_pinned) — read back by set_auto_top_up. Returns the total deposit.

    ⛔ ANY FAILURE CLOSES THE LEASE. Underfunded, it dies early and reads as a provider
    fault; with auto top-up still on, it never expires — the uncapped lease a charter
    exists to prevent. Neither is worth keeping.
    """
    minimum = charter_mod.MIN_DEPOSIT
    try:
        if price_denom != "uact":
            raise RuntimeError(f"bid priced in {price_denom!r}, not uact")
        target = charter_mod.deposit_for(charter.max_hours, price_amount, charter.max_act)
        top_up = round(target - minimum, 6)
        # The Console refuses a deposit below its minimum: round a small remainder up when
        # the budget has room for it, else leave it (under-funded by < 0.5 ACT).
        if 0 < top_up < minimum:
            top_up = minimum if minimum * 2 <= charter.max_act else 0.0
        if top_up > 0:
            client.deposit_deployment(dseq, top_up)
            _log(logging.INFO, f"CHARTER deposit +{top_up:g} USD (total {minimum + top_up:g})")
        # Written in BOTH cases: a new deployment has no settings at all (the Console
        # 404s them, which reads as OFF), so a prod-pinned lease left alone would run out
        # at max_hours exactly like a job lease.
        client.set_auto_top_up(dseq, charter.prod_pinned)
        _log(
            logging.INFO,
            f"CHARTER auto top-up {'ON (prod_pinned)' if charter.prod_pinned else 'OFF'} "
            "(verified by read-back)",
        )
    except Exception as e:
        _log(
            logging.ERROR,
            f"CHARTER funding failed for {display(dseq, 'dseq')}: {error_text(e)} — closing",
        )
        closed = _close_refused_deployment(client, dseq)
        outcome = "lease closed" if closed else "lease close FAILED; close it manually"
        emit(
            Code.CHARTER_DEPOSIT_FAILED,
            "error",
            f"charter deposit/auto top-up failed; {outcome}: {error_text(e)}",
            dseq=dseq,
            closed=closed,
        )
        raise RuntimeError(
            f"charter deposit/auto top-up failed for {display(dseq, 'dseq')}; "
            f"{outcome}: {error_text(e)}"
        ) from e
    return minimum + top_up


def _bind_charter(flynn, charter_id: str, charter: Charter, wallet_label: str, dseq: str) -> bool:
    """Bind the charter to the lease. A failure KEEPS the lease (it is funded and capped;
    Flynn shows it as uncharted and pages) — closing a healthy lease over a ledger write
    would trade a bookkeeping gap for a lost workload."""
    try:
        flynn.bind(
            charter_id,
            wallet=wallet_label,
            dseq=dseq,
            endpoint_url=charter.endpoint_url,
            telemetry_url=charter.telemetry_url,
        )
    except charter_mod.CharterError as e:
        _log(logging.ERROR, f"CHARTER {charter_id} NOT bound: {error_text(e)} — lease kept")
        emit(
            Code.CHARTER_BIND_FAILED,
            "error",
            f"charter bind failed; lease kept: {error_text(e)}",
            dseq=dseq,
            charter_id=charter_id,
        )
        return False
    _log(logging.INFO, f"CHARTER {charter_id} bound to {display(dseq, 'dseq')} ({wallet_label})")
    return True


@sdl_operation
def deploy(
    sdl_path: str,
    gpu: bool = False,
    image: str | None = None,
    bid_wait: int = 60,
    bid_wait_retry: int = 120,
    env_vars: list[str] | None = None,
    preferred_providers: list[str] | None = None,
    backup_providers: list[str] | None = None,
    deposit: float = 5.0,
    select: str = "cheapest",
    already_selected: list[str] | None = None,
    receipt_path: str | None = None,
    receipt_operation_id: str | None = None,
    quiet_wallet: bool | None = None,
    charter: Charter | None = None,
    recover_stale_on_conflict: bool = False,
    allow_third_party_providers: bool = False,
    max_bid_uact: int | None = None,
) -> dict:
    if allow_third_party_providers:
        # GA D-20261222-244: the D-233 stop rule. Four reads each found an SDL that PyYAML and
        # the Console's js-yaml read differently, so a GPU could pass a count of 0. The opt-out
        # stays off until just-akash-at3 counts and submits the same canonical text.
        why = (
            "--allow-third-party-providers is disabled until just-akash-at3: our workloads take "
            "bids only from our own providers (OWNED_PROVIDERS). Nothing was created."
        )
        # A typed code, so runner-pool.yml stops at once instead of retrying the refusal as an
        # unclassified failure and reporting PROVIDER_CAPACITY (reader N5 on 27b39cd4).
        emit(Code.CONFIG_ERROR, "error", why, option="--allow-third-party-providers")
        raise RuntimeError(why)
    # deposit is user-controlled (--deposit); reject non-finite/non-positive
    # values before they reach json.dumps (which would emit invalid NaN/Infinity).
    if not math.isfinite(deposit) or deposit <= 0:
        raise RuntimeError(f"Invalid deposit {deposit!r}: must be a positive, finite USD amount.")

    if bid_wait_retry < bid_wait:
        raise ValueError(
            "bid_wait_retry is the total auction deadline and must be greater than "
            "or equal to bid_wait"
        )
    receipt_arguments = (receipt_path, receipt_operation_id)
    if any(value is not None for value in receipt_arguments) and not all(
        value is not None for value in receipt_arguments
    ):
        raise RuntimeError(
            "deployment receipt arguments are all-or-none: receipt_path and receipt_operation_id"
        )
    # ⛔ #545: the stale-deployment recovery picks what to close by group PREFIX and then
    # re-sends a create whose first outcome is unknown. A receipt exists to bind ONE create
    # to exact authority, so the two cannot be combined. Refused here, before any spend.
    if recover_stale_on_conflict and receipt_path is not None:
        raise RuntimeError(
            "recover_stale_on_conflict cannot be combined with a deployment receipt: "
            "receipt mode never closes by prefix or re-sends a create"
        )
    if recover_stale_on_conflict:
        refusal = _stale_recovery_refusal(quiet_wallet=quiet_wallet)
        if refusal is not None:
            raise RuntimeError(f"recover_stale_on_conflict refused: {refusal}")
    fallback_wait = bid_wait_retry - bid_wait
    # ⛔ VALIDATE BEFORE YOU SPEND. This raises on a bad --select, and it must raise HERE:
    #   resolving it next to its use (just before the auction) put it AFTER
    #   create_deployment, so a typo bought a deployment and a deposit before failing.
    #   Argument validation is free; do it before the first irreversible step.
    _selection = _resolve_selection(select)
    # ⭐ ANTI-AFFINITY INPUT, normalised beside the selection mode and for the same reason:
    # validate before the first irreversible step. Empty and None are the same thing to the
    # core — no spread requested — so a caller that does not track placements is unaffected.
    #
    # ⚠ Addresses are NOT validated against the allowlist. A caller naming a provider it
    # placed on last round is stating a FACT about its own history; rejecting an unknown
    # address would turn a spread hint into a failure, and the core already treats the set as
    # ordering-only. Blank entries are dropped so `--already-selected ""` cannot poison it.
    _already_selected = frozenset(a.strip() for a in (already_selected or []) if a and a.strip())
    AuctionPolicy(
        collection_window_seconds=bid_wait,
        fallback_window_seconds=fallback_wait,
    )

    # ⛔ LEASE CHARTER GATE (openmix-pvr6.1), before the wallet is even chosen: under
    # enforce, an uncharted placement of ours must cost nothing. Read from the file as
    # given; Step 1's transforms only ever stamp just-akash- keys, which are not ours.
    _charter_mode = charter_mod.mode()
    _charter_keys, _unscanned = _sdl_placement_keys(sdl_path, gpu)
    _ours = any(charter_mod.is_ours_placement(k) for k in _charter_keys)
    if charter is not None and charter.ambient and not _ours:
        # JUST_AKASH_CHARTER_JSON is a job-wide default: a dfci-*/just-akash-* deploy in the
        # same job is not refused for it, it simply has no charter (AC1: unchanged).
        _log(
            logging.INFO,
            f"{charter_mod.CHARTER_JSON_ENV} ignored: placement "
            f"{_charter_keys or '(none)'} is not ours",
        )
        charter = None
    if charter is not None and not _ours:
        raise RuntimeError(
            f"a lease charter was given, but placement {_charter_keys or '(none)'} is not one "
            "Flynn attributes to us (flynn-*, fleet-*, dcloud, akash); the charter could never "
            "be matched to the lease"
        )
    _unstampable = [k for k in _unscanned if uncharted_key(k).startswith(OURS_PREFIXES)]
    if charter is not None and _unstampable:
        msg = (
            f"placement {', '.join(_unstampable)} is in an SDL layout the charter stamp cannot "
            "rewrite (it needs `  placement:` at 2 spaces with no trailing comment, and "
            "unquoted keys at 4); the lease could not carry its charter id. Reformat the SDL"
        )
        emit(Code.SDL_ERROR, "error", msg, placements=_unstampable)
        raise RuntimeError(msg)
    try:
        _uncharted = charter_mod.gate(_charter_keys, charter, _charter_mode)
    except charter_mod.CharterMissing as e:
        emit(Code.CHARTER_MISSING, "error", error_text(e), mode=_charter_mode)
        raise
    if _uncharted:
        _log(
            logging.WARNING,
            f"CHARTER missing for placement {', '.join(_uncharted)} — proceeding "
            f"({charter_mod.MODE_ENV}=warn; enforce will refuse this deploy)",
        )
        emit(
            Code.CHARTER_MISSING,
            "warning",
            f"no lease charter for placement {', '.join(_uncharted)}",
            mode=_charter_mode,
            placements=_uncharted,
        )
    # A chartered order is created at the Console minimum and topped up once the winning
    # bid's price is known; the wallet is still chosen, and probed, for the whole budget
    # the charter may spend. Without a charter all three are --deposit, as before.
    if charter is not None and deposit != 5.0:
        _log(
            logging.WARNING,
            f"--deposit {deposit:g} is ignored: the charter sizes the escrow from max_hours",
        )
    create_deposit = charter_mod.MIN_DEPOSIT if charter is not None else deposit
    budget = charter.max_act if charter is not None else deposit

    from .wallet_pool import select_client_for_create

    required_uact = math.ceil(budget * 1_000_000)
    # openmix-wxs8: OPT-IN (--quiet-wallet / AKASH_QUIET_WALLET=1; None reads the env): with
    # several keys, the wallet must be funded AND quiet. Default: funding-only, as before.
    wallet = select_client_for_create(
        required_uact, client_factory=AkashConsoleAPI, quiet=quiet_wallet
    )
    client = wallet.client
    if wallet.configured_keys > 1:
        _log(
            logging.INFO,
            f"WALLET policy={wallet.policy_version} "
            f"selected_account={display(wallet.account, 'address')} "
            f"available_uact={wallet.available_uact} distinct_accounts="
            f"{wallet.distinct_accounts}/{wallet.configured_keys}",
        )

    preferred = _resolve_tier(preferred_providers, "AKASH_PROVIDERS")
    # The backup tier is EXPLICIT ONLY: a provider the caller names with --backup-provider.
    # AKASH_PROVIDERS_BACKUP in the environment is never consulted -- an inherited backup tier
    # (.env.example once shipped 10 third-party providers there) is how deploys that never asked
    # for one landed on providers nobody chose (Flynn fleet leases, 2026-10-05..08).
    backup = [p.strip() for p in (backup_providers or []) if p and p.strip()]
    env_backup = [a for a in os.environ.get("AKASH_PROVIDERS_BACKUP", "").split(",") if a.strip()]
    if env_backup and backup_providers is None:
        if not preferred:
            # A legacy backup-only environment: ignoring it would leave BOTH tiers empty, an
            # open auction -- the opposite of the restriction it used to mean. Refuse before
            # anything is created; the caller names the tier it wants.
            raise RuntimeError(
                "AKASH_PROVIDERS_BACKUP is set but no longer read, and no preferred provider is "
                "set: refusing rather than guess the tier. Name the providers with --provider "
                "(or AKASH_PROVIDERS) and/or --backup-provider."
            )
        _log(
            logging.WARNING,
            "AKASH_PROVIDERS_BACKUP is set in the environment and ignored: the backup tier is "
            "only what --backup-provider names",
        )
    named_allowlist = bool(preferred or backup)
    if not named_allowlist:
        _refuse_open_auction(wallet, client)
    # Owned-only (just-akash-nke): refuses before anything is created, and with no allowlist
    # restricts the auction to our own providers, so any other bid is FOREIGN and rejected.
    preferred, backup = _enforce_owned_providers(preferred, backup)
    has_allowlist = bool(preferred or backup)

    _log(
        logging.INFO,
        f"CONFIG  sdl={sdl_path}  gpu={gpu}  image={image or '(default)'}  "
        f"preferred_window={bid_wait}s  fallback_deadline={bid_wait_retry}s total",
    )
    if preferred:
        _log(
            logging.INFO,
            f"PREFERRED_PROVIDERS ({len(preferred)}): {display(preferred, 'address_list')}",
        )
    if backup:
        _log(logging.INFO, f"BACKUP_PROVIDERS ({len(backup)}): {display(backup, 'address_list')}")
    if not named_allowlist:
        _log(logging.INFO, "ALLOWED_PROVIDERS: our own providers only (no allowlist named)")

    # Step 1: Read + validate + transform SDL (resolve GPU variant first)
    sdl_path = _resolve_sdl_path(sdl_path, gpu)
    _log(logging.INFO, "STEP 1: Preparing SDL")
    sdl_content = _prepare_sdl_content(sdl_path, image=image, env_vars=env_vars)
    protect_content(sdl_content)
    charter_id = flynn = charter_wallet_label = None
    if charter is not None:
        # The label is resolved BEFORE the charter is written: a lease that cannot be bound
        # is an uncharted lease, and finding that out after the spend is too late.
        charter_wallet_label = _charter_wallet_label(charter, wallet, client)
        # Stamping can only fail on the KEYS (a merge of two placement groups), never on
        # the id, so a dry run with a placeholder id refuses before anything is written.
        _stamp_charter_or_refuse(sdl_content, "ch-" + "0" * 10)
        flynn, charter_id = _post_charter(charter)
        sdl_content, _stamped = _stamp_charter_or_refuse(sdl_content, charter_id)
        validate_sdl(sdl_content)
        protect_content(sdl_content)
        _log(
            logging.INFO,
            f"CHARTER {charter_id}  bead={charter.bead}  kind={charter.kind}  "
            f"max_hours={charter.max_hours:g}  max_act={charter.max_act:g}  "
            f"placement={', '.join(_stamped) or ', '.join(_charter_keys)}",
        )
    _check_wallet_credit(client, budget)
    # ⛔ RE-CHECK QUIET AS LATE AS POSSIBLE, BUT BEFORE THE RECEIPT. The receipt binds the
    # owner, so a re-selection after it would record the wrong wallet. It runs AFTER the
    # credit probe (an LCD round-trip) so that probe is not inside the window. What remains
    # between this line and create_deployment is the receipt's account_address() (one Console
    # call) and a local file write: seconds at worst, not zero. Quiet is evidence, not a lock.
    if getattr(wallet, "contention_aware", False):
        from .wallet_pool import confirm_quiet_or_reselect

        rechecked = confirm_quiet_or_reselect(
            wallet, required_uact, client_factory=AkashConsoleAPI
        )
        if rechecked is not wallet:
            _log(
                logging.WARNING,
                "WALLET became busy before create; re-ranked to "
                f"selected_account={display(rechecked.account, 'address')}",
            )
            wallet = rechecked
            client = wallet.client
            # The guards hold for the wallet that CREATES: a swap onto a Flynn wallet with no
            # named allowlist is refused here, before the receipt (CodeRabbit, #477), and so
            # is the third-party opt-out on a Flynn or unresolved account (nke, MiniMax B1).
            if not named_allowlist:
                _refuse_open_auction(wallet, client)
            _check_wallet_credit(client, budget)  # the probe described the OLD wallet
            if charter is not None:
                charter_wallet_label = _charter_wallet_label(charter, wallet, client)

    prepared_receipt = None
    if receipt_path is not None:
        from .wallet_pool import configured_api_keys

        actual_owner = client.account_address()
        prepared_receipt = prepare_receipt(
            receipt_path,
            operation_id=str(receipt_operation_id),
            owner=actual_owner,
            sdl_content=sdl_content,
            # #363: record WHICH configured credential created this deployment, so
            # cleanup can select it without re-deriving ownership over the network.
            credential_binding=credential_binding_for(
                configured_api_keys(), getattr(client, "api_key", None)
            ),
        )

    # Step 2: Create deployment (with stale-deployment recovery)
    _log(
        logging.INFO,
        f"STEP 2: Creating deployment via Console API (escrow deposit: {create_deposit} USD)...",
    )
    # Stamped BEFORE the request so a deployment created by THIS call can be told from
    # one that already existed. See _report_suspected_orphans.
    _create_started = time.time()
    if prepared_receipt is not None:
        prepared_receipt = mark_submitting(*prepared_receipt)
    create_retried = False
    try:
        try:
            deployment_response = client.create_deployment(sdl_content, deposit=create_deposit)
        except AkashAPIError as timeout:
            # ⛔ ONLY AN UPSTREAM TIMEOUT, AND ONLY BEHIND A READ-BACK (#266). A create is not
            # idempotent: it is sent again once, and only when the read-back proved that the
            # first one created nothing. Every other outcome fails below, as it always did.
            if not timeout.is_upstream_timeout():
                raise
            try:
                landed = _read_back_timed_out_create(
                    client,
                    timeout,
                    since_epoch_s=_create_started,
                    sdl_content=sdl_content,
                    receipt=prepared_receipt[1] if prepared_receipt is not None else None,
                )
            except Exception as unproven:  # noqa: BLE001 — unknown is never a licence to re-send
                _log(
                    logging.WARNING,
                    f"Read-back INCONCLUSIVE, so nothing is re-sent: {error_text(unproven)}",
                )
                raise timeout from None
            if landed is not None:
                _log(
                    logging.WARNING,
                    f"Read-back: the create LANDED as {display(landed, 'dseq')}. Continuing "
                    "with it; nothing is re-sent.",
                )
                # No create response exists, so no manifest: the Console uses its own record.
                deployment_response = {"dseq": landed}
            else:
                _log(
                    logging.WARNING,
                    "Read-back: the create did NOT land. Sending it once more, for the last time.",
                )
                create_retried = True
                # The stale recovery would POST a third time.
                recover_stale_on_conflict = False
                deployment_response = client.create_deployment(sdl_content, deposit=create_deposit)
    except RuntimeError as e:
        if "already exists" in error_text(e).lower():
            # ⛔ #545: "already exists" proves neither that this create committed nor
            # which older deployment blocked it. The outcome is UNRESOLVED: record it,
            # alert, and send nothing else -- no close chosen by prefix, no second create.
            if prepared_receipt is not None or not recover_stale_on_conflict:
                # FIRST, and flushed: the caller's signal must not depend on the receipt
                # write below succeeding (ROOT3 review of #546).
                _log(logging.ERROR, CREATE_CONFLICT_MARKER)
            if prepared_receipt is not None:
                try:
                    mark_create_unresolved(*prepared_receipt, reason="already_exists")
                except Exception as receipt_error:
                    # Report only what is true: the receipt still reads "submitting".
                    emit(
                        Code.DEPLOY_CREATE_FAILED,
                        "error",
                        "create answered 'already exists'; outcome unresolved, and the "
                        "receipt could not record it (still submitting). No close and no "
                        "second create were sent.",
                    )
                    raise RuntimeError(
                        "NON-RETRYABLE CREATE OUTCOME AMBIGUOUS: Console answered "
                        "'already exists', but the local recovery receipt could not record "
                        "it. The receipt remains a create-submitted recovery seed; reconcile "
                        "it against the chain before any retry. "
                        f"Receipt error: {error_text(receipt_error)}"
                    ) from receipt_error
                _log(
                    logging.ERROR, f"Create deployment UNRESOLVED: {RECEIPT_CREATE_ALREADY_EXISTS}"
                )
                emit(
                    Code.DEPLOY_CREATE_FAILED,
                    "error",
                    "create answered 'already exists'; outcome unresolved, recorded in the "
                    "receipt. No close and no second create were sent.",
                )
                raise RuntimeError(RECEIPT_CREATE_ALREADY_EXISTS) from e
            if not recover_stale_on_conflict:
                _log(
                    logging.ERROR,
                    f"Create deployment UNRESOLVED: {CREATE_ALREADY_EXISTS_UNRESOLVED}",
                )
                emit(
                    Code.DEPLOY_CREATE_FAILED,
                    "error",
                    "create answered 'already exists'; outcome unresolved. No close and no "
                    "second create were sent (stale recovery is opt-in).",
                )
                raise RuntimeError(CREATE_ALREADY_EXISTS_UNRESOLVED) from e
            # Opt-in only (--recover-stale-on-conflict). Never reached in receipt mode.
            _log(
                logging.WARNING,
                "Deployment already exists — closing stale deployments and retrying...",
            )
            try:
                # Aged against the moment the create was ATTEMPTED, not a fresh
                # clock read. If the recovery runs long after, deployments then
                # compare as YOUNGER and fewer qualify — the conservative
                # direction for a function whose next act is to close things.
                _close_stale_for_retry(client, now=_create_started)
            except Exception as cleanup_err:  # noqa: BLE001 — documented as never raising
                _log(logging.ERROR, f"Stale deployment cleanup failed: {error_text(cleanup_err)}")
            # Retry once after cleanup
            try:
                deployment_response = client.create_deployment(sdl_content, deposit=create_deposit)
            except RuntimeError as retry_err:
                _log(
                    logging.ERROR, f"Create deployment FAILED after retry: {error_text(retry_err)}"
                )
                emit(
                    Code.DEPLOY_CREATE_FAILED,
                    "error",
                    f"create deployment failed after retry: {error_text(retry_err)}",
                )
                _report_suspected_orphans(client, _create_started, _RUN_ID)
                raise RuntimeError(
                    f"Failed to create deployment after retry: {error_text(retry_err)}"
                ) from retry_err
        else:
            # ⛔ NAME AN UPSTREAM TIMEOUT AS UPSTREAM. A Cloudflare 524 is the proxy
            # giving up on Akash's origin; it says nothing about the change under
            # test. Reported as a plain create failure it reads as "this PR broke
            # the E2E", the leg gets called flaky, and it is re-run by hand at real
            # Akash cost per round (#266).
            if isinstance(e, AkashAPIError) and e.is_upstream_timeout():
                _log(
                    logging.ERROR,
                    "Create deployment FAILED — UPSTREAM TIMEOUT, not this change: "
                    f"{error_text(e)}",
                )
                emit(
                    Code.DEPLOY_CREATE_FAILED,
                    "error",
                    f"create deployment failed UPSTREAM (HTTP {e.status}"
                    f"{', ' + e.error_name if e.error_name else ''}): the Console API's "
                    f"proxy gave up on its origin. This is NOT evidence about the code "
                    f"under test.",
                )
                # ⛔ AND WE DO NOT RE-POST IT, THOUGH THE BODY SAYS retryable:true.
                # That flag is Cloudflare describing its own proxy semantics — it
                # cannot describe whether the origin committed, because Cloudflare
                # does not know. This file's own _report_suspected_orphans records
                # the measured counter-case: a PROXY TIMEOUT can land after the
                # transaction committed (HTTP 500 at 103s). A blind retry on a
                # non-idempotent create double-spends escrow on exactly the failure
                # that is hardest to see. The one retry there is sits above, behind
                # _read_back_timed_out_create; reaching here means it was not allowed,
                # or was spent.
                # ⛔ `is not None`, NOT TRUTHINESS. `retry_after: 0` is a legitimate
                # value meaning "retry immediately", and truthiness makes it
                # indistinguishable from the upstream having said nothing at all —
                # the exact absent-vs-present collapse this change deliberately
                # avoids for `retryable`. Same distinction, and I applied it to one
                # field and not the other in the same commit.
                if e.retry_after is not None:
                    _log(
                        logging.ERROR,
                        f"  upstream advertised retry_after={e.retry_after}s — no further create "
                        "is sent; a create is not idempotent and may already have landed. "
                        "See the orphan report below before re-running.",
                    )
            else:
                _log(logging.ERROR, f"Create deployment FAILED: {error_text(e)}")
                if not create_retried:
                    # A refused retry says nothing about the first create, which timed out.
                    report_create_refused(receipt_operation_id, e)
                emit(
                    Code.DEPLOY_CREATE_FAILED,
                    "error",
                    f"create deployment failed: {error_text(e)}",
                )
            _report_suspected_orphans(client, _create_started, _RUN_ID)
            raise RuntimeError(f"Failed to create deployment: {error_text(e)}") from e

    dseq = deployment_response.get("dseq")
    if dseq is None:
        _log(
            logging.ERROR,
            "No DSEQ in response (details withheld)"
            if active()
            else f"No DSEQ in response: {json.dumps(deployment_response, default=str)}",
        )
        emit(
            Code.NO_DSEQ_RETURNED,
            "error",
            "create deployment returned no DSEQ",
            response_keys=list(deployment_response.keys())
            if isinstance(deployment_response, dict) and not active()
            else None,
        )
        raise RuntimeError(
            "No DSEQ returned from API (details withheld)"
            if active()
            else f"No DSEQ returned from API. Response: {json.dumps(deployment_response)}"
        )
    _private_create_identity(dseq)
    if prepared_receipt is not None:
        try:
            mark_create_response_received(
                *prepared_receipt,
                dseq=dseq,
                deployment_response=deployment_response,
            )
        except Exception as receipt_error:
            raise RuntimeError(
                f"NON-RETRYABLE CREATE OUTCOME AMBIGUOUS: "
                f"Console returned dseq={display(dseq, 'dseq')}, "
                "but its local recovery receipt could not be durably transitioned. The "
                "existing receipt path remains a create-submitted recovery seed; reconcile "
                "its owner and complete group identity against the chain before any retry. "
                f"Receipt error: {error_text(receipt_error)}"
            ) from receipt_error

    _manifest_raw = deployment_response.get("manifest", "")
    manifest = _manifest_raw if isinstance(_manifest_raw, str) else ""

    _log(
        logging.INFO,
        f"Deployment created  DSEQ={display(dseq, 'dseq')}  manifest_len={len(manifest)}",
    )
    _log(
        logging.DEBUG,
        "Full deployment response: withheld"
        if active()
        else f"Full deployment response: {json.dumps(deployment_response, default=str)[:500]}",
    )

    # Step 3: one equal-opportunity bid collection window, then one shared decision.
    start_time = time.time()
    collection_deadline = start_time + bid_wait
    deadline_iso = _fmt_window_deadline(collection_deadline)
    _log(
        logging.INFO,
        f"STEP 3: Collecting bids for {bid_wait}s window "
        f"(deadline={deadline_iso}, --bid-wait / AuctionPolicy.collection_window_seconds).",
    )
    bids: list = []
    poll_count = 0
    last_bid_count = -1
    first_seen_by_provider: dict[str, float] = {}

    # ⛔ A status line is written WITHOUT a trailing newline so the next poll can
    # overwrite it with \r. If anything else writes to stdout in between — a bid
    # arriving, an API error — its output lands on the SAME line, directly after
    # the progress text. `_status_open` tracks that state so the writer can close
    # the line first. Tracking it is not cosmetic: the corrupted line is the one a
    # reader consults when a poll fails, i.e. exactly when it must be legible.
    _status_open = False

    def _close_status_line() -> None:
        """Terminate a pending in-place status line before other stdout output."""
        nonlocal _status_open
        if _status_open:
            print(flush=True)
            _status_open = False

    def _log_below_status(level: int, msg: str) -> None:
        """`_log`, but never onto the tail of an unterminated status line."""
        _close_status_line()
        _log(level, msg)

    def _do_poll(total: int, window_deadline_iso: str) -> None:
        """Performs one poll, updates `bids`, prints progress + diff log line.

        ⛔ `total` and `window_deadline_iso` are PARAMETERS, not closure reads. The
        fallback round polls to `fallback_deadline`, and reading the collection
        window's `bid_wait` / `deadline_iso` here reported 100% against an ALREADY
        EXPIRED deadline while polling was still live — a progress bar that says
        finished while it is not is worse than none, because it is consulted to
        decide whether to keep waiting.
        """
        nonlocal poll_count, last_bid_count, bids, _status_open
        poll_count += 1
        elapsed = int(time.time() - start_time)
        bar = _fmt_window_progress_bar(elapsed, total)
        status_line = _fmt_window_status_line(
            elapsed=elapsed,
            total=total,
            deadline_iso=window_deadline_iso,
            poll_count=poll_count,
            bid_count=0,  # updated below when known
            bar=bar,
        )
        try:
            bids = client.get_bids(str(dseq))
        except RuntimeError as e:
            _log_below_status(
                logging.WARNING,
                f"  poll #{poll_count} @ {elapsed}s: API error: {error_text(e)}",
            )
            print(f"\r{status_line}  api_error=1", end="", flush=True)
            _status_open = True
            return

        current_count = len(bids)
        if current_count != last_bid_count:
            last_bid_count = current_count
            if current_count == 0:
                _log_below_status(logging.DEBUG, f"  poll #{poll_count} @ {elapsed}s: 0 bids")
            else:
                _log_below_status(
                    logging.INFO,
                    f"  poll #{poll_count} @ {elapsed}s: {current_count} bid(s) received",
                )
                for i, b in enumerate(bids):
                    if not isinstance(b, dict):
                        continue
                    p = _extract_provider(b) or "unknown"
                    if p != "unknown":
                        first_seen_by_provider.setdefault(p, float(elapsed))
                    s = _bid_state(b)
                    tag = _classify_bid(p, preferred, backup)
                    _log_below_status(
                        logging.INFO,
                        f"    bid[{i}] provider={display(p, 'address')}  "
                        f"price={_fmt_price(b)}  state={display(s, 'state')}  [{tag}]",
                    )

        status_line = _fmt_window_status_line(
            elapsed=elapsed,
            total=total,
            deadline_iso=window_deadline_iso,
            poll_count=poll_count,
            bid_count=current_count,
            bar=bar,
        )
        if current_count > 0:
            # This branch prints WITH a newline, so no status line is left open.
            print(f"\r{status_line}  WAITING_FOR_LATE_BIDDERS_UNTIL_DEADLINE", flush=True)
            _status_open = False
        else:
            print(f"\r{status_line}  WAITING_FOR_FIRST_BID", end="", flush=True)
            _status_open = True

    def _poll_until(
        deadline: float,
        early_exit=None,
        *,
        total: int | None = None,
        window_deadline_iso: str | None = None,
    ) -> None:
        """Poll to `deadline`, reporting progress against THAT window.

        ⚠ `total` / `window_deadline_iso` default to the COLLECTION window so the
        first call reads unchanged. The fallback round MUST pass its own, or it
        reports the previous window's numbers.
        """
        while time.time() < deadline:
            _do_poll(
                bid_wait if total is None else total,
                deadline_iso if window_deadline_iso is None else window_deadline_iso,
            )
            if early_exit is not None and early_exit(bids):
                return
            time.sleep(5)

    _poll_until(collection_deadline)
    _close_status_line()

    def _filter_tier(current: list, tier: str) -> list:
        """Bids of a tier that are still leasable (state filter — issue #14)."""
        pool = []
        skipped_stale = 0
        for b in current:
            if not isinstance(b, dict):
                continue
            if _classify_bid(_extract_provider(b) or "", preferred, backup) != tier:
                continue
            if not _is_open_bid(b):
                skipped_stale += 1
                continue
            pool.append(b)
        if skipped_stale:
            _log(
                logging.WARNING,
                f"  Skipped {skipped_stale} {tier} bid(s) not in 'open' state",
            )
        return pool

    # ⛔ THE FETCH HAPPENS ONCE, AND ONLY WHEN ASKED. `select` defaults to "cheapest",
    #   so this block is skipped entirely on the default path — an HTTP round-trip per
    #   bidder inside a bid loop is the cost that kept the funding primitive off the
    #   deploy path for weeks. The result is reused for BOTH evaluations below; bidders
    #   do not change between them, and re-fetching would pay the cost twice to answer
    #   the same question.
    _capacity: dict[str, ProviderCapacity] | None = None
    if _selection is PreferredSelection.EMPTIEST:
        _capacity = capacity_by_provider(_eligible_bidders(bids, preferred, backup))
        _readable = sum(1 for c in _capacity.values() if c.available_fraction() is not None)
        # ⚠ SAY WHAT WAS MEASURED. If no provider's /status is readable the auction
        #   silently degrades to cheapest — correct behaviour, but invisible unless the
        #   coverage is reported. "emptiest requested" and "emptiest applied" are
        #   different facts.
        _log(
            logging.INFO,
            f"  EMPTIEST: capacity readable for {_readable}/{len(_capacity)} bidding "
            f"provider(s){' — falling back to cheapest' if not _readable else ''}",
        )
        # ⛔ THE LOG LINE ABOVE DOES NOT SURVIVE. The consuming workflow truncates
        #   deploy.log PER ROUND and accumulates only `akash-diag` lines into diag.jsonl
        #   (akash-runner.yml, "Accumulate just-akash's structured diagnostics across ALL
        #   rounds"). So coverage was discarded for every round but the last — on the one
        #   fact that says whether emptiest was APPLIED or merely REQUESTED.
        # ⚠ Emitted whenever coverage is INCOMPLETE, not only when it is zero. Partial
        #   coverage still ranks a subset while reading as "emptiest applied", and the
        #   caller cannot tell 3-of-3 from 1-of-3 without the numbers.
        if _readable < len(_capacity):
            emit(
                Code.SELECTION_EMPTIEST_DEGRADED,
                "warning",
                (
                    "emptiest requested; capacity unreadable for "
                    f"{len(_capacity) - _readable}/{len(_capacity)} bidding provider(s)"
                    + (" — auction fell back to cheapest" if not _readable else "")
                ),
                readable=_readable,
                bidding=len(_capacity),
                fully_degraded=not _readable,
                unreadable_providers=sorted(
                    p for p, c in _capacity.items() if c.available_fraction() is None
                ),
            )

    # REQUEST PROFILE (just-akash#346): derived ONCE, from `sdl_content` — the exact text
    # `create_deployment` submitted — so the fit check sees what was actually ordered.
    _request_profiles = derive_resource_profiles(sdl_content)
    _log(
        logging.INFO,
        "auction[collection] REQUEST_PROFILE diagnostics withheld"
        if active()
        else f"auction[collection] {_request_profiles.describe(_count_gseqless(bids))}",
    )
    selected_bid, auction_result = _select_auction_bid(
        bids,
        preferred=preferred,
        backup=backup,
        collection_window_seconds=bid_wait,
        fallback_window_seconds=fallback_wait,
        evaluated_at=bid_wait,
        observed_at_by_provider=first_seen_by_provider,
        capacity_by_provider=_capacity,
        preferred_selection=_selection,
        already_selected=_already_selected,
        resource_profiles=_request_profiles.profiles,
        placement_group_count=_request_profiles.placement_group_count,
    )
    if auction_result.status is AuctionStatus.COLLECTING:
        fallback_deadline = start_time + bid_wait_retry
        _log(
            logging.INFO,
            "  No preferred bid in the collection window; waiting for the first "
            f"eligible fallback until {bid_wait_retry}s total...",
        )

        def _eligible_open(current: list) -> bool:
            return any(
                isinstance(item, dict)
                and _is_open_bid(item)
                and _classify_bid(_extract_provider(item), preferred, backup)
                in ("PREFERRED", "BACKUP", "ACCEPTED")
                for item in current
            )

        _poll_until(
            fallback_deadline,
            early_exit=_eligible_open,
            total=bid_wait_retry,
            window_deadline_iso=_fmt_window_deadline(fallback_deadline),
        )
        _close_status_line()
        elapsed_for_decision = min(time.time() - start_time, float(bid_wait_retry))
        # ⛔ THE FALLBACK WINDOW CAN ADD BIDDERS THE FIRST FETCH NEVER SAW. The snapshot
        #   above covers only providers present before the first evaluation. If that
        #   returned COLLECTING, polling ran on and a NEW provider may now be bidding —
        #   and it would reach the auction with no capacity entry, i.e. unrankable, and
        #   EMPTIEST would silently ignore precisely the bid it was asked to consider.
        #   Fetch only the ADDITIONS, so the common case costs nothing.
        if _selection is PreferredSelection.EMPTIEST and _capacity is not None:
            late = [pr for pr in _eligible_bidders(bids, preferred, backup) if pr not in _capacity]
            if late:
                _capacity.update(capacity_by_provider(late))
                _log(
                    logging.INFO,
                    f"  EMPTIEST: fetched capacity for {len(late)} provider(s) that "
                    "arrived during the fallback window",
                )
                # ⛔ RE-EMIT, OR THE DEGRADED RECORD DESCRIBES A POPULATION THAT NO LONGER
                # EXISTS. The coverage event above was computed from the FIRST snapshot. A
                # late bidder whose capacity is unreadable degrades the selection AFTER that
                # event was emitted (or not emitted at all, if the first snapshot was fully
                # readable) — so the run could rank on partial capacity with no
                # SELECTION_EMPTIEST_DEGRADED record anywhere. Both halves were proven and
                # the value never travelled. Caught in review on #223.
                _readable = sum(
                    1 for c in _capacity.values() if c.available_fraction() is not None
                )
                if _readable < len(_capacity):
                    emit(
                        Code.SELECTION_EMPTIEST_DEGRADED,
                        "warning",
                        (
                            "emptiest requested; capacity unreadable for "
                            f"{len(_capacity) - _readable}/{len(_capacity)} bidding "
                            "provider(s) AFTER the fallback window admitted "
                            f"{len(late)} late bidder(s)"
                            + (" — auction fell back to cheapest" if not _readable else "")
                        ),
                        readable=_readable,
                        bidding=len(_capacity),
                        fully_degraded=not _readable,
                        after_fallback=True,
                        late_providers=sorted(late),
                        unreadable_providers=sorted(
                            p for p, c in _capacity.items() if c.available_fraction() is None
                        ),
                    )
        _log(
            logging.INFO,
            "auction[fallback] REQUEST_PROFILE diagnostics withheld"
            if active()
            else f"auction[fallback] {_request_profiles.describe(_count_gseqless(bids))}",
        )
        selected_bid, auction_result = _select_auction_bid(
            bids,
            preferred=preferred,
            backup=backup,
            collection_window_seconds=bid_wait,
            fallback_window_seconds=fallback_wait,
            evaluated_at=elapsed_for_decision,
            observed_at_by_provider=first_seen_by_provider,
            capacity_by_provider=_capacity,
            preferred_selection=_selection,
            already_selected=_already_selected,
            resource_profiles=_request_profiles.profiles,
            placement_group_count=_request_profiles.placement_group_count,
        )
    selection_phase = (
        1 if auction_result.selection_reason == "cheapest_preferred" or not has_allowlist else 2
    )
    _log(
        logging.INFO,
        f"  Auction policy={auction_result.policy_version} "
        f"result={auction_result.selection_reason}",
    )

    elapsed_total = int(time.time() - start_time)

    # Post-polling diagnostics (run regardless of selection outcome): warn for
    # allowlisted providers that did not bid, mirroring legacy behavior so
    # operators see on-chain status even when selection ultimately fails.
    if has_allowlist and bids:
        bidding_providers = {_extract_provider(b) for b in bids if _extract_provider(b)}
        all_allowed = preferred + backup
        no_bid_from = [p for p in all_allowed if p not in bidding_providers]
        if no_bid_from:
            _log(
                logging.WARNING,
                f"NO BID FROM {len(no_bid_from)} allowlisted provider(s):",
            )
            for p in no_bid_from:
                tier = "preferred" if p in preferred else "backup"
                _log(logging.WARNING, f"  {display(p, 'address')} ({tier})")
                try:
                    prov_info = client.get_provider(p)
                    if prov_info:
                        online = prov_info.get("isOnline")
                        valid = prov_info.get("isValidVersion")
                        uptime = prov_info.get("uptime1d")
                        stats = prov_info.get("stats") or {}
                        if not isinstance(stats, dict):
                            stats = {}
                        cpu = stats.get("cpu") or {}
                        if not isinstance(cpu, dict):
                            cpu = {}
                        mem = stats.get("memory") or {}
                        if not isinstance(mem, dict):
                            mem = {}
                        _log(
                            logging.WARNING,
                            f"    on-chain status: isOnline={display(online, 'bool')} "
                            f"isValidVersion={display(valid, 'bool')} "
                            f"uptime1d={display(uptime, 'number')} "
                            f"cpu_avail={display(cpu.get('available'), 'number')} "
                            f"cpu_active={display(cpu.get('active'), 'number')} "
                            f"mem_avail={display(mem.get('available'), 'number')} "
                            f"mem_active={display(mem.get('active'), 'number')}",
                        )
                        # Classify WHY this provider didn't bid, from its on-chain
                        # status — a structured event a caller (CI/Sentry) can act on.
                        if online is False:
                            pcode, pmsg = Code.PROVIDER_OFFLINE, "provider reports offline"
                        elif valid is False:
                            pcode, pmsg = (
                                Code.PROVIDER_INVALID_VERSION,
                                "provider is running an invalid/disallowed version",
                            )
                        else:
                            pcode, pmsg = (
                                Code.PROVIDER_NO_BID,
                                "provider looks healthy on-chain but did not bid "
                                "(capacity full, SDL didn't match, or market timing)",
                            )
                        emit(
                            pcode,
                            "warning",
                            f"{pmsg}: {display(p, 'address')}",
                            provider=p,
                            tier=tier,
                            isOnline=online,
                            isValidVersion=valid,
                            uptime1d=uptime,
                            cpu_available=cpu.get("available"),
                            cpu_active=cpu.get("active"),
                            mem_available=mem.get("available"),
                            mem_active=mem.get("active"),
                        )
                    else:
                        _log(
                            logging.WARNING,
                            "    on-chain status: NOT FOUND in provider registry",
                        )
                        emit(
                            Code.PROVIDER_UNKNOWN,
                            "warning",
                            f"allowlisted provider not in registry: {display(p, 'address')}",
                            provider=p,
                            tier=tier,
                        )
                except RuntimeError as e:
                    _log(logging.WARNING, f"    on-chain status: query failed: {error_text(e)}")
                    emit(
                        Code.PROVIDER_STATUS_QUERY_FAILED,
                        "warning",
                        f"on-chain status query failed for "
                        f"{display(p, 'address')}: {error_text(e)}",
                        provider=p,
                        tier=tier,
                        query_error=error_text(e)[:120],
                    )

    # Failure paths.
    if selected_bid is None:
        if not bids:
            _log(
                logging.ERROR,
                f"No bids after {poll_count} polls over {elapsed_total}s",
            )
            _log(
                logging.ERROR,
                "Possible causes: SDL unsatisfiable, providers offline, "
                "network partition, deposit too low, or no capacity on "
                "allowed providers",
            )
            _log(logging.INFO, f"Cleaning up deployment {display(dseq, 'dseq')} (no bids)...")
            try:
                client.close_deployment(str(dseq))
                _log(
                    logging.INFO,
                    f"Deployment {display(dseq, 'dseq')} closed after no bids received",
                )
            except Exception as cleanup_err:
                _log(
                    logging.ERROR,
                    f"Cleanup of deployment {display(dseq, 'dseq')} "
                    f"failed: {error_text(cleanup_err)}",
                )
            emit(
                Code.NO_BIDS_RECEIVED,
                "error",
                f"no bids received after {bid_wait}s",
                dseq=str(dseq),
                poll_count=poll_count,
                elapsed_s=elapsed_total,
                has_allowlist=has_allowlist,
                preferred=preferred,
                backup=backup,
            )
            raise RuntimeError(
                f"No bids received within {bid_wait}s. "
                "Your SDL may be unsatisfiable or all providers are busy."
            )
        # Bids exist but none from preferred or backup tiers.
        valid_bids = [b for b in bids if isinstance(b, dict)]
        if has_allowlist and not valid_bids:
            _log(logging.ERROR, f"All {len(bids)} bid(s) are invalid (non-dict entries)")
            _log(
                logging.INFO, f"Cleaning up deployment {display(dseq, 'dseq')} (no valid bids)..."
            )
            try:
                client.close_deployment(str(dseq))
            except Exception as cleanup_err:
                _log(
                    logging.ERROR,
                    f"Cleanup of deployment {display(dseq, 'dseq')} "
                    f"failed: {error_text(cleanup_err)}",
                )
            emit(
                Code.BIDS_MALFORMED,
                "error",
                f"all {len(bids)} bid(s) were malformed (non-dict entries)",
                dseq=str(dseq),
            )
            raise RuntimeError("No valid bids received — all bid entries were malformed.")
        if valid_bids and not any(_extract_provider(b) for b in valid_bids):
            _log(
                logging.INFO,
                f"Cleaning up deployment {display(dseq, 'dseq')} (bids have no provider)...",
            )
            try:
                client.close_deployment(str(dseq))
            except Exception as cleanup_err:
                _log(
                    logging.ERROR,
                    f"Cleanup of deployment {display(dseq, 'dseq')} "
                    f"failed: {error_text(cleanup_err)}",
                )
            raise RuntimeError("Selected bid has no provider address")
        # Bids from our own providers exist, but every one has aged out of the
        # 'open' state (issue #14). Without this branch the failure below would
        # misreport it as "non-allowed providers", which misleads operators —
        # the real cause is stale bids, not foreign ones.
        if has_allowlist:
            allowed_bids = [
                b
                for b in valid_bids
                if _classify_bid(_extract_provider(b), preferred, backup) != "FOREIGN"
            ]
        else:
            allowed_bids = valid_bids
        if allowed_bids and not any(_is_open_bid(b) for b in allowed_bids):
            states = sorted({display(_bid_state(b), "state") for b in allowed_bids})
            providers = [_extract_provider(b) or "unknown" for b in allowed_bids]
            _log(
                logging.ERROR,
                f"All {len(allowed_bids)} bid(s) from your providers are no "
                f"longer open (states seen: {states})",
            )
            _log(logging.ERROR, f"  Providers: {display(providers, 'address_list')}")
            _log(logging.INFO, f"Cleaning up deployment {display(dseq, 'dseq')} (no open bids)...")
            try:
                client.close_deployment(str(dseq))
                _log(logging.INFO, f"Deployment {display(dseq, 'dseq')} closed after no open bids")
            except Exception as cleanup_err:
                _log(
                    logging.ERROR,
                    f"Cleanup of deployment {display(dseq, 'dseq')} "
                    f"failed: {error_text(cleanup_err)}",
                )
            emit(
                Code.BIDS_STALE,
                "error",
                f"{len(allowed_bids)} bid(s) from allowed providers but none still open",
                dseq=str(dseq),
                states=states,
                providers=providers,
            )
            raise RuntimeError(
                f"Received {len(allowed_bids)} bid(s) from your providers but none "
                f"are still open (states seen: {states}). Akash bids expire ~5 min "
                "after the order opens — retry the deployment to solicit fresh bids."
            )
        foreign = [_extract_provider(b) or "unknown" for b in bids]
        allowed_all = preferred + backup
        _log(logging.ERROR, f"All {len(bids)} bid(s) are from non-allowed providers")
        _log(logging.ERROR, f"  Preferred: {display(preferred, 'address_list')}")
        _log(logging.ERROR, f"  Backup:    {display(backup, 'address_list')}")
        _log(logging.ERROR, f"  Received from: {display(foreign, 'address_list')}")
        _log(
            logging.INFO, f"Cleaning up deployment {display(dseq, 'dseq')} (foreign bids only)..."
        )
        try:
            client.close_deployment(str(dseq))
            _log(
                logging.INFO,
                f"Deployment {display(dseq, 'dseq')} closed after foreign bids rejection",
            )
        except Exception as cleanup_err:
            _log(
                logging.ERROR,
                f"Cleanup of deployment {display(dseq, 'dseq')} failed: {error_text(cleanup_err)}",
            )
        emit(
            Code.BIDS_FOREIGN_ONLY,
            "error",
            f"{len(bids)} bid(s) but none from allowed providers",
            dseq=str(dseq),
            preferred=preferred,
            backup=backup,
            received_from=foreign,
        )
        # ⚠ DO NOT restore "check that your providers are online and have capacity" here.
        # A BID IS PROOF OF BOTH. A provider that bids has seen the order, is online, and
        # has declared it can serve that shape — so the one thing this failure can never
        # mean is that the providers are down or full. It means OUR allow-list rejected
        # what arrived.
        #
        # That advice sent at least four investigations to look at provider health.
        # Measured in Blazing-Back#1274 across 42 consecutive rejection rounds: a DFC-owned
        # `tier: preferred` provider had bid in 42 of 42 (one of two specific addresses in
        # 93% and 50% of rounds respectively). The providers were online, had capacity, and
        # bid — every single round. The advice was misleading in 100% of observed uses, and
        # the fix it eventually pointed to (Blazing-Back#1350) was to the ALLOW-LIST.
        # ⚠ The stale-bid branch above runs only when `allowed_bids` is NON-EMPTY, and it
        # is empty BY CONSTRUCTION whenever every bid is foreign — so an all-CLOSED foreign
        # set lands here, where "widen the allow-list" is true but NOT SUFFICIENT: those
        # specific bids can never be leased no matter who is allowed. Saying only "widen"
        # sends an operator to change config and re-run against an order whose bids have
        # already expired. Raised by CodeRabbit on #188 and confirmed against the branch.
        stale_note = (
            ""
            if any(_is_open_bid(b) for b in bids)
            else (
                " ALSO: every bid above has ALREADY EXPIRED (none is still open), so "
                "widening the allow-list is necessary but NOT sufficient — none of these "
                "bids can be leased. Widen it AND re-run to solicit fresh bids."
            )
        )
        raise RuntimeError(
            # ⛔ KEEP "NONE from our providers" — smoke_providers.py:943 CLASSIFIES on it
            # (`none from our providers` in its no-bid regex). Drop the phrase and an
            # allow-list rejection falls through to "deploy-failed", scoring OUR filter as
            # a PROVIDER FAIL — the exact mis-attribution this message is being fixed for.
            f"Received {len(bids)} bid(s) but NONE from our providers.\n"
            f"  Preferred: {display(preferred, 'address_list')}\n"
            f"  Backup:    {display(backup, 'address_list')}\n"
            f"  Received from: {display(foreign, 'address_list')}\n"
            f"  Allowed total: {display(allowed_all, 'address_list')}\n"
            "This is NOT a capacity or liveness problem — a bid is proof the provider was "
            "online and had capacity for this order shape. The mismatch is between the "
            "bidders above and the allow-list above. Widen the allow-list, or place the "
            "order somewhere a permitted provider will bid." + stale_note
        )

    # Selection success — log full bid table & per-tier breakdown.
    _log(
        logging.INFO,
        f"Bid polling complete: {len(bids)} total bid(s) in {elapsed_total}s",
    )
    _log_bid_table(bids, "ALL BIDS", preferred=preferred, backup=backup)

    # Step 4: per-tier bid tables.
    _log(logging.INFO, "STEP 4: Bid tier breakdown...")
    if has_allowlist:
        _log_bid_table(
            _filter_tier(bids, "PREFERRED"),
            "PREFERRED PROVIDERS",
            preferred=preferred,
            backup=backup,
        )
        if backup:
            _log_bid_table(
                _filter_tier(bids, "BACKUP"),
                "BACKUP PROVIDERS",
                preferred=preferred,
                backup=backup,
            )
        _log_bid_table(
            _filter_tier(bids, "FOREIGN"),
            "FOREIGN (rejected)",
            preferred=preferred,
            backup=backup,
        )
    else:
        _log_bid_table(
            [b for b in bids if isinstance(b, dict)],
            "ALL BIDS (no allowlist)",
            preferred=preferred,
            backup=backup,
        )

    # Step 5: announce selection (already chosen by state machine).
    phase_label = {
        1: "cheapest preferred after collection window",
        2: "first eligible fallback after preferred window",
    }
    selection_label = (
        phase_label[selection_phase]
        if has_allowlist
        else "first eligible bid after preferred window"
    )
    # ⚠ THE PHASE IS NOT THE POLICY. `phase_label` names WHEN the decision was taken
    #   ("cheapest preferred after collection window"); it hard-codes the tie-break as
    #   cheapest. Under EMPTIEST that sentence is simply false, and the deploy log is
    #   the only place an operator can see which policy actually ran.
    if _selection is PreferredSelection.EMPTIEST:
        selection_label = f"{selection_label} [selection: emptiest]"
    _log(
        logging.INFO,
        f"STEP 5: Selection made via {selection_label}",
    )
    # Show a compact ranking of the tier from which the winner came.
    if has_allowlist:
        winner_tier = _classify_bid(_extract_provider(selected_bid), preferred, backup)
        ranking_pool = _filter_tier(bids, winner_tier)
        ranking_label = winner_tier
    else:
        ranking_pool = [b for b in bids if isinstance(b, dict)]
        ranking_label = "ALL"
    for i, b in enumerate(sorted(ranking_pool, key=lambda b: _extract_bid_price(b)[0])):
        p = _extract_provider(b) or "unknown"
        marker = " <-- SELECTED" if b is selected_bid else ""
        _log(
            logging.INFO,
            f"  {ranking_label} rank[{i + 1}] "
            f"provider={display(p, 'address')}  price={_fmt_price(b)}{marker}",
        )

    provider = _extract_provider(selected_bid) or ""
    # ⛔ LEASE THE GROUP THAT WON, NOT GROUP 1. `create_lease` defaults `gseq=1`, and
    # every caller took that default — so a winning bid on group 2 created a lease
    # against group 1, which either fails or leases resources nobody bid on. Harmless
    # while orders are single-group; silently wrong the moment they are split, which is
    # the change that roughly DOUBLES the bid rate (74.9% of 191 vs 36.6% of 303).
    # ⚠ `or 1` is the deliberate floor: an unreadable shape keeps the historical
    # behaviour rather than crashing the deploy on a field Console may omit.
    lease_gseq = _extract_gseq(selected_bid) or 1
    price_amount, price_denom = _extract_bid_price(selected_bid)

    if not provider:
        _log(
            logging.INFO, f"Cleaning up deployment {display(dseq, 'dseq')} (no provider in bid)..."
        )
        try:
            client.close_deployment(str(dseq))
            _log(logging.INFO, f"Deployment {display(dseq, 'dseq')} closed after no-provider bid")
        except Exception as cleanup_err:
            _log(
                logging.ERROR,
                f"Cleanup of deployment {display(dseq, 'dseq')} failed: {error_text(cleanup_err)}",
            )
        raise RuntimeError("Selected bid has no provider address")

    _log(
        logging.INFO,
        f"SELECTED  provider={display(provider, 'address')}  price={price_amount} "
        f"{display(price_denom, 'denom')}  ({selection_label})",
    )

    # Step 6: Create lease (with stale-bid retry — issue #14).
    # A bid can expire between selection and the lease POST (the Console API
    # rejects it with 400 "no longer open"). On that specific failure,
    # re-fetch bids and fall to the next cheapest open bid, tier order
    # preserved (PREFERRED before BACKUP), before giving up.
    def _next_open_bid(fresh: list, exclude: set[str]):
        tiers = ["PREFERRED", "BACKUP"] if has_allowlist else ["ACCEPTED"]
        for tier in tiers:
            choice = _cheapest_bid(_filter_tier(fresh, tier), frozenset(exclude))
            if choice is not None:
                return choice
        return None

    def _poll_fresh_bid(
        order_dseq: str,
        wait_s: float,
        courtesy_s: float,
        interval_s: float,
        deprioritize: frozenset[str] = frozenset(),
    ):
        """Poll a freshly re-created order for the cheapest OPEN bid, tier-first.

        Preferred (or ACCEPTED when no allowlist) wins immediately; BACKUP is
        accepted only after ``courtesy_s``. Returns the bid dict, or None if
        nothing eligible appears within ``wait_s``. Reuses ``_filter_tier`` so
        only open bids are ever considered.

        ``deprioritize`` holds providers that already failed to lease THIS
        workload (issue #84). They are soft-skipped, never banned: without it
        the re-created order deterministically re-picks the cheapest bid, so
        when the provider that just failed is also the cheapest, the single
        bounded re-deploy round is guaranteed to reproduce the failure. A hard
        exclusion would over-correct — with n=2 we cannot prove the provider is
        at fault (versus Console-side order GC/propagation), and the allowlisted
        market is thin — so a de-prioritised provider is still leased if nothing
        else bids, after the same ``courtesy_s`` head start BACKUP already gets.

        Preference order: fresh preferred > fresh backup > failed preferred >
        failed backup. A provider that has NOT just failed always wins, tier
        order intact.
        """
        first_tier = "PREFERRED" if has_allowlist else "ACCEPTED"
        start = time.time()
        # Last NON-EMPTY pool seen per tier, kept so the soft skip stays soft
        # even if the courtesy window never opens (see the return below). Held
        # per tier so the fallback stays tier-first, and only overwritten when
        # non-empty so a transient get_bids() failure late in the loop cannot
        # erase the evidence and re-create the ban it exists to prevent.
        last_first: list = []
        last_backup: list = []
        while True:
            elapsed = time.time() - start
            if elapsed >= wait_s:
                break
            try:
                current = client.get_bids(str(order_dseq))
            except RuntimeError:
                current = []
            first_pool = _filter_tier(current, first_tier)
            backup_pool = _filter_tier(current, "BACKUP") if has_allowlist else []
            choice = _cheapest_bid(first_pool, deprioritize)
            if choice is None and elapsed >= courtesy_s:
                choice = (
                    _cheapest_bid(backup_pool, deprioritize)
                    # Only de-prioritised bids are on offer: the courtesy window
                    # gave a different provider its chance and none came, so take
                    # one rather than fail the deploy outright.
                    or _cheapest_bid(first_pool)
                    or _cheapest_bid(backup_pool)
                )
            if choice is not None:
                return choice
            if first_pool:
                last_first = first_pool
            if backup_pool:
                last_backup = backup_pool
            time.sleep(interval_s)
        # The wait expired without the courtesy window ever opening — reachable
        # only when courtesy_s was configured >= wait_s, which would otherwise
        # turn the soft skip into a silent hard ban (and make the "still
        # leasable if nothing else bids" log a lie). De-prioritisation is never
        # a ban, so honour a de-prioritised bid here rather than fail the
        # deploy over a misconfigured window — tier-first, as everywhere else.
        if not deprioritize:
            return None
        return (
            # Same preference order the courtesy branch uses: a provider that
            # has NOT just failed wins even across a tier drop, and only then
            # does tier order decide between the ones that did.
            _cheapest_bid(last_backup, deprioritize)
            or _cheapest_bid(last_first)
            or _cheapest_bid(last_backup)
        )

    def _redeploy_and_reselect(
        reason: str = "all bids stale",
        deprioritize: frozenset[str] = frozenset(),
    ) -> tuple[str, str, str, dict[str, Any], int]:
        """Close the stale/gone order and create a fresh one (issue #19), then select
        a fresh open bid on it.

        ``reason`` is the cause of the re-deploy (e.g. "all bids stale" for the
        issue-#14 path, or "order un-leaseable (404)" for the lease-CREATE 404) so
        the operator log names the actual failure mode, not a generic "stale".

        ``deprioritize`` names providers that already failed to lease this
        workload, so the fresh order prefers a different one (issue #84).

        Returns ``(dseq, manifest, provider, raw_bid, group)`` for the
        re-created order. Raises RuntimeError with an accurate cause if the round
        fails; any newly-created order is cleaned up before raising.
        """
        if prepared_receipt is not None:
            raise RuntimeError(
                "receipt mode refuses internal re-deploy: the durable receipt binds the "
                f"original DSEQ {display(dseq, 'dseq')}, so "
                f"closing it and creating another order would "
                "make the recovery identity false"
            )
        _log(
            logging.WARNING,
            f"Re-creating the order for fresh bids — {reason} (1 re-deploy round); "
            f"closing {display(dseq, 'dseq')}...",
        )
        # Close the stale order BEFORE creating a new one — never leave two
        # funded orders on-chain. Transient close failures (often the same
        # Console flap that triggered the re-deploy) are retried; if the close
        # persistently fails we abort rather than double-fund escrow.
        closed = False
        for close_attempt in range(1, 4):
            try:
                client.close_deployment(str(dseq))
                _log(logging.INFO, f"  Stale order {display(dseq, 'dseq')} closed")
                closed = True
                break
            except Exception as close_err:
                _log(
                    logging.WARNING,
                    f"  Close of stale order {display(dseq, 'dseq')} failed "
                    f"(attempt {close_attempt}/3): {error_text(close_err)}",
                )
                if close_attempt < 3:
                    time.sleep(2)
        if not closed:
            raise RuntimeError(
                f"could not close stale order {display(dseq, 'dseq')} after 3 attempts — not "
                "re-deploying, to avoid double escrow. Close it manually: "
                f"just-akash destroy --dseq {display(dseq, 'dseq')}"
            )
        # Same ambiguity as the initial create, and the same escrow at stake — this
        # path exists precisely because the first order went stale, so leaking a second
        # one here doubles the cost of the failure it is trying to recover from.
        _redeploy_started = time.time()
        try:
            redeploy_response = client.create_deployment(sdl_content, deposit=create_deposit)
        except RuntimeError as redeploy_err:
            _report_suspected_orphans(client, _redeploy_started, _RUN_ID)
            raise RuntimeError(
                f"re-deploy create failed: {error_text(redeploy_err)}"
            ) from redeploy_err
        new_dseq = redeploy_response.get("dseq")
        if new_dseq is None:
            raise RuntimeError(
                "re-deploy returned no DSEQ (details withheld)"
                if active()
                else f"re-deploy returned no DSEQ (response: "
                f"{json.dumps(redeploy_response, default=str)[:200]})"
            )
        _private_create_identity(new_dseq)
        _raw_manifest = redeploy_response.get("manifest", "")
        new_manifest = _raw_manifest if isinstance(_raw_manifest, str) else ""
        _log(
            logging.INFO,
            f"  Re-deployed: new order DSEQ={display(new_dseq, 'dseq')} "
            f"— fast-polling for fresh bids...",
        )
        wait_s, courtesy_s, interval_s = _redeploy_poll_window()
        if deprioritize:
            avoided = ", ".join(display(p, "address") for p in sorted(deprioritize))
            _log(
                logging.INFO,
                f"  Preferring a provider other than {avoided} on the fresh order "
                f"(still leasable if nothing else bids within {courtesy_s:g}s)",
            )
        fresh = _poll_fresh_bid(str(new_dseq), wait_s, courtesy_s, interval_s, deprioritize)
        fresh_provider = _extract_provider(fresh) if fresh is not None else None
        if fresh is None or not fresh_provider:
            try:
                client.close_deployment(str(new_dseq))
                _log(
                    logging.INFO,
                    f"  Re-created order {display(new_dseq, 'dseq')} closed (no fresh bid)",
                )
            except Exception as cleanup_err:
                _log(
                    logging.ERROR,
                    f"  Cleanup of {display(new_dseq, 'dseq')} failed: {error_text(cleanup_err)}",
                )
            raise RuntimeError(
                f"no fresh open bid on re-created order {display(new_dseq, 'dseq')}"
            )
        amount, denom = _extract_bid_price(fresh)
        _log(
            logging.INFO,
            f"  Fresh bid selected: provider={display(fresh_provider, 'address')} "
            f" price={amount} {display(denom, 'denom')} "
            "— leasing immediately",
        )
        # ⚠ The fresh bid's GROUP travels with it. A re-created order is a NEW order:
        # its winning bid may be for a different group than the one that won on the
        # order this replaced, so carrying the old `lease_gseq` forward would lease the
        # right provider against the wrong group — the exact defect this change fixes,
        # reintroduced one path over.
        return (
            str(new_dseq),
            new_manifest,
            fresh_provider,
            fresh,
            _extract_gseq(fresh) or 1,
        )

    _log(logging.INFO, "STEP 6: Creating lease...")
    max_lease_attempts = 3
    failed_providers: set[str] = set()
    lease_response = None
    # issue #19: one bounded re-deploy round. By the time a backup-only
    # market reaches lease creation, the selected bid may already be most
    # of the way to expiry (bids expire ~5 min after the ORDER opens), so a
    # single Console flap (e.g. the ~35s 'JWT has invalid claims' 400 — issue
    # #18) can age the only bid past expiry. Re-fetching
    # bids on the SAME order then finds nothing open — every bid shares the
    # order's clock. Only a NEW order gets fresh bids, so when the stale-bid
    # retry runs out of open bids: close the order, re-create it, and lease
    # the first open allowlisted bid IMMEDIATELY (no phased patience — that
    # patience is what aged the first round past expiry).
    # A create already sent twice (#266) is not sent a third time from here.
    redeployed = create_retried
    attempt = 0
    while True:
        attempt += 1
        # A retry can select a different bid. Check every attempt before leasing.
        if max_bid_uact is not None and not _bid_within_ceiling(selected_bid, max_bid_uact):
            _close_refused_deployment(client, str(dseq))
            raise RuntimeError(BID_PRICE_REFUSAL)
        if charter is not None and price_denom != "uact":
            # Refused BEFORE the lease: the deposit formula is uact/block, and a guessed
            # conversion is how a budget silently ends up a factor of 10^6 wrong. Checked on
            # EVERY attempt: a stale-bid retry or the issue-#19 re-deploy can switch bids.
            _log(
                logging.ERROR,
                f"Bid priced in {display(price_denom, 'denom')}, not uact — "
                "cannot size the charter",
            )
            closed = _close_refused_deployment(client, str(dseq))
            outcome = (
                "deployment closed before lease"
                if closed
                else "deployment close FAILED before lease; close it manually"
            )
            emit(
                Code.CHARTER_DEPOSIT_FAILED,
                "error",
                f"selected bid is priced in {price_denom}, not uact; {outcome}",
                dseq=str(dseq),
                closed=closed,
            )
            raise RuntimeError(
                f"selected bid is priced in {price_denom!r}, not uact: a chartered deposit cannot "
                f"be sized from it; {outcome}"
            )
        try:
            lease_response = client.create_lease(
                dseq=str(dseq),
                provider=provider,
                manifest=manifest,
                gseq=lease_gseq,
            )
            break
        except RuntimeError as e:
            err_str = error_text(e).lower()
            stale = "no longer open" in err_str
            # 404 "no lease for deployment": the deployment's order became
            # un-leaseable during the bid-wait (Console GC/propagation, or a
            # shared-wallet sweep closing an un-leased deployment). Unlike a
            # stale bid, re-fetching bids on the SAME order can't recover it
            # (the order is gone), so this skips the same-order bid re-fetch
            # below and goes straight to the issue-#19 re-deploy round.
            no_order = "no lease for deployment" in err_str
            # Console API intermittently rejects lease creation with
            # 400 "JWT has invalid claims" while the bid itself is healthy
            # (transient auth flap on the Console side — see issue #18).
            # Retry the SAME provider after a short backoff instead of
            # advancing to the next bid. Message-match is intentional: the
            # structured fields are generic (code=bad_request,
            # type=client_error), so the message is the only signal.
            # 5s backoff (was 15s): the failing request itself burns ~35s,
            # and every second of backoff ages the bid toward its ~5-min
            # expiry (issue #19).
            transient_auth = "jwt has invalid claims" in err_str
            if transient_auth and attempt < max_lease_attempts:
                _log(
                    logging.WARNING,
                    f"Lease attempt {attempt}/{max_lease_attempts} hit a transient "
                    f"Console auth error (JWT claims) for "
                    f"provider={display(provider, 'address')} — "
                    "retrying the same bid in 5s...",
                )
                time.sleep(5)
                continue
            if stale and attempt < max_lease_attempts:
                failed_providers.add(provider)
                _log(
                    logging.WARNING,
                    f"Lease attempt {attempt}/{max_lease_attempts} hit a stale bid "
                    f"(provider={display(provider, 'address')}): re-fetching open bids...",
                )
                try:
                    fresh_bids = client.get_bids(str(dseq))
                except RuntimeError as poll_err:
                    _log(logging.WARNING, f"  Bid re-fetch failed: {error_text(poll_err)}")
                    fresh_bids = []
                next_bid = _next_open_bid(fresh_bids, failed_providers)
                if next_bid is not None:
                    selected_bid = next_bid
                    provider = _extract_provider(next_bid) or ""
                    # The group travels with the provider on EVERY reselection. This
                    # retry picks a different bid on the SAME order; the replacement may
                    # be for a different group, and keeping the previous `lease_gseq`
                    # would lease the new provider against the old group — the very
                    # defect this change exists to fix, surviving one path over.
                    lease_gseq = _extract_gseq(next_bid) or 1
                    price_amount, price_denom = _extract_bid_price(next_bid)
                    _log(
                        logging.INFO,
                        f"  Retrying lease with next open bid: "
                        f"provider={display(provider, 'address')}  "
                        f"price={price_amount} {display(price_denom, 'denom')}",
                    )
                    continue
                _log(logging.WARNING, "  No other open bid available to retry with")
            if (stale or no_order) and not redeployed:
                # issue #19: every bid on this order has expired (bids share the
                # ORDER's ~5-min clock, so re-fetching the same order can't
                # recover), OR the order itself became un-leaseable (no_order
                # 404). Either way: close it, re-create once, lease a fresh bid.
                redeployed = True
                attempt = 0
                # issue #84: carry the provider that just failed into the fresh
                # order's bid selection, but ONLY on the 404 path. A `stale`
                # failure is the ORDER's ~5-min bid clock, which every bid
                # shares — it says nothing about the provider, and re-excluding
                # it on a NEW order would needlessly shrink an already-thin
                # allowlisted market. A 404 does carry provider-shaped signal,
                # so the fresh order prefers someone else (soft, not a ban —
                # see _poll_fresh_bid). Computed before the clear() below.
                deprioritize = (
                    frozenset(p for p in (failed_providers | {provider}) if p)
                    if no_order
                    else frozenset()
                )
                failed_providers.clear()
                try:
                    dseq, manifest, provider, selected_bid, lease_gseq = _redeploy_and_reselect(
                        reason="order un-leaseable (404 'no lease for deployment')"
                        if no_order
                        else "all bids stale",
                        deprioritize=deprioritize,
                    )
                    price_amount, price_denom = _extract_bid_price(selected_bid)
                except RuntimeError as redeploy_err:
                    emit(
                        Code.REDEPLOY_FAILED,
                        "error",
                        f"re-deploy round failed: {error_text(redeploy_err)}",
                        dseq=str(dseq),
                    )
                    raise RuntimeError(
                        f"Failed to create lease after re-deploy: {error_text(redeploy_err)}"
                    ) from redeploy_err
                continue
            _log(logging.ERROR, f"Lease creation FAILED: {error_text(e)}")
            _log(logging.INFO, f"Cleaning up deployment {display(dseq, 'dseq')}...")
            try:
                client.close_deployment(str(dseq))
                _log(
                    logging.INFO, f"Deployment {display(dseq, 'dseq')} closed after lease failure"
                )
            except Exception as cleanup_err:
                _log(
                    logging.ERROR,
                    f"Cleanup of deployment {display(dseq, 'dseq')} "
                    f"also failed: {error_text(cleanup_err)}",
                )
            emit(
                Code.LEASE_CREATE_FAILED,
                "error",
                f"lease creation failed: {error_text(e)}",
                dseq=str(dseq),
                provider=provider,
            )
            raise RuntimeError(f"Failed to create lease: {error_text(e)}") from e

    _log(logging.INFO, "Lease created successfully!")
    charter_deposit = charter_bound = None
    if charter is not None:
        # Bound to the FINAL dseq: the issue-#19 round above may have replaced the order.
        charter_deposit = _fund_charter_lease(
            client, charter, str(dseq), price_amount, price_denom
        )
        charter_bound = _bind_charter(
            flynn, str(charter_id), charter, str(charter_wallet_label), str(dseq)
        )
    _log(
        logging.INFO,
        f"DEPLOYMENT SUMMARY  DSEQ={display(dseq, 'dseq')}  "
        f"provider={display(provider, 'address')}  "
        f"price={price_amount} {display(price_denom, 'denom')}",
    )
    print("\nDeployment Summary:")
    print(f"  DSEQ: {display(dseq, 'dseq')}")
    print(f"  Provider: {display(provider, 'address')}")
    print(f"  Price: {price_amount} {display(price_denom, 'denom')}")
    wallet_account = wallet.account
    if wallet_account is None:
        try:
            resolved_account = client.account_address()
            wallet_account = resolved_account if isinstance(resolved_account, str) else None
        except RuntimeError:
            # Identity is lifecycle metadata, not a reason to fail a lease that already exists.
            wallet_account = None
    if wallet_account:
        print(f"  Wallet: {display(wallet_account, 'address')}")
    if wallet.available_uact is not None:
        print(f"  Wallet available: {wallet.available_uact} uact")
    print(f"\nUse 'just-akash status --dseq {display(dseq, 'dseq')}' to check deployment status")

    result = {
        "dseq": dseq,
        "provider": provider,
        "price": price_amount,
        "price_denom": price_denom,
        "lease": lease_response,
        "wallet_account": wallet_account,
        "wallet_policy": wallet.policy_version,
    }
    if charter is not None:
        result.update(charter_id=charter_id, deposit=charter_deposit, charter_bound=charter_bound)
    return result


def _charter_ids_in(doc: Any) -> set[str]:
    """Charter ids carried by any ``flynn-``/``fleet-`` group name in a Console deployment
    document. Walked, not indexed: only the name strings matter, wherever they sit."""
    found: set[str] = set()
    if isinstance(doc, dict):
        for value in doc.values():
            found |= _charter_ids_in(value)
    elif isinstance(doc, list):
        for value in doc:
            found |= _charter_ids_in(value)
    elif isinstance(doc, str):
        head, sep, tail = doc.rpartition(CHARTER_SEPARATOR)
        if sep and head.startswith(OURS_PREFIXES) and CHARTER_ID_RE.fullmatch(tail):
            found.add(tail)
    return found


def _restamp_charter_for_update(
    client, dseq: str, sdl_content: str, charter_id: str | None
) -> str:
    """Re-apply the charter stamp deploy() put on the placement keys, so the PUT manifest
    names the SAME groups as the chain. Not ours (no flynn-/fleet- key): unchanged."""
    if not any(uncharted_key(k).startswith(OURS_PREFIXES) for k in placement_keys(sdl_content)):
        return sdl_content
    if charter_id is None:
        try:
            ids = _charter_ids_in(client.get_deployment(dseq))
        except RuntimeError as e:
            raise RuntimeError(
                f"cannot read deployment {display(dseq, 'dseq')} to recover its charter id "
                f"({error_text(e)}); pass --charter-id"
            ) from e
        if len(ids) > 1:
            raise RuntimeError(
                f"deployment {display(dseq, 'dseq')} carries several charter ids "
                f"({', '.join(sorted(ids))}); pass --charter-id"
            )
        if not ids:
            return sdl_content  # an uncharted lease: its group names are the SDL's own
        charter_id = ids.pop()
    sdl_content, stamped = _stamp_charter_or_refuse(sdl_content, charter_id)
    validate_sdl(sdl_content)
    if stamped:
        _log(logging.INFO, f"CHARTER {charter_id} re-stamped: {', '.join(stamped)}")
    return sdl_content


def _run_ids_in(names: list[str], keys: set[str]) -> set[str]:
    """Run ids carried by group names ``<key>.<run>``, for ``key`` in ``keys``."""
    found: set[str] = set()
    for name in names:
        run_id = run_id_of(name)
        if run_id and name[: -len(run_id) - 1] in keys:
            found.add(run_id)
    return found


def _restamp_run_for_update(client, dseq: str, sdl_content: str) -> str:
    """Re-apply the run stamp deploy() put on every ``just-akash-*`` placement key
    (``stamp_run``), so the PUT manifest names the SAME groups as the chain.

    The group names are read from CHAIN (``chain.deployment_group_names``), the
    authoritative source: the Console deployment document need not carry them. An empty
    read means UNKNOWN, so the update is refused rather than sent unstamped. Names
    without a run id (a lease minted before run-scoping) leave the SDL alone. No
    unstamped ``just-akash-`` key: nothing to read.

    openmix-me5w: update() used to stamp THIS process's fresh run id, so once #493 moved
    the smoke probe from ``akash`` (never stamped) to ``just-akash-smoke``, every smoke
    ``update`` PUT a group the chain did not have."""
    keys = {
        k
        for k in placement_keys(sdl_content)
        if k.startswith(PLACEMENT_PREFIX) and not run_id_of(k)
    }
    if not keys:
        return sdl_content
    where = f"deployment {display(dseq, 'dseq')}"
    try:
        names = chain.deployment_group_names(client.account_address(), dseq)
    except Exception as e:  # noqa: BLE001 — any read failure refuses the update
        raise RuntimeError(
            f"cannot read {where}'s group names to recover its run id ({error_text(e)})"
        ) from e
    if not names:
        raise RuntimeError(
            f"cannot read {where}'s group names from chain to recover its run id; "
            "no update submitted"
        )
    ids = _run_ids_in(names, keys)
    if len(ids) > 1:
        raise RuntimeError(
            f"{where} carries several run ids ({', '.join(sorted(ids))}) "
            f"for {', '.join(sorted(keys))}"
        )
    if not ids:
        return sdl_content
    run_id = ids.pop()
    sdl_content, stamped = _stamp_run_or_refuse(sdl_content, run_id)
    validate_sdl(sdl_content)
    if stamped:
        _log(logging.INFO, f"RUN {run_id} re-stamped: {', '.join(stamped)}")
    return sdl_content


_SEALED_REFERENCE = "ac-secret://"
#: The --env rule's test: the whole value is a reference, a name, and nothing after it.
_SEALED_REFERENCE_RE = re.compile(r"ac-secret://\S+")


def _sealed_references(sdl_content: str) -> tuple[set[str], set[str]]:
    """The names an SDL's env and registry credentials reference as ``ac-secret://NAME``, and
    the env variables set to such a reference."""
    names: set[str] = set()
    variables: set[str] = set()
    doc = yaml.safe_load(sdl_content)
    services = doc.get("services") if isinstance(doc, dict) else None
    for service in services.values() if isinstance(services, dict) else ():
        if not isinstance(service, dict):
            continue
        env = service.get("env")
        for entry in env if isinstance(env, list) else ():
            variable, _, value = str(entry).partition("=")
            if value.startswith(_SEALED_REFERENCE):
                names.add(value.removeprefix(_SEALED_REFERENCE))
                variables.add(variable)
        credentials = service.get("credentials")
        for value in credentials.values() if isinstance(credentials, dict) else ():
            if isinstance(value, str) and value.startswith(_SEALED_REFERENCE):
                names.add(value.removeprefix(_SEALED_REFERENCE))
    return names, variables


_B64URL_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _decode_seal_part(part: str) -> bytes:
    """Decode one part of a compact JWE as unpadded base64url, raising ValueError for a
    character outside the alphabet or a length the unpadded rules do not carry.

    The caller turns a decode failure into the fixed refusal: the Console unseals, so
    nothing here is decrypted."""
    if any(c not in _B64URL_ALPHABET for c in part):
        raise ValueError
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _check_seal(seal: object, sdl_content: str) -> str:
    """Return ``seal`` if it is a compact JWE that is not bound to another SDL text.

    The whole contract, nothing more: the value is a string; it splits on the dot into
    exactly five parts; each part decodes as unpadded base64url through the one helper
    above, and a decode failure (ValueError, RecursionError) is the fixed not-a-JWE
    refusal and never another exception; every part is non-empty except the second, the
    encrypted key, which may be empty for any algorithm; the first part decodes to a
    JSON object with a non-empty string alg and a non-empty string enc; and a header
    sdlHash, if present, equals the base64url SHA-256 of the text that is sent. Nothing
    else is checked: the Console unseals and judges the rest.
    """
    if not isinstance(seal, str):
        raise RuntimeError(SEALED_NOT_A_JWE)
    parts = seal.split(".")
    if len(parts) != 5:
        raise RuntimeError(SEALED_NOT_A_JWE)
    try:
        decoded = [_decode_seal_part(part) for part in parts]
        header = json.loads(decoded[0])
    except (ValueError, RecursionError):
        raise RuntimeError(SEALED_NOT_A_JWE) from None
    if any(not part for i, part in enumerate(decoded) if i != 1):
        raise RuntimeError(SEALED_NOT_A_JWE)
    if (
        not isinstance(header, dict)
        or not isinstance(header.get("alg"), str)
        or not header["alg"]
        or not isinstance(header.get("enc"), str)
        or not header["enc"]
    ):
        raise RuntimeError(SEALED_NOT_A_JWE)
    digest = base64.urlsafe_b64encode(hashlib.sha256(sdl_content.encode()).digest())
    if "sdlHash" in header and header["sdlHash"] != digest.rstrip(b"=").decode():
        raise RuntimeError(SEALED_FOR_OTHER_SDL)
    return seal


@sdl_operation
def update(
    dseq: str,
    sdl_path: str,
    image: str | None = None,
    env_vars: list[str] | None = None,
    api_key: str | None = None,
    charter_id: str | None = None,
    sealed_secrets: str | Callable[[str], str] | None = None,
    sealed_names: Collection[str] | None = None,
) -> dict:
    """Update an active deployment in place with a revised SDL.

    Reuses the same SDL preparation as deploy() (validation, image/SSH/env
    overrides) then PUTs to the Console API. The DSEQ and existing lease are
    preserved — no re-bid or new lease is created.

    A chartered lease's placement group is named ``<key>.ch-<id>`` on chain, so its own
    SDL file no longer matches it: the charter id (``charter_id``, else read back from the
    deployment's group names) is stamped again before the PUT. A ``just-akash-*`` group is
    ``<key>.<run>`` on chain, and its run id is read back and stamped again the same way.

    ``sealed_secrets`` is the compact JWE of the values the SDL references as
    ``ac-secret://NAME``, passed on unchanged; ``sealed_names`` lists the names it covers,
    which cannot be read from it. The steps above can change the SDL text, so a seal bound to
    the text is best given as a function: it is called once with the exact text submitted and
    returns the seal. The SDL file is read once. Refused before submitting, on the prepared
    text that is sent: a reference ``sealed_names`` does not list. And one rule for
    ``env_vars``: an entry is refused when its value is not a whole ``ac-secret://NAME``
    reference and its variable is set to a reference in the SDL as read, or is itself one
    of the sealed names; a value that is a reference is allowed, and the name it names is
    then checked by the coverage rule above. A seal is refused when it is not a compact JWE
    by the rules of ``_check_seal``, or when it is bound to another text.
    """
    api_key = api_key or os.environ.get("AKASH_API_KEY")
    if not api_key:
        raise RuntimeError(
            "AKASH_API_KEY environment variable not set. Set AKASH_API_KEY before calling update."
        )
    if (sealed_secrets is None) != (not sealed_names):
        raise RuntimeError(SEALED_NAMES_REQUIRED)

    if active() and not canonical_dseq(dseq):
        raise RuntimeError("Private update identity was not verified; no update submitted")
    client = AkashConsoleAPI(api_key)

    _log(
        logging.INFO,
        f"UPDATE  dseq={display(dseq, 'dseq')}  sdl={sdl_path}  image={image or '(default)'}",
    )

    # Step 1: Read + validate + transform SDL (identical to deploy).
    _log(logging.INFO, "STEP 1: Preparing SDL")
    read: list[str] = []
    sdl_content = _prepare_sdl_content(
        sdl_path, image=image, env_vars=env_vars, run_id=None, read_into=read
    )
    names = set(sealed_names or ())
    if sealed_secrets is not None:
        # One read of the file serves both checks: the conflict check takes its variables
        # from the text as read, before any --env value replaced a reference in it, and
        # the coverage check takes its references from the prepared text, the text that
        # gets submitted.
        _, variables = _sealed_references(read[0])
        for entry in env_vars or ():
            variable, _, value = str(entry).partition("=")
            if not _SEALED_REFERENCE_RE.fullmatch(value) and variable in (names | variables):
                raise RuntimeError(SEALED_ENV_CONFLICT)
        references, _ = _sealed_references(sdl_content)
        if not references <= names:
            raise RuntimeError(SEALED_NAME_UNLISTED)
    sdl_content = _restamp_charter_for_update(client, str(dseq), sdl_content, charter_id)
    sdl_content = _restamp_run_for_update(client, str(dseq), sdl_content)
    protect_content(sdl_content)
    sealed: dict[str, str] = {}
    if sealed_secrets is not None:
        seal = sealed_secrets(sdl_content) if callable(sealed_secrets) else sealed_secrets
        sealed["sealed_secrets"] = _check_seal(seal, sdl_content)

    # Step 2: Submit the in-place update.
    _log(
        logging.INFO,
        f"STEP 2: Submitting in-place update for deployment {display(dseq, 'dseq')}...",
    )
    try:
        result = client.update_deployment(str(dseq), sdl_content, **sealed)
    except RuntimeError as e:
        _log(logging.ERROR, f"Update FAILED: {error_text(e)}")
        raise RuntimeError(
            f"Failed to update deployment {display(dseq, 'dseq')}: {error_text(e)}"
        ) from e

    _log(
        logging.INFO,
        f"Deployment {display(dseq, 'dseq')} updated in place (DSEQ and lease preserved).",
    )
    print(f"\nDeployment {display(dseq, 'dseq')} updated.")
    print(
        f"Use 'just-akash status --dseq {display(dseq, 'dseq')}' "
        f"to verify the new revision is live."
    )

    return {"dseq": str(dseq), "result": result}


def deploy_main():
    import argparse

    parser = argparse.ArgumentParser(
        description="Deploy to Akash Network",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--sdl",
        default="sdl/cpu-backtest.yaml",
        help="Path to SDL file (default: sdl/cpu-backtest.yaml)",
    )
    parser.add_argument(
        "--gpu",
        action="store_true",
        help="Use GPU variant SDL if available",
    )
    parser.add_argument(
        "--image",
        help="Override container image",
    )
    parser.add_argument(
        "--bid-wait",
        type=int,
        default=60,
        help="Equal-opportunity auction window, 0-60 seconds (default: 60)",
    )
    parser.add_argument(
        "--bid-wait-retry",
        type=int,
        default=120,
        help="Deprecated compatibility option; ignored",
    )
    parser.add_argument(
        "--env",
        action="append",
        dest="env_vars",
        default=[],
        help="KEY=VALUE env var to inject into SDL (repeatable, provider-visible)",
    )
    parser.add_argument(
        "--provider",
        action="append",
        dest="preferred_providers",
        default=None,
        help="Preferred provider address (repeatable; overrides AKASH_PROVIDERS)",
    )
    parser.add_argument(
        "--backup-provider",
        action="append",
        dest="backup_providers",
        default=None,
        help="Backup provider address (repeatable; overrides AKASH_PROVIDERS_BACKUP)",
    )
    parser.add_argument(
        "--allow-third-party-providers",
        action="store_true",
        dest="allow_third_party_providers",
        help=(
            "Disabled until just-akash-at3: refused before anything is created. Deploys "
            "take bids only from our own providers."
        ),
    )
    parser.add_argument("--receipt-path")
    parser.add_argument("--receipt-operation-id")
    # Mirrors `just-akash deploy --recover-stale-on-conflict` (cli.py), #545.
    parser.add_argument(
        "--recover-stale-on-conflict",
        action="store_true",
        dest="recover_stale_on_conflict",
        help="Opt in: on an 'already exists' create reply, close this repo's aged lease-less "
        "deployments (selected by group prefix) and send ONE more create. Off by default; "
        "refused with --receipt-path, in CI or an agent, without a terminal, and on a "
        "shared wallet.",
    )
    # Mirrors `just-akash deploy --charter` (cli.py): without it, enforce would refuse every
    # flynn-*/fleet-* deploy here with advice this entry point could not follow.
    parser.add_argument(
        "--charter",
        metavar="FILE.json",
        help="Lease charter for a placement of ours (flynn-*, fleet-*, dcloud, akash). "
        "Falls back to JUST_AKASH_CHARTER_JSON; see `just-akash deploy --help`.",
    )
    # Mirrors the flag on `just-akash deploy` (cli.py). Both entry points reach the same
    # deploy(), so a flag on only one of them is a trap for whoever uses the other.
    parser.add_argument(
        "--no-backup-fallback",
        action="store_true",
        dest="no_backup_fallback",
        help="Fail if no PREFERRED provider bids, instead of falling back to the backup "
        "tier. Ignores AKASH_PROVIDERS_BACKUP entirely.",
    )

    args = parser.parse_args()

    if args.no_backup_fallback and args.backup_providers:
        print(
            "Error: --no-backup-fallback and --backup-provider contradict each other. "
            f"--no-backup-fallback means 'the preferred provider or nothing', but "
            f"{len(args.backup_providers)} backup provider(s) were also given. Drop one.",
            file=sys.stderr,
        )
        sys.exit(2)
    # Without a preferred tier this flag inverts its own promise: named_allowlist becomes False
    # and deploy() accepts a bid from any of our providers. Same guard as cli.py -- both entry
    # points reach the same deploy(). Raised by Copilot on #145.
    if args.no_backup_fallback and not _resolve_tier(args.preferred_providers, "AKASH_PROVIDERS"):
        print(
            "Error: --no-backup-fallback requires a preferred provider, and none is "
            "configured. Pass --provider or set AKASH_PROVIDERS. Without one there is no "
            "allowlist at all, so the deploy would accept a bid from any of our providers -- "
            "the opposite of what this flag promises.",
            file=sys.stderr,
        )
        sys.exit(2)

    logging.basicConfig(
        level=logging.DEBUG if os.environ.get("AKASH_DEBUG") else logging.INFO,
        format="",
    )

    try:
        deploy(
            sdl_path=args.sdl,
            gpu=args.gpu,
            image=args.image,
            bid_wait=args.bid_wait,
            bid_wait_retry=args.bid_wait_retry,
            env_vars=args.env_vars,
            preferred_providers=args.preferred_providers,
            # [] means "no backups, ignore the environment"; None means "read
            # AKASH_PROVIDERS_BACKUP". See _resolve_tier.
            backup_providers=[] if args.no_backup_fallback else args.backup_providers,
            allow_third_party_providers=args.allow_third_party_providers,
            receipt_path=args.receipt_path,
            receipt_operation_id=args.receipt_operation_id,
            charter=charter_mod.load_charter(args.charter),
            recover_stale_on_conflict=args.recover_stale_on_conflict,
        )
        report_outcome_complete(args.receipt_operation_id, 0)
        sys.exit(0)
    except WithheldError as e:
        # No completion line: the create's outcome may be unknown (see WithheldError).
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    except RuntimeError as e:
        print(f"Error: {error_text(e)}", file=sys.stderr)
        report_outcome_complete(args.receipt_operation_id, 1)
        sys.exit(1)
