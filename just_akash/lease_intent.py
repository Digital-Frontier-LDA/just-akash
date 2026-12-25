"""Record WHY a just-akash lease exists in Flynn's lease intent ledger (Flynn openmix-h2l7).

Flynn's /leases page and its `flynn_lease_intent{dseq}` gauge show, for every active lease on
our Console wallets, whether something declared why it exists: who opened it, for what, how
long it may run and how much it may spend. just-akash's persistent canaries were the leases
with no such declaration (prod 2026-10-17: 1789100636167, 1789100716448, 1789100804519, all
console-2). This module is the just-akash writer:

  create   POST /api/v1/lease-intents         before a canary is deployed (prints the id)
  bind     POST /api/v1/lease-intents/{id}/bind   once the deploy printed its dseq
  abandon  POST /api/v1/lease-intents/{id}/close  the deploy did not happen (-> abandoned)
  close    POST /api/v1/lease-intents/by-dseq/{dseq}/close   the deployment was closed
  renew    POST /api/v1/lease-intents/{id}/renew   every canary run raises the bound
                                              intent's limits in place, only when it is due
                                              (missing, exceeded, or within its margin);
                                              at or near the per-lease cap (within the
                                              margin of it) it reports the canary as due
                                              for replacement instead, so the notice
                                              comes before the intent runs out
  backfill   register + bind leases that already run (the three canaries above)

CREDENTIAL. Keycloak machine client `just-akash-lease-intent` (Akash-Console #1147), realm
console-staging, client_credentials, scope flynn-lease-intent. The secret is
JUST_AKASH_LEASE_INTENT_CLIENT_SECRET, delivered to CI by .github/actions/sops-env from
secrets/ci.sops.env. It and the access token travel only in request BODIES and headers: never
argv, never a file, never a log line.

NO SECRET = INERT AND SILENT. Until the secret exists every command does nothing and exits 0,
so wiring this into a workflow changes nothing before the credential lands. The one exception
is a command whose whole job is the measurement: `renew` in enforce mode (the switch on) with
no secret refuses visibly and exits 1, because a green step that measured nothing is the
defect this module exists to remove.

MODE (JUST_AKASH_INTENT_MODE): `warn` (default) logs a failure and exits 0, so the canary is
never blocked by the ledger; `enforce` exits 1 on failure; `off` does nothing. For `renew`
and `bind` the exit code comes from the target's OUTCOME (the closed list below), in every
mode that measures: a refused bind is never read as bound, and an unmeasured renew is never
read as a pass, warn or enforce.

BOTH LIMITS RUN FROM THE LEASE'S CREATION ON CHAIN, not from the intent's: Flynn flags
INTENT_EXCEEDED when `age_h > max_hours` or `act_per_day * age_h / 24 > max_spend_act`, with
age measured from the lease's created height. For a NEW lease that is the same thing. A
BACKFILL must therefore pass the lease's age plus the horizon, never a bare horizon: four
720 h intents on 760-870 h old Flynn leases were red the moment they were bound (pvr6.6,
Flynn #1504/#1506). `backfill` computes max_hours from chain heights for that reason.

THE BOUND INTENT ID IS DURABLE CANARY STATE. `renew` raises an intent in place and needs
its id, but the ledger has no read-by-dseq, so the id lives next to its dseq in the canary
targets file (provider -> {dseq, intent_id, intent_max_hours}), which the canary workflow
carries between runs (canary-targets.json). The deploy step records it only on a proven
bind (a 200, or a 409 that says the intent is already bound to the same dseq); a refused
or failed bind abandons the intent and records nothing. renew updates the hours after each
raise. A lease without a recorded id is stopped for, never
guessed at: no close, no create, one clear line naming the dseq.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

CLIENT_ID = "just-akash-lease-intent"
SCOPE = "flynn-lease-intent"
REPO = "Digital-Frontier-LDA/just-akash"
DEFAULT_TOKEN_URL = (
    "https://auth.console.digitalfrontier.so/realms/console-staging/protocol/openid-connect/token"  # noqa: S105 - a URL, not a password
)
DEFAULT_FLYNN_URL = "https://api.flynn.digitalfrontier.so"
DEFAULT_CHAIN_URL = "https://api.akashnet.net"
SECRET_ENV = "JUST_AKASH_LEASE_INTENT_CLIENT_SECRET"  # noqa: S105  # pragma: allowlist secret - a NAME
MODE_ENV = "JUST_AKASH_INTENT_MODE"
TIMEOUT_S = 15
UA = "just-akash-lease-intent/1.0"

# Owner ADDRESS -> the wallet label Flynn accepts (Flynn app/settings lease_owner_wallets).
# Public addresses of our three Console wallets; a deploy from any other account is never
# recorded under a guessed label.
WALLET_LABELS = {
    "akash1cklqag0e0v794msgqkr6uwf7sr6zyy42gm78f0": "console-1",  # pragma: allowlist secret
    "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee": "console-2",  # pragma: allowlist secret
    "akash14n4rkmz64rn0tey0r5g07l8q5x0fh2h4hu44kt": "console-3",  # pragma: allowlist secret
}

#: Seconds per block, the figure Flynn's lease report uses (app/background/leases.py).
BLOCK_TIME_S = 5.883
BLOCKS_PER_DAY = 86400.0 / BLOCK_TIME_S
#: Default horizon a persistent canary declares beyond its current age.
DEFAULT_HORIZON_H = 720.0
#: Flynn's ceiling on max_hours (app/api/v1/lease_intents.py MAX_HOURS).
FLYNN_MAX_HOURS = 2160.0
#: Spend cap headroom over price x hours, so a price move within the auction does not trip it.
SPEND_HEADROOM = 1.25

# ── One outcome per target, from a closed list (round 4 design) ──────────────────────────────
#
# Each target (a live canary in renew, the single bind) starts as NOT_MEASURED and ends
# in exactly one of these. GREEN_OUTCOMES are the only ones a step may end green on;
# everything else -- including a target that never left NOT_MEASURED -- is not a pass.
# The exit code and the report are both computed from the list of outcomes by
# summarize(), so they cannot disagree: a red is never quiet, and a green never hides
# an unmeasured target. A 409 is a pass only when it says so for THIS target: renew's
# answer must be 'must extend' AND name the intent, bind's must say 'already bound'
# AND name the dseq and this intent; any other 409 is ERROR.
NOT_MEASURED = "NOT_MEASURED"  # never measured; not green
OFF = "OFF"  # the switch is off: no call at all; green
BOUND = "BOUND"  # bind proven (HTTP 200); the id is recorded; green
ALREADY_BOUND_SAME = "ALREADY_BOUND_SAME"  # ledger: already bound to this dseq; green
RENEWED = "RENEWED"  # limits raised in place; the hours are recorded; green
NOTHING_TO_EXTEND = "NOTHING_TO_EXTEND"  # 409 'must extend' naming this intent; green
NO_INTENT_ID = "NO_INTENT_ID"  # no id recorded: stopped for, reported; not green
DUE_FOR_REPLACEMENT = "DUE_FOR_REPLACEMENT"  # at/near the cap: reported; not green
ERROR = "ERROR"  # refusal, ledger error, unrecognized 409; not green

GREEN_OUTCOMES = frozenset({OFF, BOUND, ALREADY_BOUND_SAME, RENEWED, NOTHING_TO_EXTEND})

_DSEQ = re.compile(r"^[1-9][0-9]{0,19}$")
_ID = re.compile(r"^[A-Za-z0-9-]{1,64}$")


class IntentError(RuntimeError):
    """A ledger call failed. The message never contains the secret or the token."""


def _log(msg: str) -> None:
    print(f"[intent] {msg}", file=sys.stderr)


def _https(url: str) -> str:
    """Refuse anything but https before a request is built: an env override of a URL must not
    turn into a file:// read or a cleartext POST of the client secret."""
    if not url.startswith("https://"):
        raise IntentError("refusing a non-https URL")
    return url


