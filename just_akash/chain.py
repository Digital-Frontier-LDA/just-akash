"""Read-only Akash chain queries over a Cosmos REST (LCD) endpoint.

The Console API this tool normally talks to exposes NO balance endpoint (see
``smoke_providers`` — the only credit signal it has is a 402 on deploy). But the
credit *is* on-chain: Console holds the real funds in a managed depositor wallet
and grants each account an escrow ``DepositAuthorization`` whose ``spend_limits``
is the remaining deploy credit. That grant, and the account's liquid bank balance,
are both plain public-chain state, so we read them straight from a public LCD with
stdlib HTTP — no ``akash`` binary, no secret, nothing spent.

``AKASH_REST_URL`` overrides the endpoint; the default is the same provider that
backs the default ``AKASH_NODE`` RPC.
"""

from __future__ import annotations

import base64
import binascii
import concurrent.futures
import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any, cast

from .owner_lookup import Deadline, bounded_call

# 🐢 #404 unreachability retry budget. Exponential backoff initial/milli-second-of-CPU
# at most, capped per step. The defaults match what runner-teardown.yml's outer loop
# already accepts: a handful of attempts inside a 30s wallet step, so an outage is
# recovered by the source itself rather than by a caller re-running the resolve.
_CHAIN_BORROBORATION_RETRY_INITIAL_BACKOFF_SECONDS = 0.25
_CHAIN_BORROBORATION_RETRY_MAX_BACKOFF_SECONDS = 4.0
_CHAIN_BORROBORATION_RETRY_MAX_ATTEMPTS = 5

# Companion to the default AKASH_NODE (akash-rpc.publicnode.com): the same provider's
# REST/LCD host. A public default matches how AKASH_NODE already defaults.
DEFAULT_REST_URL = "https://akash-rest.publicnode.com"

# Additional public LCDs, queried alongside the default when reading deploy credit.
#
# WHY: a single public LCD can lag, and a lagging node UNDER-reports a grant because
# it has not yet seen the newest deposit. Measured 2026-08-06 on one account:
#
#     api.akashnet.net        407.85 ACT   (expiration 2036-08-04)
#     akash-api.polkachu.com  407.85 ACT   (expiration 2036-08-04)
#     akash-rest.publicnode.com  246.19 ACT   (expiration 2036-07-14)  <- default
#
# The default was $161 behind and still serving an expired-and-replaced grant. Any
# caller gating on credit — `balance --check --min-usd`, the Prometheus credit gauge,
# a CI preflight — would report a funded account as short and take the failure path.
# In CI that means falling back to paid runners while the wallet is fine.
#
# Reconciled by LATEST EXPIRATION (see `deploy_credit`). The OLD rule — MAX across
# endpoints, justified as "staleness can only lose a deposit, never invent one" — is
# FALSE: a lagging node can serve a SUPERSEDED grant whose remaining allowance is
# LARGER than the replacement's. Measured 2026-08-29 on akash1n4uut3…: publicnode
# served 170.62 ACT (expiration 2036-07-08) while akashnet + polkachu agreed on the
# fresh 116.33 ACT vintage (2036-08-24). MAX picked the dead grant, and every
# deposit sized between the two was refused with 402 for 13 days.
DEFAULT_REST_FALLBACKS = (
    "https://api.akashnet.net",
    "https://akash-api.polkachu.com",
)

# Destructive identity reads use trust paths, not the availability/credit endpoints above.
# Registry 4 candidate source labels and URLs: pinned cosmos/chain-registry akash/chain.json.
# Route names describe observed operator/gateway/cache boundaries, not an assertion
# that either response is uncached. See docs/owner-corroboration-registry.md.
# Bump the registry version when any entry or proof contract changes.
# Keep the V2 Python symbol for callers of the existing proof API. The registry
# identity below is version 4; this does not alias historical registries 2 or 3.
OWNER_CORROBORATION_SOURCES_V2 = (
    {
        "source_id": "allnodes",
        "url": "https://akash-rest.publicnode.com",
        "chain_id": "akashnet-2",
        "operator": "allnodes",
        "gateway_ancestry": "allnodes-publicnode-rest",
        "cache_ancestry": "allnodes-publicnode-rest-route",
        "proof_mode": "fresh-common-height-and-complete-creation-block",
        "finality_rule": "committed-tip-minus-2",
        "max_age_seconds": 180,
        "max_height_skew": 5,
    },
    {
        "source_id": "polkachu",
        "url": "https://akash-api.polkachu.com",
        "chain_id": "akashnet-2",
        "operator": "polkachu",
        "gateway_ancestry": "cloudflare-polkachu-api",
        "cache_ancestry": "cloudflare-polkachu-api-route",
        "proof_mode": "fresh-common-height-and-complete-creation-block",
        "finality_rule": "committed-tip-minus-2",
        "max_age_seconds": 180,
        "max_height_skew": 5,
    },
)
# Pocket is deliberately absent. It returned deployment data during the 2026-09-12
# capability probe but did not echo ``x-cosmos-block-height``. That makes the response
# useful for availability reads and ineligible for height-pinned destructive authority.


