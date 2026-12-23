"""Crash-contained, receipt-bound execution for commands that spend Akash escrow."""

from __future__ import annotations

import os
import re
import secrets
import signal
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

from . import chain
from ._e2e import robust_destroy
from .deployment_receipt import (
    DeploymentReceipt,
    create_conflict_reported,
    decode_receipt,
    outcome_complete_reported,
)
from .deployment_receipt import (  # re-exported for callers and tests
    outcome_complete_line as outcome_complete_line,
)
from .provenance import run_id_of


# How long a caller lets a paid create run as a child process. After an upstream timeout,
# deploy waits, reads back and may POST once more (#266): two POSTs of ~125s, up to 180s of
# waiting and an auction of up to 180s. Killing it before that leaves a submitting receipt
# nobody can settle, instead of a handled failure with its orphan report.
PAID_CREATE_TIMEOUT_S = 660


class ReceiptOperationMismatch(RuntimeError):
    """The durable receipt belongs to a different paid-create operation."""


def receipt_environment(label: str, *, unique: bool = False) -> tuple[Path, str, dict[str, str]]:
    root = os.environ.get("RUNNER_TEMP")
    if root:
        parent = Path(root) / "just-akash-deployment-receipts"
        parent.mkdir(mode=0o700, parents=False, exist_ok=True)
        parent.chmod(0o700)
    else:
        parent = Path(tempfile.mkdtemp(prefix="just-akash-deployment-receipts-"))
    suffix = f"-{secrets.token_hex(8)}" if unique else ""
    path = parent / f"{label}{suffix}.json"
    operation_id = f"{label}-{secrets.token_hex(8)}"
    return (
        path,
        operation_id,
        {
            "JUST_AKASH_RECEIPT_PATH": str(path),
            "JUST_AKASH_RECEIPT_OPERATION_ID": operation_id,
        },
    )


def run_process_group(
    argv: list[str], *, env: dict[str, str], timeout: int
) -> tuple[subprocess.CompletedProcess, bool]:
    process = subprocess.Popen(  # noqa: S603 - argv is always an explicit vector
        argv,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )

    def terminate_group() -> tuple[str, str]:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            return process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            return process.communicate()

    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr), False
    except subprocess.TimeoutExpired:
        stdout, stderr = terminate_group()
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr), True
    except BaseException:
        terminate_group()
        raise


def receipt_identity(path: Path, operation_id: str) -> tuple[DeploymentReceipt, str | None]:
    """Read identity only from the receipt created for this lifecycle operation."""
    receipt = decode_receipt(path.read_bytes())
    if receipt["operation_id"] != operation_id:
        raise ReceiptOperationMismatch(
            "create receipt operation ID disagrees with this lifecycle operation"
        )
    dseq = str(receipt["dseq"]) if receipt["state"] == "create_response_received" else None
    return receipt, dseq


def delete_receipt(path: Path) -> None:
    path.unlink(missing_ok=True)
    with suppress(OSError):
        path.parent.rmdir()


# Set on a carrier whose receipt must outlive a verified close: settle_receipt left it
# pending, so the smoke reports it and the upload must still find the file (#376 review).
RECEIPT_HOLD_KEY = "receipt_held"


def verified_cleanup(ref: dict) -> bool:
    dseq = ref.get("dseq")
    owner = ref.get("owner")
    groups = ref.get("groups")
    if not dseq or not isinstance(owner, str) or not isinstance(groups, list):
        return False
    if not robust_destroy(str(dseq), owner=owner, groups=groups, credential=ref.get("credential")):
        return False
    ref["dseq"] = None
    path = ref.get("receipt_path")
    if isinstance(path, Path) and not ref.get(RECEIPT_HOLD_KEY):
        delete_receipt(path)
    return True


def _receipt_run_id(receipt: DeploymentReceipt) -> str:
    names = [entry.get("name") for entry in receipt["group_population"]]
    if not all(isinstance(name, str) for name in names):
        raise RuntimeError("receipt population contains an invalid group name")
    run_ids = {run_id_of(name) for name in names if isinstance(name, str)}
    if len(run_ids) != 1 or "" in run_ids:
        raise RuntimeError("receipt population has no single agreeing provenance run stamp")
    return next(iter(run_ids))


# What settle_receipt found. Only the three SETTLED outcomes say that no paid deployment
# of this operation is left: the create was never sent, nothing of this owner created since
# the run started is active, or the one match was closed and verified closed. Everything
# else is PENDING: the receipt stays, and a smoke caller must fail, not skip (#376 review).
SETTLE_DSEQ = "dseq"
SETTLE_NOT_SUBMITTED = "not-submitted"
SETTLE_NONE_ACTIVE = "none-active"
SETTLE_CLEANED = "cleaned"
SETTLE_PENDING = "pending"
SETTLED = frozenset({SETTLE_NOT_SUBMITTED, SETTLE_NONE_ACTIVE, SETTLE_CLEANED})