# The transport is injectable so tests never touch the network.
Transport = Callable[[urllib.request.Request], tuple[int, bytes]]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A credential-bearing request never follows a redirect. urllib's default handler would
    re-send the request (with its Authorization header) to a target `_https()` never saw, and a
    redirected GET answering 200 would read as a bind or close that never happened."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None  # urllib then raises HTTPError(3xx), returned below as a refusal


_OPENER = urllib.request.build_opener(_NoRedirect)


# How much of an error body to carry back. The 409 answers are told apart from the one
# that is a pass by their WORDS, and the words are in the body. It is never logged.
ERROR_BODY_LIMIT = 4096


def _urlopen(req: urllib.request.Request) -> tuple[int, bytes]:
    try:
        with _OPENER.open(req, timeout=TIMEOUT_S) as r:  # noqa: S310 - https-only, guarded by _https
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read(ERROR_BODY_LIMIT)
        except OSError:
            body = b""
        return e.code, body
    except Exception as e:  # network failure: say what kind, never the payload
        raise IntentError(f"request failed ({type(e).__name__})") from None


class Ledger:
    def __init__(
        self,
        secret: str,
        *,
        transport: Transport = _urlopen,
        token_url: str | None = None,
        flynn_url: str | None = None,
    ) -> None:
        self._secret = secret
        self._transport = transport
        self._token_url = _https(
            token_url or os.environ.get("JUST_AKASH_INTENT_TOKEN_URL") or DEFAULT_TOKEN_URL
        )
        self._flynn = _https(
            (
                flynn_url or os.environ.get("JUST_AKASH_INTENT_FLYNN_URL") or DEFAULT_FLYNN_URL
            ).rstrip("/")
        )
        self._token: str | None = None

    def _get_token(self) -> str:
        if self._token:
            return self._token
        body = urllib.parse.urlencode(
            {
                "grant_type": "client_credentials",
                "client_id": CLIENT_ID,
                "scope": SCOPE,
                "client_secret": self._secret,
            }
        ).encode()
        req = urllib.request.Request(  # noqa: S310 - scheme checked by _https()
            self._token_url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": UA},
        )
        status, raw = self._transport(req)
        if status != 200:
            raise IntentError(f"token request refused (HTTP {status})")
        try:
            tok = json.loads(raw or b"{}").get("access_token") or ""
        except ValueError:
            tok = ""
        if not tok:
            raise IntentError("token response carried no access_token")
        self._token = tok
        return tok

    def _post(self, path: str, doc: dict) -> tuple[int, dict]:
        req = urllib.request.Request(  # noqa: S310 - scheme checked by _https()
            _https(self._flynn + path),
            data=json.dumps(doc).encode(),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "User-Agent": UA,
                "Authorization": f"Bearer {self._get_token()}",
            },
        )
        status, raw = self._transport(req)
        try:
            out = json.loads(raw) if raw else {}
        except ValueError:
            out = {}
        return status, out if isinstance(out, dict) else {}

    def create(self, doc: dict) -> str:
        status, out = self._post("/api/v1/lease-intents", doc)
        iid = str(out.get("id") or "")
        if status != 201 or not _ID.fullmatch(iid):
            raise IntentError(f"register refused (HTTP {status})")
        return iid

    def bind(self, iid: str, dseq: str) -> str:
        """Attach the deployed dseq. BOUND on 200; ALREADY_BOUND_SAME on the 409 that
        says the dseq is already bound AND names this intent; a refusal on anything
        else, which the caller abandons and never records as bound (round 4: a refused
        bind must not leave an id behind that reads as a bound one; round 5: a dseq
        already bound to ANOTHER intent -- or an answer that names no intent at all --
        is a refusal, not an already-bound pass)."""
        if not _ID.fullmatch(iid) or not _DSEQ.fullmatch(dseq):
            raise IntentError("bind needs an intent id and a canonical dseq")
        status, out = self._post(f"/api/v1/lease-intents/{iid}/bind", {"dseq": dseq})
        if status == 200:
            return BOUND
        if status == 409:
            body = json.dumps(out)
            # Both values matched as whole values: a dseq inside a longer number, or
            # an id inside a longer one, must not read as a pass for this target.
            if (
                "already bound" in body.lower()
                and re.search(rf"(?<!\d){re.escape(dseq)}(?!\d)", body)
                and re.search(rf"(?<![A-Za-z0-9-]){re.escape(iid)}(?![A-Za-z0-9-])", body)
            ):
                return ALREADY_BOUND_SAME
        raise IntentError(f"bind {dseq} refused (HTTP {status})")

    def renew(self, iid: str, max_hours: float, max_spend_act: float) -> bool:
        """Raise a bound intent's limits in place (the ledger's /{id}/renew): measured
        from the lease's creation, must go UP, stops at the per-lease cap. True when
        raised. False only for the 409 that says the limits must extend AND names this
        intent id as a WHOLE VALUE (the same rule bind uses: an id inside a longer
        token is not this intent): the ask is not above what is already allowed, and
        that is not an error. Any other 409 -- a closed, abandoned or unbound intent
        -- is an error, not a pass (round 4; the whole-value match is round 7)."""
        if not _ID.fullmatch(iid):
            raise IntentError("renew needs an intent id")
        status, out = self._post(
            f"/api/v1/lease-intents/{iid}/renew",
            {"max_hours": float(max_hours), "max_spend_act": float(max_spend_act)},
        )
        if status == 200:
            return True
        if status == 409:
            body = json.dumps(out)
            if "must extend" in body.lower() and re.search(
                rf"(?<![A-Za-z0-9-]){re.escape(iid)}(?![A-Za-z0-9-])", body
            ):
                return False
            raise IntentError(
                f"renew {iid} conflict (HTTP 409): the ledger's answer is not "
                f"'must extend' for this intent"
            )
        raise IntentError(f"renew {iid} refused (HTTP {status})")

    def abandon(self, iid: str, reason: str) -> None:
        if not _ID.fullmatch(iid):
            raise IntentError("abandon needs an intent id")
        status, _ = self._post(
            f"/api/v1/lease-intents/{iid}/close", {"reason": (reason or "not deployed")[:500]}
        )
        if status != 200:
            raise IntentError(f"abandon refused (HTTP {status})")

    def close(self, dseq: str, reason: str) -> bool:
        """True when an intent was closed; False when none is bound to dseq (404 is normal)."""
        if not _DSEQ.fullmatch(dseq):
            raise IntentError("close needs a canonical dseq")
        status, _ = self._post(
            f"/api/v1/lease-intents/by-dseq/{dseq}/close", {"reason": (reason or "closed")[:500]}
        )
        if status == 404:
            return False
        if status != 200:
            raise IntentError(f"close {dseq} refused (HTTP {status})")
        return True