def _source_registry_digest(sources) -> str:
    return hashlib.sha256(
        json.dumps(
            sources,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode()
    ).hexdigest()


OWNER_CORROBORATION_REGISTRY_VERSION = 4
OWNER_CORROBORATION_REGISTRY_PROVENANCE = (
    "https://github.com/cosmos/chain-registry/blob/"
    "cc1ed04b31326bc79f3208e571fb71fa0fddb987/akash/chain.json"
)
OWNER_CORROBORATION_REGISTRY_PROVENANCE_SHA256 = (
    "3720728bb01b964132cf1452678c6aaf20f0f5b2df098e2d56ceb577e741b1c2"
)
# A literal, never computed from the sources above: a digest derived from the registry
# it guards always matches it, so an edited entry would pass. Any change to
# OWNER_CORROBORATION_SOURCES_V2 must bump the version and replace this digest.
OWNER_CORROBORATION_REGISTRY_SHA256 = (
    "ce7726373109617d75c04e5027d8a9ea131c3868d069345d358cad9f96741dbf"
)

# Akash's own escrow authorization type (custom, not a generic cosmos SendAuthorization).
_DEPOSIT_AUTH_TYPE = "/akash.escrow.v1.DepositAuthorization"

# Human labels for the denoms we expect. Both are 6-decimal ("micro") units.
# uact = Akash Credit Token, the USD-pegged Console credit; uakt = AKT.
_DENOM_META = {
    "uact": {"label": "ACT", "decimals": 6, "usd_pegged": True},
    "uakt": {"label": "AKT", "decimals": 6, "usd_pegged": False},
}


class ChainResponseError(RuntimeError):
    """A chain endpoint answered, but its response cannot support the requested read."""


class ChainCorroborationUnreachable(RuntimeError):
    """One or more registered chain sources did not answer within the deadline
    (#404). Distinct from disagreement or "answered-but-bad-data" — every
    unreachability here is a transport-level failure or a transport-shaped
    error code after the deadline expired.

    Carries the unreachability map ``{source_id: reason}`` so callers can report
    which host failed and why without re-querying. A ``RuntimeError`` subclass
    so an existing ``except RuntimeError`` handler still traps the call.
    """

    def __init__(self, unreachable: dict[str, str]) -> None:
        super().__init__(
            "registered chain sources did not answer within the deadline: "
            + ", ".join(f"{sid}: {reason}" for sid, reason in unreachable.items())
        )
        self.unreachable = unreachable


def rest_url() -> str:
    """The LCD base URL (no trailing slash), from env or the public default.

    Restricted to http/https so a crafted ``AKASH_REST_URL`` (e.g. ``file://``)
    can't point ``urllib`` at a local resource — this is what justifies the
    ``# noqa: S310`` on the ``urlopen`` calls below. Raises RuntimeError on any
    other scheme.
    """
    url = os.environ.get("AKASH_REST_URL", DEFAULT_REST_URL).rstrip("/")
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise RuntimeError(
            f"AKASH_REST_URL must use an http/https scheme; got {scheme!r} from {url!r}"
        )
    return url


def rest_urls() -> list[str]:
    """Every LCD to consult, most-trusted first.

    An explicit ``AKASH_REST_URL`` is an operator decision and is honoured ALONE —
    silently querying other hosts would defeat the point of pinning one (an
    air-gapped or private LCD, a node under test). Only the default path fans out.
    """
    # `is not None`, NOT truthiness. An explicitly-set-but-empty AKASH_REST_URL is a
    # misconfiguration, and treating it as "not pinned" silently fans out to the public
    # defaults — the exact opposite of what someone pinning an air-gapped or private LCD
    # asked for. Defer to rest_url(), which raises on an empty value, so the two agree.
    pinned = os.environ.get("AKASH_REST_URL")
    if pinned is not None:
        return [rest_url()]
    return [DEFAULT_REST_URL, *DEFAULT_REST_FALLBACKS]


class _NoChainRedirect(urllib.request.HTTPRedirectHandler):
    """Keep a registered observation on the selected operator's exact endpoint."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _lcd_get(
    path: str,
    timeout: int | float = 15,
    base: str | None = None,
    height: int | None = None,
    *,
    follow_redirects: bool = True,
) -> dict[str, Any]:
    """GET a Cosmos REST path and return parsed JSON. Raises RuntimeError on any
    transport/HTTP/parse failure, with the endpoint in the message so a dead LCD is
    obvious (and swappable via AKASH_REST_URL)."""
    url = f"{(base or rest_url()).rstrip('/')}{path}"
    headers = {"Accept": "application/json", "User-Agent": "just-akash-balance/1.0"}
    if height is not None:
        headers["x-cosmos-block-height"] = str(height)
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 — fixed base
    try:
        if follow_redirects:
            response = urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 — fixed base
        else:
            response = urllib.request.build_opener(_NoChainRedirect()).open(req, timeout=timeout)
        with response as resp:
            raw_body = resp.read()
            echoed = getattr(resp, "headers", {}).get("x-cosmos-block-height")
    except urllib.error.HTTPError as e:
        raise ChainResponseError(f"chain query returned HTTP {e.code} ({url})") from e
    except Exception as e:  # noqa: BLE001 — normalize every failure to one error type
        raise RuntimeError(f"chain query failed ({url}): {type(e).__name__}: {e}") from e
    try:
        body = raw_body.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ChainResponseError(f"chain query returned non-UTF-8 ({url})") from e
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as e:
        raise ChainResponseError(f"chain query returned non-JSON ({url}): {body[:200]}") from e
    if not isinstance(parsed, dict):
        raise ChainResponseError(f"chain query returned unexpected shape ({url}): {type(parsed)}")
    if height is not None:
        try:
            if echoed is None or int(echoed) != height:
                raise ChainResponseError(f"chain query did not echo pinned height ({url})")
        except (TypeError, ValueError) as e:
            raise ChainResponseError(f"chain query returned invalid pinned height ({url})") from e
    return parsed


# The akash module's CURRENT REST version. v1beta3 is gone: every configured endpoint
# answers it with HTTP 501 "Not Implemented" while serving v1beta4 with a 200. That 501
# is what this repo recorded as "public LCD nodes don't serve akash-module queries" — it
# was a version mismatch, not a limitation of public nodes, and the difference matters:
# one closes the door on reading chain-native deployment state, the other is a URL edit.
#
# Verified 2026-08-12 against all three configured endpoints (publicnode, akashnet,
# polkachu): v1beta3 -> 501, v1beta4 -> 200.
_DEPLOYMENT_API = "/akash/deployment/v1beta4"

# ⚠ THE MARKET MODULE IS ON A DIFFERENT VERSION FROM DEPLOYMENT, AND THAT IS EASY TO GET
# BACKWARDS. Deployments answer on v1beta4 (above); market/leases answer on v1beta5 and
# return 501 on v1beta4. Verified 2026-08-25 against the configured endpoints.
_MARKET_API = "/akash/market/v1beta5"


def active_deployment_count(owner: str, timeout: int = 15) -> int | None:
    """How many ACTIVE deployments the chain attributes to ``owner``.

    ⛔ Returns ``None`` — never 0 — when the chain cannot be read. This exists to
    CORROBORATE a Console listing, so collapsing "could not ask" into "zero" would
    defeat its only purpose: it would confirm an empty listing with an empty answer.
    """
    if not isinstance(owner, str):
        return None  # no address, so nothing to ask the chain about
    try:
        quoted_owner = urllib.parse.quote(owner)
    except UnicodeEncodeError:
        return None  # not an address (a lone surrogate, say): the chain cannot be asked
    path = (
        f"{_DEPLOYMENT_API}/deployments/list"
        f"?filters.owner={quoted_owner}&filters.state=active&pagination.limit=1000"
    )
    try:
        data = _lcd_get(path, timeout=timeout)
    except RuntimeError:
        return None
    deployments = data.get("deployments")
    if not isinstance(deployments, list):
        return None
    return len(deployments)


def list_active_deployments(owner: str, timeout: int = 15) -> list[dict[str, Any]] | None:
    """Every ACTIVE deployment record the chain attributes to ``owner``, or None if unknown.

    ⛔ WHY THIS EXISTS: THE CONSOLE LISTING CANNOT SCOPE TO AN ACCOUNT. `list_deployments`
    sends `GET /v1/deployments` and relies on the API key to scope the response server-side.
    It does not. MEASURED 2026-08-30 from one host, three DISTINCT keys for three DISTINCT
    accounts, same minute:

        AKASH_CONSOLE    -> n=2  sha256(body)[:10] = 56432a8d66
        AKASH_CONSOLE_2  -> n=2  sha256(body)[:10] = 56432a8d66
        AKASH_CONSOLE_3  -> n=2  sha256(body)[:10] = 56432a8d66

    Byte-identical bodies for three different accounts, against a chain showing 23 / 42 / 0
    active. The same endpoint is separately NON-DETERMINISTIC over time — 44 / 27 / 0 for one
    key minutes apart, every time HTTP 200 — which is what `verify_not_silently_empty` was
    written to catch downstream. Both faults have the same fix: ask the chain, which is
    keyless, per-owner and authoritative.

    ⛔ None IS NOT []. `[]` means "asked, and this owner genuinely holds nothing"; ``None``
    means "could not ask". Collapsing them is how a sweeper skips a wallet with no error for
    an unknown number of cycles, and a caller that DESTROYS things must branch on the
    difference. Every failure path below returns None — never a partial page.

    ⚠ PAGINATED, unlike :func:`active_deployment_count`, which asks for `limit=1000` once and
    would silently truncate a larger account. Truncation here is not a smaller report, it is
    a set of deployments that are invisible to the sweep.
    """
    if not owner:
        return None
    # One endpoint answers for the whole listing. Paging ACROSS endpoints could interleave
    # two nodes at different heights and produce a set that never existed at any height.
    for base in rest_urls():
        listing = _active_deployments_from(base, owner, timeout)
        if listing is not None:
            return listing
    return None


def _active_deployments_from(base: str, owner: str, timeout: int) -> list[dict[str, Any]] | None:
    """The COMPLETE active listing of ``owner`` as ONE endpoint gives it, or None."""
    base_path = (
        f"{_DEPLOYMENT_API}/deployments/list"
        f"?filters.owner={urllib.parse.quote(owner)}&filters.state=active&pagination.limit=200"
    )
    out: list[dict[str, Any]] = []
    next_key: str | None = None
    for _ in range(50):  # hard page cap — a runaway cursor must not loop forever
        path = base_path
        if next_key:
            path += f"&pagination.key={urllib.parse.quote(next_key)}"
        try:
            data = _lcd_get(path, timeout=timeout, base=base)
        except RuntimeError:
            return None
        deployments = data.get("deployments")
        if not isinstance(deployments, list):
            return None
        if any(not isinstance(d, dict) for d in deployments):
            return None  # a malformed sibling is an incomplete population, never an empty one
        out.extend(deployments)
        # ⛔ A MALFORMED CURSOR IS "UNKNOWN", NOT "DONE". Treating an unreadable
        # `pagination` as end-of-list returns a PARTIAL set that looks complete — the
        # same empty-vs-failed collapse this function refuses one level up, and the
        # caller's next act is to close what it did not see. A non-string `next_key`
        # would additionally raise TypeError inside `quote`, which is a crash rather
        # than a verdict.
        pagination = data.get("pagination")
        if pagination is not None and not isinstance(pagination, dict):
            return None
        raw = pagination.get("next_key") if isinstance(pagination, dict) else None
        if raw is None or raw == "":
            return out
        if not isinstance(raw, str):
            return None
        next_key = raw
    return None  # exhausted the page cap without terminating — refuse the partial


def active_deployments_by_source(
    owner: str, timeout: int = 15
) -> list[tuple[list[dict[str, Any]], datetime | None]]:
    """Each endpoint's own complete active listing, with the time of its latest block.

    :func:`list_active_deployments` takes the first endpoint that answers, and a lagging one
    answers 200 with an older set. That is enough to find a deployment, never to prove that
    one is absent: for that, a caller needs several answers and must know how old each is.

    An endpoint with no complete listing is left out. The block time is read BEFORE the
    listing, so it never claims more than the listing can show, and is None when unreadable.
    """
    if not owner:
        return []

    def read(base: str) -> tuple[list[dict[str, Any]] | None, datetime | None]:
        block_time = _latest_block_time(base, timeout)
        return _active_deployments_from(base, owner, timeout), block_time

    bases = rest_urls()
    # Concurrent for the reason given in deploy_credit: the timeouts of dead endpoints add up.
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(bases))) as pool:
        answers = list(pool.map(read, bases))
    return [(listing, block_time) for listing, block_time in answers if listing is not None]


def _latest_block_time(base: str, timeout: int) -> datetime | None:
    """When ONE endpoint's latest block was made, or None when it cannot be read."""
    try:
        data = _lcd_get(
            "/cosmos/base/tendermint/v1beta1/blocks/latest", timeout=timeout, base=base
        )
        return _rfc3339(data["block"]["header"]["time"])
    except (RuntimeError, KeyError, TypeError):
        return None


def deployment_group_names(owner: str, dseq: str) -> list[str]:
    """``group_spec.name`` for every group of one deployment, read from chain.

    This is the READ half of just_akash.provenance. The placement key an SDL declares
    becomes ``group_spec.name`` inside ``MsgCreateDeployment`` — author-controlled,
    written atomically, immutable afterwards — so reading it back is how a deployment
    proves WHO created it. Nothing else on chain does: just-akash's tags live in a local
    file, and the Console API exposes no tag at all.

    Without this, ownership could only be inferred from shape (service names, age), which
    is why `cleanup_stale --reap-runners` had to be an operator's assertion rather than a
    check, and why a suspected orphan could only be reported and never acted on. A sweep
    that reaps on shape alone once destroyed 14 third-party deployments.

    Returns [] when the deployment cannot be read — from every endpoint, or because it no
    longer exists. An empty list therefore means UNKNOWN, never "not ours", and a caller
    that destroys things must treat it as such.
    """
    if not owner or not dseq:
        return []
    path = (
        f"{_DEPLOYMENT_API}/deployments/info"
        f"?id.owner={urllib.parse.quote(owner)}&id.dseq={urllib.parse.quote(dseq)}"
    )
    for base in rest_urls():
        try:
            data = _lcd_get(path, base=base)
        except RuntimeError:
            continue  # one dead or lagging endpoint must not answer for the whole chain
        deployment = data.get("deployment")
        deployment_id = deployment.get("id") if isinstance(deployment, dict) else None
        if not isinstance(deployment_id, dict):
            continue
        if deployment_id.get("owner") != owner or str(deployment_id.get("dseq")) != dseq:
            continue
        groups = data.get("groups")
        if not isinstance(groups, list) or not groups:
            continue
        # ALL-OR-NOTHING per response. A partial parse — three groups, two readable —
        # would claim ownership from incomplete evidence, and the caller uses this to
        # decide whether to DESTROY. Half an answer is not a weaker proof, it is a
        # different deployment's proof. So an unnamed group makes the whole response
        # unreadable and we try the next endpoint, which may simply be healthier.
        names: list[str] = []
        for g in groups:
            group_id = g.get("id") if isinstance(g, dict) else None
            name = (g.get("group_spec") or {}).get("name") if isinstance(g, dict) else None
            if (
                not isinstance(group_id, dict)
                or group_id.get("owner") != owner
                or str(group_id.get("dseq")) != dseq
                or not isinstance(name, str)
                or not name
            ):
                names = []
                break
            names.append(name)
        if names:
            return names
    return []


def _deployment_group_snapshot(
    data: dict[str, Any], owner: str, dseq: str
) -> tuple[tuple[str, str], ...] | None:
    """Parse one complete deployment-group population, including every group id."""

    # ``deployments/info`` is an atomic, non-paginated endpoint. It has no total-count
    # contract to reconcile. If a server starts returning pagination metadata, refuse it
    # instead of silently treating the first page as the complete group population.
    if "pagination" in data:
        return None
    deployment = data.get("deployment")
    deployment_id = deployment.get("id") if isinstance(deployment, dict) else None
    if not isinstance(deployment_id, dict):
        return None
    if deployment_id.get("owner") != owner or str(deployment_id.get("dseq")) != dseq:
        return None

    return _group_rows_snapshot(data.get("groups"), owner, dseq)


def _group_rows_snapshot(
    groups: object, owner: str, dseq: str
) -> tuple[tuple[str, str], ...] | None:
    """Parse a complete set of group rows without inferring that the set is complete."""
    if not isinstance(groups, list) or not groups:
        return None
    snapshot: dict[str, str] = {}
    for group in groups:
        group_id = group.get("id") if isinstance(group, dict) else None
        spec = group.get("group_spec") if isinstance(group, dict) else None
        if not isinstance(group_id, dict) or not isinstance(spec, dict):
            return None
        gseq = group_id.get("gseq")
        if isinstance(gseq, bool) or not isinstance(gseq, (str, int)):
            return None
        gseq_text = str(gseq)
        name = spec.get("name")
        if (
            group_id.get("owner") != owner
            or str(group_id.get("dseq")) != dseq
            or not re.fullmatch(r"[1-9][0-9]{0,31}", gseq_text)
            or str(int(gseq_text)) in snapshot
            or not isinstance(name, str)
            or not name
        ):
            return None
        snapshot[str(int(gseq_text))] = name
    return tuple(sorted(snapshot.items(), key=lambda item: int(item[0])))


def _corroborated_deployment_group_names(
    owner: str,
    dseq: str,
    *,
    sources,
    reader,
    expected_group: str | None = None,
    expected_population: tuple[tuple[str, str], ...] | None = None,
    deadline: Deadline | None = None,
    sleep: Callable[[float], Any] | None = None,
) -> list[str]:
    """Return all group names only when two independent chain sources agree.

    This is the destructive-path companion to :func:`deployment_group_names`.
    The latter deliberately accepts the first complete response because its other
    callers use an unreadable source only to hold or report a candidate. Selecting
    a mutating Console client needs a stronger statement: two HTTPS endpoints with
    distinct registered operators and gateway ancestries must return the same complete
    owner/DSEQ/group-id/name map.

    A malformed, truncated, missing, single-source, or disagreeing population is
    unknown and returns ``[]``. Console is not a vote in this consensus.

    ⛔ AN UNREACHABLE SOURCE IS NOT AN EMPTY VOTE (#404). With ``deadline=None``
    the function preserves its legacy behaviour: every transport-level failure is
    silently skipped and a deadline-less single-vote consensus still returns ``[]``
    for downstream `RuntimeError`. With a ``Deadline`` (wall-clock budget) each
    unreachable source is retried within the budget with exponential backoff and,
    if it still has not answered when the budget expires, the function raises
    :class:`ChainCorroborationUnreachable` carrying the per-host reason. ``[]``
    after retries is reserved for the case where sources DID answer but disagreed
    or returned bad data — never for "we couldn't reach them".
    """

    if not owner or not dseq:
        return []
    path = (
        f"{_DEPLOYMENT_API}/deployments/info"
        f"?id.owner={urllib.parse.quote(owner)}&id.dseq={urllib.parse.quote(dseq)}"
    )
    get = reader
    candidates = sources
    snapshots: list[tuple[tuple[str, str], ...]] = []
    source_ids: set[str] = set()
    hostnames: set[str] = set()
    operators: set[str] = set()
    ancestries: set[str] = set()
    cache_ancestries: set[str] = set()
    # Per (source_id, reason). Filled by the unreachable branch ONLY; the disagreement
    # branch never reaches here because disagreements use snapshots == [] differently.
    unreachable: dict[str, str] = {}
    for source in candidates:
        if not isinstance(source, dict):
            return []
        base = source.get("url")
        source_id = source.get("source_id")
        operator = source.get("operator")
        ancestry = source.get("gateway_ancestry")
        cache_ancestry = source.get("cache_ancestry")
        identifiers = (source_id, operator, ancestry, cache_ancestry)
        if not all(
            isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9.-]*", value)
            for value in identifiers
        ):
            return []
        if (
            source.get("chain_id") != "akashnet-2"
            or source.get("proof_mode") != "fresh-common-height-and-complete-creation-block"
            or source.get("finality_rule") != "committed-tip-minus-2"
            or source.get("max_age_seconds") != 180
            or source.get("max_height_skew") != 5
            or not isinstance(base, str)
        ):
            return []
        parsed = urllib.parse.urlsplit(base)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        try:
            port = parsed.port
        except ValueError:
            return []
        if (
            not base.isascii()
            or parsed.scheme.lower() != "https"
            or not hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or hostname != (parsed.hostname or "")
            or port not in (None, 443)
        ):
            return []
        if (
            source_id in source_ids
            or hostname in hostnames
            or operator in operators
            or ancestry in ancestries
            or cache_ancestry in cache_ancestries
        ):
            return []
        source_ids.add(cast(str, source_id))
        hostnames.add(hostname)
        operators.add(cast(str, operator))
        ancestries.add(cast(str, ancestry))
        cache_ancestries.add(cast(str, cache_ancestry))
        # ⛔ A LEGACY CALLER (deadline=None) keeps the original semantics: one
        # attempt per source, transport failures silently skipped, the function
        # returns ``[]`` for downstream disagreement detection. The retry +
        # raise path lives strictly behind the deadline-bounded branch.
        if deadline is not None:
            # Deadline-bounded path. One source, multiple attempts, exponential
            # backoff, retries stop the moment the deadline expires (a
            # zero-budget deadline still makes exactly one attempt). Same
            # per-source classification as legacy, but "the source kept failing"
            # is now an explicit verdict rather than a silent skip.
            source_answered = False
            source_data_bad = False
            source_unreachable_reason: str | None = None
            backoff_local = _CHAIN_BORROBORATION_RETRY_INITIAL_BACKOFF_SECONDS
            for attempt in range(1, _CHAIN_BORROBORATION_RETRY_MAX_ATTEMPTS + 1):
                # A zero-budget deadline still permits one bounded attempt so callers
                # can classify the source; no retry may begin after the budget expires.
                if attempt > 1 and deadline.expired:
                    break
                try:
                    # ⛔ Capture ``base`` by argument default — a closure over the
                    # loop variable would be B023 and would alias the WRONG
                    # ``base`` once the for-loop reassigned it for the next source.
                    answered, data = bounded_call(
                        lambda _base=base: get(path, base=_base), deadline
                    )
                    if not answered:
                        source_unreachable_reason = "deadline expired during request"
                        break
                except ChainResponseError:
                    # "Source answered, data is bad" - a 4xx/parse/pinned-height
                    # failure. This is NOT an outage: the registry has told us
                    # we cannot trust this source for THIS read, and retrying
                    # the same query is pointless. Record a permanent rebuttal
                    # and let the consensus step decide (return [] -> downstream
                    # RuntimeError).
                    source_data_bad = True
                    break
                except Exception as exc:  # noqa: BLE001 - outage; classify below
                    source_unreachable_reason = (f"{type(exc).__name__}: {exc}")[:240]
                    if attempt >= _CHAIN_BORROBORATION_RETRY_MAX_ATTEMPTS or deadline.expired:
                        break
                    wait = min(backoff_local, deadline.remaining())
                    if wait > 0:
                        if sleep is not None:
                            sleep(wait)
                        else:
                            time.sleep(wait)
                    backoff_local = min(
                        backoff_local * 2,
                        _CHAIN_BORROBORATION_RETRY_MAX_BACKOFF_SECONDS,
                    )
                    continue
                # Success path: parse and validate.
                if not isinstance(data, dict):
                    source_data_bad = True
                    break
                snapshot = _deployment_group_snapshot(data, owner, dseq)
                if snapshot is None:
                    source_data_bad = True
                    break
                snapshots.append(snapshot)
                source_answered = True
                break
            if source_data_bad:
                return []
            if not source_answered:
                # Loop exited via deadline/attempt cap and this source never answered.
                if source_unreachable_reason is None:  # invariant: caught above
                    return []
                unreachable[cast(str, source_id)] = source_unreachable_reason
            continue
        try:
            data = get(path, base=base)
        except ChainResponseError:
            return []
        except Exception:  # noqa: BLE001,S112 — failed source contributes no authority
            continue
        if not isinstance(data, dict):
            return []
        snapshot = _deployment_group_snapshot(data, owner, dseq)
        if snapshot is None:
            return []
        snapshots.append(snapshot)
    if len(snapshots) < 2:
        if unreachable:
            # ⛔ Two-and-more unanswered is the destructive-path unreachability
            # verdict. The CLI maps this to OWNER_LOOKUP_UNREACHABLE_EXIT_CODE so
            # callers can distinguish it from "sources disagreed" (which still
            # surfaces as ``[]`` → wallet_pool RuntimeError → exit 1).
            raise ChainCorroborationUnreachable(unreachable)
        return []
    if any(snapshot != snapshots[0] for snapshot in snapshots[1:]):
        return []
    if expected_group is not None and snapshots[0] != (("1", expected_group),):
        return []
    if expected_population is not None and snapshots[0] != expected_population:
        return []
    return [name for _gseq, name in snapshots[0]]