def reconcile_receipt(
    path: Path,
    operation_id: str,
    started_at: float,
    ref: dict,
    *,
    output: str | None,
) -> str | None:
    """Recover a response DSEQ or safely close one uniquely corroborated submit.

    The DSEQ when the receipt carries one, else None; see settle_receipt for the
    outcome itself. Kept for the callers that only need the DSEQ.
    """
    outcome, dseq = settle_receipt(path, operation_id, started_at, ref, output=output)
    return dseq if outcome == SETTLE_DSEQ else None


# settle_receipt records its outcome here too, so a caller can read it without assigning
# the reconciliation result (test_paid_create_lifecycle guards that no caller does).
OUTCOME_KEY = "receipt_outcome"


def settle_receipt(
    path: Path,
    operation_id: str,
    started_at: float,
    ref: dict,
    *,
    output: str | None,
) -> tuple[str, str | None]:
    """Recover a response DSEQ or safely close one uniquely corroborated submit, and say
    which happened: (SETTLE_*, dseq or None). The outcome is also stored in
    ``ref[OUTCOME_KEY]``.

    ``output`` is the deploy's captured output, or None when the outcome is unavailable
    (the deploy was interrupted or killed on timeout, and its output with it). Both hold a
    "submitting" receipt pending, as does output that reports an "already exists" conflict:
    the receipt may read "submitting" only because deploy could not record the conflict
    before it died (#545). Required, so no caller can reconcile by census by omission.

    Census reconciliation runs only when the output POSITIVELY reports a completed
    outcome: this operation's completion line, printed by the deploy CLI as its last act.
    A child killed by a signal (raised or not, or reported by a wrapper as an ordinary
    nonzero exit) never prints it, so its receipt stays pending (ROOT3 item 96).

    A completion line also follows a handled failure, so it proves the deploy finished,
    not that nothing is left. The census settles it only when it is read and is
    unambiguous: no active deployment of this owner since the run started
    (SETTLE_NONE_ACTIVE), or every candidate positively someone else's but one, closed
    and verified closed (SETTLE_CLEANED). An unreadable census, a candidate whose groups
    could not be corroborated, several matches or a failed close are SETTLE_PENDING.
    """
    ref.pop(OUTCOME_KEY, None)
    outcome, dseq = _settle(path, operation_id, started_at, ref, output)
    ref[OUTCOME_KEY] = outcome
    if outcome == SETTLE_PENDING:
        # Sticky: a later verified close (the caller's final cleanup retrying a failed
        # one) must not delete the receipt this run reported as unsettled.
        ref[RECEIPT_HOLD_KEY] = True
    return outcome, dseq


def _settle(
    path: Path, operation_id: str, started_at: float, ref: dict, output: str | None
) -> tuple[str, str | None]:
    try:
        receipt, dseq = receipt_identity(path, operation_id)
    except ReceiptOperationMismatch:
        return SETTLE_PENDING, None
    run_id = _receipt_run_id(receipt)
    if receipt["operation_id"] == run_id:
        return SETTLE_PENDING, None
    ref.update(
        owner=receipt["expected_owner"],
        groups=receipt["group_population"],
        credential=receipt.get("credential_binding"),
        receipt_path=path,
    )
    if dseq is not None:
        return SETTLE_DSEQ, dseq
    if receipt["state"] == "prepared":
        # deploy marks the receipt "submitting" before it sends the create.
        return SETTLE_NOT_SUBMITTED, None
    if (
        receipt["state"] != "submitting"
        or not outcome_complete_reported(output, operation_id)
        or create_conflict_reported(output)
    ):
        return SETTLE_PENDING, None
    active = chain.list_active_deployments(receipt["expected_owner"])
    if active is None:
        return SETTLE_PENDING, None
    since_ms = int(started_at * 1000)
    matches: list[str] = []
    uncertain = False
    for row in active:
        identity = row.get("id") if isinstance(row, dict) else None
        candidate = (
            identity.get("dseq")
            if isinstance(identity, dict)
            else row.get("dseq")
            if isinstance(row, dict)
            else None
        )
        if not re.fullmatch(r"[1-9][0-9]*", str(candidate)):
            uncertain = True  # an active row we cannot place in time
            continue
        if int(str(candidate)) < since_ms:
            continue
        candidate_text = str(candidate)
        population = chain.corroborated_deployment_group_population(
            receipt["expected_owner"], candidate_text, receipt["group_population"]
        )
        if population == receipt["group_population"]:
            matches.append(candidate_text)
        elif not population:
            # [] is also what an unreadable or disagreeing source returns: not proof
            # that this candidate is someone else's.
            uncertain = True
    if not matches:
        return (SETTLE_PENDING if uncertain else SETTLE_NONE_ACTIVE), None
    if len(matches) != 1:
        return SETTLE_PENDING, None
    # The unique match is closed as before; an uncertain other candidate means this cannot
    # be called settled, so the receipt is held BEFORE the close, which would delete it.
    if uncertain:
        ref[RECEIPT_HOLD_KEY] = True
    ref["dseq"] = matches[0]
    if not verified_cleanup(ref) or uncertain:
        return SETTLE_PENDING, None
    return SETTLE_CLEANED, None