def intent_doc(
    *,
    reason: str,
    wallet: str,
    max_hours: float,
    group_name: str | None = None,
    max_spend_act: float | None = None,
    workflow: str | None = None,
    run_url: str | None = None,
    actor: str | None = None,
    bead: str | None = None,
) -> dict:
    """The register body. Only contract keys; Flynn refuses unknown ones."""
    if wallet not in WALLET_LABELS.values():
        raise IntentError("wallet is not one of our Console wallets")
    if not 0 < max_hours <= FLYNN_MAX_HOURS:
        raise IntentError(f"max_hours must be in (0, {FLYNN_MAX_HOURS:g}]")
    doc: dict = {
        "repo": REPO,
        "reason": reason[:1000],
        "charter": "CAPACITY",
        "wallet": wallet,
        "max_hours": float(max_hours),
    }
    for key, val, limit in (
        ("workflow", workflow, 200),
        ("run_url", run_url, 300),
        ("actor", actor, 64),
        ("bead", bead, 64),
        ("group_name", group_name, 128),
    ):
        if val:
            doc[key] = val[:limit]
    if max_spend_act is not None:
        if max_spend_act <= 0:
            raise IntentError("max_spend_act must be positive")
        doc["max_spend_act"] = float(max_spend_act)
    return doc