def corroborated_deployment_group_names(
    owner: str,
    dseq: str,
    expected_group: str,
) -> list[str]:
    """Closed-registry containment evidence; it is not fresh/finalized authority.

    The destructive-path callers (wallet_pool + runner-teardown.yml #404) need to
    distinguish a half-answered consensus from a disagreeing one. This wrapper
    always passes a default ``Deadline()`` so unreachable sources surface as
    :class:`ChainCorroborationUnreachable` rather than the legacy bare ``[]``
    that the old wrapper returned for both outcomes. Tests that need to
    override the deadline pass it through ``_corroborated_deployment_group_names``
    directly (keyword-only).
    """
    if not re.fullmatch(r"[1-9][0-9]{0,19}", dseq) or int(dseq) > 2**64 - 1:
        return []
    if os.environ.get("AKASH_REST_URL") is not None:
        return []
    if (
        _source_registry_digest(OWNER_CORROBORATION_SOURCES_V2)
        != OWNER_CORROBORATION_REGISTRY_SHA256
    ):
        return []

    return _corroborated_deployment_group_names(
        owner,
        dseq,
        sources=OWNER_CORROBORATION_SOURCES_V2,
        reader=_lcd_get,
        expected_group=expected_group,
        deadline=Deadline(),
    )


def corroborated_deployment_group_population(
    owner: str, dseq: str, expected_population: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Return the expected complete population only after two-source agreement.

    ``expected_population`` is the receipt shape: contiguous one-based gseqs and their
    exact group names.  The destructive caller needs the whole population, rather than
    the singleton convenience accepted by :func:`corroborated_deployment_group_names`.
    """
    if not re.fullmatch(r"[1-9][0-9]{0,19}", dseq) or int(dseq) > 2**64 - 1:
        return []
    expected = [
        {"gseq": index, "name": entry.get("name") if isinstance(entry, dict) else None}
        for index, entry in enumerate(expected_population, start=1)
    ]
    if expected_population != expected or any(
        not isinstance(entry["name"], str) or not entry["name"] for entry in expected
    ):
        return []
    if os.environ.get("AKASH_REST_URL") is not None:
        return []
    if (
        _source_registry_digest(OWNER_CORROBORATION_SOURCES_V2)
        != OWNER_CORROBORATION_REGISTRY_SHA256
    ):
        return []
    names = _corroborated_deployment_group_names(
        owner,
        dseq,
        sources=OWNER_CORROBORATION_SOURCES_V2,
        reader=_lcd_get,
        expected_population=tuple(
            (str(entry["gseq"]), entry["name"])
            for entry in expected
            if isinstance(entry["name"], str)
        ),
    )
    if names != [entry["name"] for entry in expected]:
        return []
    return expected_population


def describe_deployment_group_sources(owner: str, dseq: str) -> list[str]:
    """What each registered corroboration source says about one deployment, as log text.

    ⛔ DIAGNOSTIC ONLY, NEVER AUTHORITY. :func:`corroborated_deployment_group_population`
    folds every miss (an HTTP 5xx, a reset connection, a node that has not yet seen a
    deployment created a minute ago, two sources that disagree) into the same ``[]``, so a
    hold could only say "two sources did not prove" and never which source, or why. A
    caller that has ALREADY held calls this to say so in its log line. Nothing it returns
    may decide a close: one read per source, no retries, no agreement rule, and every
    failure folded into that source's line rather than raised.
    """
    if not owner or not re.fullmatch(r"[1-9][0-9]{0,19}", dseq):
        return []
    path = (
        f"{_DEPLOYMENT_API}/deployments/info"
        f"?id.owner={urllib.parse.quote(owner)}&id.dseq={urllib.parse.quote(dseq)}"
    )
    lines: list[str] = []
    for source in OWNER_CORROBORATION_SOURCES_V2:
        source_id = source.get("source_id", "?")
        try:
            data = _lcd_get(path, timeout=10, base=source["url"])
        except Exception as exc:  # noqa: BLE001 - diagnostic: a failure is that source's line
            lines.append(f"{source_id}: {type(exc).__name__}: {str(exc)[:160]}")
            continue
        snapshot = _deployment_group_snapshot(data, owner, dseq)
        if snapshot is None:
            lines.append(f"{source_id}: answered, but not a complete record of this deployment")
        else:
            groups = ", ".join(f"gseq {gseq} {name}" for gseq, name in snapshot)
            lines.append(f"{source_id}: {groups}")
    return lines


def _rfc3339(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})",
        value,
    )
    if match is None:
        return None
    second, fraction, zone = match.groups()
    normalized_zone = "+00:00" if zone == "Z" else zone
    normalized = f"{second}{normalized_zone}"
    if fraction is not None:
        # Tendermint emits nanoseconds while datetime stores microseconds. Truncating
        # the sub-microsecond remainder makes freshness at most 0.999 us stricter.
        normalized = f"{second}.{fraction[:6].ljust(6, '0')}{normalized_zone}"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc)


def _block_hash(value: object) -> str | None:
    """Cosmos REST emits Tendermint block hashes as canonical base64, not hex."""
    if not isinstance(value, str):
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) != 32 or base64.b64encode(raw).decode() != value:
        return None
    return raw.hex()


_CREATION_PAGE_SIZE = 100
_CREATION_MAX_TXS = 10_000
_CREATE_DEPLOYMENT_TYPE = "/akash.deployment.v1beta4.MsgCreateDeployment"


def _canonical_base64_bytes(value: object) -> bytes | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw or base64.b64encode(raw).decode() != value:
        return None
    return raw


def _canonical_document_hash(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode()
    except (TypeError, ValueError):
        return None
    return hashlib.sha256(encoded).hexdigest()


def _strict_population_total(value: object) -> int | None:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]+", value):
        return None
    total = int(value)
    return total if 0 < total <= _CREATION_MAX_TXS else None


def _creation_group_snapshot(groups: object) -> tuple[tuple[str, str], ...] | None:
    """The ordered group population signed in ``MsgCreateDeployment``.

    Akash assigns GSEQ from the one-based position in this repeated field. The create
    message is therefore the positive population count that ``deployments/info`` lacks.
    """
    if not isinstance(groups, list) or not groups:
        return None
    snapshot = []
    names = set()
    for index, group in enumerate(groups, 1):
        name = group.get("name") if isinstance(group, dict) else None
        if not isinstance(name, str) or not name or name in names:
            return None
        names.add(name)
        snapshot.append((str(index), name))
    return tuple(snapshot)


def _deployment_snapshot_at_height(
    data: dict[str, Any], owner: str, dseq: str
) -> tuple[tuple[tuple[str, str], ...], int] | None:
    snapshot = _deployment_group_snapshot(data, owner, dseq)
    deployment = data.get("deployment")
    raw_created_at = deployment.get("created_at") if isinstance(deployment, dict) else None
    if (
        snapshot is None
        or not isinstance(raw_created_at, str)
        or not re.fullmatch(r"[1-9][0-9]*", raw_created_at)
    ):
        return None
    return snapshot, int(raw_created_at)


def _read_source_document(reader, source, path: str, *, height: int) -> dict | None:
    """Return one response, None for transport absence, and raise for protocol defects."""
    try:
        data = reader(path, base=source["url"], height=height)
    except ChainResponseError:
        raise
    except Exception:  # noqa: BLE001 — an unavailable trust path contributes no vote
        return None
    if not isinstance(data, dict):
        raise ChainResponseError("registered source returned a non-object response")
    return data


def _history_context(block_height: int, state_height: int | None) -> int:
    """Immutable inclusion height differs from the REST server's state context.

    A historical block/transaction is addressed and checked in its body. The
    optional context is an already proven fresh finalized state height whose
    transport echo remains mandatory; no historical state is inferred from it.
    """
    selected = block_height if state_height is None else state_height
    if (
        type(block_height) is not int
        or not 0 < block_height <= 2**64 - 1
        or type(selected) is not int
        or not block_height <= selected <= 2**64 - 1
    ):
        raise ChainResponseError("immutable history context is invalid")
    return selected


def _creation_block_population(
    reader, source, created_at: int, *, state_height: int | None = None
) -> dict | None:
    """Exhaust one exact creation block and reconcile decoded and raw populations."""
    context = _history_context(created_at, state_height)
    decoded = []
    fingerprints = []
    expected_raw_hashes = None
    expected_block = None
    total = None
    offset = 0
    for _page in range((_CREATION_MAX_TXS // _CREATION_PAGE_SIZE) + 1):
        path = (
            f"/cosmos/tx/v1beta1/txs/block/{created_at}"
            f"?pagination.offset={offset}&pagination.limit={_CREATION_PAGE_SIZE}"
            "&pagination.count_total=true"
        )
        doc = _read_source_document(reader, source, path, height=context)
        if doc is None:
            return None
        pagination = doc.get("pagination")
        page_txs = doc.get("txs")
        block = doc.get("block")
        block_id = doc.get("block_id")
        if (
            not isinstance(pagination, dict)
            or not isinstance(page_txs, list)
            or any(not isinstance(tx, dict) for tx in page_txs)
            or not isinstance(block, dict)
            or not isinstance(block_id, dict)
            or pagination.get("next_key") not in (None, "")
        ):
            raise ChainResponseError("creation block returned malformed pagination or rows")
        page_total = _strict_population_total(pagination.get("total"))
        header = block.get("header")
        data = block.get("data")
        raw_txs = data.get("txs") if isinstance(data, dict) else None
        block_hash = _block_hash(block_id.get("hash"))
        block_time = _rfc3339(header.get("time")) if isinstance(header, dict) else None
        if (
            page_total is None
            or not isinstance(header, dict)
            or header.get("chain_id") != source.get("chain_id")
            or str(header.get("height")) != str(created_at)
            or block_hash is None
            or block_time is None
            or not isinstance(raw_txs, list)
            or len(raw_txs) != page_total
        ):
            raise ChainResponseError("creation block did not prove its exact population")
        raw_bytes = [_canonical_base64_bytes(raw) for raw in raw_txs]
        if any(raw is None for raw in raw_bytes):
            raise ChainResponseError("creation block contained a malformed raw transaction")
        complete_raw_bytes = cast(list[bytes], raw_bytes)
        raw_hashes = tuple(hashlib.sha256(raw).hexdigest().upper() for raw in complete_raw_bytes)
        if len(set(raw_hashes)) != page_total:
            raise ChainResponseError("creation block contained duplicate raw transactions")
        page_block = (block_hash, block_time, raw_hashes)
        if total is None:
            total = page_total
            expected_raw_hashes = raw_hashes
            expected_block = page_block
        elif page_total != total or page_block != expected_block:
            raise ChainResponseError("creation block changed while it was paginated")
        expected_count = min(_CREATION_PAGE_SIZE, total - offset)
        if len(page_txs) != expected_count:
            raise ChainResponseError("creation block decoded population was truncated")
        page_fingerprints = [_canonical_document_hash(tx) for tx in page_txs]
        if any(value is None for value in page_fingerprints):
            raise ChainResponseError("creation block contained an unreadable decoded transaction")
        decoded.extend(page_txs)
        fingerprints.extend(page_fingerprints)
        offset += len(page_txs)
        if offset == total:
            break
    else:
        raise ChainResponseError("creation block pagination did not terminate")
    if (
        total is None
        or len(decoded) != total
        or len(fingerprints) != total
        or len(set(fingerprints)) != total
    ):
        raise ChainResponseError("creation block population did not reconcile")
    complete_block = cast(tuple[str, datetime, tuple[str, ...]], expected_block)
    complete_raw_hashes = cast(tuple[str, ...], expected_raw_hashes)
    result = {
        "block_hash": complete_block[0],
        "block_time": complete_block[1],
        "raw_hashes": complete_raw_hashes,
        "fingerprints": tuple(fingerprints),
        "txs": decoded,
    }
    if state_height is not None:
        indexed = _indexed_transaction_population(reader, source, created_at, state_height=context)
        if indexed is None:
            return None
        if (
            indexed["fingerprints"] != result["fingerprints"]
            or indexed["raw_hashes"] != result["raw_hashes"]
        ):
            raise ChainResponseError("immutable block and complete indexed results disagree")
        result["response_population"] = indexed["response_population"]
    return result


def _indexed_transaction_population(
    reader, source, created_at: int, *, state_height: int | None = None
) -> dict | None:
    """Exhaust exact-height indexed results, including failed sibling transactions."""
    context = _history_context(created_at, state_height)
    txs = []
    responses = []
    total = None
    page = 1
    encoded_query = urllib.parse.urlencode(
        {
            "query": f"tx.height={created_at}",
            "page": page,
            "limit": _CREATION_PAGE_SIZE,
            "order_by": "ORDER_BY_ASC",
        }
    )
    while page <= (_CREATION_MAX_TXS // _CREATION_PAGE_SIZE) + 1:
        page_query = re.sub(r"page=[0-9]+", f"page={page}", encoded_query, count=1)
        doc = _read_source_document(
            reader, source, f"/cosmos/tx/v1beta1/txs?{page_query}", height=context
        )
        if doc is None:
            return None
        page_txs = doc.get("txs")
        page_responses = doc.get("tx_responses")
        page_total = _strict_population_total(doc.get("total"))
        if (
            doc.get("pagination") is not None
            or not isinstance(page_txs, list)
            or not isinstance(page_responses, list)
            or any(not isinstance(tx, dict) for tx in page_txs)
            or any(not isinstance(response, dict) for response in page_responses)
            or page_total is None
            or len(page_txs) != len(page_responses)
        ):
            raise ChainResponseError("creation tx search returned malformed pagination or rows")
        if total is None:
            total = page_total
        elif page_total != total:
            raise ChainResponseError("creation tx-search total changed while paginating")
        expected_count = min(_CREATION_PAGE_SIZE, total - len(txs))
        if len(page_txs) != expected_count:
            raise ChainResponseError("creation tx-search population was truncated")
        txs.extend(page_txs)
        responses.extend(page_responses)
        if len(txs) == total:
            break
        page += 1
    if total is None or len(txs) != total or len(responses) != total:
        raise ChainResponseError("creation tx-search population did not reconcile")
    fingerprints = tuple(_canonical_document_hash(tx) for tx in txs)
    if None in fingerprints or len(set(fingerprints)) != len(fingerprints):
        raise ChainResponseError("indexed decoded transaction population is invalid")
    response_hashes = []
    for response in responses:
        txhash = response.get("txhash")
        code = response.get("code")
        if (
            not isinstance(txhash, str)
            or not re.fullmatch(r"[0-9A-F]{64}", txhash)
            or not isinstance(code, int)
            or isinstance(code, bool)
            or not 0 <= code <= 2**32 - 1
            or str(response.get("height")) != str(created_at)
        ):
            raise ChainResponseError("creation tx response did not bind exact height and hash")
        response_hashes.append(txhash)
    if len(set(response_hashes)) != len(response_hashes):
        raise ChainResponseError("indexed transaction hash population is duplicated")
    return {
        "txs": txs,
        "responses": responses,
        "fingerprints": fingerprints,
        "raw_hashes": tuple(response_hashes),
        "response_population": tuple(
            (str(response["height"]), response["txhash"], response["code"], fingerprint)
            for response, fingerprint in zip(responses, fingerprints, strict=True)
        ),
    }


def _signed_creation_population(
    reader,
    source,
    created_at: int,
    owner: str,
    dseq: str,
    block_population: dict,
    *,
    state_height: int | None = None,
) -> dict | None:
    """Bind one successful signed create to complete raw and indexed populations."""
    indexed = _indexed_transaction_population(
        reader, source, created_at, state_height=state_height
    )
    if indexed is None:
        return None
    txs, responses = indexed["txs"], indexed["responses"]
    if indexed["fingerprints"] != block_population["fingerprints"]:
        raise ChainResponseError("creation block and tx-search decoded populations disagree")
    if indexed["raw_hashes"] != block_population["raw_hashes"]:
        raise ChainResponseError("raw creation transactions did not match tx response hashes")
    if (
        "response_population" in block_population
        and indexed["response_population"] != block_population["response_population"]
    ):
        raise ChainResponseError("creation indexed results changed while observed")

    matches = []
    for tx_index, (tx, response) in enumerate(zip(txs, responses, strict=True)):
        body = tx.get("body")
        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list) or any(not isinstance(msg, dict) for msg in messages):
            raise ChainResponseError("creation transaction contained malformed messages")
        for message in messages:
            identity = message.get("id")
            if (
                message.get("@type") == _CREATE_DEPLOYMENT_TYPE
                and isinstance(identity, dict)
                and identity.get("owner") == owner
                and str(identity.get("dseq")) == dseq
            ):
                matches.append((tx_index, tx, response, message))
    if len(matches) != 1:
        raise ChainResponseError("creation block did not contain exactly one matching create")
    tx_index, tx, response, message = matches[0]
    signatures = tx.get("signatures")
    auth_info = tx.get("auth_info")
    signer_infos = auth_info.get("signer_infos") if isinstance(auth_info, dict) else None
    if (
        response.get("code") != 0
        or not isinstance(signatures, list)
        or not signatures
        or any(_canonical_base64_bytes(signature) is None for signature in signatures)
        or not isinstance(signer_infos, list)
        or len(signer_infos) != len(signatures)
        or any(not isinstance(info, dict) for info in signer_infos)
    ):
        raise ChainResponseError("matching create was not a successful signed transaction")
    snapshot = _creation_group_snapshot(message.get("groups"))
    if snapshot is None:
        raise ChainResponseError("matching create carried an unreadable group population")
    return {
        "snapshot": snapshot,
        "txhash": response["txhash"],
        "tx_index": tx_index,
        "response_population": indexed["response_population"],
    }


def _owner_close_evidence(
    owner: str,
    dseq: str,
    expected_group: str,
    *,
    sources,
    reader,
    now: datetime,
    expected_population: tuple[tuple[str, str], ...] | None = None,
) -> dict[str, Any] | None:
    """Fresh authority plus a complete signed creation population, or ``None``.

    The common recent block proves that independent registered voters are on the same
    fresh chain. At that exact state height each voter supplies ``deployment.created_at``.
    The historical block and tx-search APIs are then exhausted at that creation height;
    their totals, raw hashes, decoded order, execution result, and signed create groups
    must agree. Tests inject transport and time only through this private boundary.
    """
    target_population = expected_population or (("1", expected_group),)
    target_names = [name for _gseq, name in target_population]
    # Validate the closed registry and exact population before doing the authority reads.
    # This unpinned observation is containment only and is never reused as authority.
    if (
        _corroborated_deployment_group_names(
            owner,
            dseq,
            sources=sources,
            reader=reader,
            expected_population=target_population,
        )
        != target_names
    ):
        return None
    bases = [source.get("url") for source in sources if isinstance(source, dict)]
    if len(bases) != len(sources) or len(bases) < 2:
        return None

    malformed = object()

    def fetch(source, path, height=None):
        try:
            return reader(path, base=source["url"], height=height)
        except ChainResponseError:
            return malformed
        except Exception:  # noqa: BLE001 — transport failure abstains
            return None

    latest_path = "/cosmos/base/tendermint/v1beta1/blocks/latest"
    tips = []
    for source in sources:
        doc = fetch(source, latest_path)
        if doc is malformed:
            return None
        if doc is None:
            continue
        header = (doc.get("block") or {}).get("header") if isinstance(doc, dict) else None
        if not isinstance(header, dict):
            return None
        raw_height = header.get("height")
        if not isinstance(raw_height, str) or not re.fullmatch(r"[1-9][0-9]*", raw_height):
            return None
        height = int(raw_height)
        if header.get("chain_id") != source.get("chain_id") or height <= 2:
            return None
        tips.append((source, height))
    if len(tips) < 2:
        return None
    if max(height for _source, height in tips) - min(height for _source, height in tips) > 5:
        return None
    height = min(value for _source, value in tips) - 2

    block_path = f"/cosmos/base/tendermint/v1beta1/blocks/{height}"
    blocks = []
    for source, _tip in tips:
        doc = fetch(source, block_path)
        if doc is malformed:
            return None
        if doc is None:
            continue
        header = (doc.get("block") or {}).get("header") if isinstance(doc, dict) else None
        block_id = doc.get("block_id") if isinstance(doc, dict) else None
        if not isinstance(header, dict) or not isinstance(block_id, dict):
            return None
        block_hash = _block_hash(block_id.get("hash"))
        block_time = _rfc3339(header.get("time"))
        if (
            header.get("chain_id") != source.get("chain_id")
            or str(header.get("height")) != str(height)
            or block_hash is None
            or block_time is None
        ):
            return None
        blocks.append((source, block_hash, block_time))
    if len(blocks) < 2:
        return None
    if any((item[1], item[2]) != (blocks[0][1], blocks[0][2]) for item in blocks[1:]):
        return None
    block_time = blocks[0][2]
    if now.tzinfo is None or now < block_time or (now - block_time).total_seconds() > 180:
        return None

    snapshot = None
    created_at = None
    creation_proof = None
    used = []
    for source, _observed_hash, _observed_time in blocks:
        # The repeated groups in deployments/info have no completeness marker. Bind them
        # to the signed create message in a positively exhausted creation block instead.
        info_path = (
            f"{_DEPLOYMENT_API}/deployments/info"
            f"?id.owner={urllib.parse.quote(owner)}&id.dseq={urllib.parse.quote(dseq)}"
        )
        try:
            info = _read_source_document(reader, source, info_path, height=height)
        except ChainResponseError:
            return None
        if info is None:
            continue
        current = _deployment_snapshot_at_height(info, owner, dseq)
        if current is None:
            return None
        current_snapshot, current_created_at = current
        if current_created_at > height:
            return None
        try:
            block_population = _creation_block_population(
                reader, source, current_created_at, state_height=height
            )
            if block_population is None:
                continue
            signed_population = _signed_creation_population(
                reader,
                source,
                current_created_at,
                owner,
                dseq,
                block_population,
                state_height=height,
            )
        except ChainResponseError:
            return None
        if signed_population is None:
            continue
        if block_population["block_time"] > block_time:
            return None
        current_proof = (
            current_created_at,
            block_population["block_hash"],
            block_population["block_time"],
            block_population["raw_hashes"],
            block_population["fingerprints"],
            signed_population["txhash"],
            signed_population["tx_index"],
            signed_population["snapshot"],
            signed_population["response_population"],
        )
        if signed_population["snapshot"] != current_snapshot:
            return None
        if snapshot is None:
            snapshot = current_snapshot
            created_at = current_created_at
            creation_proof = current_proof
        elif current_snapshot != snapshot or current_proof != creation_proof:
            return None
        used.append(source["source_id"])
    if (
        len(used) < 2
        or snapshot != target_population
        or created_at is None
        or creation_proof is None
    ):
        return None
    complete_snapshot = cast(tuple[tuple[str, str], ...], snapshot)
    population = json.dumps(complete_snapshot, separators=(",", ":"), ensure_ascii=True)
    expires = min(now.timestamp() + 30, block_time.timestamp() + 180)
    if expires <= now.timestamp():
        return None
    return {
        "evidence_version": 2,
        "registry_version": OWNER_CORROBORATION_REGISTRY_VERSION,
        "registry_digest": OWNER_CORROBORATION_REGISTRY_SHA256,
        "registry_provenance": OWNER_CORROBORATION_REGISTRY_PROVENANCE,
        "registry_provenance_digest": OWNER_CORROBORATION_REGISTRY_PROVENANCE_SHA256,
        "chain_id": "akashnet-2",
        "source_ids": used,
        "height": height,
        "block_hash": blocks[0][1],
        "block_time": block_time.isoformat(),
        "creation_height": created_at,
        "creation_block_hash": creation_proof[1],
        "creation_block_time": creation_proof[2].isoformat(),
        "creation_txhash": creation_proof[5],
        "creation_tx_index": creation_proof[6],
        "owner": owner,
        "dseq": dseq,
        "gseq": "1",
        "group": expected_group,
        "groups": [{"gseq": int(gseq), "name": name} for gseq, name in complete_snapshot],
        "population_count": len(complete_snapshot),
        "population_digest": hashlib.sha256(population.encode()).hexdigest(),
        "observed_at": now.isoformat(),
        "evaluated_at": now.isoformat(),
        "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
    }


def owner_close_evidence(owner: str, dseq: str, expected_group: str) -> dict[str, Any] | None:
    """Closed-registry fresh authority evidence for one exact owner/DSEQ/group."""
    if (
        not isinstance(dseq, str)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", dseq)
        or int(dseq) > 2**64 - 1
    ):
        return None
    if not isinstance(expected_group, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", expected_group):
        return None
    if not isinstance(owner, str) or not re.fullmatch(r"akash1[a-z0-9]{38,58}", owner):
        return None
    if os.environ.get("AKASH_REST_URL") is not None:
        return None
    if (
        _source_registry_digest(OWNER_CORROBORATION_SOURCES_V2)
        != OWNER_CORROBORATION_REGISTRY_SHA256
    ):
        return None
    return _owner_close_evidence(
        owner,
        dseq,
        expected_group,
        sources=OWNER_CORROBORATION_SOURCES_V2,
        reader=_lcd_get,
        now=datetime.now(timezone.utc),
    )


def owner_close_population_evidence(
    owner: str, dseq: str, expected_population: list[dict[str, object]]
) -> dict[str, Any] | None:
    """Fresh authority for an exact complete ordered deployment population.

    The evidence path binds the two height-pinned ``deployments/info`` snapshots to
    the one successful signed ``MsgCreateDeployment`` in a creation block whose
    transaction population is positively exhausted.  This is what proves that the
    all-group read is complete; the exact info endpoint has no pagination contract or
    total-count field of its own.
    """
    if (
        not isinstance(dseq, str)
        or not re.fullmatch(r"[1-9][0-9]{0,19}", dseq)
        or int(dseq) > 2**64 - 1
        or not isinstance(owner, str)
        or not re.fullmatch(r"akash1[a-z0-9]{38,58}", owner)
        or not isinstance(expected_population, list)
        or not expected_population
    ):
        return None
    population: list[tuple[str, str]] = []
    for index, entry in enumerate(expected_population, start=1):
        if not isinstance(entry, dict) or entry.get("gseq") != index:
            return None
        name = entry.get("name")
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            return None
        population.append((str(index), name))
    if os.environ.get("AKASH_REST_URL") is not None:
        return None
    if (
        _source_registry_digest(OWNER_CORROBORATION_SOURCES_V2)
        != OWNER_CORROBORATION_REGISTRY_SHA256
    ):
        return None
    return _owner_close_evidence(
        owner,
        dseq,
        population[0][1],
        sources=OWNER_CORROBORATION_SOURCES_V2,
        reader=_lcd_get,
        now=datetime.now(timezone.utc),
        expected_population=tuple(population),
    )


def _coins_map(coins: list[dict[str, Any]]) -> dict[str, int]:
    """Sum a list of {denom, amount} into {denom: int_amount}. Amounts arrive as
    integer strings; some nodes append a decimal suffix (``"170623558.000…"``), so
    the integer part is parsed directly — never via float(), which would silently
    round large micro-unit balances."""
    out: dict[str, int] = {}
    for c in coins or []:
        denom = c.get("denom")
        raw = c.get("amount")
        if not denom or raw is None:
            continue
        try:
            amt = int(str(raw).split(".", 1)[0])  # drop any ".000…" suffix, parse as int
        except (TypeError, ValueError):
            continue
        out[denom] = out.get(denom, 0) + amt
    return out


def _deposit_grant_breakdown(
    data: dict[str, Any],
) -> list[tuple[dict[str, int], str | None]]:
    """One ``(coins, expiration)`` per DepositAuthorization grant in `data`.

    The chain payload lists every authz grant to the address. The deploy credit
    is the grant with the LATEST ``expiration`` — that is the granter currently
    funding the account. Earlier grants have been SUPERSEDED by a new depositor
    and remain on-chain until they lapse, but their ``spend_limit`` is dead: the
    depositor no longer funds them, so any remaining allowance is unreachable.

    Summing all grants double-counts (dead + fresh). Max-among-grants picks the
    dead one when its remaining allowance happens to be larger — which is the
    exact bug a real grant-supersession produces: a chain measured today has an
    old grant of 1000 ACT expiring 2027-01-01 and a fresh grant of 50 ACT
    expiring 2030-01-01, and max returns 1000 ACT while the live wallet has 50.

    `expiration` is None iff the chain payload did not include the field
    (malformed response, or a grant that genuinely never lapses — the chain
    never returns the latter, but the type allows it). The freshness
    discriminator requires the field, so a grant without it cannot contribute
    to "which is freshest" and is excluded — but that exclusion is a state, not
    a silent loss; see ``deploy_credit`` for the three-way contract handling.
    """
    out: list[tuple[dict[str, int], str | None]] = []
    for grant in data.get("grants", []) or []:
        auth = grant.get("authorization", {})
        if auth.get("@type") != _DEPOSIT_AUTH_TYPE:
            continue
        coins = _coins_map(auth.get("spend_limits") or [])
        out.append((coins, grant.get("expiration")))
    return out


def _parse_expiration(value: str) -> datetime | None:
    """Parse a Cosmos RFC3339 ``expiration`` to a tz-aware UTC datetime.

    REQUIRED for the freshness discriminator: the chain returns expiration as a
    string, and different endpoints emit DIFFERENT SURFACE FORMS of the SAME
    instant — ``"2030-01-01T00:00:00Z"`` vs ``"2030-01-01T00:00:00.000Z"`` vs
    ``"2030-01-01T00:00:00+00:00"``. A string-based ``max()`` over these is
    LEXICOGRAPHIC, not chronological: ``ord('.') == 46`` and ``ord('Z') == 90``,
    so ``"...00Z"`` sorts AFTER ``"...00.000Z"`` — the whole-second form is
    treated as LATER than the fractional form, even when the fractional form
    is 1ms LATER in time. Picking the wrong one is the same defect class as
    #168, one layer up: max(amount) became max(string), and both lie about
    freshness.

    Returns ``None`` on any parse failure. ``None`` is the "could not ask"
    state for this accessor — the caller (deploy_credit) routes it to the
    three-way contract exclusion list with ``warnings.warn``, never into the
    freshness discriminator. Returning ``None`` instead of raising here
    keeps the helper composable and the error message in one place.

    Accepts the surface forms measured in production:
      * ``2030-01-01T00:00:00Z``                  — whole second, UTC
      * ``2030-01-01T00:00:00.001Z``              — fractional, UTC
      * ``2030-01-01T00:00:00.123456Z``           — microseconds, UTC
      * ``2030-01-01T00:00:00+00:00``             — explicit offset
    """
    if not isinstance(value, str) or not value:
        return None
    s = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        dt = datetime.fromisoformat(s)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        # A naive datetime has no instant — comparing it against a tz-aware
        # one in `max()` would raise TypeError. Treat as un-parseable.
        return None
    return dt.astimezone(timezone.utc)


def deploy_credit(address: str) -> dict[str, int]:
    """Remaining Console deploy credit for ``address``, as {denom: micro_amount}.

    Reads every escrow ``DepositAuthorization`` granted TO this account, picks
    the grant with the LATEST ``expiration`` (the fresh depositor's grant),
    and returns ITS ``spend_limits``. Earlier grants are SUPERSEDED — they
    remain on-chain until they lapse, but their remaining allowance is dead.
    A larger amount from an earlier-expiring grant is not more money; it is a
    different, dead grant.

    ⛔ NOT max-across-endpoints, NOT sum-across-grants. The OLD rule was
    ``totals[denom] = max(totals.get(denom, 0), amt)``: "staleness can only
    lose a deposit, never invent one, so the highest reading is the freshest".
    FALSE when a grant has been REPLACED — the OLD (superseded) grant keeps a
    fixed ``spend_limit`` until it lapses, while the NEW grant starts at a
    smaller amount; max picks the OLD, dead grant. Measured today on
    ``akash1me``:

        api.akashnet.net        407.85 ACT   (expiration 2036-08-04)  ← fresh
        akash-api.polkachu.com  407.85 ACT   (expiration 2036-08-04)  ← fresh
        akash-rest.publicnode.com 246.19 ACT (expiration 2036-07-14)  ← superseded

    In a chain where the supersession is the OPPOSITE shape (the old grant
    happens to have a larger remaining allowance than the new one), max picks
    the dead grant and over-reports deploy credit by the OLD allowance —
    every gate that read deploy credit reads a phantom balance. #168.

    ⛔ AND the freshness discriminator compares PARSED DATETIMES, not raw
    RFC3339 strings. ``max("2030-01-01T00:00:00Z", "2030-01-01T00:00:00.001Z")``
    returns the WHOLE-SECOND form because ``ord('Z') == 90`` > ``ord('.') == 46`` —
    a lexicographic comparison, not chronological. The moment one endpoint
    emits fractional seconds and another does not, the string-max selects the
    SUPERSEDED grant. #168, second take.

    Reconciles across endpoints:
      * Flatten every grant from every endpoint into ``(coins, expiration, source)``.
      * Parse each ``expiration`` to a tz-aware datetime via
        ``_parse_expiration``. Un-parseable or missing expirations route to
        the three-way contract below.
      * Pick the grant with the LATEST ``expiration`` (datetime comparison) —
        the fresh depositor.
      * Ties on ``expiration`` (same datetime across endpoints) break by MAX
        ``uact`` — staleness-only, no supersession. Tied amounts across all
        denoms (uakt rides along at 0 in every grant and is harmless).

    Three-way contract on missing or un-parseable ``expiration``
    (akash-lease-core #18): the field is required to discriminate fresh from
    superseded, so a grant without it (or with a value that does not parse as
    RFC3339) is "could not ask" — must NOT silently win or silently lose:
      * If EVERY grant (across every endpoint) lacks a parseable
        ``expiration``: raise with the list of sources, so a caller gates
        destructively.
      * If SOME have a parseable expiration and some do not: use the ones
        that do (the freshness discriminator is sound) and emit a
        ``warnings.warn`` naming the excluded sources — they contributed 0
        to the answer, not silently, by being named.
    """
    import warnings

    errors: list[str] = []
    bases = rest_urls()

    def _one(base: str) -> tuple[str, list[tuple[dict[str, int], str | None]], str]:
        try:
            data = _lcd_get(f"/cosmos/authz/v1beta1/grants/grantee/{address}", base=base)
        except RuntimeError as e:  # one dead LCD must not sink the reading
            return base, [], str(e)
        return base, _deposit_grant_breakdown(data), ""

    # CONCURRENT, because the timeouts add up. Queried in sequence, three dead endpoints
    # at the 15s _lcd_get timeout block for ~45s — and this call sits in front of every
    # deploy, so a slow reading looks like a hung CI job. Fanning out costs one thread
    # each and bounds the wait at the slowest single endpoint.
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(bases))) as pool:
        per_endpoint: list[tuple[str, list[tuple[dict[str, int], str | None]]]] = []
        for base, breakdown, err in pool.map(_one, bases):
            if err:
                errors.append(f"{base}: {err}")
            else:
                per_endpoint.append((base, breakdown))
    if not per_endpoint:
        raise RuntimeError(
            "no LCD endpoint could be reached for deploy credit: " + "; ".join(errors)
        )
    # Flatten across endpoints, tagging each grant with its source.
    all_grants: list[tuple[dict[str, int], str | None, str]] = []
    for base, breakdown in per_endpoint:
        for coins, exp in breakdown:
            all_grants.append((coins, exp, base))
    if not all_grants:
        return {}  # every endpoint returned 200 but no DepositAuthorization grants
    # Three-way contract: a grant whose `expiration` is missing OR does not
    # parse as RFC3339 is "could not ask" for the freshness discriminator —
    # we cannot tell fresh from superseded, so it cannot contribute. Surface
    # the state, never silently lose. The un-parseable grants share the same
    # warning channel as the missing ones; both are excluded for the SAME
    # reason (the discriminator cannot use them), and treating them
    # uniformly is what keeps the three-way contract simple.
    grants_with_exp: list[tuple[dict[str, int], datetime, str]] = []
    grants_without_exp: list[tuple[dict[str, int], str]] = []
    for coins, exp, source in all_grants:
        parsed = _parse_expiration(exp) if exp else None
        if parsed is None:
            grants_without_exp.append((coins, source))
        else:
            grants_with_exp.append((coins, parsed, source))
    if not grants_with_exp:
        sources = sorted({s for _, s in grants_without_exp})
        raise RuntimeError(
            "every LCD returned DepositAuthorization grants WITHOUT a parseable "
            "`expiration` field; cannot reconcile by LATEST EXPIRATION (the "
            "discriminator that distinguishes a fresh grant from a superseded "
            "one). Sources: " + ", ".join(sources)
        )
    # LATEST EXPIRATION wins (datetime comparison, NOT string). Ties: pick
    # the coins map with the MAX uact (one endpoint indexed a deposit the
    # other hasn't yet — same expiry, higher uact = fresh reading). Other
    # denoms ride along at 0 and don't affect the tie-break.
    latest_exp = max(e for _, e, _ in grants_with_exp)
    fresh_readings = [(c, s) for c, e, s in grants_with_exp if e == latest_exp]
    chosen = max(fresh_readings, key=lambda cs: cs[0].get("uact", 0))[0]
    # VISIBILITY: the reconciliation above is correct whether the endpoints
    # agree or not — and that is the trap. Measured 2026-08-29 on
    # akash1n4uut3…: publicnode served a superseded 170.62-ACT grant
    # (expiration 2036-07-08) all day while akashnet + polkachu agreed on the
    # fresh 116.33-ACT vintage (2036-08-24). The rule silently picked the
    # right value, a 54-ACT phantom sat in the fleet's key ranking, and
    # nothing anywhere said "these LCDs disagree". So when the endpoints'
    # CHOSEN vintages differ — or a fan-out member was unreachable — SAY SO.
    # Per-endpoint choice = that endpoint's latest-expiration grant; in the
    # common case every endpoint reports BOTH grants and chooses identically,
    # so unanimous chains stay silent (see the no-noise test).
    per_endpoint_choice: list[tuple[str, int, datetime]] = []
    # ⛔ AN ENDPOINT WITH NO SELECTABLE GRANT IS A DISAGREEMENT, NOT AN ABSENCE. These
    # were dropped by `if endpoint_grants:` before the message was built, so an LCD that
    # ANSWERED and reported no usable deploy grant — while its peers reported one — was
    # silently missing from a warning whose whole job is to name who disagrees. That is
    # the strongest disagreement available and it was the one form it could not print.
    barren: list[str] = []
    for base, breakdown in per_endpoint:
        endpoint_grants: list[tuple[dict[str, int], datetime]] = []
        for coins, exp in breakdown:
            parsed = _parse_expiration(exp) if exp else None
            if parsed is not None:
                endpoint_grants.append((coins, parsed))
        if not endpoint_grants:
            barren.append(base)
        if endpoint_grants:
            # ⛔ TIE-BREAK ON uact, EXACTLY AS THE GLOBAL RECONCILIATION ABOVE DOES.
            # Keying on expiration alone made `max` return the FIRST maximal element, so
            # when an endpoint served two grants with the SAME expiration the PAYLOAD
            # ORDER picked the winner. Two endpoints holding the identical pair,
            # serialised in opposite order, then "chose" different uact and this reported
            # a DISAGREE about data that was byte-equal as a set. Two selections compared
            # against each other have to use one rule.
            coins, exp = max(endpoint_grants, key=lambda ce: (ce[1], ce[0].get("uact", 0)))
            per_endpoint_choice.append((base, coins.get("uact", 0), exp))
    # ⛔ THE PAIR, NOT THE AMOUNT. Comparing only `uact` misses endpoints that agree on
    # the figure while having chosen DIFFERENT grant vintages — same money, different
    # expiration, and the vintage is what decides whether the grant is live or superseded.
    # A silent reconciliation of exactly that kind hid a 54-ACT phantom. Caught on #223.
    # A barren endpoint only means something ALONGSIDE one that did select a grant; if
    # nothing anywhere has a grant there is no disagreement, just no data.
    if len({(u, e) for _, u, e in per_endpoint_choice}) > 1 or (barren and per_endpoint_choice):
        # ⛔ PRINT THE WHOLE INSTANT, AT THE COMPARISON'S OWN RESOLUTION. `%Y-%m-%d`
        # rendered endpoints differing by HOURS as the SAME STRING. Fixing that with
        # `%Y-%m-%dT%H:%M:%S%z` moved the defect rather than removing it: `_parse_expiration`
        # preserves MICROSECONDS and the comparison is over full datetimes, so
        # `…00.000Z` and `…00.001Z` still rendered identically —
        #     2036-08-24T22:00:00+0000  |  2036-08-24T22:00:00+0000
        # measured. `isoformat()` is the only rendering that cannot fall behind the
        # comparison, because it carries whatever precision the datetime holds:
        #     2036-08-24T22:00:00+00:00 | 2036-08-24T22:00:00.001000+00:00
        # A warning that fires correctly and offers two identical values as its evidence
        # reads as a bug in the warning. Any FIXED format string re-opens this the moment
        # the parser gains precision; the message must follow the comparison, not a
        # snapshot of it.
        detail = "; ".join(
            f"{base}={uact}uact@{exp.isoformat()}" for base, uact, exp in per_endpoint_choice
        )
        if barren:
            detail += "; " + "; ".join(f"{base}=NO SELECTABLE GRANT" for base in barren)
        warnings.warn(
            f"deploy_credit: LCDs DISAGREE on the deploy grant — {detail}. "
            f"Kept the latest-expiration vintage ({latest_exp:%Y-%m-%d}); an endpoint "
            "holding the LARGER figure on an OLDER expiration is serving a "
            "superseded grant, not more money.",
            stacklevel=2,
        )
    if errors:
        warnings.warn(
            f"deploy_credit: {len(errors)} endpoint(s) unreachable during the grant "
            f"read: {'; '.join(errors)}. Answer rests on the "
            f"{len(per_endpoint)} endpoint(s) that answered.",
            stacklevel=2,
        )
    # Surface (do not silently lose) grants whose freshness we could not
    # verify. ``warnings.warn`` is the documented channel — callers can
    # filter with ``warnings.simplefilter("error")`` if they want a hard gate.
    if grants_without_exp:
        excluded = sorted({s for _, s in grants_without_exp})
        warnings.warn(
            f"deploy_credit: {len(grants_without_exp)} grant(s) from {excluded} "
            "had no parseable `expiration` and were excluded from the freshness "
            "discriminator (not silently lost — named here). Re-run on a healthier "
            "LCD if this is unexpected.",
            stacklevel=2,
        )
    return chosen


def granted_uact(
    address: str, *, quorum: tuple[str, ...] | None = None, height: int | None = None
) -> int | None:
    """Canonical uact accessor for callers that need an explicit quorum contract.

    ``deploy_credit`` remains the backwards-compatible rich result. This narrow API
    returns only plural ``spend_limits[uact]`` and never converts an unreadable grant
    into zero. The optional arguments are retained as the integration seam for the
    pinned-height reader used by CI selectors.
    """
    bases = list(quorum or tuple(rest_urls()))
    if not bases:
        return None
    if height is None:
        try:
            tip = int(
                _lcd_get("/cosmos/base/tendermint/v1beta1/blocks/latest", base=bases[0])["block"][
                    "header"
                ]["height"]
            )
        except (RuntimeError, KeyError, TypeError, ValueError):
            return None
        height = tip - 3
    if height <= 0:
        return None
    readings: list[int] = []
    outcomes: list[tuple[str, int | None, str]] = []  # (base, uact | None, skip reason)
    for base in bases:
        try:
            value = _sum_deposit_grants(
                _lcd_get(
                    f"/cosmos/authz/v1beta1/grants/grantee/{address}", base=base, height=height
                )
            ).get("uact")
        except RuntimeError as e:
            outcomes.append((base, None, str(e)))
            continue
        if value is not None:
            readings.append(value)
            outcomes.append((base, value, ""))
        else:
            outcomes.append((base, None, "no parseable uact grant"))
    if not readings:
        return None
    counts = {value: readings.count(value) for value in set(readings)}
    agreeing = [value for value, count in counts.items() if count >= 2]
    if not agreeing:
        return None
    # FAIL-SAFE on an even split (CodeRabbit, #222): with a four-member quorum
    # reading 2-2, BOTH values satisfy `count >= 2` and max() would return the
    # LARGER — the optimistic direction this module exists to prevent. min()
    # under-reports; the TIED warning below tells the operator why.
    result = min(agreeing)
    # VISIBILITY, same contract as deploy_credit: a correct-but-silent quorum
    # hides the split. Name every member that was excluded (could not serve
    # the pinned height — the measured case is the DEFAULT LCD, which ignores
    # the x-cosmos-block-height pin and must be skipped every single call)
    # and every reading that dissented from the majority. The operator sees
    # WHO was not counted; the value still comes from the agreeing pair.
    import warnings

    excluded = [(b, r) for b, v, r in outcomes if v is None]
    # Classify against `result`, NOT membership in `agreeing`: on an even
    # split both values qualify and the losing pair would be labelled
    # "agreeing" while differing from the canonical answer (CodeRabbit, #222).
    dissent = [(b, v) for b, v, r in outcomes if v is not None and v != result]
    if excluded or dissent:
        parts: list[str] = []
        if excluded:
            listed = ", ".join(f"{b} ({r[:80]})" for b, r in excluded)
            parts.append(f"quorum excluded {len(excluded)} endpoint(s): {listed}")
        if dissent:
            tied = any(counts[v] == counts[result] for _, v in dissent)
            listed = ", ".join(f"{b}={v}uact" for b, v in dissent)
            parts.append(f"{'TIED equal-majority split; ' if tied else ''}dissent: {listed}")
        n_agree = counts[result]
        warnings.warn(
            f"granted_uact: {'; '.join(parts)} — canonical {result} uact from "
            f"{n_agree}/{len(bases)} agreeing endpoint(s) at height {height}.",
            stacklevel=2,
        )
    return result


def free_uact(granted_uact_value: int) -> int:
    """Free deploy credit in uact, derived from the DepositAuthorization spend_limit.

    ⭐ Fix for #169: ``spend_limits`` is ALREADY NET of locked escrow. The Cosmos
    authz module decrements ``spend_limits`` as the grantee uses escrow, so the
    value the chain returns is the *remaining* allowance, NOT the gross grant.
    Subtracting a separately-measured ``locked_uact`` double-subtracts and clamps
    to 0 — so a 90 ACT account with 346 ACT in escrow reads ``free_uact = 0``,
    firing the low-credit alarm permanently on a funded wallet.

    The OLD expression ``max(granted_uact - locked_uact, 0)`` is wrong. The
    correct expression is the spend_limit value itself (clamped to 0 defensively):

    - **Two independent payload-level disproofs (from the issue):**
      1. ``locked > granted`` is routine on real accounts
         (e.g. akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee: granted=90.23 ACT,
         locked=346.43 ACT). A gross grant could not allow more escrow to be
         locked than was ever granted. ``spend_limits`` must be net.
      2. ``spend_limits`` falls in exact 5 ACT steps as deployments are created
         (measured: ``25.670005 -> 15.670001`` = -10.000004 on 2 deposits,
         ``15.670001 -> 10.662414`` = -5.007587 on 1 deposit). A deposit's
         escrow cost is 5 ACT; only a *remaining allowance* decreases by that
         exact amount. A gross grant does not move when a deposit is taken.

    - **Where this is used:** ``cli.py:999`` (deploy-credit-check path) and
      ``cli.py:1097`` (wallet-balance path). Both sites previously computed
      ``free_uact = max(granted_uact - locked_uact, 0)`` — the bug. They now
      call this helper.

    ``locked_in_escrow_uact`` is still useful as a DISPLAY field (how much is
    parked in escrow right now) — keep emitting it in payloads. It is just
    not a subtrahend of free credit.
    """
    if granted_uact_value < 0:
        return 0
    return granted_uact_value


def _sum_deposit_grants(data: dict[str, Any]) -> dict[str, int]:
    """Sum uact spend_limits across DepositAuthorization grants in one LCD payload."""
    totals: dict[str, int] = {}
    for grant in data.get("grants", []) or []:
        auth = grant.get("authorization", {})
        if auth.get("@type") != _DEPOSIT_AUTH_TYPE:
            continue
        # The chain carries a singular `spend_limit` uakt decoy alongside the
        # plural DepositAuthorization allowance. Never fall back to the singular
        # field: treating it as a list reports zero deploy credit for a funded
        # Console AUTHZ grantee.
        limits = auth.get("spend_limits")
        for denom, amt in _coins_map(limits or []).items():
            totals[denom] = totals.get(denom, 0) + amt
    return totals


def credit_grant_detail(address: str) -> dict[str, Any] | None:
    """The escrow DepositAuthorization granted to ``address`` (granter + expiration),
    or None if there is none. Diagnostic detail for the wallet report — which managed
    wallet funds this account, and when the authorization lapses."""
    data = _lcd_get(f"/cosmos/authz/v1beta1/grants/grantee/{address}")
    for grant in data.get("grants", []) or []:
        if grant.get("authorization", {}).get("@type") == _DEPOSIT_AUTH_TYPE:
            return {
                "granter": grant.get("granter"),
                "grantee": grant.get("grantee"),
                "expiration": grant.get("expiration"),
            }
    return None


def bank_balances(address: str) -> dict[str, int]:
    """Liquid on-chain balance for ``address`` as {denom: micro_amount}. Usually empty
    for a Console-managed account (funds live as the credit grant, not liquid AKT)."""
    data = _lcd_get(f"/cosmos/bank/v1beta1/balances/{address}")
    return _coins_map(data.get("balances", []))


def format_amount(denom: str, micro: int) -> str:
    """Render a micro-unit amount as e.g. '170.62 ACT'. Unknown denoms pass through
    with their raw denom so nothing is silently mislabeled."""
    meta = _DENOM_META.get(denom)
    if not meta:
        return f"{micro} {denom}"
    value = micro / (10 ** meta["decimals"])
    return f"{value:,.2f} {meta['label']}"


def usd_estimate(denom: str, micro: int) -> float | None:
    """USD estimate for a USD-pegged denom (uact ≈ $1/ACT), else None. Never guesses a
    price for AKT — that floats — so callers only show '$' when it's actually pegged."""
    meta = _DENOM_META.get(denom)
    if not meta or not meta.get("usd_pegged"):
        return None
    return round(micro / (10 ** meta["decimals"]), 2)


def describe_coins(coins: dict[str, int]) -> list[dict[str, Any]]:
    """Turn {denom: micro} into display rows for the CLI/JSON, dropping zero amounts
    (a DepositAuthorization carries a 0-uakt entry beside the real uact limit). Sorted
    largest-first so the meaningful balance leads."""
    rows = [
        {
            "denom": denom,
            "micro": micro,
            "display": format_amount(denom, micro),
            "usd_estimate": usd_estimate(denom, micro),
        }
        for denom, micro in coins.items()
        if micro > 0
    ]
    rows.sort(key=lambda r: r["micro"], reverse=True)
    return rows


def corroborate_listing(
    listing_is_empty: bool, chain_active: int | None, address: str = ""
) -> list[str]:
    """Why an empty Console listing must not be reported as a clean fleet.

    Returns the degradation reasons; empty list means the result stands on its own.

    ⛔ THE THREE EMPTY CASES ARE NOT ONE CASE. An empty listing can mean the fleet is
    clean, that the listing is incomplete, or that nobody could check — and all three
    print `closeable_count: 0`. Only the first is an all-clear.

      listing non-empty            -> []                      (nothing to corroborate)
      empty + chain says N>0       -> [mismatch]              (the listing is lying)
      empty + chain says 0         -> []                      (corroborated clean)
      empty + chain unreadable     -> [unconfirmed]           (an unasked question)

    ⚠ `chain_active == 0` and `chain_active is None` MUST stay distinguishable here.
    Collapsing "could not ask" into "zero" would confirm an empty listing with an empty
    answer — which is the exact defect this function exists to prevent (#208).
    """
    if not listing_is_empty:
        return []
    if chain_active is None:
        return [
            "Console listing returned 0 deployments and the chain could not be "
            "read to corroborate it. UNCONFIRMED, not clean."
        ]
    if chain_active > 0:
        return [
            f"Console listing returned 0 deployments for {address}, but the chain "
            f"reports {chain_active} ACTIVE. The listing is incomplete, so "
            f"'closeable_count: 0' is NOT an all-clear — it is an unasked question."
        ]
    return []


def latest_height(timeout: int = 15) -> int | None:
    """The chain's current block height, or None when it cannot be read.

    ⛔ None, never 0. Height is the denominator of every age computation here; a 0 would
    make every deployment look infinitely old, which is the direction that closes live
    escrow. An unreadable height must make ages UNKNOWN, not ancient.
    """
    try:
        data = _lcd_get("/cosmos/base/tendermint/v1beta1/blocks/latest", timeout=timeout)
    except RuntimeError:
        return None
    try:
        return int(data["block"]["header"]["height"])
    except (KeyError, TypeError, ValueError):
        return None