def ci_context() -> dict:
    """workflow / run_url / actor from the GitHub Actions environment, when present."""
    env = os.environ
    out = {
        "workflow": env.get("GITHUB_WORKFLOW") or None,
        "actor": env.get("GITHUB_ACTOR") or None,
    }
    if env.get("GITHUB_SERVER_URL") and env.get("GITHUB_REPOSITORY") and env.get("GITHUB_RUN_ID"):
        out["run_url"] = (
            f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}"
            f"/actions/runs/{env['GITHUB_RUN_ID']}"
        )
    return out


def act_per_day(price_uact_per_block: float) -> float:
    return price_uact_per_block * BLOCKS_PER_DAY / 1e6


def renew_limits(
    *,
    created_height: int,
    latest_height: int,
    price_uact_per_block: float,
    horizon_h: float = DEFAULT_HORIZON_H,
) -> dict:
    """Renewal plan for a lease that already runs.

    The same arithmetic as a backfill -- age plus horizon, rounded up, spend at the
    lease's rate over those hours with SPEND_HEADROOM -- clipped at FLYNN_MAX_HOURS,
    the wall the ledger measures from the lease's CREATION: a lease aged 1500 h is
    still declared up to 2160 h, never stopped early. The only answer besides a number
    is `needs_replacement`, and only for a lease whose age alone has reached the wall:
    nothing it is allowed to declare can keep up with it. Saying so is not a ledger
    failure: the lease still runs, and the replacement is a human decision
    (just-akash-v1x).
    """
    if latest_height < created_height:
        raise IntentError("latest height is below the lease's created height")
    age_h = (latest_height - created_height) * BLOCK_TIME_S / 3600.0
    if age_h >= FLYNN_MAX_HOURS:
        return {"status": "needs_replacement", "age_h": age_h}
    max_hours = min(math.ceil(age_h + horizon_h), FLYNN_MAX_HOURS)
    spend = act_per_day(price_uact_per_block) * max_hours / 24.0 * SPEND_HEADROOM
    return {
        "status": "renew",
        "age_h": age_h,
        "max_hours": float(max_hours),
        "max_spend_act": max(math.ceil(spend * 100) / 100.0, 0.01),
    }


def backfill_limits(
    *,
    created_height: int,
    latest_height: int,
    price_uact_per_block: float,
    horizon_h: float = DEFAULT_HORIZON_H,
) -> tuple[float, float]:
    """(max_hours, max_spend_act) for a lease that already runs: its chain age plus the
    horizon, and the spend that rate implies over those hours with SPEND_HEADROOM. Rounded
    UP, so the cap is never below what the lease has already used. REFUSES a lease whose
    age plus horizon would exceed Flynn's cap: that one needs replacing, not extending.
    (Unlike renew, which clips at the cap: a renewal keeps an already-running lease
    declared up to the wall; a backfill must not declare hours nobody asked for.)"""
    if latest_height < created_height:
        raise IntentError("latest height is below the lease's created height")
    age_h = (latest_height - created_height) * BLOCK_TIME_S / 3600.0
    max_hours = math.ceil(age_h + horizon_h)
    if max_hours > FLYNN_MAX_HOURS:
        raise IntentError(f"age {age_h:.0f} h + horizon exceeds Flynn's {FLYNN_MAX_HOURS:g} h cap")
    spend = act_per_day(price_uact_per_block) * max_hours / 24.0 * SPEND_HEADROOM
    return float(max_hours), max(math.ceil(spend * 100) / 100.0, 0.01)


# ── chain reads for backfill (public REST, no credential) ──────────────────────────────────


def _chain_get(path: str, transport: Transport, chain_url: str) -> dict:
    req = urllib.request.Request(  # noqa: S310 - scheme checked by _https()
        _https(chain_url.rstrip("/") + path),
        headers={"Accept": "application/json", "User-Agent": UA},
    )
    status, raw = transport(req)
    if status != 200:
        raise IntentError(f"chain read refused (HTTP {status})")
    try:
        return json.loads(raw)
    except ValueError:
        raise IntentError("chain read was not JSON") from None


def read_lease(
    owner: str, dseq: str, *, transport: Transport = _urlopen, chain_url: str = DEFAULT_CHAIN_URL
) -> dict:
    """{created_height, latest_height, price, group_name, state} for owner's lease dseq."""
    q = urllib.parse.urlencode({"filters.owner": owner, "filters.dseq": dseq})
    leases = (
        _chain_get(f"/akash/market/v1beta5/leases/list?{q}", transport, chain_url).get("leases")
        or []
    )
    active = [
        entry["lease"] for entry in leases if entry.get("lease", {}).get("state") == "active"
    ]
    if len(active) != 1:
        raise IntentError(f"{dseq}: expected one active lease, found {len(active)}")
    lease = active[0]
    q = urllib.parse.urlencode({"id.owner": owner, "id.dseq": dseq})
    dep = _chain_get(f"/akash/deployment/v1beta4/deployments/info?{q}", transport, chain_url)
    gseq = int(lease["id"].get("gseq", 1))
    names = [
        (g.get("group_spec") or {}).get("name") or ""
        for g in dep.get("groups") or []
        if int((g.get("id") or {}).get("gseq", -1)) == gseq
    ]
    latest = _chain_get("/cosmos/base/tendermint/v1beta1/blocks/latest", transport, chain_url)
    return {
        "created_height": int(lease["created_at"]),
        "latest_height": int(latest["block"]["header"]["height"]),
        "price": float((lease.get("price") or {}).get("amount") or 0.0),
        "group_name": names[0] if names else "",
        "state": lease.get("state"),
    }


def close_quietly(dseq: str, reason: str, *, transport: Transport = _urlopen) -> None:
    """Close the intent bound to `dseq`, if there is one. For callers whose own job is
    closing deployments (close_orphans): inert without the secret, never raises, and a
    failure is one log line, so the ledger can never stand in the way of a close."""
    if os.environ.get(MODE_ENV, "warn") == "off" or not os.environ.get(SECRET_ENV):
        return
    try:
        if Ledger(os.environ[SECRET_ENV], transport=transport).close(dseq, reason):
            _log(f"intent for {dseq} closed")
    except Exception as e:  # noqa: BLE001 - the close it follows already happened
        _log(f"WARN: could not close the intent for {dseq} ({type(e).__name__})")


def _abandon_quietly(ledger: Ledger, iid: str, reason: str) -> None:
    """Abandon a leftover intent. A failure here must not replace the error that made it
    leftover: name the id and the reason, log it, and let the original error stand."""
    try:
        ledger.abandon(iid, reason)
    except IntentError as e:
        _log(f"WARN: could not abandon intent {iid} ({reason}) ({type(e).__name__})")


# ── renew: raise the bound intent in place, only when it is due ────────────────────────────


def _read_targets(path: str) -> dict:
    """The canary targets: provider -> {uri, dseq, live, intent_id, intent_max_hours}.
    A missing or malformed file is a refusal, not an empty fleet: 'nothing to renew'
    read off an absent file is the absent-input-is-not-evidence error again."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except OSError as e:
        raise IntentError(f"cannot read the targets {path} ({type(e).__name__})") from None
    except ValueError:
        raise IntentError(f"the targets {path} is not JSON") from None
    if not isinstance(doc, dict):
        # Valid JSON that is not an object ([] or null) is a wrong shape, not an
        # empty fleet: 'nothing to renew' read off it would be a green on an
        # unmeasured result.
        raise IntentError(f"the targets {path} is not a JSON object")
    return doc


def _write_targets(path: str, doc: dict) -> None:
    """The same shape ensure.py writes (sorted keys, 2-space indent, trailing newline),
    so the file renew touched is the file the collector and the next run read. Atomic:
    a temp file in the same directory, then a rename over the original, so a failure
    can never leave a truncated or half-written file -- and a failure is a refusal, not
    a WARN: a renewal that cannot be saved must not end green (round 7)."""
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, path)
    except OSError as e:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise IntentError(
            f"could not save the raised hours to {path} ({type(e).__name__})"
        ) from None


def summarize(results: list[tuple[str, str, str]]) -> tuple[int, list[str]]:
    """(exit code, report lines) over a list of (label, outcome, detail).

    The ONE place the exit code and the report come from, both computed from the
    outcomes: the step is green only when every target ended in a green outcome, and
    every target is named in the report. A red is never quiet, and a green never hides
    an unmeasured target -- which includes the empty list: a green that names no
    target measured nothing, so it is red.
    """
    lines = [f"{label}: {outcome} - {detail}" for label, outcome, detail in results]
    if not lines:
        return 1, lines
    rc = 0 if all(outcome in GREEN_OUTCOMES for _, outcome, _ in results) else 1
    return rc, lines


def renew_one(
    *,
    ledger: Ledger,
    owner: str,
    dseq: str,
    intent_id: str,
    declared_hours: float,
    transport: Transport,
    group_prefix: str,
    horizon_h: float,
    margin_h: float,
) -> tuple[str, str, float | None]:
    """(outcome, detail, hours now declared or None) for one live canary with a
    recorded id. One outcome per target, from the closed list.

    In place: the ledger raises the BOUND intent's limits (measured from the lease's
    creation, going up, stopping at its per-lease cap). Nothing is closed, so a failure
    here can never leave the canary without an intent.
    """
    lease = read_lease(owner, dseq, transport=transport)
    if not lease["group_name"].startswith(group_prefix):
        raise IntentError(f"{dseq}: group {lease['group_name']!r} is not a {group_prefix} lease")
    plan = renew_limits(
        created_height=lease["created_height"],
        latest_height=lease["latest_height"],
        price_uact_per_block=lease["price"],
        horizon_h=horizon_h,
    )
    if plan["status"] == "needs_replacement":
        return (
            DUE_FOR_REPLACEMENT,
            f"needs replacement - age {plan['age_h']:.0f} h is at or past "
            f"the {FLYNN_MAX_HOURS:g} h cap; the bound intent is not renewed",
            None,
        )
    if declared_hours > 0 and (declared_hours - plan["age_h"]) > margin_h:
        return (
            ALREADY_BOUND_SAME,
            f"bound intent still has {declared_hours - plan['age_h']:.0f} h left "
            f"(margin {margin_h:g} h) - not renewed",
            None,
        )
    if declared_hours >= FLYNN_MAX_HOURS:
        # Declared to the cap with the margin used up: nothing it can be raised to
        # keeps it declared. The report comes now, at the margin, not when the
        # intent has already run out -- and no call is made, because the ledger
        # could only answer 409.
        return (
            DUE_FOR_REPLACEMENT,
            f"needs replacement - the bound intent is declared to the "
            f"{FLYNN_MAX_HOURS:g} h cap with {declared_hours - plan['age_h']:.0f} h left "
            f"(margin {margin_h:g} h); a renewal cannot extend it",
            None,
        )
    if ledger.renew(intent_id, plan["max_hours"], plan["max_spend_act"]):
        left = plan["max_hours"] - plan["age_h"]
        if plan["max_hours"] >= FLYNN_MAX_HOURS and left <= margin_h:
            # Raised to the cap, but the MEASURED age is already inside the margin:
            # the next renewal cannot extend it, so the report comes NOW with the
            # raise still recorded -- a RENEWED green would hide it until the next
            # run (round 7).
            return (
                DUE_FOR_REPLACEMENT,
                f"intent {intent_id} renewed to the {FLYNN_MAX_HOURS:g} h cap, but the "
                f"measured age {plan['age_h']:.0f} h leaves {left:.0f} h "
                f"(margin {margin_h:g} h) - needs replacement; a renewal cannot extend it",
                plan["max_hours"],
            )
        return (
            RENEWED,
            f"intent {intent_id} renewed ({plan['max_hours']:g} h, {plan['max_spend_act']:g} ACT)",
            plan["max_hours"],
        )
    # The ledger says the bound intent already allows at least the ask: the ask is
    # now the PROVEN value, so it is returned and recorded -- a stale recorded hours
    # must not keep hiding what the ledger actually allows (round 5). When the ask IS
    # the cap, the canary is due for replacement only once the MEASURED age has used
    # up the margin: at the cap the lease still has 2160 - age h declared, and that
    # remainder must be down to the margin. A lease aged 1500 h still has 660 h left
    # against the 72 h margin -- its must-extend 409 is a measured pass, not a
    # replacement (round 6).
    if plan["max_hours"] >= FLYNN_MAX_HOURS and (plan["max_hours"] - plan["age_h"]) <= margin_h:
        return (
            DUE_FOR_REPLACEMENT,
            f"needs replacement - the ledger confirms the bound intent is already "
            f"declared to the {FLYNN_MAX_HOURS:g} h cap (measured age "
            f"{plan['age_h']:.0f} h, {plan['max_hours'] - plan['age_h']:.0f} h left, "
            f"margin {margin_h:g} h); a renewal cannot extend it",
            plan["max_hours"],
        )
    return (
        NOTHING_TO_EXTEND,
        f"intent {intent_id} already allows at least {plan['max_hours']:g} h "
        f"(nothing to extend) - not renewed",
        plan["max_hours"],
    )


def _renew(
    *,
    ledger: Ledger,
    owner: str,
    targets_path: str,
    transport: Transport,
    horizon_h: float,
    margin_h: float,
    group_prefix: str,
) -> int:
    """just-akash-v1x: a bound intent is a finite max_hours measured from the lease's
    CREATION, so a canary that keeps running ages out of it on schedule. Each live
    canary's intent is raised in place, only when it is due: never recorded, already
    exceeded, or down to the margin. The ledger has no read-by-dseq, so a lease without
    a recorded intent id is stopped for (one line naming the dseq), never guessed at.
    Every target starts as NOT_MEASURED and ends in exactly one outcome from the
    closed list; an exception for one target is that target's ERROR and the others
    still run; an empty target list with the switch on is an ERROR, not a green
    (round 5). The exit code and the report both come from summarize(), so they
    cannot disagree.
    """
    doc = _read_targets(targets_path)
    # One slot per target, and every live target starts as NOT_MEASURED: no branch
    # may leave a target unmeasured, so a green can never hide one it forgot.
    slots: list[list[str]] = []
    dirty = False
    for provider in sorted(doc):
        entry = doc[provider]
        if not isinstance(entry, dict):
            slots.append(
                [provider, ERROR, f"the entry for {provider} is not an object - refusing it"]
            )
            continue
        live = entry.get("live")
        if not isinstance(live, bool):
            # A missing live key, or one that is not a boolean, is a refusal, not a
            # silent skip: the target is named, and a non-empty string like 'false'
            # must not read as live (round 7).
            slots.append(
                [
                    provider,
                    ERROR,
                    f"the live key for {provider} is missing or not a boolean - refusing it",
                ]
            )
            continue
        if not live:
            continue  # not a target
        dseq = str(entry.get("dseq") or "")
        slot = [dseq or provider, NOT_MEASURED, ""]
        slots.append(slot)
        if not _DSEQ.fullmatch(dseq):
            slot[1:] = [ERROR, f"dseq {dseq!r} in the targets is not digits - refusing it"]
            continue
        intent_id = str(entry.get("intent_id") or "")
        if not _ID.fullmatch(intent_id):
            slot[1:] = [
                NO_INTENT_ID,
                f"no intent id recorded for {provider} - nothing renewed; the "
                f"ledger has no read-by-dseq yet, so recover the id from the run that "
                f"bound it, or the canary keeps its current declaration",
            ]
            continue
        raw = entry.get("intent_max_hours") or 0
        try:
            declared = float(raw)
        except (TypeError, ValueError, OverflowError):
            slot[1:] = [
                ERROR,
                f"intent_max_hours {raw!r} for {provider} is not a number - refusing it",
            ]
            continue
        if not math.isfinite(declared) or declared < 0 or declared > FLYNN_MAX_HOURS:
            # A hand-typed value above the cap (or a non-finite one) must not read as
            # 'plenty of margin left' and end green (round 7).
            slot[1:] = [
                ERROR,
                f"intent_max_hours {declared!r} for {provider} is not a finite hour "
                f"count between 0 and {FLYNN_MAX_HOURS:g} - refusing it",
            ]
            continue
        try:
            outcome, detail, hours = renew_one(
                ledger=ledger,
                owner=owner,
                dseq=dseq,
                intent_id=intent_id,
                declared_hours=declared,
                transport=transport,
                group_prefix=group_prefix,
                horizon_h=horizon_h,
                margin_h=margin_h,
            )
        except IntentError as e:
            slot[1:] = [ERROR, str(e)]
            continue
        except Exception as e:  # noqa: BLE001
            # A bad value in the targets (a hand-typed intent_max_hours) or a chain
            # answer of an unexpected shape is THIS target's ERROR, never the run's:
            # the other targets still run, and the run ends red behind them (round 5).
            slot[1:] = [ERROR, f"{type(e).__name__}: {e}"]
            continue
        if hours is not None:
            entry["intent_max_hours"] = hours
            dirty = True
        slot[1:] = [outcome, detail]
    if not slots:
        slots.append(
            [
                "renew",
                ERROR,
                "no live canary in the targets - an empty target list with the switch "
                "on is not a pass: nothing was measured",
            ]
        )
    if dirty:
        try:
            _write_targets(targets_path, doc)
        except IntentError as e:
            # The raise happened but its record was not saved: red, and said so --
            # a green would re-measure the stale hours on the next run (round 7).
            slots.append(["renew", ERROR, str(e)])
    rc, lines = summarize([(slot[0], slot[1], slot[2]) for slot in slots])
    for line in lines:
        _log(line)
    return rc


# ── CLI ─────────────────────────────────────────────────────────────────────────────────────


def _ledger_or_none(transport: Transport) -> Ledger | None:
    mode = os.environ.get(MODE_ENV, "warn")
    if mode == "off":
        return None
    secret = os.environ.get(SECRET_ENV, "")
    if not secret:
        return None
    return Ledger(secret, transport=transport)


def _fail(msg: str) -> int:
    if os.environ.get(MODE_ENV, "warn") == "enforce":
        _log(f"REFUSED (enforce): {msg}")
        return 1
    _log(f"WARN (the canary goes on): {msg}")
    return 0


def main(argv: list[str] | None = None, *, transport: Transport = _urlopen) -> int:
    p = argparse.ArgumentParser(
        prog="python -m just_akash.lease_intent",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create", help="register an intent before a deploy; prints its id")
    c.add_argument("--owner", required=True, help="the deploying wallet's owner address")
    c.add_argument("--group-name", required=True)
    c.add_argument("--reason", required=True)
    c.add_argument("--max-hours", type=float, default=DEFAULT_HORIZON_H)
    c.add_argument("--max-spend-act", type=float)
    c.add_argument("--bead")
    b = sub.add_parser("bind", help="attach the deployed dseq")
    b.add_argument("--id", required=True)
    b.add_argument("--dseq", required=True)
    a = sub.add_parser("abandon", help="the deploy did not happen")
    a.add_argument("--id", required=True)
    a.add_argument("--reason", default="deploy did not happen")
    x = sub.add_parser("close", help="the deployment was closed")
    x.add_argument("--dseq", required=True)
    x.add_argument("--reason", default="deployment closed")
    r = sub.add_parser(
        "renew", help="raise the bound intent of each live canary in place, when it is due"
    )
    r.add_argument("--owner", required=True)
    r.add_argument(
        "--targets",
        required=True,
        help="the canary targets file (provider -> {dseq, live, intent_id, intent_max_hours})",
    )
    r.add_argument("--horizon-hours", type=float, default=DEFAULT_HORIZON_H)
    r.add_argument(
        "--margin-hours",
        type=float,
        default=72.0,
        help="renew only when the bound intent is down to this much (default 72 h)",
    )
    r.add_argument(
        "--group-prefix",
        default="just-akash-canary",
        help="refuse a lease whose group name does not start with this",
    )
    f = sub.add_parser("backfill", help="register + bind leases that already run")
    f.add_argument("--owner", required=True)
    f.add_argument("--dseq", required=True, nargs="+")
    f.add_argument("--reason", required=True)
    f.add_argument("--horizon-hours", type=float, default=DEFAULT_HORIZON_H)
    f.add_argument(
        "--group-prefix",
        default="just-akash-canary",
        help="refuse a lease whose group name does not start with this",
    )
    f.add_argument("--bead")
    args = p.parse_args(argv)

    try:
        ledger = _ledger_or_none(transport)
    except IntentError as e:  # e.g. a non-https URL override: refused before any request
        return _fail(str(e))
    if ledger is None:
        mode = os.environ.get(MODE_ENV, "warn")
        if args.cmd == "renew":
            if mode == "off":
                # The off switch: no call, no state read. One report line, same function.
                rc, lines = summarize(
                    [("renew", OFF, "the switch is off - no ledger call was made")]
                )
                for line in lines:
                    _log(line)
                return rc
            if mode == "enforce":
                # The switch is on and the secret is absent: a visible refusal before
                # the first call, never a green that measured nothing (round 4).
                rc, lines = summarize(
                    [
                        (
                            "renew",
                            ERROR,
                            "the switch is on but the client secret is absent - "
                            "nothing was measured or renewed",
                        )
                    ]
                )
                for line in lines:
                    _log(line)
                return rc
        return 1 if (args.cmd == "create" and mode == "enforce") else 0

    try:
        if args.cmd == "create":
            wallet = WALLET_LABELS.get(args.owner)
            if not wallet:
                return _fail("the deploying account is not one of our Console wallets")
            doc = intent_doc(
                reason=args.reason,
                wallet=wallet,
                max_hours=args.max_hours,
                group_name=args.group_name,
                max_spend_act=args.max_spend_act,
                bead=args.bead,
                **ci_context(),
            )
            iid = ledger.create(doc)
            _log(f"intent {iid} (CAPACITY, {args.max_hours:g} h) on {wallet}")
            print(iid)
        elif args.cmd == "bind":
            try:
                outcome = ledger.bind(args.id, args.dseq)
            except IntentError as e:
                # Never leave a requested intent behind for a lease it does not name:
                # close_quietly finds intents by dseq and could never reach it. Same
                # rule as backfill. A refused or failed bind is ERROR in every mode:
                # it must not be read as bound, and the id is not recorded (round 4).
                try:
                    ledger.abandon(args.id, f"bind to {args.dseq} failed")
                except IntentError as e2:
                    _log(f"WARN: could not abandon {args.id} after a failed bind ({e2})")
                rc, lines = summarize([(args.dseq, ERROR, str(e))])
                for line in lines:
                    _log(line)
                return rc
            if outcome == BOUND:
                detail = f"intent {args.id} bound to {args.dseq}"
            else:
                detail = f"intent {args.id} already bound to {args.dseq} - recorded as such"
            rc, lines = summarize([(args.dseq, outcome, detail)])
            for line in lines:
                _log(line)
            return rc
        elif args.cmd == "abandon":
            ledger.abandon(args.id, args.reason)
            _log(f"intent {args.id} abandoned")
        elif args.cmd == "close":
            if ledger.close(args.dseq, args.reason):
                _log(f"intent for {args.dseq} closed")
        elif args.cmd == "renew":
            if args.owner not in WALLET_LABELS:
                # The owner names the leases to read; without it nothing can be
                # measured. ERROR before the first call, in every mode (round 4).
                rc, lines = summarize(
                    [("renew", ERROR, "the owner is not one of our Console wallets")]
                )
                for line in lines:
                    _log(line)
                return rc
            try:
                return _renew(
                    ledger=ledger,
                    owner=args.owner,
                    targets_path=args.targets,
                    transport=transport,
                    horizon_h=args.horizon_hours,
                    margin_h=args.margin_hours,
                    group_prefix=args.group_prefix,
                )
            except IntentError as e:
                # A missing or wrong-shape targets file: ERROR before the first
                # ledger call, never an empty fleet (round 4).
                rc, lines = summarize([("targets.json", ERROR, str(e))])
                for line in lines:
                    _log(line)
                return rc
        elif args.cmd == "backfill":
            wallet = WALLET_LABELS.get(args.owner)
            if not wallet:
                return _fail("the owner is not one of our Console wallets")
            bad = [d for d in args.dseq if not _DSEQ.fullmatch(d)]
            if bad:
                return _fail(f"not a dseq: {bad}")
            rc = 0
            for dseq in args.dseq:
                try:
                    lease = read_lease(args.owner, dseq, transport=transport)
                    if not lease["group_name"].startswith(args.group_prefix):
                        raise IntentError(
                            f"{dseq}: group {lease['group_name']!r} is not a "
                            f"{args.group_prefix} lease"
                        )
                    hours, spend = backfill_limits(
                        created_height=lease["created_height"],
                        latest_height=lease["latest_height"],
                        price_uact_per_block=lease["price"],
                        horizon_h=args.horizon_hours,
                    )
                    doc = intent_doc(
                        reason=args.reason,
                        wallet=wallet,
                        max_hours=hours,
                        group_name=lease["group_name"],
                        max_spend_act=spend,
                        bead=args.bead,
                        **ci_context(),
                    )
                    iid = ledger.create(doc)
                    try:
                        ledger.bind(iid, dseq)
                    except IntentError:
                        # never leave a requested intent behind for a lease it does not name
                        _abandon_quietly(ledger, iid, f"backfill bind of {dseq} failed")
                        raise
                    _log(f"{dseq}: intent {iid} bound ({hours:g} h, {spend:g} ACT)")
                except IntentError as e:
                    rc = max(rc, _fail(f"{dseq}: {e}"))
            return rc
    except IntentError as e:
        return _fail(str(e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
