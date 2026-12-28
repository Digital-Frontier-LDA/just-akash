#!/usr/bin/env python3
"""Provider capability smoke test.

Deploys a tiny throwaway workload to each configured provider and exercises every
just-akash feature that depends on the provider, then destroys it and prints a
provider x feature pass/fail matrix (non-zero exit if any provider fails any
feature). Features covered:

  deploy    bid + lease creation
  status    lease status from the provider
  exec      run a command over the lease-shell WebSocket (tty=false)
  inject    write a file over lease-shell
  logs      stream container logs (bounded snapshot)
  events    stream kube events (bounded snapshot)
  ssh       exec over the SSH transport (provider port-forwarding)
  connect   interactive session over SSH
  ingress   the provider routes the exposed HTTP port to the container
  update    in-place manifest update (provider applies a new revision)

The point: catch a provider that accepts deployments and runs containers -- so it
looks healthy by every rental metric -- but has a broken shell/logs/exec/ingress
path. That is the v0.14.2-df.1 regression where lease-shell returned HTTP 500
while the provider bid and ran workloads fine; a normal rental never exercises
that path, so nothing else surfaces it.

With --volume-proof (opt-in, default off), each provider gets one lease running
the persistent-volume update check instead of the matrix: the probe also
serves from a small persistent volume (class beta3, 1Gi) at /data; a marker
file and a 200 MB file are written to the volume, and they must still be there
with the same sha256 after an in-place update with a changed marker, after an
update to a container that cannot start, and after a rollback back to the good
SDL. The run is bounded by a 2 h wall budget in the tool, and the close is
verified at the end (the deployment's closed state read back; anything else
fails).

Start the volume proof only through the volume-proof workflow
(.github/workflows/volume-proof.yml), never by hand: the workflow closes the
lease from its receipt and sweeps even when the run itself is interrupted.

Usage:
    uv run python -m just_akash.smoke_providers            # preferred tier (AKASH_PROVIDERS)
    uv run python -m just_akash.smoke_providers --all       # preferred + backup tiers
    uv run python -m just_akash.smoke_providers --provider akash1... [--provider ...]
    uv run python -m just_akash.smoke_providers --volume-proof --provider P --vp-result-file R
        # opt-in: the persistent-volume update check (default off, one lease per provider)

Costs a small amount of AKT: one minimal lease per provider, destroyed
immediately (and on Ctrl-C). An ephemeral SSH keypair is generated per run for
the SSH-transport checks.

Preflight guards (so a low balance or a full provider doesn't score a FALSE
failure): before deploying, a provider whose published capacity can't fit the
probe (or that reports offline) is skipped as NO-ROOM; a deploy that returns
HTTP 402 (insufficient Console credit — nothing is created on-chain) skips the
whole run as NO-CREDIT. Along with NO-BID, these are "couldn't test", never
"failed".

Run from the repository root: cleanup goes through robust_destroy(), which invokes
`just destroy`, so the Justfile and `just` must be available.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import provider_capacity
from ._confidential import error_text
from ._diagnostics import Code, emit
from ._e2e import (
    GREEN,
    RED,
    RESET,
    YELLOW,
    _best_effort_print,
    _run,
    defer_signal_release,
    guard_repeated_signals,
    install_signal_cleanup,
    resolve_tiers,
)
from ._e2e import (
    destroy_owned_deployment as robust_destroy,
)
from ._states import TERMINAL_DEPLOYMENT_STATES
from .api import AkashAPIError, AkashConsoleAPI, _extract_dseq
from .deployment_receipt import create_refusal_status, decode_receipt
from .paid_create import (
    OUTCOME_KEY as RECEIPT_OUTCOME_KEY,
)
from .paid_create import (
    PAID_CREATE_TIMEOUT_S,
    SETTLE_NONE_ACTIVE,
    SETTLE_NOT_SUBMITTED,
    SETTLED,
    delete_receipt,
    receipt_environment,
    receipt_identity,
    reconcile_receipt,
    verified_cleanup,
)
from .provenance import RUN_SEPARATOR, run_id_of

# The baseline HTTP marker the probe serves; the update check changes it and
# re-reads it through the ingress to prove a new revision went live.
INGRESS_BASELINE = "probe-baseline"

# Readiness caps (seconds). These are *ceilings*, not fixed waits — a healthy
# provider returns in well under a minute; the cap only bites on a slow or truly
# broken one. Generous on purpose: the failures we chase are readiness LAG
# (service available / ingress route propagation) crossing a short fixed timeout,
# which made a fine provider look broken. Env-tunable so the ceiling can later be
# set from observed p99 latency without a code change.
READY_CAP_S = float(os.environ.get("SMOKE_READY_CAP_S", "240"))
INGRESS_CAP_S = float(os.environ.get("SMOKE_INGRESS_CAP_S", "180"))

# The inject check reads its file back with a lease-shell exec, which can hit the
# cold-stdout race (rc=0 with EMPTY stdout: the exit-code frame arrives before the
# stdout frame) even though the write succeeded — so a healthy inject reads back as
# a FAIL. Retry ONLY that signature a few times; a nonzero rc or wrong content still
# fails on the first read (never mask a genuine inject regression). This is the
# retry-on-empty-stdout remedy the quorum approved for the same fleet-wide race.
_INJECT_READBACK_ATTEMPTS = int(os.environ.get("SMOKE_INJECT_READBACK_ATTEMPTS", "3"))
_INJECT_READBACK_BACKOFF_S = float(os.environ.get("SMOKE_INJECT_READBACK_BACKOFF_S", "2"))

# After a check's cap expires (verdict already FAIL) — readiness, initial-ingress,
# and update-cutover — keep probing for at most this long to classify the failure as
# SLOW (resource eventually appears → the cap was too tight) vs STUCK (never appears
# → a genuine provider defect).
# Diagnostic-only: this NEVER changes the PASS/FAIL verdict — it only records
# evidence so cap-widening is data-driven instead of blind. Paid only on an already-
# failing run, so it costs nothing on the happy path; hard-bounded so a truly-stuck
# provider cannot hang the run. (Quorum-designed; see CHANGELOG 1.18.0.)
POST_CAP_OBSERVE_S = float(os.environ.get("SMOKE_POST_CAP_OBSERVE_S", "90"))

# Probe resource needs, matching PROBE_SDL below. Used by the pre-deploy room
# check so we skip an offline/full provider (NO-ROOM) instead of wasting a deploy
# + bid-wait on it and then mis-reading the result. CPU is in milli-units (Akash
# stats report available cpu as milli-cpu: 1000 = 1 core).
_PROBE_CPU_MILLI = 1000  # 1 cpu
_PROBE_MEM_BYTES = 1 * 1024**3  # 1Gi
_PROBE_STORAGE_BYTES = 5 * 1024**3  # 5Gi

# A single richer probe drives every check: alpine that runs sshd on 22 (SSH
# transport + connect), serves the marker over HTTP on 80 (ingress + update), and
# idles. openssh + busybox-extras (for httpd) are installed at boot -- the stock
# busybox has no httpd applet. Nothing about this workload can explain a provider
# feature failing, so a failure is unambiguously the provider's.
_PROBE_SDL_TEMPLATE = """\
---
version: "2.0"
services:
  probe:
    image: alpine:3.20
    env:
      - SSH_PUBKEY_B64=PLACEHOLDER_SSH_PUBKEY_B64
      - SMOKE_MARKER=__SMOKE_MARKER__
      - BEACON_URL=__BEACON_URL__
    expose:
      - port: 22
        as: 22
        to:
          - global: true
      - port: 80
        as: 80
        to:
          - global: true
    args:
      - sh
      - -c
      - |
        set -e
        # HTTP first: it only needs busybox-extras, so the ingress backend starts
        # serving ASAP -- decoupled from the slower openssh install that used to
        # gate it and inflate ingress readiness latency + variance.
        apk add --no-cache busybox-extras >/dev/null 2>&1
        mkdir -p /www
        printf '%s' "$SMOKE_MARKER" > /www/index.html
        busybox-extras httpd -p 80 -h /www
        echo probe-http-up
        # Then SSH (a separate, later install; sshd readiness is checked on its own).
        apk add --no-cache openssh >/dev/null 2>&1
        mkdir -p /run/sshd /root/.ssh
        echo "$SSH_PUBKEY_B64" | base64 -d > /root/.ssh/authorized_keys
        chmod 700 /root/.ssh; chmod 600 /root/.ssh/authorized_keys
        ssh-keygen -A
        sed -i 's/#\\?PermitRootLogin.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config
        /usr/sbin/sshd
        echo probe-container-up
        # --- instrumentation: heartbeat + death-cause capture (issue #646) --------
        # Keep the container alive AND make a lease-down self-diagnosing. Each
        # heartbeat pins liveness + the memory/PSI pressure at that instant; the
        # signal trap names a GRACEFUL termination (the provider deleting the pod).
        # A hard kill (OOM / eviction / node loss) is un-trappable -- it just stops
        # the heartbeats, so the gap + the last pressure reading is the tell.
        # PSI (/proc/pressure) + cgroup throttling are the right in-container health
        # signals (CPU steal is hypervisor-level and ~0 on bare-metal k8s).
        # BEACON_URL (optional, unset by default): POST each heartbeat + the dying
        # line to a user-run collector so the evidence survives the lease teardown
        # (provider logs can go empty the moment the lease closes). Needs curl, which
        # busybox wget can't POST -- installed only when the beacon is enabled.
        if [ -n "$BEACON_URL" ]; then apk add --no-cache curl >/dev/null 2>&1 || true; fi
        beacon() {
          [ -z "$BEACON_URL" ] && return 0
          command -v curl >/dev/null 2>&1 || return 0
          curl -sf -m 3 -o /dev/null --data-urlencode "probe=$1" "$BEACON_URL" || true
        }
        die() {
          M="PROBE-DYING signal=$1 ts=$(date +%s)"
          echo "$M"; beacon "$M"; exit 0
        }
        set +e  # this monitor loop is deliberately failure-tolerant
        HB_START=$(date +%s)
        trap 'die TERM' TERM
        trap 'die INT' INT
        trap 'die QUIT' QUIT
        while true; do
          NOW=$(date +%s)
          MEM=$(cat /sys/fs/cgroup/memory.current 2>/dev/null || echo -1)
          MMAX=$(cat /sys/fs/cgroup/memory.max 2>/dev/null || echo -1)
          MPSI=$(grep '^some' /proc/pressure/memory 2>/dev/null | cut -d' ' -f2)
          CPSI=$(grep '^some' /proc/pressure/cpu 2>/dev/null | cut -d' ' -f2)
          THR=$(grep nr_throttled /sys/fs/cgroup/cpu.stat 2>/dev/null | cut -d' ' -f2)
          HB="PROBE-HB ts=$NOW up=$((NOW-HB_START)) mem=$MEM/$MMAX mpsi=$MPSI cpsi=$CPSI thr=$THR"
          echo "$HB"
          beacon "$HB"
          sleep 5 &
          wait "$!"
        done
profiles:
  compute:
    probe:
      resources:
        cpu: { units: 1 }
        memory: { size: 1Gi }
        storage: [{ size: 5Gi }]
  placement:
    just-akash-smoke:
      pricing:
        probe: { denom: uact, amount: __MAX_BID_UACT__ }
deployment:
  probe:
    just-akash-smoke:
      profile: probe
      count: 1
"""


def _beacon_url() -> str:
    # The death-cause beacon ships DARK: BEACON_URL reaches the container only when
    # the operator sets SMOKE_BEACON_URL in the smoke's environment (a collector on
    # their infra). Empty by default -> the in-probe `[ -z "$BEACON_URL" ]` guard
    # no-ops it, so nothing is POSTed and no curl is installed.
    # .strip() so a pasted trailing newline/space in the secret can't inject a broken
    # line or a spurious extra env entry into the SDL YAML.
    return os.environ.get("SMOKE_BEACON_URL", "").strip()


# The --volume-proof variant of the probe: the same service, plus one small
# PERSISTENT volume (class beta3, 1Gi) mounted at /data beside the existing
# ephemeral storage, plus a ticker (one epoch-seconds line per second, from
# boot, on the volume) so the gap between the old and the new container is
# measurable from the file after each update.
_VP_MAX_BID_UACT = 1000
BID_PRICE_REFUSAL = "Selected bid outside price ceiling"
_VP_STORAGE_EPHEMERAL = "        storage: [{ size: 5Gi }]"
_VP_STORAGE_VOLUME = (
    "        storage:\n"
    "          - size: 5Gi\n"
    "          - name: data\n"
    "            size: 1Gi\n"
    "            attributes:\n"
    "              persistent: true\n"
    "              class: beta3"
)
_VP_PARAMS_MOUNT = "    params:\n      storage:\n        data:\n          mount: /data\n"
_VP_TICKER = (
    "        # Ticker: one line per second on the volume, from the top of the boot\n"
    "        # script, before the slow installs (so a container that dies during\n"
    "        # the install still leaves ticks). Each line is the epoch seconds plus\n"
    "        # a random id written once at boot: the old container keeps ticking\n"
    "        # after an update is sent, so a cutover gap is measured from the old\n"
    "        # boot's last tick to the new boot's first, never from the send time.\n"
    "        BOOT_ID=$(od -An -N4 -tx4 /dev/urandom | tr -d ' \\n')\n"
    "        (\n"
    "          while true; do\n"
    '            echo "$(date +%s) $BOOT_ID" >> /data/ticks.log\n'
    "            sleep 1\n"
    "          done\n"
    "        ) &\n"
)
_VP_TICKER_TOP_ANCHOR = "        set -e\n        # HTTP first:"


def _probe_sdl(marker: str, *, volume_proof: bool = False) -> str:
    """The probe SDL serving ``marker``.

    The daily smoke is ``_probe_sdl(INGRESS_BASELINE)`` -- byte for byte the
    historical PROBE_SDL. With ``volume_proof`` the probe has a lower bid
    ceiling, a small persistent volume at /data and a ticker started at boot.
    The baseline and updated volume probes differ only in their marker.
    """
    ceiling = _VP_MAX_BID_UACT if volume_proof else 10000
    sdl = _PROBE_SDL_TEMPLATE.replace("__MAX_BID_UACT__", str(ceiling))
    sdl = sdl.replace("__SMOKE_MARKER__", marker)
    if volume_proof:
        sdl = (
            sdl.replace(_VP_STORAGE_EPHEMERAL, _VP_STORAGE_VOLUME, 1)
            .replace("\nprofiles:", "\n" + _VP_PARAMS_MOUNT + "profiles:", 1)
            .replace(_VP_TICKER_TOP_ANCHOR, _VP_TICKER + _VP_TICKER_TOP_ANCHOR, 1)
        )
    return sdl.replace("__BEACON_URL__", _beacon_url())


PROBE_SDL = _probe_sdl(INGRESS_BASELINE)

# Ordered feature columns for the report.
FEATURES = [
    "deploy",
    "status",
    "exec",
    "inject",
    "logs",
    "events",
    "ssh",
    "connect",
    "ingress",
    "update",
]

# Telemetry rows = every feature plus "ready" (time-to-serving — not a matrix
# column, but the leading latency signal for the readiness-lag we chase).
_TELEMETRY_FEATURES = [*FEATURES, "ready"]

# Outcomes that count as a provider FAILURE (trip the run + carry diagnostics).
# LEASE-DOWN is distinct from FAIL — the provider ACCEPTED the bid and the lease
# then terminated on-chain (state failed/closed), a fulfillment failure rather than
# a broken feature — but it is still a genuine reliability failure, unlike the
# pre-commitment NO-BID / NO-ROOM / NO-CREDIT skips. (Quorum-designed, unanimous.)
LEASE_DOWN = Code.LEASE_DOWN
_FAILING_OUTCOMES = ("FAIL", LEASE_DOWN)


def _quarantined_providers() -> set[str]:
    """Providers explicitly quarantined as genuinely-unreliable (env
    SMOKE_QUARANTINE_PROVIDERS, comma-separated). Their PROVIDER-RELIABILITY failures
    (LEASE-DOWN, or a proven ingress-routing stall) are still deployed, tested, shown
    and recorded — but do NOT gate CI. A TOOLING regression on them (a feature breaking
    on a HEALTHY lease) STILL gates. Lets a known-bad provider stay monitored without
    its infra flakiness reddening the run. (Quorum-designed, unanimous.)"""
    raw = os.environ.get("SMOKE_QUARANTINE_PROVIDERS", "")
    return {p.strip() for p in raw.split(",") if p.strip()}


def _service_ready(service_at_timeout: object) -> bool:
    """Parse a 'ready/total' snapshot string; True if >=1 replica was ready."""
    if not isinstance(service_at_timeout, str) or "/" not in service_at_timeout:
        return False
    try:
        return int(service_at_timeout.split("/", 1)[0]) >= 1
    except ValueError:
        return False


def _is_reliability_failure(feature: str, outcome: str, diag: dict | None) -> bool:
    """Does this failing cell reflect PROVIDER infra (demote for a quarantined provider)
    vs a just-akash TOOLING bug (always gate)?

    LEASE-DOWN always qualifies (the lease died on-chain). An update-cutover stall
    qualifies ONLY when the diagnostics prove the new pod was healthy but the ingress
    never routed, or the marker eventually served (merely slow) — NOT when the update
    command itself failed (``fail_mode``) or the update never reached the pod
    (``in_pod_marker == 'old'``, the genuine-bug signature that must stay gating).
    A real just-akash regression is deterministic across providers, so the multi-
    provider matrix still catches it. (Quorum-designed, 2 unanimous rounds.)"""
    if outcome == LEASE_DOWN:
        return True
    if outcome == "FAIL" and feature == "update" and isinstance(diag, dict):
        if diag.get("fail_mode") == "update_command":
            return False  # the update command itself failed = tooling bug → gate
        eventual = diag.get("eventual")
        if eventual == "arrived":
            return True  # the marker eventually served = provider was slow, not a bug
        if eventual == "never":
            in_pod = diag.get("in_pod_marker")
            if in_pod == "new":
                return True  # new pod HAS the env, ingress never routed = provider infra
            if in_pod == "unreachable" and _service_ready(diag.get("service_at_timeout")):
                return True  # exec flaky but service healthy = the unreliability we quarantined
    return False


def _mass_lease_down(rows: dict) -> bool:
    """True when EVERY provider that got a lease (deploy PASS) LEASE-DOWNed in this
    run AND at least 2 did. A LEASE-DOWN is normally independent per-provider infra,
    but a fleet-wide SIMULTANEOUS one is deterministic — the tell-tale of a just-akash
    manifest/deploy bug (a malformed SDL every provider accepts then fails) rather than
    coincident hiccups. The >=2 floor stops a single-provider run from degenerating to
    'gate on any LEASE-DOWN', which is the exact flakiness we're removing."""
    leased = [p for p, r in rows.items() if r.get("deploy") == "PASS"]
    if len(leased) < 2:
        return False
    return all(any(rows[p].get(f) == LEASE_DOWN for f in FEATURES) for p in leased)


def _gating_providers(rows: dict, records: list, quarantined: set) -> dict:
    """Providers whose failures GATE the run → ``{provider: [gating features]}``.

    LEASE-DOWN is a fleet-wide PROVIDER-INFRA outcome (the provider accepted the bid
    then the lease died on-chain) — never a just-akash tooling bug — so it is
    NON-GATING for every provider, and stays visible in the matrix + telemetry. The
    one exception is the mass-lease-down safety valve (see ``_mass_lease_down``): a
    simultaneous fleet-wide lease death is re-gated as a likely just-akash manifest
    bug. A TOOLING regression (a feature broken on a healthy lease) always gates; a
    quarantined provider's proven update-ingress stall is additionally demoted."""
    diag_by = {(r.get("provider"), r.get("feature")): r.get("diag") for r in records}
    out: dict = {}
    for provider, row in rows.items():
        gating = []
        for f in FEATURES:
            v = row.get(f)
            if v not in _FAILING_OUTCOMES:
                continue
            if v == LEASE_DOWN:
                continue  # provider infra, non-gating (mass check below re-gates a fleet-wide one)
            if provider in quarantined and _is_reliability_failure(
                f, v, diag_by.get((provider, f))
            ):
                continue  # a quarantined provider's proven update-ingress stall
            gating.append(f)
        if gating:
            out[provider] = gating
    # Safety valve: a simultaneous fleet-wide lease death is likely OUR manifest bug.
    # MERGE the LEASE-DOWN features into any existing gating list (don't setdefault —
    # a provider could already be gating on a tooling FAIL, and its LEASE-DOWN features
    # must still be added, not dropped), preserving feature order.
    if _mass_lease_down(rows):
        for p, r in rows.items():
            if r.get("deploy") != "PASS":
                continue
            existing = set(out.get(p, []))
            merged = [f for f in FEATURES if f in existing or r.get(f) == LEASE_DOWN]
            if merged:
                out[p] = merged
    return out


def _pkg_version() -> str:
    try:
        from importlib.metadata import version

        return version("just-akash")
    except Exception:  # noqa: BLE001 — telemetry must never break the run
        return "unknown"


def _provider_records(
    provider: str,
    dseq: str | None,
    results: dict,
    latencies: dict,
    diagnostics: dict | None = None,
    frame_shape: str | None = None,
    exit_code_shapes: set[str] | None = None,
) -> list[dict]:
    """One telemetry record per feature: outcome + how long it took (ms).

    latency_ms is None for a feature that was never reached (e.g. everything
    after a no-bid). Pass/fail is the lagging binary; latency is the leading
    signal that lets us later set percentile timeouts and spot regressions. A
    feature with a failing outcome (FAIL or LEASE-DOWN) also carries a ``diag``
    classification (slow-vs-stuck, or the lease-down terminal state), so a failure
    says WHY without turning green.
    """
    diagnostics = diagnostics or {}
    return [
        {
            "provider": provider,
            "feature": feat,
            "outcome": results.get(feat, "-"),
            "latency_ms": latencies.get(feat),
            "dseq": dseq,
            # frame_shape rides on the exec record for EVERY exec (pass or fail) so the
            # DROP-vs-drained-reorder rate is quantifiable over time (issue #3438).
            **({"frame_shape": frame_shape} if feat == "exec" and frame_shape else {}),
            # issue #85 survey: the null/missing-exit_code shapes the shim reported
            # anywhere in this probe. Recorded ONLY when the shim actually fired, so
            # the field's absence is the clean signal the 30-day streak counts — a
            # present-but-empty field would be indistinguishable from "not measured"
            # in the historical records written before this existed.
            **(
                {"exit_code_shapes": sorted(exit_code_shapes)}
                if feat == "exec" and exit_code_shapes
                else {}
            ),
            # diag is failure evidence — attach it only to a failing outcome (FAIL or
            # LEASE-DOWN), so a PASS/skip can never carry a stale/partial diag payload.
            **(
                {"diag": diagnostics[feat]}
                if results.get(feat) in _FAILING_OUTCOMES and diagnostics.get(feat)
                else {}
            ),
        }
        for feat in _TELEMETRY_FEATURES
    ]


def _write_telemetry(path: str, run_ts: str, version: str, records: list[dict]) -> None:
    """Append one JSON line per record. Best-effort: a telemetry failure must
    never fail the smoke run."""
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps({"ts": run_ts, "version": version, **rec}) + "\n")
        print(f"  telemetry: wrote {len(records)} record(s) to {path}")
    except OSError as e:
        print(f"  {YELLOW}telemetry write failed: {e}{RESET}")


_API: AkashConsoleAPI | None = None


def _api() -> AkashConsoleAPI:
    global _API
    if _API is None:
        _API = AkashConsoleAPI(os.environ["AKASH_API_KEY"])
    return _API


def _hdr(msg: str) -> None:
    print(f"\n{YELLOW}== {msg} =={RESET}", flush=True)


# ── orphaned-probe sweep ─────────────────────────────────────────────
#
# A run that is hard-killed (CI job timeout -> SIGKILL, runner crash) can die
# after creating a probe lease but before its finally / signal-handler cleanup
# destroys it. Nothing else reaps that probe, so it drains escrow for days until
# the chain closes it. So every run sweeps FIRST: it reaps any deployment whose
# only service is the probe service, before deploying fresh probes -- making the
# daily job self-healing. Identification is surgical (the probe SDL names its one
# service `probe`, which real workloads like runner/train never use) and
# fail-safe (a deployment we cannot positively identify is left alone). An age
# floor spares a probe that a *concurrent* run is still holding.

# The probe SDL's sole service name. A deployment whose service set is exactly
# {PROBE_SERVICE} is unambiguously a leaked smoke probe, never a user workload.
PROBE_SERVICE = "probe"
# The probe SDL's placement key (openmix-me5w). It carries PLACEMENT_PREFIX, so Flynn and the
# IB leak audit attribute the probe to just-akash: as plain `akash` it read as Flynn's own
# rnd_fleet and paged lease-leaks DOWN on every daily smoke. `just-akash deploy` run-stamps it,
# so on chain it is `just-akash-smoke.<run id>`.
PROBE_GROUP = "just-akash-smoke"
# Probes created before the rename are named `akash` on chain; the sweep still reaps them.
LEGACY_PROBE_GROUP = "akash"

# Don't reap a probe younger than this: a concurrent smoke run could still be
# using it (a run holds one probe for up to the whole matrix, ~tens of minutes).
# A genuine orphan is seen by the next daily run (~24h later), far past this.
MIN_ORPHAN_AGE_SECONDS = 3600  # 1 hour


def _delete_resolved_provider_smoke_receipts(dseq: str, owner: str) -> list[Path]:
    """Delete only durable provider-smoke receipts bound to a settled DSEQ.

    This intentionally decodes without a caller operation ID: the sweep has
    already verified closure and uses the receipt only as the deletion target,
    never as authority to close. Both response DSEQ and owner must match.
    """
    runner_temp = os.environ.get("RUNNER_TEMP")
    if not runner_temp:
        return []
    receipt_dir = Path(runner_temp) / "just-akash-deployment-receipts"
    deleted: list[Path] = []
    try:
        paths = list(receipt_dir.glob("provider-smoke-*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            receipt = decode_receipt(path.read_bytes())
            receipt_dseq = (
                str(receipt["dseq"]) if receipt["state"] == "create_response_received" else None
            )
        except Exception:  # noqa: BLE001 - unreadable receipts must remain for upload
            continue
        if receipt_dseq == str(dseq) and receipt["expected_owner"] == owner:
            try:
                delete_receipt(path)
            except OSError:
                continue
            else:
                deleted.append(path)
    return deleted


def _deployment_service_names(detail: dict) -> set[str]:
    """Service names an active deployment is running, from its lease status.

    Reads leases[].status.services.<name>; the provider populates this from the
    live manifest. Empty when the provider reported no services (down / still
    starting) -- callers must treat "empty" as "cannot classify", not "probe".
    """
    names: set[str] = set()
    for lease in detail.get("leases") or []:
        if not isinstance(lease, dict):
            continue
        # Guard every hop: a non-dict `status` (string/list from a malformed or
        # partial provider response) would make `.get` raise and abort the
        # best-effort sweep. Treat anything unexpected as "no services".
        status = lease.get("status")
        services = status.get("services") if isinstance(status, dict) else None
        if isinstance(services, dict):
            names.update(str(k) for k in services)
    return names


def _probe_age_seconds(dseq: str | None, now: float | None = None) -> float | None:
    """Age of a deployment in seconds, derived from its millisecond-epoch dseq.

    just-akash mints dseqs as ms-since-epoch timestamps, so the dseq itself is a
    reliable creation clock (the on-chain created_at is a block height, not a
    wall time). Returns None if the dseq is missing or is not a plausible recent
    ms timestamp (e.g. a legacy block-height dseq) so we never mis-age and reap
    wrongly.
    """
    try:
        created = int(dseq) / 1000.0  # type: ignore[arg-type]  # None -> TypeError, handled below
    except (TypeError, ValueError):
        return None
    now = time.time() if now is None else now
    # A real ms-epoch dseq lands in a sane window: after 2020 and not implausibly
    # far in the future (allow ~1 day of clock skew between us and the chain).
    # Anything outside it (tiny block height, garbage) -> unknown age.
    if created < 1_577_836_800 or created > now + 86_400:  # 2020-01-01 .. now+1d
        return None
    return now - created


def _is_orphan_probe(
    detail: dict, dseq: str, *, min_age_seconds: float, now: float | None = None
) -> bool:
    """True only if `detail` is unambiguously a reapable leaked probe.

    Requires BOTH: the service set is exactly {PROBE_SERVICE}, and the
    deployment is at least `min_age_seconds` old (so a concurrent run's live
    probe is spared). Anything we cannot positively identify is left alone.
    """
    if _deployment_service_names(detail) != {PROBE_SERVICE}:
        return False
    age = _probe_age_seconds(dseq, now)
    # Unknown age -> do not reap (fail safe). Known-but-young -> spare it.
    return age is not None and age >= min_age_seconds


def _probe_group_names(owner: str, dseq: str) -> list[str]:
    """The deployment's on-chain group names ([] = unknown, never "not ours")."""
    from . import chain

    return chain.deployment_group_names(owner, dseq)


def _probe_group(names: list[str]) -> str | None:
    """The exact on-chain group to close a leaked probe under, or None to leave it alone.

    The destroy refuses unless `--expected-group` equals the chain name exactly, and
    `just-akash deploy` run-stamps PROBE_GROUP, so the sweep must pass the name the chain
    holds: PROBE_GROUP, PROBE_GROUP.<run id>, or LEGACY_PROBE_GROUP (created before
    openmix-me5w). A single group is required; anything else is not a probe this sweep
    may close.
    """
    if len(names) != 1:
        return None
    name = names[0]
    if name in (PROBE_GROUP, LEGACY_PROBE_GROUP):
        return name
    head, sep, _ = name.rpartition(RUN_SEPARATOR)
    if sep and head == PROBE_GROUP and run_id_of(name):
        return name
    return None


def _is_not_found_error(exc: Exception) -> bool:
    """True only for a 404 (deployment already gone), not any other API error.

    The API client raises RuntimeError("API Error (404): ...") with the status
    code as a fixed prefix, so match that prefix -- a bare "(404)" substring
    could spuriously match a non-404 error whose body merely mentions "(404)"
    and wrongly treat an uninspected deployment as gone, hiding a leak.
    """
    return str(exc).startswith("API Error (404)")


def sweep_orphan_probes(
    *, dry_run: bool = False, min_age_seconds: float = MIN_ORPHAN_AGE_SECONDS
) -> list[str]:
    """Reap probe deployments leaked by a hard-killed earlier run.

    Returns the dseqs destroyed (or, in dry_run, the ones that would be).
    Best-effort: never raises -- a sweep failure must not block the smoke run.
    """
    now = time.time()
    try:
        api = _api()
        owner = api.account_address()
        deployments = api.list_deployments(active_only=True)
    except Exception as e:  # noqa: BLE001 -- sweep must never abort the run
        print(f"  {YELLOW}orphan sweep skipped: list_deployments failed: {e}{RESET}")
        return []
    found: list[str] = []  # orphans identified
    swept: list[str] = []  # orphans confirmed destroyed (or, in dry-run, matched)
    uninspected: list[str] = []  # listed but detail fetch genuinely failed
    for dep in deployments:
        dseq = _extract_dseq(dep)
        if not dseq:
            continue
        try:
            detail = api.get_deployment(dseq)
        except Exception as e:  # noqa: BLE001 -- must not abort the sweep
            # A 404 means the deployment is already gone -> not an active leak,
            # safe to skip. Any OTHER error means we could not inspect it, so the
            # sweep is INCOMPLETE and must say so rather than report an all-clear
            # (list said it exists; we just couldn't confirm what it is).
            if not _is_not_found_error(e):
                uninspected.append(dseq)
                print(f"  {YELLOW}orphan sweep: could not inspect {dseq}: {str(e)[:120]}{RESET}")
            continue
        if not _is_orphan_probe(detail, dseq, min_age_seconds=min_age_seconds, now=now):
            continue
        # openmix-me5w: close it under the group name the chain actually holds.
        try:
            names = _probe_group_names(owner, dseq)
            why = "no group readable on chain"
        except Exception as e:  # noqa: BLE001 -- must not abort the sweep
            names, why = [], str(e)[:120]
        if not names:
            # Unknown, not "not a probe": the sweep is incomplete, exactly as for detail.
            uninspected.append(dseq)
            print(f"  {YELLOW}orphan sweep: could not read the group of {dseq}: {why}{RESET}")
            continue
        group = _probe_group(names)
        if group is None:
            continue
        found.append(dseq)
        age = _probe_age_seconds(dseq, now)
        age_note = f"{int(age // 60)}m old" if age is not None else "age unknown"
        # In dry-run we only report; say so, so the per-probe line can't be read
        # as "this was destroyed" for a safety-critical cleanup that did nothing.
        action = "would reap (dry-run)" if dry_run else "reaping"
        print(
            f"  {YELLOW}orphaned probe {dseq} ({age_note}) — leaked by an earlier "
            f"run; {action}{RESET}"
        )
        if dry_run or robust_destroy(dseq, owner=owner, group=group):
            swept.append(dseq)
            if not dry_run:
                _delete_resolved_provider_smoke_receipts(dseq, owner)
    # An incomplete sweep must never masquerade as a clean all-clear: flag any
    # deployment we could not inspect so the log reflects that a leak may have
    # gone unseen.
    if uninspected:
        print(
            f"  {YELLOW}orphan sweep INCOMPLETE: {len(uninspected)} deployment(s) "
            f"could not be inspected: {', '.join(uninspected)}{RESET}"
        )
    if not found:
        suffix = " among inspected deployments" if uninspected else ""
        print(f"  orphan sweep: no leaked probes found{suffix}")
    elif dry_run:
        print(f"  orphan sweep: would reap {len(swept)} leaked probe(s): {', '.join(swept)}")
    else:
        print(
            f"  orphan sweep: reaped {len(swept)}/{len(found)} leaked probe(s): {', '.join(swept)}"
        )
        # A found-but-not-destroyed orphan must NOT be silently reported as clean:
        # it is still draining escrow and needs a human. Surface it loudly.
        stuck = [d for d in found if d not in swept]
        if stuck:
            print(
                f"  {RED}orphan sweep: {len(stuck)} probe(s) could NOT be destroyed "
                f"(manual cleanup required): {', '.join(stuck)}{RESET}"
            )
    return swept


# ── readiness + resolution helpers ───────────────────────────────────


def _death_cause(log_lines: list[str], lease_down: bool) -> str | None:
    """Summarize HOW the container died, from instrumented-probe logs (issue #646).

    A ``PROBE-DYING`` line after the probe's last heartbeat (i.e. not followed by a
    restart's newer heartbeats) means it caught a termination signal — the provider
    deleted the pod, i.e. a graceful, deliberate close. If the
    lease is down but the probe only left heartbeats (no dying line), it vanished
    without a signal: a hard kill (OOM / eviction / node loss); the last heartbeat
    pins the death instant + the memory/PSI pressure then, separating an OOM (pressure
    climbing) from a clean close. When the lease is NOT down (a feature flaked on a
    live container) heartbeats are just liveness, not a death — return None so we
    never mislabel a healthy-lease failure as a kill. Also None when uninstrumented.
    """
    # Token membership (not substring) so an unrelated line mentioning the marker in
    # prose can't false-match; the log line is "[pod] PROBE-HB …" so the marker is its
    # own whitespace-delimited token.
    dying_idx = max(
        (i for i, ln in enumerate(log_lines) if "PROBE-DYING" in ln.split()), default=-1
    )
    hb_idx = max((i for i, ln in enumerate(log_lines) if "PROBE-HB" in ln.split()), default=-1)
    # A dying line AFTER the last heartbeat = a termination signal was the final thing
    # the probe emitted (a stale one before newer heartbeats would be a restart).
    if dying_idx > hb_idx:
        return f"death-cause: GRACEFUL termination — {log_lines[dying_idx].strip()}"
    if lease_down and hb_idx >= 0:
        return (
            "death-cause: NO termination signal (hard kill / OOM / eviction) — "
            f"last heartbeat: {log_lines[hb_idx].strip()}"
        )
    return None


def _capture_diagnostics(dseq: str, reason: str) -> None:
    """On a failure, dump the provider's lease status + kube events + container
    logs, so an INTERMITTENT problem (e.g. an occasional 'lease never ready')
    self-documents in the run log instead of needing a live catch. The kube
    events are the payoff — they say WHY a pod didn't come up (FailedScheduling,
    Insufficient cpu/memory, ImagePullBackOff, OOMKilled, …). Best-effort: never
    raises, and bounded by each stream's --duration."""
    print(f"  {YELLOW}── diagnostics: {reason} (dseq {dseq}) ──{RESET}")
    avail: tuple[int, int] | None = None
    try:
        st = _status_json(dseq)
        avail = _service_availability(dseq)
        state = st.get("status") if isinstance(st, dict) else st
        print(f"    lease status={state} availability={avail}")
    except Exception as e:  # noqa: BLE001 — diagnostics must never break the run
        print(f"    status capture failed: {type(e).__name__}: {e}")
    log_lines: list[str] = []
    for kind, dur in (("events", 12), ("logs", 8)):
        try:
            r = _run(
                ["uv", "run", "just-akash", kind, "--dseq", dseq, "--duration", str(dur)],
                timeout=dur + 25,
            )
            lines = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
            if kind == "logs":
                log_lines = lines
            # Show the TAIL, not the head: the death signal (PROBE-DYING), the most
            # recent heartbeats, and the terminating kube events (Killing/OOMKilled)
            # all live at the END of the stream -- the head is just startup noise.
            trunc = f" (last 20 of {len(lines)})" if len(lines) > 20 else ""
            print(f"    --- {kind} ({len(lines)} line(s)){trunc} ---")
            for ln in lines[-20:]:
                print(f"      {ln}")
            # Surface a stream failure (non-zero exit / stderr) in ALL cases, even
            # when it also produced some stdout — a partial/errored stream is
            # itself diagnostic, and a bare "(no output)" would hide it. Collapse
            # stderr to one line so a multi-line message can't break indentation.
            err = " ".join((r.stderr or "").split())
            if r.returncode != 0 or err:
                print(f"      ({kind} stream errored: rc={r.returncode} {err[:200]})")
            elif not lines:
                print(f"      (no {kind} returned — nothing to show)")
        except Exception as e:  # noqa: BLE001
            print(f"    {kind} capture failed: {type(e).__name__}: {e}")
    # Is the lease actually down? Trust the availability check (0 serving replicas)
    # as the primary, reason-independent signal, so a real lease-down that surfaced
    # first as a feature failure (reason "status check failed", not "lease …") is
    # still classified — falling back to the reason string only when availability is
    # unknown (None, e.g. lazily-unreported). Diagnostic only; the raw events tail
    # still shows an OOMKilled/Killing event even if this stays silent.
    # Classify a death only when the lease is terminally down via a PROVIDER-fulfillment
    # state (_LEASE_DOWN_STATES = failed/closed) — not insufficient_funds (a funding
    # close, not a provider kill). Fall back to the reason string ("lease never became
    # ready") only when the on-chain state is unreadable. Diagnostic only; the events
    # tail still shows OOMKilled/Killing even when this stays silent.
    lease_down = _dead_state(dseq) in _LEASE_DOWN_STATES or "lease" in reason.lower()
    cause = _death_cause(log_lines, lease_down=lease_down)
    if cause:
        print(f"    {YELLOW}{cause}{RESET}")


def _provider_room(provider: str) -> tuple[bool, str]:
    """(has_room, reason) from the provider's published capacity stats.

    A proactive pre-deploy check: skip an offline or full provider instead of
    spending a deploy + bid-wait on it. FAIL-OPEN — if capacity can't be read
    (registry miss, stats absent, API error), return True and let the bid decide,
    so a stats hiccup never skips a healthy provider.
    """
    try:
        p = _api().get_provider(provider)
    except Exception as e:  # noqa: BLE001 — capacity check must never abort the run
        return True, f"capacity unknown ({type(e).__name__}); proceeding"
    if not isinstance(p, dict):
        return True, "provider not in registry; proceeding"
    if p.get("isOnline") is False:
        return False, "provider reports offline"
    stats = p.get("stats")
    if not isinstance(stats, dict):
        return True, "no capacity stats; proceeding"

    def _avail(*keys) -> float | None:
        node = stats
        for k in keys:
            node = node.get(k) if isinstance(node, dict) else None
        return node.get("available") if isinstance(node, dict) else None

    checks = (
        ("cpu", _avail("cpu"), _PROBE_CPU_MILLI),
        ("memory", _avail("memory"), _PROBE_MEM_BYTES),
        ("storage", _avail("storage", "ephemeral"), _PROBE_STORAGE_BYTES),
    )
    for name, avail, need in checks:
        if isinstance(avail, (int, float)) and avail < need:
            return False, f"insufficient {name} (available {avail} < {need} needed)"
    return True, "ok"


def _bidders_from_output(out: str) -> list[str]:
    """Provider addresses that DID bid, parsed from deploy's bid-table output.

    deploy logs every bid it saw as ``provider=akash1... price=N uact state=...``
    (both the poll lines and the tier tables), so a no-bid run still carries proof
    of who was in the market. Deduped, order-preserving.
    """
    seen: dict[str, None] = {}
    for m in re.finditer(r"provider=(akash1[a-z0-9]+)", out):
        seen.setdefault(m.group(1), None)
    return list(seen)


_SECRETISH = re.compile(r"[A-Za-z0-9+/=_-]{24,}")


def _explain_deploy_failed(provider: str, out: str, rc: int) -> None:
    """Print WHY a deploy failed. Without this the note is undiagnosable.

    `deploy-failed` is the fallthrough: every classified cause (no-credit,
    no-auth, no-bid, index-lag) has its own note, so reaching this one means the
    output matched nothing we know. `_run` captures stdout+stderr and no caller
    ever printed it, so the only evidence of the actual error was discarded — a
    red matrix row with no way to tell an expired credential from a broken CLI
    from a network fault. Measured 2026-08-27: three providers failing in
    240-749ms, and answering "why" needed a source dive plus a code change,
    because the run itself said nothing.

    This repo is PUBLIC, so the excerpt is bounded and any long opaque token is
    redacted before printing. Best-effort, never raises: diagnostics must not
    become control flow.
    """
    try:
        tail = (out or "").strip()[-400:]
        tail = _SECRETISH.sub("<redacted>", tail)
        if not tail:
            tail = "(the deploy produced no output at all)"
        print(f"  {YELLOW}deploy-failed evidence{RESET} [{provider} rc={rc}]: {tail}")
    except Exception:  # noqa: BLE001 — evidence is best-effort
        pass


def _record_no_bid_evidence(provider: str, out: str, dseq: str = "") -> None:
    """Explain a NO-BID instead of silently recording it.

    A bare "NO-BID" cannot distinguish "the provider declined" from "we never got a
    usable answer" — that ambiguity let a HEALTHY, actively-bidding provider read as
    absent for 32 consecutive runs. So capture the evidence that was already on
    screen but thrown away: WHO did bid on the same order, and the target's on-chain
    status. Emits a structured PROVIDER_NO_BID / PROVIDER_OFFLINE / ... diagnostic
    (docs/diagnostics.md) so CI/Sentry can act on it, plus a human line.

    `dseq` NAMES THE ORDER, and without it a NO-BID is not diagnosable from this
    side at all. This harness runs OUTSIDE the cluster and cannot read provider
    logs, so the only way to learn why a provider declined is to go to its logs
    and find the order — which needs the dseq. Chasing one NO-BID on 2026-08-30
    took five passes and two wrong diagnoses purely because the verdict never
    said which order it was about; the operator had to guess from timestamps,
    and the fleet runs a bid-probe from the SAME wallet whose orders interleave
    with the smoke's. With the dseq, `{instance="akash-provider"} |= "<dseq>"`
    in Loki answers it in one query. The real reasons found that way were
    `unable to fulfill: incompatible attributes` and `insufficient capacity` —
    both of which the provider logs plainly and neither of which is a fault.

    Best-effort and never raises: this is diagnostics, not control flow.
    """
    try:
        bidders = _bidders_from_output(out)
        others = [b for b in bidders if b != provider]
        info = {}
        try:
            info = _api().get_provider(provider) or {}
        except Exception:  # noqa: BLE001 — evidence is best-effort
            info = {}
        online = info.get("isOnline")
        valid = info.get("isValidVersion")
        raw_stats = info.get("stats")
        stats: dict = raw_stats if isinstance(raw_stats, dict) else {}
        raw_cpu = stats.get("cpu")
        cpu: dict = raw_cpu if isinstance(raw_cpu, dict) else {}
        raw_mem = stats.get("memory")
        mem: dict = raw_mem if isinstance(raw_mem, dict) else {}

        # Classify from the on-chain status, mirroring deploy.py's no-bid block.
        if not info:
            code, msg = Code.PROVIDER_UNKNOWN, "not found in the provider registry"
        elif online is False:
            code, msg = Code.PROVIDER_OFFLINE, "provider reports offline"
        elif valid is False:
            code, msg = Code.PROVIDER_INVALID_VERSION, "provider runs an invalid version"
        else:
            code, msg = (
                Code.PROVIDER_NO_BID,
                f"healthy on-chain but did not bid, while {len(others)} other "
                "provider(s) bid on the same order",
            )
        emit(
            code,
            "warning",
            f"NO-BID {provider}: {msg}",
            provider=provider,
            isOnline=online,
            isValidVersion=valid,
            cpu_available=cpu.get("available"),
            mem_available=mem.get("available"),
            other_bidders=len(others),
            market_had_bids=bool(bidders),
            dseq=dseq or None,
        )
        # Human line: the market context is the part that makes a NO-BID readable,
        # and the dseq is what makes it INVESTIGABLE — it is the join key into the
        # provider's own logs, which are the only place the decline reason exists.
        where = f" dseq={dseq}" if dseq else " dseq=unknown"
        if others:
            print(
                f"  {YELLOW}NO-BID evidence{RESET}:{where} — {len(others)} other provider(s) bid "
                f"on this order — {msg} (isOnline={online} isValidVersion={valid})"
            )
        else:
            print(
                f"  {YELLOW}NO-BID evidence{RESET}:{where} — NOBODY bid on this order "
                f"(market-wide, not {provider[:14]}…-specific)"
            )
    except Exception as e:  # noqa: BLE001 — diagnostics must never break the run
        # Still name the order: the dseq is the one thing worth having even when
        # every enrichment lookup failed.
        print(
            f"  {YELLOW}NO-BID evidence unavailable{RESET} (dseq={dseq or 'unknown'}): "
            f"{type(e).__name__}: {e}"
        )


def _chain_bids_exist(
    dseq: str, owner: str | None = None, provider: str | None = None
) -> bool | None:
    """Do any bids exist ON-CHAIN for this dseq? (2026-07-23 audit.)

    With ``provider``, only THAT provider's bids count. The bid probe needs this:
    its question is "did OUR provider bid", and two of our providers can be
    eligible for the same pinned order (onidc and oni_h6i carry identical
    attributes, as do porto and porto_h6i). Counting any bidder let one
    provider's bid turn the other's real NO-BID into an "index lag" skip.

    The smoke's NO-BID verdict — and the critical page behind it — used to rest
    entirely on the Console bid index, a single endpoint whose HTTP-200 empty
    answer during indexer lag is indistinguishable from "nobody bid". Ask the
    chain's own LCD before believing the absence. Evidence rules match the rest
    of the fleet: positive data from any endpoint wins; an EMPTY answer needs
    TWO independent endpoints to agree; anything less is None (unverifiable).
    """
    if not dseq or not str(dseq).isdigit():
        return None
    default_bases = "https://akash-api.polkachu.com,https://akash-rest.publicnode.com"

    # `or default` (not a .get default): an env var set-but-empty must fall
    # back too, not silently disable the cross-check. Dedupe preserving order —
    # a repeated entry must not count as two independent confirmations. HTTPS
    # only (urllib would happily open file:// etc., and an LCD answer that can
    # be tampered with in transit is not evidence).
    def _parse_bases(raw: str) -> list[str]:
        out: list[str] = []
        for b in raw.split(","):
            b = b.strip().rstrip("/")
            if b and b.startswith("https://") and b not in out:
                out.append(b)
        return out

    # An env var that parses to nothing usable (empty, whitespace, bad
    # schemes) falls back to the defaults rather than silently disabling
    # the cross-check.
    bases = _parse_bases(os.environ.get("JUST_AKASH_LCD_BASES") or default_bases)
    if not bases:
        bases = _parse_bases(default_bases)
    empty_confirmations = 0
    for base in bases:
        # filters.owner is not cosmetic — it is the difference between a
        # selective lookup and a full scan. Measured 2026-08-30 against both
        # default LCDs: dseq alone TIMED OUT past 30s (the cross-check allows
        # 8s, so it could never succeed and every verdict came back None);
        # owner+dseq answered in ~0.2s. Semantics are unchanged: no state
        # filter, so bids in ANY state still count — which matters because the
        # probe closes its deployment before cross-checking, leaving the bid in
        # `closed`, and filtering by state to gain speed would return zero bids
        # and manufacture a CONFIRMED false no-bid.
        params = {"filters.dseq": dseq, "pagination.limit": "5"}
        if owner:
            params["filters.owner"] = owner
        if provider:
            # Verified 2026-12-14 on both default LCDs: the bidder's address
            # returns its bid, another address returns none for the same dseq.
            params["filters.provider"] = provider
        # urlencode, not concatenation: an owner or dseq carrying a reserved
        # character (&, ?, #) would otherwise change the query's meaning — at
        # best dropping the owner filter and silently restoring the timeout
        # this function exists to avoid, at worst returning another account's
        # bids as evidence about ours.
        url = f"{base}/akash/market/v1beta5/bids/list?{urllib.parse.urlencode(params)}"
        # ⛔ AN EXPLICIT USER-AGENT IS LOAD-BEARING. Both default LCDs sit behind
        # Cloudflare, which answers urllib's default `Python-urllib/3.x` with
        # HTTP 403 "error code: 1010" — measured 2026-10-21 on both, while the
        # identical query with any other agent returned the bid. A 403 is no
        # evidence, so without this header every verdict was None, even with the
        # owner filter. Every other LCD caller in this package sets one already.
        req = urllib.request.Request(
            url, headers={"Accept": "application/json", "User-Agent": "just-akash-bid-check/1.0"}
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:  # noqa: S310 — scheme-validated above
                payload = json.load(resp)
        except (OSError, ValueError):
            # URLError/HTTPError/timeouts are OSError; JSONDecodeError is
            # ValueError. An unreachable or garbled LCD is simply no evidence.
            continue
        # Defensive shape check: a non-dict payload or non-list "bids" is a
        # garbled answer, not evidence of anything.
        bids = payload.get("bids") if isinstance(payload, dict) else None
        if not isinstance(bids, list):
            continue
        if bids:
            return True
        empty_confirmations += 1
    # Positive data wins over ANY number of empties, so the verdict on
    # absence is only reached after every base has been given the chance
    # to produce a bid.
    if empty_confirmations >= 2:
        return False
    return None


RECEIPT_UNKNOWN = "receipt-unknown"
# The create's own refusals: nothing reaches the chain (see _deploy's no-credit / no-auth).
_NO_CREDIT_RE = re.compile(r"\(402\)|PaymentRequired|[Ii]nsufficient balance")
_NO_AUTH_RE = re.compile(r"\(401\)|\(403\)|UnauthorizedError|Invalid API key|[Uu]nauthorized")


def _report_receipt_unresolved(state: str, receipt_path: Path, operation_id: str) -> None:
    """Say that the receipt was read but leaves the create's outcome open (just-akash-xoo)."""
    print(
        f"  {RED}{RECEIPT_UNKNOWN}{RESET}: receipt reads {state} and is not settled "
        f"(receipt {receipt_path}, operation {operation_id}). Whether a paid deployment "
        "exists is unknown: the receipt stays for the upload and the sweep.",
        flush=True,
    )


def _report_receipt_failure(
    where: str, receipt_path: Path, operation_id: str, exc: BaseException
) -> None:
    """Say why the create receipt could not be read or reconciled (#376).

    Names the receipt file and operation id so the uploaded receipt and the sweep can be
    matched to this line. The message goes through error_text, which withholds it in
    confidential mode: the exception can come from chain, Console or destroy paths.
    """
    print(
        f"  {RED}{RECEIPT_UNKNOWN}{RESET}: {where}: {type(exc).__name__}: {error_text(exc)[:300]} "
        f"(receipt {receipt_path}, operation {operation_id}). Whether a paid deployment "
        "exists is unknown: the receipt stays for the upload and the sweep.",
        flush=True,
    )


def _deploy(
    sdl_path: str, provider: str, dseq_ref: dict, *, max_bid_uact: int | None = None
) -> tuple[str | None, str]:
    """Deploy the probe pinned to ``provider``. Returns (dseq, note).

    dseq is None when the provider did not bid (note == "no-bid") or the deploy
    failed (note == "deploy-failed"). note == "receipt-unknown" when the create
    receipt exists but could not be read or reconciled: a deployment may exist.
    Backups are disabled so the lease can only land on the target provider.
    SSH_PUBKEY (set by main) is substituted into the SDL's PLACEHOLDER so sshd
    trusts our ephemeral key.

    A returned dseq means a lease genuinely exists: deploy exits non-zero on every
    pre-lease failure, and only ever returns 0 after create_lease succeeds. That is
    what entitles the caller to read a later terminal state as a real LEASE-DOWN
    rather than a lease that never formed. ``dseq_ref`` is populated whenever a dseq
    was seen at all — including on failure — so cleanup can never miss one.
    """
    receipt_path, operation_id, receipt_env = receipt_environment("provider-smoke", unique=True)
    dseq_ref["receipt_path"] = receipt_path
    command = [
        "uv",
        "run",
        "just-akash",
        "deploy",
        "--sdl",
        sdl_path,
        "--provider",
        provider,
        "--backup-provider",
        "",
        # deploy() maps these onto AuctionPolicy, which bounds BOTH windows:
        #   collection_window_seconds = bid_wait                 must be 0..60
        #   fallback_window_seconds   = bid_wait_retry - bid_wait must be 0..120
        # and deploy() separately requires bid_wait_retry >= bid_wait.
        #
        # This read "--bid-wait 120 --bid-wait-retry 60", which broke BOTH rules and
        # raised before any network call, so every provider scored deploy FAIL in
        # ~250ms from 2026-08-22. 60/180 is the longest legal auction: a 60s
        # collection window plus a 120s fallback, both at the maximum, keeping the
        # 180s total the original pair was reaching for.
        "--bid-wait",
        "60",
        "--bid-wait-retry",
        "180",
        "--receipt-path",
        str(receipt_path),
        "--receipt-operation-id",
        operation_id,
    ]
    if max_bid_uact is not None:
        command.extend(["--max-bid-uact", str(max_bid_uact)])
    started_at = time.time()
    # Enter both handlers before create so there is no new try boundary between
    # the child's return and registration of the DSEQ for cleanup.
    has_receipt = False
    with defer_signal_release():
        try:
            try:
                r = _run(command, env={**os.environ, **receipt_env}, timeout=PAID_CREATE_TIMEOUT_S)
                timed_out = False
                out = (r.stdout or "") + (r.stderr or "")
                receipt, receipt_dseq = None, None
                # A missing receipt means no submit. A missing file during reconciliation
                # is a receipt failure and must never turn into a skip.
                has_receipt = receipt_path.exists()
                if has_receipt:
                    receipt, receipt_dseq = receipt_identity(receipt_path, operation_id)
                    dseq_ref.update(
                        owner=receipt["expected_owner"],
                        groups=receipt["group_population"],
                        credential=receipt.get("credential_binding"),
                    )
                    dseq_ref["dseq"] = receipt_dseq
                    dseq_ref.pop(RECEIPT_OUTCOME_KEY, None)
                    if receipt_dseq is None:
                        reconcile_receipt(
                            receipt_path, operation_id, started_at, dseq_ref, output=out
                        )
            except Exception as exc:
                if not has_receipt:
                    raise
                _report_receipt_failure("after deploy", receipt_path, operation_id, exc)
                return None, RECEIPT_UNKNOWN
        except BaseException as cause:
            # A proof deadline must not interrupt the receipt read or cleanup.
            signal.setitimer(signal.ITIMER_REAL, 0)
            with guard_repeated_signals(cause):
                if dseq_ref.get("dseq") or not receipt_path.exists():
                    raise
                try:
                    receipt, receipt_dseq = receipt_identity(receipt_path, operation_id)
                    dseq_ref.update(
                        dseq=receipt_dseq,
                        owner=receipt["expected_owner"],
                        groups=receipt["group_population"],
                        credential=receipt.get("credential_binding"),
                    )
                    if receipt_dseq:
                        verified_cleanup(dseq_ref)
                    elif receipt["state"] == "submitting":
                        # The outcome is unavailable, so the receipt stays pending.
                        reconcile_receipt(
                            receipt_path, operation_id, started_at, dseq_ref, output=None
                        )
                except Exception as exc:
                    _report_receipt_failure("interrupted deploy", receipt_path, operation_id, exc)
            raise
    if (
        receipt is not None
        and receipt_dseq is None
        and dseq_ref.get(RECEIPT_OUTCOME_KEY) not in SETTLED
    ):
        # just-akash-xoo and its review: no exception, but unless settle_receipt
        # positively settled the receipt (never sent, nothing active since the run
        # started, or the one match verified closed), a deployment may exist. Nothing in
        # the output may then turn it into a skip: not a 402/401 line (it can come from
        # the orphan lookup after a timed-out create, or follow an "already exists"
        # conflict), and not a no-bid line. create_unresolved, the conflict marker, a
        # missing completion line, an unreadable census, several matches or a failed
        # close all land here.
        _report_receipt_unresolved(receipt["state"], receipt_path, operation_id)
        return None, RECEIPT_UNKNOWN
    # findall + [-1], never search: on the stale-bid path (issue #19) deploy closes
    # the original order and re-creates a fresh one, printing BOTH dseqs. The LAST
    # is the live lease; the first is already closed. Taking the first would test a
    # dead deployment (every feature reads LEASE-DOWN) AND orphan the live lease to
    # drain escrow. Only one dseq can ever be live: the re-deploy aborts outright if
    # the original's close fails ("not re-deploying, to avoid double escrow").
    dseqs = re.findall(r"DSEQ[:=]\s*(\d+)", out)
    if receipt_dseq:
        # Record for cleanup even when the deploy FAILED: deploy closes its own
        # deployment on the way out, but that close is best-effort and can itself
        # fail, so the finally must still be able to destroy it. A redundant destroy
        # is a no-op; a missed one drains real escrow.
        dseq_ref["dseq"] = receipt_dseq
    # A printed DSEQ is NOT success. deploy prints it at CREATE time, long before
    # bidding, then closes the deployment and exits non-zero on every no-bid path.
    # Gating on the exit code is what stops a no-bid (a market condition) from being
    # misreported as a provider LEASE-DOWN — and it is what makes the notes below
    # reachable at all: without it the DSEQ match short-circuits every one of them.
    if receipt_dseq and r.returncode == 0 and not timed_out:
        return receipt_dseq, "ok"
    if max_bid_uact is not None and BID_PRICE_REFUSAL in out:
        # The captured bid table must not reach the failure excerpt.
        return None, BID_PRICE_REFUSAL
    # #376 review and Sentinel cbht79: once the create was SUBMITTED, a credit or credential
    # skip is read only from deploy's own refusal line for THIS operation (an AkashAPIError
    # from the Console, not an upstream timeout), never from error text: the Console's
    # message is passed verbatim, and three rounds showed any text rule can be quoted
    # around. And only when the census found nothing of ours active since the run started
    # (SETTLE_NONE_ACTIVE): with a response DSEQ, or a deployment closed by reconciliation
    # (SETTLE_CLEANED), something reached the chain, so the create was not refused. Every
    # other failure after submit is deploy-failed. With no receipt, or one never marked
    # submitting, nothing was sent and the whole output still counts.
    refusal = out
    if receipt is not None and dseq_ref.get(RECEIPT_OUTCOME_KEY) != SETTLE_NOT_SUBMITTED:
        status = None
        if not receipt_dseq and dseq_ref.get(RECEIPT_OUTCOME_KEY) == SETTLE_NONE_ACTIVE:
            status = create_refusal_status(out, operation_id)
        refusal = f"({status})" if status is not None else ""
    # Insufficient Console credit is account-wide, not a provider fault: the
    # deployment create returns HTTP 402 and NOTHING is created on-chain. Surface
    # it as its own note so the run skips cleanly instead of scoring the provider
    # FAIL. (This is the authoritative credit check — the Console API exposes no
    # balance endpoint, and a 402 probe commits no resources.)
    if _NO_CREDIT_RE.search(refusal):
        return None, "no-credit"
    # OUR OWN CREDENTIAL BEING DEAD IS NOT A PROVIDER FAULT. A rejected Console API
    # key fails the deploy before any order reaches the chain — same shape as the 402
    # above: account-wide, nothing created, every provider "fails" identically and
    # instantly. Without this branch it falls through to "deploy-failed", scores FAIL
    # against all three providers, gates the run, and pages the fleet for a key.
    # Observed 2026-08-27: the Console key returned HTTP 401 "Invalid API key" and the
    # daily smoke had been red since 08-22 with deploy FAIL in 260-402ms per provider —
    # far too fast to be a bid wait, which is the tell.
    if _NO_AUTH_RE.search(refusal):
        return None, "no-auth"
    # Case-insensitive, and "bids" as well as "bid": deploy's wording differs by path
    # — "NO BID FROM n allowlisted provider(s)" when an allowlisted provider ignored
    # us, but "No bids received within Ns" when nothing bid at all. The old
    # case-sensitive "NO BID|no bid" matched neither "No bids", so that second path
    # fell through to deploy-failed and scored a pure market condition as a provider
    # FAIL. It only classified correctly by accident, via the co-occurring
    # "Cleaning up deployment N (no bids)" log line — i.e. the verdict hung on
    # incidental log wording. Matching the real message removes that dependency.
    if re.search(r"no bids?\b|none from our providers|foreign bids", out, re.IGNORECASE):
        _record_no_bid_evidence(provider, out, dseq=dseqs[-1] if dseqs else "")
        # 2026-07-23 audit: "no bids AT ALL" is an absence claim from the single
        # Console bid index — cross-check the chain's own LCD before letting it
        # page as NO-BID. (The "foreign bids / none from ours / NO BID FROM n
        # allowlisted" variants carry positive evidence that the order flow
        # worked — other bids were seen and classified — so they stay NO-BID.)
        if not re.search(r"none from our providers|foreign bids|no bid from", out, re.IGNORECASE):
            on_chain = _chain_bids_exist(dseqs[-1] if dseqs else "")
            if on_chain is True:
                # Providers DID bid on-chain; the Console index lagged/lied.
                return None, "bid-index-lag"
            if on_chain is None:
                # Neither Console nor chain could confirm the absence — a
                # "couldn't test", never a provider verdict.
                return None, "no-bid-unverified"
        return None, "no-bid"
    _explain_deploy_failed(provider, out, r.returncode)
    return None, "deploy-failed"


def _status_json(dseq: str) -> dict:
    r = _run(["uv", "run", "just-akash", "status", "--dseq", dseq, "--json"], timeout=30)
    try:
        data = json.loads(r.stdout)
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _service_availability(dseq: str) -> tuple[int, int] | None:
    """(available_replicas, service_count) from the provider's lease status.

    Reads leases[].status.services[*].available / ready_replicas — the field that
    reflects whether the container is actually SERVING, which the lease-level
    ``status: ready`` does not (that flips the moment a manifest is accepted, long
    before the pod is up). Returns None when no service was reported yet (can't
    classify — keep waiting), so callers never read "unreported" as "available".
    """
    try:
        dep = _api().get_deployment(dseq)
    except Exception:  # noqa: BLE001 — a transient read error just means "keep waiting"
        return None
    available = 0
    count = 0
    saw_service = False
    for lease in dep.get("leases") or []:
        if not isinstance(lease, dict):
            continue
        status = lease.get("status")
        services = status.get("services") if isinstance(status, dict) else None
        if not isinstance(services, dict):
            continue
        for info in services.values():
            if not isinstance(info, dict):
                continue
            saw_service = True
            count += 1
            # Providers populate one or both; take the larger as "serving replicas".
            a = info.get("available")
            rr = info.get("ready_replicas")
            serving = max(
                a if isinstance(a, (int, float)) else 0,
                rr if isinstance(rr, (int, float)) else 0,
            )
            available += int(serving)
    return (available, count) if saw_service else None


# Terminal on-chain states readiness can't recover from. "failed"/"closed" are the
# provider mapping of Console status "down" (api.py canopy_status) — the provider
# accepted the bid then the lease died = a LEASE-DOWN fulfillment failure. Escrow
# exhaustion is OUR funding issue, not a provider fault, so it is dead but NOT
# lease-down. "failed" was originally missing here — that omission is why a failed
# lease wasn't fast-failed and readiness burned the whole cap. _DEAD_STATES is the
# shared TERMINAL_DEPLOYMENT_STATES (single-sourced in _states.py); _LEASE_DOWN_STATES
# is a distinct, smoke-specific subset (failed/closed = provider infra fault).
_DEAD_STATES = TERMINAL_DEPLOYMENT_STATES
_LEASE_DOWN_STATES = {"failed", "closed"}


def _dead_state(dseq: str) -> str | None:
    """The specific terminal state the deployment/lease is stuck in, or None if it is
    still live (or unreadable — a transient read error is NOT treated as dead)."""
    try:
        dep = _api().get_deployment(dseq)
    except Exception:  # noqa: BLE001
        return None
    states: list = []
    d = dep.get("deployment") if isinstance(dep, dict) else None
    if isinstance(d, dict):
        states.append(d.get("state"))
    for lease in dep.get("leases") or []:
        if isinstance(lease, dict):
            states.append(lease.get("state"))
    for s in states:
        if isinstance(s, str) and s.lower() in _DEAD_STATES:
            return s.lower()
    return None


def _deployment_dead(dseq: str) -> bool:
    """True if the deployment/lease is in a terminal state it can't recover from,
    so readiness waits fail FAST instead of burning the whole cap."""
    return _dead_state(dseq) is not None


def _wait_ready(
    dseq: str,
    cap_s: float = READY_CAP_S,
    diag: dict | None = None,
    deadline: float | None = None,
) -> bool:
    """Wait until the container is genuinely SERVING, not just lease-'ready'.

    The lease flips to ``status: ready`` the moment the provider accepts a
    manifest — well before the pod is scheduled and serving — so gating on that
    is exactly why a healthy provider looked "ready" and then failed every
    downstream check. We instead gate on the service's reported availability
    (ready_replicas/available >= 1), with a lease-shell exec as a fallback for
    providers that don't populate availability (a working exec proves the
    container is running). Fails FAST on a terminal deployment state, and waits
    up to a generous cap otherwise so readiness LAG isn't misread as failure.
    """
    start = time.monotonic()
    end = start + cap_s
    if deadline is not None:
        return _vp_ready_until(dseq, min(end, deadline), deadline, cap_s, diag)
    time.sleep(6)
    last_exec_probe = 0.0
    while time.monotonic() < end:
        elapsed = int(time.monotonic() - start)
        dead_state = _dead_state(dseq)
        if dead_state is not None:
            print(
                f"  {RED}deployment reached terminal state '{dead_state}'{RESET} after {elapsed}s"
            )
            if diag is not None:
                diag["terminal_state"] = dead_state
                # LEASE-DOWN only for a provider-fulfillment terminal state (the lease
                # failed/closed after the bid was accepted). Escrow exhaustion
                # (insufficient_funds) is our funding issue → a plain readiness FAIL.
                if dead_state in _LEASE_DOWN_STATES:
                    diag["fail_kind"] = "lease-down"
            return False
        avail = _service_availability(dseq)
        if avail is not None and avail[0] >= 1:
            print(f"  service available ({avail[0]}/{avail[1]}) after {elapsed}s")
            return True
        # Fallback ~every 30s: a working lease-shell exec proves the container is
        # up even when the provider never populates availability. _exec_works is
        # exception-isolated, so a subprocess timeout/OSError from the probe can't
        # escape and abort the readiness wait (and its slow-vs-stuck diagnostics).
        now = time.monotonic()
        if now - last_exec_probe >= 30:
            last_exec_probe = now
            if _exec_works(dseq):
                print(
                    f"  container exec-ready after {int(now - start)}s (availability unreported)"
                )
                return True
        time.sleep(6)
    print(f"  {RED}not serving within {int(cap_s)}s{RESET}")
    # Cap exceeded → FAIL. Classify slow-vs-stuck WITHOUT changing that verdict.
    _record_ready_timeout(dseq, diag, cap_s)
    return False


def _wait_exec_ready(
    dseq: str, attempts: int = 12, interval: int = 8, deadline: float | None = None
) -> bool:
    """Poll until an exec both succeeds AND returns its output.

    Two warm-up effects to clear before the matrix is meaningful: (1) a lease
    reports ready before its container has finished starting, so an early exec
    fails outright; (2) even once exec succeeds, the very first command against a
    freshly-started container can come back rc=0 with EMPTY stdout (the exit-code
    frame arriving ahead of the stdout frame). Verifying a round-tripped marker
    clears both, so a healthy provider is never misreported as broken.
    """
    marker = "exec-ready-probe"
    for _ in range(attempts):
        if deadline is not None:
            timeout = _vp_timeout(30, deadline)
            if not timeout:
                return False
            r = _vp_exec(dseq, f"echo {marker}", timeout=timeout)
            if r is not None and r.returncode == 0 and marker in (r.stdout or ""):
                return time.monotonic() < deadline
            _vp_sleep(interval, deadline)
            continue
        r = _run(
            [
                "uv",
                "run",
                "just-akash",
                "exec",
                f"echo {marker}",
                "--dseq",
                dseq,
                "--transport",
                "lease-shell",
            ],
            timeout=30,
        )
        if r.returncode == 0 and marker in (r.stdout or ""):
            return True
        time.sleep(interval)
    return False


def _ssh_info(dseq: str) -> tuple[str, int] | None:
    """(host, port) for the forwarded SSH port, or None if the provider isn't
    forwarding port 22 yet / at all."""
    data = _status_json(dseq)
    host, port = data.get("ssh_host"), data.get("ssh_port")
    if host and port:
        return host, int(port)
    return None


def _ingress_uri(dseq: str) -> str | None:
    """The provider-assigned ingress hostname for the exposed HTTP service."""
    try:
        dep = _api().get_deployment(dseq)
    except Exception:  # noqa: BLE001 — resolution failure just means "no ingress yet"
        return None
    for lease in dep.get("leases") or []:
        if not isinstance(lease, dict):
            continue
        # Guard the status hop: a non-dict `status` (string/list from a malformed
        # or partial provider response) would make `.get("services")` raise.
        status = lease.get("status")
        services = status.get("services") if isinstance(status, dict) else None
        for svc in services.values() if isinstance(services, dict) else []:
            uris = svc.get("uris") if isinstance(svc, dict) else None
            if isinstance(uris, list) and uris:
                return uris[0]
    return None


# The ingress fetch keeps urllib's default VERIFYING HTTPS context (an ingress may
# redirect to https), with n6p's redirect check. It must not reuse
# provider_capacity._OPENER, whose context skips certificate checks on purpose
# (capacity endpoints are self-signed and carry no secret). #559, CodeRabbit.
_SMOKE_OPENER = urllib.request.build_opener(provider_capacity._CheckedRedirects())


def _fetch(uri: str, timeout: int = 10) -> str:
    # `uri` is the provider-assigned ingress hostname from lease status; require it to
    # be a bare host[:port] so a surprising value can't smuggle a scheme or path into
    # the fetched URL. The scheme is hard-coded http://, so file:// is unreachable.
    if not re.fullmatch(r"[A-Za-z0-9.\-:]+", uri):
        raise ValueError(f"unexpected ingress host: {uri!r}")
    # The host is still provider-controlled, so it must resolve public (not our CGNAT
    # mesh, private, loopback or link-local space) and every redirect is re-checked
    # (just-akash-817; same guard and redirect check as provider_capacity, #255, n6p). A
    # refusal is a ValueError, which callers treat as unreachable: the check FAILs.
    url = provider_capacity._require_safe_url(f"http://{uri}/")
    req = provider_capacity._require_safe_request(urllib.request.Request(url))  # noqa: S310
    with _SMOKE_OPENER.open(req, timeout=timeout) as r:  # plain-http ingress, verified https
        return r.read().decode("utf-8", "replace")


def _wait_ssh_ready(dseq: str, key: str, attempts: int = 15, interval: int = 8) -> bool:
    """Poll SSH exec until it works — sshd comes up only after the boot-time
    `apk add openssh`, well after lease-shell is ready.

    The forwarded SSH port itself can also lag in lease status, so re-check for it
    on every iteration rather than bailing out if it's absent on the first poll.
    """
    for _ in range(attempts):
        if _ssh_info(dseq) is not None:
            r = _run(
                [
                    "uv",
                    "run",
                    "just-akash",
                    "exec",
                    "echo ssh-ready",
                    "--dseq",
                    dseq,
                    "--transport",
                    "ssh",
                    "--key",
                    key,
                ],
                timeout=30,
            )
            if r.returncode == 0 and "ssh-ready" in (r.stdout or ""):
                return True
        time.sleep(interval)
    return False


# ── per-feature checks (each returns bool, never raises here) ─────────


def _check_status(dseq: str) -> bool:
    return bool(_status_json(dseq).get("provider"))


# exec frame-shape captured from the transport's FRAME-TRACE stderr line, keyed by
# dseq, for telemetry enrichment (issue #3438: quantify a true DROP vs a drained
# reorder over time without mining CI logs).
_EXEC_FRAME_SHAPES: dict[str, str] = {}

# dseq -> the null/missing-exit_code shapes the issue-#85 shim reported during this
# run, across every exec (not just the `exec` check). Absent means the shim never
# fired, which is the outcome the removal condition is waiting to see hold.
_EXEC_EXIT_CODE_SHAPES: dict[str, set[str]] = {}


def _frame_trace_line(stderr: str) -> str | None:
    """The transport's one-line FRAME-TRACE from captured stderr, if present.

    Anchor on the stable ``[lease-shell] FRAME-TRACE`` prefix so unrelated stderr that
    merely contains the token (a wrapper, a dependency, a future command) can't be
    mistaken for the trace and fed to the shape parser.
    """
    for line in (stderr or "").splitlines():
        if line.lstrip().startswith("[lease-shell] FRAME-TRACE"):
            return line.strip()
    return None


def _exit_code_shapes(stderr: str) -> set[str]:
    """Null/missing-``exit_code`` shapes reported by the issue-#85 compatibility
    shim, parsed from a command's captured stderr.

    Reads the structured ``akash-diag`` event (``EXEC_EXIT_CODE_UNKNOWN``) rather
    than the human warning beside it: the shim's removal condition is a COUNT per
    provider over time, and a prose log line cannot be counted. Unparseable or
    unrelated stderr yields an empty set — this must never raise into a check.
    """
    shapes: set[str] = set()
    for line in (stderr or "").splitlines():
        line = line.strip()
        if not line.startswith("{") or Code.EXEC_EXIT_CODE_UNKNOWN not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("code") != Code.EXEC_EXIT_CODE_UNKNOWN:
            continue
        # stderr is untrusted input: a line can carry the right code with a
        # scalar/list context, and `.get` on that would raise straight through
        # the no-raise contract and fail the smoke check this only rides along on.
        context = event.get("context")
        if not isinstance(context, dict):
            continue
        shape = context.get("shape")
        if isinstance(shape, str) and shape:
            shapes.add(shape)
    return shapes


def _note_exit_code_shapes(dseq: str, stderr: str) -> None:
    """Accumulate shim occurrences seen on ANY exec for ``dseq``.

    Every exec the smoke runs is a survey sample, not just the ``exec`` check —
    under-counting here would let the 30-day clean streak run out on partial
    evidence and retire the shim early.
    """
    shapes = _exit_code_shapes(stderr)
    if shapes:
        _EXEC_EXIT_CODE_SHAPES.setdefault(dseq, set()).update(shapes)


def _frame_shape(trace_line: str | None) -> str | None:
    """Ordered frame shape (e.g. 'stdout,result') parsed from a FRAME-TRACE line."""
    if not trace_line:
        return None
    m = re.search(r"shape=\[([^\]]*)\]", trace_line)
    return m.group(1) if m else None


def _check_exec(dseq: str) -> bool:
    token = f"smoke-{dseq[-6:]}-ok"
    # Default the shape to "unavailable" BEFORE running the subprocess, so an exec that
    # dies via exception (e.g. subprocess.TimeoutExpired, which run_check catches and
    # still records as an exec FAIL) keeps a frame_shape on its telemetry record. It is
    # overwritten below with the real shape when a FRAME-TRACE is parsed. Recording a
    # shape for EVERY exec that ran is the point (issue #3438 quantification); an absent
    # field then unambiguously means the exec never ran (no-bid / never-ready).
    _EXEC_FRAME_SHAPES[dseq] = "unavailable"
    # JUST_AKASH_TRACE_FRAMES makes the transport emit a FRAME-TRACE line to stderr.
    # Pass it in this subprocess's explicit environment so it cannot leak into every
    # other check that runs exec.
    # On an empty-stdout FAIL the trace is the frame-level evidence for issue #3438
    # (a genuine DROP shows shape=[result] with no stdout frame).
    r = _run(
        [
            "uv",
            "run",
            "just-akash",
            "exec",
            f"echo {token}",
            "--dseq",
            dseq,
            "--transport",
            "lease-shell",
        ],
        timeout=45,
        env={**os.environ, "JUST_AKASH_TRACE_FRAMES": "1"},
    )
    ok = r.returncode == 0 and token in (r.stdout or "")
    _note_exit_code_shapes(dseq, r.stderr or "")
    trace = _frame_trace_line(r.stderr or "")
    shape = _frame_shape(trace)
    if shape:
        _EXEC_FRAME_SHAPES[dseq] = shape
    if not ok and trace:
        # Surface the frame evidence inline so it lands in the CI log at the failure
        # point, next to the kube-event/log diagnostics captured by run_check.
        print(f"    {YELLOW}exec {trace}{RESET}")
    return ok


def _inject_and_read(dseq: str, transport: str) -> bool:
    """Inject an env file over ``transport`` then read it back via exec."""
    remote = f"/tmp/smoke-inject-{transport}.env"  # path is inside the probe container
    with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
        f.write("SMOKE_SECRET=injected_ok\nSECOND_VAR=hello_world\n")  # pragma: allowlist secret
        env_file = f.name
    try:
        inj = _run(
            [
                "uv",
                "run",
                "just-akash",
                "inject",
                "--dseq",
                dseq,
                "--env-file",
                env_file,
                "--remote-path",
                remote,
                "--transport",
                transport,
            ],
            timeout=60,
        )
        if inj.returncode != 0:
            return False
        # Read the file back. The readback is a lease-shell exec, so it can hit the
        # cold-stdout race (rc=0 + EMPTY stdout) even though the file was written
        # fine — a transport flake, not a failed inject. Retry ONLY that signature;
        # a nonzero rc or non-empty-but-wrong content is a real failure and returns
        # immediately, so a genuine inject regression is never masked.
        for attempt in range(_INJECT_READBACK_ATTEMPTS):
            back = _run(
                [
                    "uv",
                    "run",
                    "just-akash",
                    "exec",
                    f"cat {remote}",
                    "--dseq",
                    dseq,
                    "--transport",
                    transport,
                ],
                timeout=45,
            )
            out = back.stdout or ""
            _note_exit_code_shapes(dseq, back.stderr or "")
            if back.returncode == 0 and "injected_ok" in out:
                return True
            # Only rc=0-with-empty-stdout (the race) is retryable — stop otherwise.
            if not (back.returncode == 0 and not out.strip()):
                return False
            if attempt + 1 < _INJECT_READBACK_ATTEMPTS:
                print(
                    f"    {YELLOW}inject: empty readback (cold-stdout race) — "
                    f"retry {attempt + 2}/{_INJECT_READBACK_ATTEMPTS}{RESET}"
                )
                time.sleep(_INJECT_READBACK_BACKOFF_S)
        return False
    finally:
        os.unlink(env_file)


def _check_inject(dseq: str) -> bool:
    return _inject_and_read(dseq, "lease-shell")


def _check_stream(dseq: str, command: str) -> bool:
    """logs/events must return within the bounded --duration window (no hang)
    AND produce readable output.

    Exit-0 alone is not enough: providers that stream each frame as a JSON
    log/event object (rather than base64) used to exit cleanly while every line
    was silently discarded as "undecodable", so a "PASS" masked a blind stream.
    Require at least one non-empty output line — the CLI writes only the streamed
    lines to stdout (errors go to stderr), so any content means real output.

    logs/events are lease-shell-only and take no --transport flag (passing one is
    an argparse error), so the command must not include it.
    """
    start = time.monotonic()
    r = _run(["uv", "run", "just-akash", command, "--dseq", dseq, "--duration", "8"], timeout=40)
    elapsed = time.monotonic() - start
    got_output = any(line.strip() for line in (r.stdout or "").splitlines())
    return r.returncode == 0 and elapsed < 35 and got_output


def _check_ssh(dseq: str, key: str) -> bool:
    """exec over the SSH transport (provider port-forwarding). Inject is refused over ssh."""
    r = _run(
        [
            "uv",
            "run",
            "just-akash",
            "exec",
            "echo SSH_OK",
            "--dseq",
            dseq,
            "--transport",
            "ssh",
            "--key",
            key,
        ],
        timeout=45,
    )
    return r.returncode == 0 and "SSH_OK" in (r.stdout or "")


def _check_connect(dseq: str, key: str) -> bool:
    """Interactive session over SSH, driven through a pseudo-terminal.

    connect refuses a stdin that is not a terminal. Only this fixed marker command is sent:
    the host key cannot be verified (just-akash-xit).
    """
    import termios  # POSIX only, and deploy.py imports this module

    tag = dseq[-6:]
    # A terminal echoes what is typed, so the typed text must not contain the marker itself.
    typed = f"printf 'CONNECT_%s\\n' {tag}\nexit\n"
    marker = f"CONNECT_{tag}"
    terminal, stdin = os.openpty()
    try:
        # No local echo: nobody reads it, and unread output can block ssh's switch to raw mode.
        attrs = termios.tcgetattr(stdin)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(stdin, termios.TCSANOW, attrs)
        os.write(terminal, typed.encode())
        # List form (no shell) — connect needs a terminal on stdin, which _run doesn't
        # provide. Args are internal (a numeric dseq and a temp key path).
        r = subprocess.run(
            [
                "uv",
                "run",
                "just-akash",
                "connect",
                "--dseq",
                dseq,
                "--transport",
                "ssh",
                "--key",
                key,
            ],
            stdin=stdin,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except subprocess.TimeoutExpired:
        return False
    finally:
        os.close(stdin)
        os.close(terminal)
    return r.returncode == 0 and marker in (r.stdout or "")


def _check_ingress(
    dseq: str, uri: str, cap_s: float = INGRESS_CAP_S, diag: dict | None = None
) -> bool:
    """The provider routes the exposed HTTP port to the container's httpd.

    Polls the ingress for the marker up to a generous cap. Route propagation
    (the ingress controller registering the container as a healthy backend) lags
    behind the service becoming available, and returns 404/503 in the meantime —
    a short fixed budget here is a top cause of false ingress FAILs.
    """
    start = time.monotonic()
    last = ""
    while time.monotonic() - start < cap_s:
        try:
            body = _fetch(uri)
            if INGRESS_BASELINE in body:
                print(f"  ingress reachable after {int(time.monotonic() - start)}s")
                return True
            last = body[:60].replace("\n", " ")
        except (urllib.error.URLError, OSError, ValueError) as e:
            # ValueError covers a malformed provider-reported URI — record it and keep
            # polling; the timeout path classifies it, rather than aborting the check.
            last = str(e)[:60]
        time.sleep(6)
    print(f"  {RED}ingress not reachable within {int(cap_s)}s{RESET} (last: {last!r})")
    # Cap exceeded → FAIL. Classify slow-vs-stuck WITHOUT changing that verdict.
    _record_ingress_timeout(dseq, uri, last, diag, cap_s)
    return False


def _classify_served(body: str | None, new_token: str) -> str:
    """What the ingress was serving at the timeout instant: 'new' (the update is
    live — a race we lost), 'old' (serving prior content, cutover pending), 'none'
    (empty body) or 'unreachable' (fetch raised)."""
    if body is None:
        return "unreachable"
    if new_token in body:
        return "new"
    if not body.strip():
        return "none"
    return "old"


def _probe_in_pod_marker(dseq: str, expected_token: str) -> str:
    """Best-effort: exec into the container and read the SMOKE_MARKER env the update
    set. This is the ONE signal that splits the two look-alike update-timeout causes:
    'new' => the new revision reached the pod, so a still-stale ingress is a routing
    lag; 'old' => the update never propagated to the container; 'unreachable' => exec
    failed (a flaky exec must never be mistaken for a real signal). Diagnostic-only."""
    try:
        r = _run(
            [
                "uv",
                "run",
                "just-akash",
                "exec",
                "printenv SMOKE_MARKER",
                "--dseq",
                dseq,
                "--transport",
                "lease-shell",
            ],
            timeout=45,
        )
    except Exception:  # noqa: BLE001 — a diagnostic probe must never raise
        return "unreachable"
    if r.returncode != 0:
        return "unreachable"
    out = (r.stdout or "").strip()
    if not out:
        # rc=0 with empty stdout is the exec cold-stdout race (fixed in v1.17.0, but
        # still possible on an un-upgraded path) — a flaky read, NOT proof the env is
        # old. Never let it masquerade as a real 'old'/stale-update signal.
        return "unreachable"
    return "new" if expected_token in out else "old"


def _observe_after_cap(probe, window_s: float = POST_CAP_OBSERVE_S) -> tuple[str, int | None]:
    """After a check's cap has expired (verdict is already FAIL), keep polling for up
    to ``window_s`` to classify SLOW vs STUCK. Returns ('arrived', <seconds into the
    post-cap window>) the moment ``probe()`` is truthy, else ('never', None). Bounded
    and diagnostic-only — it never changes the caller's verdict, and a raising probe
    is swallowed so the classification itself can never fail the run."""
    if window_s <= 0:
        return ("never", None)
    start = time.monotonic()
    while time.monotonic() - start < window_s:
        try:
            if probe():
                return ("arrived", int(time.monotonic() - start))
        except Exception:  # noqa: BLE001 — a diagnostic probe must never raise
            pass
        # Recompute the remaining time AFTER probe() (which may itself be slow) and
        # clamp to [0, 6]: never overshoot a short window by a full poll interval,
        # and never pass a negative duration to sleep() if the probe outlasts it.
        time.sleep(max(0.0, min(6.0, window_s - (time.monotonic() - start))))
    return ("never", None)


def _record_update_timeout(
    dseq: str, uri: str, token: str, last_body: str | None, diag: dict | None
) -> None:
    """Classify + report an update-cutover timeout (verdict already FAIL). Populates
    ``diag`` for telemetry and prints one self-explaining line. Read it as:
    eventual=arrived => SLOW (cap too tight, widen); eventual=never + in_pod_marker=new
    => ingress routing STUCK; eventual=never + in_pod_marker=old => update never reached
    the pod (STUCK, deeper). Never flips the verdict."""
    served = _classify_served(last_body, token)
    try:
        avail = _service_availability(dseq)
    except Exception:  # noqa: BLE001 — one failing probe must not abort the classification
        avail = None
    service = f"{avail[0]}/{avail[1]}" if avail else None
    in_pod = _probe_in_pod_marker(dseq, token)
    eventual, after_s = _observe_after_cap(lambda: token in _fetch(uri))
    if diag is not None:
        diag.update(
            {
                "fail_cap_s": int(INGRESS_CAP_S),
                "body_at_timeout": served,
                "service_at_timeout": service,
                "in_pod_marker": in_pod,
                "eventual": eventual,
                "eventual_after_s": after_s,
            }
        )
    print(
        f"  update slow-vs-stuck: served={served} service={service or 'unknown'} "
        f"in_pod_marker={in_pod} eventual={eventual}{_post_cap_tail(after_s)}"
    )


def _post_cap_tail(after_s: int | None) -> str:
    """One-line suffix noting when (if) the resource arrived in the post-cap window."""
    if after_s is None:
        return ""
    return f" (arrived {after_s}s into the {int(POST_CAP_OBSERVE_S)}s post-cap window)"


def _availability_ready(dseq: str) -> bool:
    """Exception-safe: is the lease service reporting >=1 ready replica right now?"""
    try:
        a = _service_availability(dseq)
    except Exception:  # noqa: BLE001 — a diagnostic probe must never raise
        return False
    return a is not None and a[0] >= 1


def _exec_works(dseq: str) -> bool:
    """Exception-safe one-shot: does a lease-shell exec round-trip a marker? Treats an
    rc=0-but-empty-stdout (the cold-stdout race) as NOT working, so a flaky read is
    never mistaken for a live container."""
    try:
        r = _run(
            [
                "uv",
                "run",
                "just-akash",
                "exec",
                "echo ready",
                "--dseq",
                dseq,
                "--transport",
                "lease-shell",
            ],
            timeout=25,
        )
    except Exception:  # noqa: BLE001 — a diagnostic probe must never raise
        return False
    return r.returncode == 0 and "ready" in (r.stdout or "").strip()


def _record_ready_timeout(dseq: str, diag: dict | None, cap_s: float = READY_CAP_S) -> None:
    """Classify a readiness timeout (verdict already FAIL): SLOW (the container becomes
    ready within the post-cap window → the cap was too tight) vs STUCK (never → a
    genuine defect: a dead lease, an unschedulable pod, or a container that never
    serves). Every probe is exception-isolated; the verdict never changes."""
    try:
        dead = _deployment_dead(dseq)
    except Exception:  # noqa: BLE001 — one failing probe must not abort the classification
        dead = False
    avail = None
    try:
        avail = _service_availability(dseq)
    except Exception:  # noqa: BLE001
        avail = None
    service = f"{avail[0]}/{avail[1]}" if avail else None
    exec_state = "ok" if _exec_works(dseq) else "unreachable"
    # Cheap eventual-probe: availability only (an exec every 6s would overlap its own
    # 25s timeout). The one-shot exec above already snapshots the exec path.
    eventual, after_s = _observe_after_cap(lambda: _availability_ready(dseq))
    if eventual == "never" and exec_state == "ok":
        # Availability never populated but exec works => the container IS up; the
        # readiness signal, not the container, was the laggard. Record it as arrived.
        eventual, after_s = "arrived", 0
    if diag is not None:
        diag.update(
            {
                "fail_cap_s": int(cap_s),
                "service_at_timeout": service,
                "dead_at_timeout": dead,
                "exec_at_timeout": exec_state,
                "eventual": eventual,
                "eventual_after_s": after_s,
            }
        )
    print(
        f"  ready slow-vs-stuck: service={service or 'unknown'} dead={dead} "
        f"exec={exec_state} eventual={eventual}{_post_cap_tail(after_s)}"
    )


def _record_ingress_timeout(
    dseq: str, uri: str, last: str, diag: dict | None, cap_s: float = INGRESS_CAP_S
) -> None:
    """Classify an initial-ingress timeout (verdict already FAIL): SLOW (the marker
    routes within the post-cap window → route propagation was just slow) vs STUCK
    (never). Records the lease service state + last error so a genuine backend failure
    is distinguishable from pure routing lag. Never flips the verdict."""
    avail = None
    try:
        avail = _service_availability(dseq)
    except Exception:  # noqa: BLE001
        avail = None
    service = f"{avail[0]}/{avail[1]}" if avail else None
    eventual, after_s = _observe_after_cap(lambda: INGRESS_BASELINE in _fetch(uri))
    if diag is not None:
        diag.update(
            {
                "fail_cap_s": int(cap_s),
                "service_at_timeout": service,
                "last_at_timeout": last or None,
                "eventual": eventual,
                "eventual_after_s": after_s,
            }
        )
    print(
        f"  ingress slow-vs-stuck: service={service or 'unknown'} "
        f"eventual={eventual}{_post_cap_tail(after_s)}"
    )


def _check_update(dseq: str, sdl_path: str, uri: str, diag: dict | None = None) -> bool:
    """In-place manifest update: change the served marker and confirm the new
    revision goes live at the same ingress (lease preserved).

    On a timeout the verdict stays FAIL, but before returning we classify WHY —
    slow-vs-stuck, and routing-lag-vs-stale-update — so the failure self-explains in
    the run log + telemetry and any later cap change is data-driven, not a guess. The
    diagnostics never flip the verdict: a genuine provider defect must stay visible."""
    token = f"probe-updated-{dseq[-6:]}"
    r = _run(
        [
            "uv",
            "run",
            "just-akash",
            "update",
            "--dseq",
            dseq,
            "--sdl",
            sdl_path,
            "--env",
            f"SMOKE_MARKER={token}",
        ],
        timeout=120,
    )
    if r.returncode != 0:
        err = " ".join((r.stderr or r.stdout or "").split())
        # the error is at the END of the command's log (openmix-me5w: the head was all
        # "STEP 1: Preparing SDL", and the reason was cut off)
        shown = err if len(err) <= 400 else f"…{err[-400:]}"
        print(f"  update command failed (rc={r.returncode}): {shown}")
        if diag is not None:
            diag["fail_mode"] = "update_command"
        return False
    # The container restarts (and reinstalls its packages), so give it room —
    # same generous cap as the initial ingress check — before the new marker
    # appears at the ingress.
    start = time.monotonic()
    last: str | None = None
    while time.monotonic() - start < INGRESS_CAP_S:
        try:
            last = _fetch(uri)
            if token in last:
                print(f"  update live at ingress after {int(time.monotonic() - start)}s")
                return True
        except (urllib.error.URLError, OSError, ValueError):
            # ValueError covers a malformed provider-reported URI — treat as a
            # transient unreachable and keep polling; the timeout path classifies it.
            last = None
        time.sleep(6)
    # Cap exceeded → FAIL. Classify slow-vs-stuck WITHOUT changing that verdict.
    _record_update_timeout(dseq, uri, token, last, diag)
    return False


# ── --volume-proof: the opt-in persistent-volume update check ────────────
#
# Default off, so the daily smoke is untouched. One throwaway lease: the usual
# probe plus a small PERSISTENT volume (class beta3, 1Gi) at /data. Phases,
# riskiest last:
#   write-files  a marker file + a 200 MB file are written to /data over the
#                same lease-shell exec the smoke already uses; their sha256 are
#                recorded (an empty readback is unknown, never a pass)
#   good-update  in-place update with a changed marker: the files are still
#                there with the same sha256 (a lost file fails), the new marker
#                serves, and the tick gap across the cutover is measured from
#                the ticks file (not measurable is unknown, never a pass)
#   bad-update   update to a container that cannot start (args exit 1):
#                status, events, and how long the marker that was live kept
#                serving are recorded
#   rollback     update back to the good SDL: time to serving again, files
#                still there
#   close        the hard end: the close is verified by reading the
#                deployment's state back (a closed deployment is the only
#                pass; any other or unread state, or an unverified destroy,
#                fails loudly)
# One JSON result (phase rows like the smoke's feature rows, plus timings) is
# written to --vp-result-file. The run is bounded by a 2 h wall budget enforced
# in the tool itself (the deadline is checked between steps and inside every
# wait), so the run stops itself.
VP_BASELINE = "vp-baseline"
VP_UPDATED = "vp-updated"

VP_MARKER_PATH = "/data/vp-marker"
VP_MARKER_CONTENT = "vp-marker-1"
VP_PAYLOAD_PATH = "/data/vp-payload.bin"
VP_PAYLOAD_MB = 200
VP_TICKS_PATH = "/data/ticks.log"

VP_READY_CAP_S = float(os.environ.get("SMOKE_VP_READY_CAP_S", "240"))
VP_CUTOVER_CAP_S = float(os.environ.get("SMOKE_VP_CUTOVER_CAP_S", "300"))
VP_BAD_WATCH_S = float(os.environ.get("SMOKE_VP_BAD_WATCH_S", "300"))
VP_ROLLBACK_CAP_S = float(os.environ.get("SMOKE_VP_ROLLBACK_CAP_S", "600"))
VP_READ_ATTEMPTS = int(os.environ.get("SMOKE_VP_READ_ATTEMPTS", "3"))
VP_READ_BACKOFF_S = float(os.environ.get("SMOKE_VP_READ_BACKOFF_S", "2"))
VP_TICK_WAIT_S = float(os.environ.get("SMOKE_VP_TICK_WAIT_S", "60"))
VP_BAD_FETCH_FAILURES = int(os.environ.get("SMOKE_VP_BAD_FETCH_FAILURES", "3"))

# The readback's per-file marker for an absent file: a definitive answer (the
# caller FAILs it), not an unknown.
_VP_MISSING = "MISSING"

# The hard end: a 2 h wall budget in the tool, and the close verified at the
# end (only a read-confirmed closed deployment passes).
VP_RUNTIME_LIMIT_S = 2 * 3600
# Leave room for owner lookup, destroy retries, settlement and the final read.
VP_CLOSE_RESERVE_S = 15 * 60
# One state lookup after a destroy that exceeded the run budget.
VP_LATE_CLOSE_READ_S = 120
VP_LATE_REPORT_S = 60

VP_PHASES = [
    "deploy",
    "ready",
    "write-files",
    "good-update",
    "bad-update",
    "rollback",
    "close",
]

# _deploy's refusal notes, read the same way the daily smoke reads them.
# RECEIPT_UNKNOWN is unknown (an unknown deployment may exist: never a pass);
# everything else that returns no dseq is a skip, not a provider verdict.
_VP_DEPLOY_NOTES = {
    "no-bid": "NO-BID",
    "no-credit": "NO-CREDIT",
    "no-auth": "NO-AUTH",
    "bid-index-lag": "BID-INDEX-LAG",
    "no-bid-unverified": "NO-BID-UNVERIFIED",
    "receipt-unknown": "UNKNOWN",
}


def _vp_bad_sdl(good_sdl: str) -> str:
    """The VP probe whose start command exits immediately (the bad update):
    same image, volume, mount and ticker -- only the args change."""
    head, sep, tail = good_sdl.partition("\nprofiles:")
    if not sep:
        raise ValueError("probe SDL: profiles section not found")
    before, args_sep, rest = head.partition("\n    args:")
    if not args_sep:
        raise ValueError("probe SDL: args block not found")
    # The args block is the last service key before the params block; the
    # params (the /data mount) must stay: the bad container holds the same
    # volume, it just cannot start.
    _, params_sep, params = rest.partition("\n    params:")
    params_block = ("\n    params:" + params) if params_sep else ""
    return (
        before
        + "\n    args:\n      - sh\n      - -c\n      - exit 1"
        + params_block
        + "\nprofiles:"
        + tail
    )


def _vp_within_budget(run_start: float, now: float | None = None) -> bool:
    """The run must fit the 2 h wall budget (the hard end)."""
    now = time.monotonic() if now is None else now
    return now - run_start <= VP_RUNTIME_LIMIT_S


def _vp_timeout(limit: int, deadline: float | None) -> int:
    """Whole seconds left for one call. Zero means do not start it."""
    if deadline is None:
        return limit
    return max(0, min(limit, int(deadline - time.monotonic())))


def _vp_sleep(delay: float, deadline: float | None) -> None:
    if deadline is not None:
        delay = min(delay, deadline - time.monotonic())
    if delay > 0:
        time.sleep(delay)


class _VPReadExpired(BaseException):
    """Escape even the API helpers that catch all ordinary read errors."""


def _vp_call_until(end: float, read, *args, mandatory=False, **kwargs):
    """Bound a blocking call. Only destruction must still run after expiry."""

    def expired(signum, frame):
        raise _VPReadExpired

    remaining = end - time.monotonic()
    if remaining <= 0:
        return read(*args, **kwargs) if mandatory else None
    previous = signal.signal(signal.SIGALRM, expired)
    armed = True
    try:
        signal.setitimer(signal.ITIMER_REAL, remaining)
        value = read(*args, **kwargs)
        signal.setitimer(signal.ITIMER_REAL, 0)
        armed = False
        return value
    except _VPReadExpired:
        if not mandatory:
            return None
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous if previous is not None else signal.SIG_DFL)
    # The alarm interrupted cleanup. Recover outside the proof budget.
    return read(*args, **kwargs)


def _vp_read_until(end: float, read, *args, **kwargs):
    value = _vp_call_until(end, read, *args, **kwargs)
    return value if time.monotonic() < end else None


def _vp_fetch(uri: str, timeout: int, end: float) -> str:
    limit = min(end, time.monotonic() + timeout)
    try:
        body = _vp_read_until(limit, _fetch, uri, timeout=timeout)
    except urllib.error.HTTPError as e:
        if time.monotonic() >= limit:
            raise TimeoutError("ingress read expired") from e
        raise
    if body is None:
        raise TimeoutError("ingress read expired")
    return body


def _vp_ready_until(
    dseq: str, end: float, deadline: float, cap_s: float, diag: dict | None
) -> bool:
    """Keep the proof's readiness checks inside both the phase and run limits."""
    _vp_sleep(6, end)
    last_probe = 0.0
    while time.monotonic() < end:
        if _vp_read_until(end, _dead_state, dseq) is not None:
            return False
        avail = _vp_read_until(end, _service_availability, dseq)
        if avail is not None and avail[0] >= 1:
            return True
        now = time.monotonic()
        timeout = _vp_timeout(25, end)
        if timeout and now - last_probe >= 30:
            last_probe = now
            r = _vp_exec(dseq, "echo ready", timeout=timeout)
            if r is not None and r.returncode == 0 and "ready" in (r.stdout or ""):
                return time.monotonic() < end
        _vp_sleep(6, end)
    if deadline - time.monotonic() >= POST_CAP_OBSERVE_S + 25:
        _vp_read_until(deadline, _record_ready_timeout, dseq, diag, cap_s)
    return False


def _vp_attempts(limit: int, deadline: float | None):
    """Recompute the available timeout after each retry delay."""
    for attempt in range(VP_READ_ATTEMPTS):
        if attempt:
            _vp_sleep(VP_READ_BACKOFF_S, deadline)
        timeout = _vp_timeout(limit, deadline)
        if not timeout:
            return
        yield timeout


def _vp_exec(dseq: str, command: str, timeout: int = 60) -> subprocess.CompletedProcess | None:
    """One lease-shell exec (the same transport the smoke's checks use). None on
    a subprocess-level failure (timeout/OSError): the answer is unknown, never a
    pass."""
    try:
        return _run(
            [
                "uv",
                "run",
                "just-akash",
                "exec",
                command,
                "--dseq",
                dseq,
                "--transport",
                "lease-shell",
            ],
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError) as e:
        # A transport failure is unknown, not a verdict: log what broke, then
        # the caller retries or re-reads (an empty answer is never a pass).
        print(
            f"  {YELLOW}volume-proof: exec failed: {type(e).__name__}: "
            f"{error_text(e)[:120]} — unknown{RESET}"
        )
        return None


def _vp_write(dseq: str, command: str, timeout: int = 120, deadline: float | None = None) -> str:
    """Run a lease-shell write command, retrying a failed round-trip. Returns
    'ok' (rc=0), 'failed' (a definitive nonzero rc on the last attempt) or
    'unknown' (no usable answer). The write itself produces no output: the
    readback (the sha256s) is the verification."""
    last = "unknown"
    for remaining in _vp_attempts(timeout, deadline):
        r = _vp_exec(dseq, command, timeout=remaining)
        if deadline is not None and time.monotonic() >= deadline:
            return "unknown"
        if r is None:
            last = "unknown"
        elif r.returncode == 0:
            return "ok"
        else:
            last = "failed"
    return last


def _vp_parse_shas(out: str) -> dict | None:
    """Parse the readback for exactly the two volume files: a sha256 line per
    present file, or a 'MISSING <path>' line per absent one (a definitive
    answer). None when a file is not accounted for (unusable answer)."""
    want = {VP_MARKER_PATH: "marker", VP_PAYLOAD_PATH: "payload"}
    found: dict[str, str] = {}
    for line in (out or "").splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        digest, path = parts[0], parts[-1]
        key = want.get(path)
        if key is None or key in found:
            continue
        if digest == _VP_MISSING:
            found[key] = _VP_MISSING
        elif re.fullmatch(r"[0-9a-f]{64}", digest):
            found[key] = digest
    return found if len(found) == 2 else None


def _vp_read_shas(dseq: str, deadline: float | None = None) -> dict | None:
    """The readback of both volume files (a sha256 per present file, MISSING
    per absent one), or None when the answer is unusable (unknown, never a
    pass): re-read up to VP_READ_ATTEMPTS times. A definitive answer (both
    files accounted for) is returned as-is, even when a file is missing."""
    # The lease-shell argv has no shell: the per-file logic rides in sh -c. The
    # script is shlex.quote()d so the whole command splits cleanly back to
    # [sh, -c, <script>] (an unbalanced hand-placed quote would raise in the
    # transport). The script always exits 0 so an absent file reads as
    # MISSING, not rc 1.
    script = (
        "for f in " + VP_MARKER_PATH + " " + VP_PAYLOAD_PATH + "; do "
        'if [ -f "$f" ]; then sha256sum "$f"; else echo "MISSING $f"; fi; done'
    )
    command = "sh -c " + shlex.quote(script)
    for timeout in _vp_attempts(120, deadline):
        r = _vp_exec(dseq, command, timeout=timeout)
        if deadline is not None and time.monotonic() >= deadline:
            return None
        if r is not None and r.returncode == 0:
            shas = _vp_parse_shas(r.stdout or "")
            if shas:
                return shas
    return None


def _vp_read_ticks(dseq: str, deadline: float | None = None) -> list[tuple[int, str]] | None:
    """The probe's ticks file (one line per second: the epoch seconds and the
    boot's random id), or None when it cannot be read (unknown, never a pass)."""
    for timeout in _vp_attempts(60, deadline):
        r = _vp_exec(dseq, f"cat {VP_TICKS_PATH}", timeout=timeout)
        if deadline is not None and time.monotonic() >= deadline:
            return None
        if r is not None and r.returncode == 0:
            ticks = []
            for line in (r.stdout or "").splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[0].isdigit() and len(parts[0]) >= 9:
                    ticks.append((int(parts[0]), parts[1]))
            if ticks:
                return ticks
    return None


def _vp_current_boot(
    dseq: str, deadline: float | None = None, seen_boots: set[str] | None = None
) -> str | None:
    """Read the baseline boot, or None if the log is missing or ambiguous."""
    ticks = _vp_read_ticks(dseq, deadline=deadline)
    if not ticks:
        return None
    if seen_boots is not None:
        seen_boots.update(bid for _, bid in ticks)
    return _vp_serving_boot(ticks)


def _vp_tick_gap(ticks: list[int] | None) -> int | None:
    """Largest gap between consecutive ticks, in seconds. 1 = no gap; more =
    the silent seconds between the old and the new container. None = not
    measurable (fewer than two ticks / unknown)."""
    if not ticks or len(ticks) < 2:
        return None
    return max(ticks[i + 1] - ticks[i] for i in range(len(ticks) - 1))


def _vp_next_boot(ticks: list[tuple[int, str]], old_boot: str) -> str | None:
    """Order boots by first appearance in the log, including overlapping boots."""
    boots = iter(dict.fromkeys(bid for _, bid in ticks))
    for bid in boots:
        if bid == old_boot:
            return next(boots, None)
    return None


def _vp_serving_boot(ticks: list[tuple[int, str]], old_boot: str | None = None) -> str | None:
    """Ignore overlap with the old boot. Interleaved successors are ambiguous."""
    seen: set[str] = set()
    serving = None
    for _, bid in ticks:
        if (old_boot is None or old_boot in seen) and bid != old_boot and bid != serving:
            if bid in seen:
                return None
            serving = bid
        seen.add(bid)
    return serving


def _vp_tick_gap_across(ticks: list[tuple[int, str]] | None, old_boot: str | None) -> int | None:
    """The silent seconds across a cutover: the OLD boot's last tick to the
    first tick of the boot that started after it (the new container). Not from
    the update's send time (the old container keeps ticking after it), and not
    to an earlier boot's ticks. None when the old boot never ticked or no later
    boot ever did (not measurable: never a pass)."""
    if not ticks or old_boot is None:
        return None
    new_boot = _vp_next_boot(ticks, old_boot)
    if new_boot is None:
        return None
    old_last = max(epoch for epoch, bid in ticks if bid == old_boot)
    new_first = next(epoch for epoch, bid in ticks if bid == new_boot)
    return new_first - old_last


def _vp_wait_new_boot(
    dseq: str,
    old_boot: str,
    cap_s: float,
    deadline: float | None = None,
    seen_boots: set[str] | None = None,
) -> list[tuple[int, str]] | None:
    """Poll the ticks file until the new boot's first tick appears: a tick
    from a boot that started AFTER ``old_boot``, even if their ticks overlap.
    An EARLIER boot's ticks do not end the wait -- on a rollback the
    append-only file still holds the first boot's ticks. Returns the most
    recent ticks read -- a later-boot tick is present only when the new
    container has ticked -- or None when the file was never readable
    (unknown, never a pass). A file that only ever holds the old boot's (and
    earlier boots') ticks times out: the new container never ticked, which
    the caller fails (never a pass)."""
    t0 = time.monotonic()
    end = t0 + cap_s
    if deadline is not None:
        end = min(end, deadline)
    last = None
    while time.monotonic() < end:
        ticks = _vp_read_ticks(dseq, deadline=end)
        if time.monotonic() >= end:
            break
        if ticks is not None:
            if seen_boots:
                ticks = [(t, b) for t, b in ticks if b == old_boot or b not in seen_boots]
            last = ticks
            if _vp_tick_gap_across(ticks, old_boot) is not None:
                return ticks
        _vp_sleep(5, end)
    return last


def _vp_wait_serving(
    uri: str, marker: str, t0: float, cap_s: float, deadline: float | None = None
) -> float | None:
    """Seconds from ``t0`` (set when the update command is sent) until the
    ingress serves ``marker``, or None past the cap (or the run deadline)."""
    end = t0 + cap_s
    if deadline is not None:
        end = min(end, deadline)
    while timeout := _vp_timeout(10, end):
        try:
            if marker in _vp_fetch(uri, timeout, end):
                now = time.monotonic()
                return now - t0 if now < end else None
        except (urllib.error.URLError, OSError, ValueError):
            pass
        _vp_sleep(5, end)
    return None


def _vp_status(dseq: str, deadline: float | None = None) -> str:
    """The lease status word (Console read), or 'unknown' (unknown is never a
    pass)."""
    timeout = _vp_timeout(30, deadline)
    if not timeout:
        return "unknown"
    try:
        cmd = ["uv", "run", "just-akash", "status", "--dseq", dseq, "--json"]
        r = _run(cmd, timeout=timeout)
        st = json.loads(r.stdout or "{}")
    except (subprocess.TimeoutExpired, OSError, ValueError, json.JSONDecodeError) as e:
        # A read error is unknown, not a verdict: log what broke; the caller
        # treats the sentinel as "not yet", never as a pass.
        print(
            f"  {YELLOW}volume-proof: status read failed: {type(e).__name__}: "
            f"{error_text(e)[:120]} — unknown{RESET}"
        )
        return "unknown"
    state = st.get("status") if isinstance(st, dict) else None
    return state if isinstance(state, str) and state else "unknown"


_VP_EVENT_REASONS = frozenset(
    {
        "Scheduled",
        "Pulling",
        "Pulled",
        "Created",
        "Started",
        "Killing",
        "BackOff",
        "Failed",
        "FailedMount",
        "FailedScheduling",
        "Unhealthy",
        "OOMKilled",
        "Evicted",
        "Preempting",
        "ErrImagePull",
        "ImagePullBackOff",
    }
)


def _vp_events(dseq: str, duration: int = 15, deadline: float | None = None) -> list[str]:
    """A bounded tail of kube events (what names the failure). Best-effort:
    [] on any failure — an empty events record is evidence in itself."""
    timeout = _vp_timeout(duration + 25, deadline)
    if not timeout:
        return []
    try:
        r = _run(
            [
                "uv",
                "run",
                "just-akash",
                "events",
                "--dseq",
                dseq,
                "--duration",
                str(min(duration, timeout)),
            ],
            timeout=timeout,
        )
    except (subprocess.TimeoutExpired, OSError, ValueError) as e:
        # A capture failure is an empty transcript, not a verdict: log it.
        print(
            f"  {YELLOW}volume-proof: events capture failed: {type(e).__name__}: "
            f"{error_text(e)[:120]}{RESET}"
        )
        return []
    if r.returncode != 0:
        return []
    # Event text can name a node host: keep only known reason words, never the text.
    words = set(re.findall(r"[A-Za-z]+", r.stdout or ""))
    return sorted(words & _VP_EVENT_REASONS)


def _expected_marker_sha() -> str:
    """The known sha256 of the exact bytes written to the marker file."""
    return hashlib.sha256(VP_MARKER_CONTENT.encode()).hexdigest()


def _expected_payload_sha() -> str:
    """The known sha256 of the payload (200 MB of zeros), streamed."""
    h = hashlib.sha256()
    chunk = b"\0" * (1024 * 1024)
    for _ in range(VP_PAYLOAD_MB):
        h.update(chunk)
    return h.hexdigest()


def _vp_write_files(dseq: str, deadline: float | None = None) -> tuple[str, dict]:
    """Write the marker + the 200 MB payload to /data over lease-shell exec
    (the shell syntax rides in sh -c: the argv path has no shell), then read
    both back. The readback is checked against the known sums of the exact
    bytes written (an empty or rewritten file is not a pass). Returns
    (outcome, extra)."""
    marker_w = _vp_write(
        dseq, f"sh -c 'printf %s {VP_MARKER_CONTENT} > {VP_MARKER_PATH}'", deadline=deadline
    )
    if marker_w == "failed":
        return "FAIL", {}
    if marker_w == "unknown":
        return "UNKNOWN", {}
    payload_w = _vp_write(
        dseq,
        f"sh -c 'dd if=/dev/zero bs=1M count={VP_PAYLOAD_MB} of={VP_PAYLOAD_PATH}'",
        timeout=180,
        deadline=deadline,
    )
    if payload_w == "failed":
        return "FAIL", {}
    if payload_w == "unknown":
        return "UNKNOWN", {}
    _vp_write(dseq, "sync", deadline=deadline)
    shas = _vp_read_shas(dseq, deadline=deadline)
    if shas is None:
        return "UNKNOWN", {}
    lost = [k for k in ("marker", "payload") if shas[k] == _VP_MISSING]
    if lost:
        return "FAIL", {"lost_files": lost}
    # A readback that is not the known sum of the bytes we wrote is a failure:
    # an empty (or rewritten) file is not a pass.
    if shas["marker"] != _expected_marker_sha() or shas["payload"] != _expected_payload_sha():
        return "FAIL", {
            "sums_mismatch": True,
            "marker_sha256": shas["marker"],
            "payload_sha256": shas["payload"],
        }
    return (
        "PASS",
        {
            "marker_sha256": shas["marker"],
            "payload_sha256": shas["payload"],
            "payload_mb": VP_PAYLOAD_MB,
        },
    )


def _vp_send_update(
    dseq: str, sdl: str, deadline: float | None
) -> subprocess.CompletedProcess | None:
    timeout = _vp_timeout(120, deadline)
    if not timeout:
        return None
    return _run(
        ["uv", "run", "just-akash", "update", "--dseq", dseq, "--sdl", sdl],
        timeout=timeout,
    )


def _vp_good_update(
    dseq: str,
    updated_sdl: str,
    uri: str,
    shas: dict,
    cap_s: float = VP_CUTOVER_CAP_S,
    deadline: float | None = None,
    seen_boots: set[str] | None = None,
) -> tuple[str, dict]:
    """The in-place update with the changed marker: the new marker serves
    (timed from the command), the volume files are still there with the same
    sha256 (a lost file is a FAIL), and the tick gap across THIS update is
    measured (the new container never ticking is a fail; an unreadable ticks
    file is an unknown; never a pass). Returns (outcome, extra)."""
    # The boot serving now (its ticks' id): the gap is measured from ITS last
    # tick to the new boot's first, not from the update's send time (the old
    # container keeps ticking after the send).
    old_boot = _vp_current_boot(dseq, deadline=deadline, seen_boots=seen_boots)
    t0 = time.monotonic()
    r = _vp_send_update(dseq, updated_sdl, deadline)
    if r is None:
        return "UNKNOWN", {"cutover_s": None}
    if r.returncode != 0:
        err = " ".join((r.stderr or r.stdout or "").split())
        err = _SECRETISH.sub("<redacted>", err)
        shown = err if len(err) <= 400 else f"…{err[-400:]}"
        print(f"  good-update: update command failed (rc={r.returncode}): {shown}")
        return "FAIL", {"cutover_s": None}
    cutover = _vp_wait_serving(uri, VP_UPDATED, t0, cap_s, deadline=deadline)
    if cutover is None:
        print(f"  {RED}good-update: new marker not served within {int(cap_s)}s{RESET}")
        return "FAIL", {"cutover_s": None}
    new_shas = _vp_read_shas(dseq, deadline=deadline)
    if new_shas is None:
        print(f"  {RED}good-update: volume files unreadable after the update (unknown){RESET}")
        return "UNKNOWN", {"cutover_s": round(cutover, 1)}
    lost = [k for k in ("marker", "payload") if new_shas[k] == _VP_MISSING]
    intact = new_shas == shas
    extra = {
        "cutover_s": round(cutover, 1),
        "files_intact": intact,
        "marker_sha256": new_shas["marker"],
        "payload_sha256": new_shas["payload"],
    }
    if lost:
        print(f"  {RED}good-update: volume files LOST after the update ({', '.join(lost)}){RESET}")
        return "FAIL", extra
    if not intact:
        print(f"  {RED}good-update: volume files CHANGED after the update{RESET}")
        return "FAIL", extra
    # The tick gap across THIS update: wait for the new boot's first tick. The
    # old container keeps ticking after the update is sent, so the gap is from
    # the old boot's last tick to the new boot's first, never from the send time.
    if old_boot is None:
        extra["tick_gap_s"] = None
        print(f"  {YELLOW}good-update: the serving boot could not be read — unknown{RESET}")
        return "UNKNOWN", extra
    ticks = _vp_wait_new_boot(dseq, old_boot, VP_TICK_WAIT_S, deadline=deadline)
    if ticks is None:
        extra["tick_gap_s"] = None
        print(f"  {YELLOW}good-update: the ticks file was never readable — unknown{RESET}")
        return "UNKNOWN", extra
    gap = _vp_tick_gap_across(ticks, old_boot)
    extra["tick_gap_s"] = gap
    if gap is None:
        print(f"  {RED}good-update: the new container never ticked — fail{RESET}")
        return "FAIL", extra
    if seen_boots is not None:
        seen_boots.update(bid for _, bid in ticks)
    extra["serving_boot"] = _vp_serving_boot(ticks, old_boot)
    if extra["serving_boot"] is None:
        extra["tick_gap_s"] = None
        return "UNKNOWN", extra
    print(f"  good-update: new marker served after {int(cutover)}s, files intact, tick gap {gap}s")
    return "PASS", extra


def _vp_bad_update(
    dseq: str,
    bad_sdl: str,
    uri: str,
    watch_s: float = VP_BAD_WATCH_S,
    deadline: float | None = None,
    seen_boots: set[str] | None = None,
) -> tuple[str, dict]:
    """The update to a container that cannot start. An OBSERVATION (RECORDED,
    or UNKNOWN): status, events, and how long the LIVE marker kept serving.
    The live marker is READ (fetched) just before the update is sent, not
    inferred from the good update's outcome. A 502/503 from the ingress is an
    ANSWER (the marker is not served): several in a row are an observed stop,
    a single one is not. A timeout or a refused connection is not an answer:
    only a run of those leaves the marker unread. A watch that never read the
    ingress at all is unknown, never a recorded 0 s (an unread value is never
    a pass)."""
    # The marker the serving container is answering with right now: read it.
    timeout = _vp_timeout(10, deadline)
    if not timeout:
        return "UNKNOWN", {"status": "unknown", "old_marker_serving_s": None}
    try:
        body = _vp_fetch(uri, timeout, deadline) if deadline is not None else _fetch(uri)
    except (urllib.error.URLError, OSError, ValueError):
        print(f"  {YELLOW}bad-update: the live marker could not be read — unknown{RESET}")
        return "UNKNOWN", {"status": "unknown", "old_marker_serving_s": None}
    if VP_UPDATED in body:
        old_marker = VP_UPDATED
    elif VP_BASELINE in body:
        old_marker = VP_BASELINE
    else:
        print(f"  {YELLOW}bad-update: the serving marker is not a known one — unknown{RESET}")
        return "UNKNOWN", {"status": "unknown", "old_marker_serving_s": None}
    t0 = time.monotonic()
    r = _vp_send_update(dseq, bad_sdl, deadline)
    if r is None:
        return "UNKNOWN", {"status": "unknown", "old_marker_serving_s": None}
    if r.returncode != 0:
        print(f"  {YELLOW}bad-update: update command failed (rc={r.returncode}) — unknown{RESET}")
        return "UNKNOWN", {"status": "unknown", "old_marker_serving_s": None}
    # How long does the live marker keep serving after the bad update is sent?
    # A successful read is definitive (the marker is there or gone); a run of
    # consecutive 5xx is an observed stop. A single 5xx, a non-5xx answer, or
    # a transport error proves nothing on its own and sets no serving time.
    read_after = False
    old_serving_s = 0.0
    failed = 0  # consecutive transport errors (not an answer)
    http_failed = 0  # consecutive 5xx answers ("the marker is not served")
    end = t0 + watch_s
    if deadline is not None:
        end = min(end, deadline)
    while timeout := _vp_timeout(10, end):
        try:
            body = _vp_fetch(uri, timeout, end) if deadline is not None else _fetch(uri)
        except urllib.error.HTTPError as e:
            if 500 <= e.code <= 599:
                # A 5xx is an ANSWER from the ingress: the marker is not
                # served. A single one is not a stop and sets nothing; only
                # a run of them is an observed stop (record the stop, never
                # a pass).
                http_failed += 1
                failed = 0
                if http_failed >= VP_BAD_FETCH_FAILURES:
                    read_after = True
                    break
                _vp_sleep(5, end)
                continue
            # A non-5xx (a 401/404) is not an answer that the marker stopped
            # serving: it proves nothing, so count it like a transport error
            # (a run of non-answers leaves the marker unread -- unknown).
            http_failed = 0
            failed += 1
            if failed >= VP_BAD_FETCH_FAILURES:
                break
            _vp_sleep(5, end)
            continue
        except (urllib.error.URLError, OSError, ValueError):
            # A timeout / refused connection is NOT an answer: only a run of
            # these leaves the marker unread (unknown, never a recorded 0 s).
            http_failed = 0
            failed += 1
            if failed >= VP_BAD_FETCH_FAILURES:
                break
            _vp_sleep(5, end)
            continue
        # A successful read: a definitive answer (the marker is there or gone).
        failed = 0
        http_failed = 0
        read_after = True
        if old_marker in body:
            old_serving_s = time.monotonic() - t0
            _vp_sleep(5, end)
            continue
        break  # the marker stopped serving: a definitive answer
    watched_s = time.monotonic() - t0
    status = _vp_status(dseq, deadline=deadline) if _vp_timeout(30, deadline) else "unknown"
    ticks = _vp_read_ticks(dseq, deadline=deadline) if _vp_timeout(60, deadline) else None
    if seen_boots is not None and ticks:
        seen_boots.update(bid for _, bid in ticks)
    # No ticks read is unknown (the container may be stopped): never a crash.
    last_tick = max((epoch for epoch, _ in ticks), default=None) if ticks else None
    last_tick_age_s = max(0.0, time.time() - last_tick) if last_tick is not None else None
    extra = {
        "status": status,
        "old_marker": old_marker,
        "old_marker_serving_s": round(old_serving_s, 1) if read_after else None,
        "watched_s": round(watched_s, 1),
        "events": _vp_events(dseq, deadline=deadline) if _vp_timeout(40, deadline) else [],
        "last_tick_age_s": round(last_tick_age_s, 1) if last_tick_age_s is not None else None,
    }
    if not read_after:
        print(f"  {YELLOW}bad-update: the watch never read the live marker — unknown{RESET}")
        return "UNKNOWN", extra
    if status == "unknown":
        print(f"  {YELLOW}bad-update: status unreadable — unknown{RESET}")
        return "UNKNOWN", extra
    print(
        f"  bad-update: recorded status={status} old-marker-served={int(old_serving_s)}s "
        f"events={len(extra['events'])} line(s)"
    )
    return "RECORDED", extra


def _vp_rollback(
    dseq: str,
    baseline_sdl: str,
    uri: str,
    shas: dict,
    old_boot: str | None,
    cap_s: float = VP_ROLLBACK_CAP_S,
    deadline: float | None = None,
    seen_boots: set[str] | None = None,
) -> tuple[str, dict]:
    """Back to the good SDL: time to serving again, files still there (a lost
    file is a FAIL), and the tick gap across THIS cutover (the new container
    never ticking is a fail; an unreadable ticks file is an unknown; never a
    pass). ``old_boot`` is the boot serving when the bad update was sent: read
    after the good update and before the bad one (the bad update may have
    stopped that container, so no later exec can read its boot id). Returns
    (outcome, extra)."""
    t0 = time.monotonic()
    r = _vp_send_update(dseq, baseline_sdl, deadline)
    if r is None:
        return "UNKNOWN", {"rollback_s": None}
    if r.returncode != 0:
        err = " ".join((r.stderr or r.stdout or "").split())
        err = _SECRETISH.sub("<redacted>", err)
        shown = err if len(err) <= 400 else f"…{err[-400:]}"
        print(f"  rollback: update command failed (rc={r.returncode}): {shown}")
        return "FAIL", {"rollback_s": None}
    roll = _vp_wait_serving(uri, VP_BASELINE, t0, cap_s, deadline=deadline)
    if roll is None:
        print(f"  {RED}rollback: baseline not served within {int(cap_s)}s{RESET}")
        return "FAIL", {"rollback_s": None}
    new_shas = _vp_read_shas(dseq, deadline=deadline)
    if new_shas is None:
        print(f"  {RED}rollback: volume files unreadable after the rollback (unknown){RESET}")
        return "UNKNOWN", {"rollback_s": round(roll, 1)}
    lost = [k for k in ("marker", "payload") if new_shas[k] == _VP_MISSING]
    intact = new_shas == shas
    extra = {
        "rollback_s": round(roll, 1),
        "files_intact": intact,
        "marker_sha256": new_shas["marker"],
        "payload_sha256": new_shas["payload"],
    }
    if lost:
        print(f"  {RED}rollback: volume files LOST after the rollback ({', '.join(lost)}){RESET}")
        return "FAIL", extra
    if not intact:
        print(f"  {RED}rollback: volume files CHANGED after the rollback{RESET}")
        return "FAIL", extra
    if old_boot is None:
        extra["tick_gap_s"] = None
        print(f"  {YELLOW}rollback: the serving boot could not be read — unknown{RESET}")
        return "UNKNOWN", extra
    ticks = _vp_wait_new_boot(
        dseq, old_boot, VP_TICK_WAIT_S, deadline=deadline, seen_boots=seen_boots
    )
    if ticks is None:
        extra["tick_gap_s"] = None
        print(f"  {YELLOW}rollback: the ticks file was never readable — unknown{RESET}")
        return "UNKNOWN", extra
    gap = _vp_tick_gap_across(ticks, old_boot)
    extra["tick_gap_s"] = gap
    if gap is None:
        print(f"  {RED}rollback: the new container never ticked — fail{RESET}")
        return "FAIL", extra
    if _vp_serving_boot(ticks, old_boot) is None:
        extra["tick_gap_s"] = None
        return "UNKNOWN", extra
    print(f"  rollback: baseline served after {int(roll)}s, files intact, tick gap {gap}s")
    return "PASS", extra


def _vp_close_on_chain(dseq: str) -> str:
    """The hard end: 'closed' (the deployment's state read back closed),
    'not-closed' (another readable state) or 'unknown' (unreadable). The close
    is decided by the deployment state alone: a closed lease can coexist with
    an active deployment (retained escrow), so lease states are not consulted.
    Unknown is never a pass."""
    try:
        dep = _api().get_deployment(dseq)
    except (AkashAPIError, TimeoutError, RuntimeError, OSError, http.client.HTTPException) as e:
        # A read error (incl. a 404) is unknown, never a pass: log it, then the
        # run fails loudly on the unverified close.
        print(
            f"  {YELLOW}volume-proof: close read failed: {type(e).__name__}: "
            f"{error_text(e)[:120]} — unknown{RESET}"
        )
        return "unknown"
    d = dep.get("deployment") if isinstance(dep, dict) else None
    state = d.get("state") if isinstance(d, dict) else None
    if not isinstance(state, str) or not state.strip():
        return "unknown"
    return "closed" if state.strip().lower() == "closed" else "not-closed"


# The exact outcomes that make the proof PASSED (a whitelist, not a
# blacklist): every phase reached with its expected result, and the close
# verified.
_VP_PASS_RESULTS = {
    "deploy": "PASS",
    "ready": "PASS",
    "write-files": "PASS",
    "good-update": "PASS",
    "bad-update": "RECORDED",
    "rollback": "PASS",
    "close": "PASS",
}


def _vp_verdict(
    results: dict,
    *,
    run_s: float,
    cleanup_verified: bool | None,
    crashed: bool,
    write_verified: bool,
) -> str:
    """Decide once, using elapsed time through the unfinished result's readback."""
    if crashed or "FAIL" in results.values():
        return "FAILED"
    if not write_verified:
        return "FAILED"
    if cleanup_verified is not True or results.get("close") != "PASS":
        return "FAILED"
    if run_s > VP_RUNTIME_LIMIT_S:
        return "FAILED"
    if results != _VP_PASS_RESULTS:
        return "INCONCLUSIVE"
    return "PASSED"


def _vp_write_result(path: Path, result: dict, deadline: float) -> bool:
    """Read back red files in place. Verify a pass before its final rename."""
    passing = result["verdict"] == "PASSED"

    def write_and_verify() -> Path:
        if path.exists() and not path.is_file():
            raise OSError("Expected a regular result file")
        # Opened here and closed by `with temp:` below; the name outlives the handle
        # for the rename and for the unlink on failure.
        temp = tempfile.NamedTemporaryFile(  # noqa: SIM115
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        )
        try:
            with temp:
                json.dump(result, temp, indent=2)
                temp.write("\n")
            staged = Path(temp.name)
            if not passing:
                os.replace(staged, path)
            written = staged if passing else path
            with written.open(encoding="utf-8") as f:
                if json.load(f) != result:
                    raise ValueError("Result readback mismatch")
            return written
        except BaseException:
            Path(temp.name).unlink(missing_ok=True)
            raise

    try:
        now = time.monotonic()
        if passing and now > deadline:
            return False
        end = deadline
        if result["verdict"] != "UNFINISHED" and now >= deadline:
            end = now + VP_LATE_REPORT_S
        staged = _vp_call_until(end, write_and_verify)
        if staged is None:
            return False
        if passing:
            # Restore the alarm before the final clock check and commit.
            try:
                if time.monotonic() > deadline:
                    raise TimeoutError("Result publication expired")
                os.replace(staged, path)
            except BaseException:
                staged.unlink(missing_ok=True)
                raise
    except (OSError, ValueError, TypeError) as e:
        _best_effort_print(f"  {RED}volume-proof result write failed: {type(e).__name__}{RESET}")
        return False
    return True


def _vp_initialize_result(path: Path, deadline: float) -> bool:
    pending = {"mode": "volume-proof", "verdict": "UNFINISHED"}
    return _vp_write_result(path, pending, deadline)


def _vp_write_sdl(base_dir: str, name: str, content: str) -> str:
    path = os.path.join(base_dir, name)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def volume_proof(
    provider: str,
    sdl_paths: dict,
    key_path: str,
    result_path: str | None = None,
    *,
    result_initialized: bool = False,
) -> str:
    """The opt-in persistent-volume update check against one provider (one
    throwaway lease). ``sdl_paths`` maps 'baseline' / 'updated' / 'bad' to SDL
    files (the same probe: baseline serves VP_BASELINE, 'updated' serves
    VP_UPDATED, 'bad' cannot start). ``key_path`` is the ephemeral keypair the
    probe's boot needs (deploy substitutes the pubkey); the check itself never
    uses it. A pass requires a verified JSON result at ``result_path``."""
    if not result_path or not os.fspath(result_path).strip():
        raise ValueError("A volume proof requires a result file")
    results: dict[str, str] = dict.fromkeys(VP_PHASES, "-")
    timings: dict[str, float] = {}
    extras: dict[str, dict] = {}
    dseq_ref: dict = {"dseq": None}
    install_signal_cleanup(dseq_ref)
    run_start = time.monotonic()
    run_end = run_start + VP_RUNTIME_LIMIT_S
    deadline = run_end - VP_CLOSE_RESERVE_S
    path = Path(result_path)
    if not result_initialized and not _vp_initialize_result(path, deadline):
        return "FAILED"
    _hdr("volume-proof: persistent volume across in-place updates (--volume-proof)")
    crashed = False  # a hard error: the verdict is FAILED whatever the phases scored
    try:
        t0 = time.monotonic()
        deployed = _vp_call_until(
            deadline,
            _deploy,
            sdl_paths["baseline"],
            provider,
            dseq_ref,
            max_bid_uact=_VP_MAX_BID_UACT,
        )
        finished = time.monotonic()
        timings["deploy"] = finished - t0
        if deployed is None or finished > deadline:
            dseq, note = None, "deploy deadline exceeded"
        else:
            dseq, note = deployed
        if dseq:
            results["deploy"] = "PASS"
            print(f"  {GREEN}deployed{RESET} DSEQ={dseq}, waiting for lease...")
        else:
            results["deploy"] = _VP_DEPLOY_NOTES.get(note, "FAIL")
            colour = RED if results["deploy"] in ("FAIL", "UNKNOWN") else YELLOW
            print(f"  {colour}{note} — volume check not possible{RESET}")
            dseq = None
        shas: dict | None = None
        uri: str | None = None
        serving_boot: str | None = None  # the boot serving after the good update
        seen_boots: set[str] = set()

        def _phase(name: str, fn) -> str:
            """Run one phase: record its outcome + seconds, print one line."""
            t = time.monotonic()
            if t >= deadline:
                print(f"  {RED}{name}: NOT STARTED — time reserved for cleanup{RESET}")
                results[name] = "SKIPPED"
                return results[name]
            try:
                outcome, extra = fn()
            except Exception as e:  # noqa: BLE001 — a broken phase must not abort the run
                outcome, extra = "FAIL", {}
                shown = _SECRETISH.sub("<redacted>", error_text(e))
                print(f"  {name}: raised {type(e).__name__}: {shown}")
            finished = time.monotonic()
            timings[name] = finished - t
            if finished > deadline:
                outcome = "FAIL"
                extra["deadline_exceeded"] = True
            results[name] = outcome
            extras[name] = extra
            colour = (
                GREEN
                if outcome == "PASS"
                else (YELLOW if outcome in ("RECORDED", "UNKNOWN") else RED)
            )
            print(f"  {colour}{name}: {outcome} ({timings[name]:.0f}s){RESET}")
            return outcome

        if dseq:
            lease = dseq

            def _do_ready() -> tuple[str, dict]:
                nonlocal uri
                if not _wait_ready(lease, cap_s=VP_READY_CAP_S, deadline=deadline):
                    return "FAIL", {}
                if not _wait_exec_ready(lease, deadline=deadline):
                    print(
                        f"  {YELLOW}container slow to accept exec — checks may reflect that{RESET}"
                    )
                if time.monotonic() >= deadline:
                    return "FAIL", {"ingress": "SKIPPED"}
                uri = _vp_read_until(deadline, _ingress_uri, lease)
                if not uri:
                    print(f"  {RED}no ingress URI assigned{RESET}")
                    return "FAIL", {}
                if (
                    _vp_wait_serving(
                        uri, VP_BASELINE, time.monotonic(), VP_CUTOVER_CAP_S, deadline
                    )
                    is None
                ):
                    print(
                        f"  {RED}baseline marker not served within {int(VP_CUTOVER_CAP_S)}s{RESET}"
                    )
                    return "FAIL", {}
                return "PASS", {}

            _phase("ready", _do_ready)
            if results["ready"] == "PASS":
                wf = _phase("write-files", lambda: _vp_write_files(lease, deadline=deadline))
                if wf == "PASS":
                    e = extras["write-files"]
                    shas = {"marker": e["marker_sha256"], "payload": e["payload_sha256"]}
                # Order, riskiest last: files + good update, then the bad update,
                # then the rollback.
                if shas and uri:
                    marker_uri, marker_shas = uri, shas
                    _phase(
                        "good-update",
                        lambda: _vp_good_update(
                            lease,
                            sdl_paths["updated"],
                            marker_uri,
                            marker_shas,
                            deadline=deadline,
                            seen_boots=seen_boots,
                        ),
                    )
                    # The boot serving now, read AFTER the good update and
                    # BEFORE the bad one is sent: the bad update may stop it,
                    # and an exec cannot run on a stopped container.
                    serving_boot = extras.get("good-update", {}).get("serving_boot")
                else:
                    print(f"  {YELLOW}good-update: SKIPPED — write-files not PASS{RESET}")
                if uri:
                    live_uri = uri
                    # The bad-update reads the live marker itself (fetched just
                    # before the update is sent), whatever the good update did.
                    _phase(
                        "bad-update",
                        lambda: _vp_bad_update(
                            lease,
                            sdl_paths["bad"],
                            live_uri,
                            deadline=deadline,
                            seen_boots=seen_boots,
                        ),
                    )
                else:
                    print(f"  {YELLOW}bad-update: SKIPPED — no ingress URI{RESET}")
                if shas and uri:
                    marker_uri, marker_shas = uri, shas
                    _phase(
                        "rollback",
                        lambda: _vp_rollback(
                            lease,
                            sdl_paths["baseline"],
                            marker_uri,
                            marker_shas,
                            serving_boot,
                            deadline=deadline,
                            seen_boots=seen_boots,
                        ),
                    )
                else:
                    print(f"  {YELLOW}rollback: SKIPPED — write-files not PASS{RESET}")
    except BaseException:
        crashed = True
        raise
    finally:
        cleanup_ok = None
        cleanup_error: str | None = None
        read_error: str | None = None
        _dseq = dseq_ref["dseq"]
        if _dseq:
            t0 = time.monotonic()
            try:
                _best_effort_print(f"  cleanup: destroying {_dseq}...")
            finally:
                try:
                    cleanup_ok = _vp_call_until(
                        run_end, verified_cleanup, dseq_ref, mandatory=True
                    )
                except Exception as e:  # noqa: BLE001 — still verify state and write the result
                    cleanup_ok = False
                    cleanup_error = type(e).__name__
            destroyed_at = time.monotonic()
            read_end = run_end
            if destroyed_at > run_end:
                read_end = destroyed_at + VP_LATE_CLOSE_READ_S
            try:
                on_chain = _vp_read_until(read_end, _vp_close_on_chain, _dseq) or "unknown"
            except Exception as e:  # noqa: BLE001 — preserve the close failure in the result
                on_chain = "unknown"
                read_error = type(e).__name__
            timings["close"] = time.monotonic() - t0
            results["close"] = "PASS" if (cleanup_ok and on_chain == "closed") else "FAIL"
            extras["close"] = {
                "on_chain": on_chain,
                "cleanup_verified": cleanup_ok,
                "cleanup_error": cleanup_error,
                "read_error": read_error,
            }
            if on_chain != "closed":
                extras["close"]["dseq"] = _dseq
        run_s = time.monotonic() - run_start
        if run_s >= VP_RUNTIME_LIMIT_S - VP_CLOSE_RESERVE_S:
            for name in VP_PHASES[1:-1]:
                if results[name] == "-":
                    results[name] = "SKIPPED"
        result = {
            "mode": "volume-proof",
            "verdict": "UNFINISHED",
            "run_s": run_s,
            "budget_s": VP_RUNTIME_LIMIT_S,
            "phases": [
                {
                    "feature": name,
                    "outcome": results[name],
                    "latency_s": round(timings[name], 1) if name in timings else None,
                    **extras.get(name, {}),
                }
                for name in VP_PHASES
            ],
        }
        written = _vp_write_result(path, result, run_end)
        run_s = time.monotonic() - run_start
        result["run_s"] = run_s
        verdict = _vp_verdict(
            results,
            run_s=run_s,
            cleanup_verified=cleanup_ok,
            crashed=crashed,
            write_verified=written is True,
        )
        result["verdict"] = verdict
        if not _vp_write_result(path, result, run_end):
            verdict = "FAILED"
        if _dseq:
            colour = GREEN if results["close"] == "PASS" else RED
            _best_effort_print(
                f"  {colour}close: {results['close']} ({timings['close']:.0f}s) "
                f"deployment-state={on_chain} cleanup-verified={cleanup_ok} DSEQ={_dseq}{RESET}"
            )
            if results["close"] != "PASS":
                _best_effort_print(
                    f"  {RED}close NOT verified — the deployment may still hold escrow{RESET}"
                )
        if verdict == "PASSED":
            _best_effort_print(
                f"{GREEN}VOLUME-PROOF PASSED{RESET}: files survived every update, close "
                f"verified, run {result['run_s']:.0f}s / {VP_RUNTIME_LIMIT_S}s budget"
            )
        else:
            bad = [f"{k}={v}" for k, v in results.items() if v not in ("PASS", "RECORDED", "-")]
            _best_effort_print(
                f"{RED}VOLUME-PROOF {verdict}{RESET}: {', '.join(bad) or 'see phases above'} "
                f"(run {result['run_s']:.0f}s)"
            )
    return verdict


def _volume_proof_main(args: argparse.Namespace) -> int:
    """The opt-in --volume-proof run: one persistent-volume update check per
    provider, each a single throwaway lease (one provider at a time)."""
    if not os.environ.get("AKASH_API_KEY"):
        print("Error: AKASH_API_KEY not set.", file=sys.stderr)
        return 1
    if not args.providers:
        print(
            "Error: --volume-proof needs --provider (one lease per provider).",
            file=sys.stderr,
        )
        return 1
    if args.sweep_only:
        print("Error: --volume-proof cannot be combined with --sweep-only.", file=sys.stderr)
        return 1
    if not args.vp_result_file or not os.fspath(args.vp_result_file).strip():
        print(
            "Error: --volume-proof needs --vp-result-file or SMOKE_VP_RESULT_FILE.",
            file=sys.stderr,
        )
        return 1
    providers = list(dict.fromkeys(args.providers))
    result_paths = [args.vp_result_file]
    if len(providers) > 1:
        result_paths = [f"{args.vp_result_file}.{i + 1}" for i in range(len(providers))]
    deadline = time.monotonic() + VP_RUNTIME_LIMIT_S - VP_CLOSE_RESERVE_S
    for path in result_paths:
        if not _vp_initialize_result(Path(path), deadline):
            return 1
    if _startup_sweep(args):
        return 1
    print(
        f"Volume-proof: {len(providers)} provider(s), one lease each "
        f"(each run bounded by a 2 h wall budget in the tool)."
    )
    key_path = _generate_keypair()
    base_dir = tempfile.mkdtemp(prefix="smoke-vp-")
    try:
        baseline_sdl = _probe_sdl(VP_BASELINE, volume_proof=True)
        paths = {
            "baseline": _vp_write_sdl(base_dir, "vp-baseline.yaml", baseline_sdl),
            "updated": _vp_write_sdl(
                base_dir, "vp-updated.yaml", _probe_sdl(VP_UPDATED, volume_proof=True)
            ),
            "bad": _vp_write_sdl(base_dir, "vp-bad.yaml", _vp_bad_sdl(baseline_sdl)),
        }
        codes: list[int] = []
        for provider, path in zip(providers, result_paths, strict=True):
            try:
                verdict = volume_proof(
                    provider, paths, key_path, result_path=path, result_initialized=True
                )
            except Exception as e:  # noqa: BLE001 — one provider's hard error must not abort the run
                shown = _SECRETISH.sub("<redacted>", error_text(e))
                print(f"  {RED}volume-proof aborted: {type(e).__name__}: {shown}{RESET}")
                codes.append(1)
                continue
            codes.append(0 if verdict == "PASSED" else 1)
    finally:
        shutil.rmtree(base_dir, ignore_errors=True)
        # Remove the ephemeral keypair — the unencrypted private key must not be
        # left behind in the temp dir after the run.
        shutil.rmtree(os.path.dirname(key_path), ignore_errors=True)
    return max(codes) if codes else 1


# ── orchestration ────────────────────────────────────────────────────


def _benchmark_provider(dseq: str, provider: str) -> dict | None:
    """Grade the LIVE lease's hardware (quality), on top of the feature matrix
    (responsiveness). Runs the benchmark CLI against the probe and returns its
    parsed metrics as one telemetry record, or None.

    Best-effort and NON-GATING by construction: it runs only AFTER the feature
    matrix is complete and recorded, so benchmark load can never mask a feature
    result (the #61 concern), and any failure here is swallowed — the smoke's
    pass/fail is never affected by the grade. Enabled only when SMOKE_BENCHMARK_FILE
    is set, so the default daily run is unchanged unless a benchmark sink is wired.
    """
    if not os.environ.get("SMOKE_BENCHMARK_FILE", "").strip():
        return None
    try:
        print("  benchmark: grading hardware (non-gating)...")
        r = _run(["uv", "run", "just-akash", "benchmark", "--dseq", dseq, "--json"], timeout=150)
        line = next(
            (ln for ln in (r.stdout or "").splitlines() if ln.strip().startswith("{")), None
        )
        if not line:
            print(f"  {YELLOW}benchmark: no metrics returned (non-gating){RESET}")
            return None
        rec = json.loads(line)
        if not isinstance(rec, dict):
            return None
        # Trust our provider/dseq over anything the probe emitted (same rule as the
        # benchmark CLI's build_json_record).
        rec["provider"] = provider
        rec["dseq"] = dseq
        return rec
    except Exception as e:  # noqa: BLE001 — grading must never break the smoke
        print(f"  {YELLOW}benchmark: skipped ({type(e).__name__}) — non-gating{RESET}")
        return None


def smoke_provider(
    provider: str,
    sdl_path: str,
    key: str,
    records: list | None = None,
    bench_records: list | None = None,
) -> dict:
    """Run the full feature matrix against one provider.

    The ``finally`` guarantees the deployment is destroyed and (when ``records``
    is provided) appends one telemetry record per feature — outcome + latency.
    A hard error in the deploy/readiness helpers (e.g. a subprocess timeout) is
    not swallowed here — it propagates to ``main()``, which records the provider
    as all-FAIL and moves on, so one provider's failure never aborts the run.

    When ``bench_records`` is provided AND the lease came up healthy, a hardware
    benchmark runs on the live lease AFTER the matrix (quality, not just pass/fail)
    and one record is appended — see :func:`_benchmark_provider`.
    """
    results = dict.fromkeys(FEATURES, "-")
    latencies: dict[str, float] = {}
    # Per-feature slow-vs-stuck evidence captured on a timeout (see _check_update).
    # Defined before the try so the finally can always attach it to telemetry.
    diagnostics: dict[str, dict] = {}
    dseq_ref: dict = {"dseq": None}
    install_signal_cleanup(dseq_ref)
    _hdr(f"provider {provider}")
    try:
        # Pre-deploy room check: don't spend a deploy on an offline/full provider.
        room_ok, room_reason = _provider_room(provider)
        if not room_ok:
            results["deploy"] = "NO-ROOM"
            print(f"  {YELLOW}NO-ROOM{RESET}: {room_reason} — skipping (not a failure)")
            return results

        _t0 = time.monotonic()
        dseq, note = _deploy(sdl_path, provider, dseq_ref)
        latencies["deploy"] = round((time.monotonic() - _t0) * 1000)
        if not dseq:
            # NO-BID (no capacity/interest) and NO-CREDIT (account-wide, nothing
            # created on-chain) are skips, not provider failures.
            results["deploy"] = {
                "no-bid": "NO-BID",
                "no-credit": "NO-CREDIT",
                # A dead/rejected Console API key: account-wide, our side, nothing
                # testable. A skip, never a provider verdict.
                "no-auth": "NO-AUTH",
                # 2026-07-23 audit: Console-index lag / unverifiable absence are
                # "couldn't test" skips — they never page and never gate.
                "bid-index-lag": "BID-INDEX-LAG",
                "no-bid-unverified": "NO-BID-UNVERIFIED",
                # RECEIPT_UNKNOWN is deliberately absent: an unknown deployment is a FAIL.
            }.get(note, "FAIL")
            colour = RED if results["deploy"] == "FAIL" else YELLOW
            print(f"  {colour}{note}{RESET} — cannot test remaining features")
            return results
        results["deploy"] = "PASS"
        print(f"  {GREEN}deployed{RESET} DSEQ={dseq}, waiting for lease...")

        # Capture diagnostics on the FIRST failure only (a readiness failure
        # cascades to every feature; one events/logs dump is enough to root-cause
        # it, and avoids 10x captures).
        diag_captured = False

        def _diag_once(reason: str) -> None:
            nonlocal diag_captured
            if not diag_captured:
                diag_captured = True
                _capture_diagnostics(dseq, reason)

        _t0 = time.monotonic()
        ready = _wait_ready(dseq, diag=diagnostics.setdefault("ready", {}))
        latencies["ready"] = round((time.monotonic() - _t0) * 1000)
        if not ready:
            # A lease that never serves is a real failure, not a pass: every untested
            # feature reads a failing outcome so the provider counts against the run.
            # Distinguish LEASE-DOWN (provider accepted the bid, the lease then died
            # on-chain — a fulfillment failure) from a plain readiness FAIL (container
            # slow/never-served). Both trip the run; LEASE-DOWN is labelled distinctly
            # so it isn't mistaken for a broken-feature regression.
            lease_down = diagnostics.get("ready", {}).get("fail_kind") == "lease-down"
            outcome = LEASE_DOWN if lease_down else "FAIL"
            results["ready"] = outcome
            label = (
                "lease went down (terminal on-chain state)"
                if lease_down
                else "lease never became ready"
            )
            print(f"  {RED}{label}{RESET} — marking untested features {outcome}")
            _diag_once(label)
            for feat in FEATURES:
                if results[feat] == "-":
                    results[feat] = outcome
            return results
        results["ready"] = "PASS"
        if not _wait_exec_ready(dseq):
            print(f"  {YELLOW}container slow to accept exec{RESET} — checks may reflect that")

        def run_check(name: str, fn) -> None:
            _t = time.monotonic()
            try:
                ok = fn()
            except Exception as e:  # noqa: BLE001 — a broken feature must not abort the run
                ok = False
                print(f"  {name}: raised {type(e).__name__}: {e}")
            latencies[name] = round((time.monotonic() - _t) * 1000)
            results[name] = "PASS" if ok else "FAIL"
            print(f"  {GREEN if ok else RED}{name}: {results[name]}{RESET}")
            if not ok:
                _diag_once(f"{name} check failed")

        # lease-shell features (container is exec-ready)
        run_check("status", lambda: _check_status(dseq))
        run_check("exec", lambda: _check_exec(dseq))
        run_check("inject", lambda: _check_inject(dseq))
        run_check("logs", lambda: _check_stream(dseq, "logs"))
        run_check("events", lambda: _check_stream(dseq, "events"))

        # SSH transport + connect (sshd starts only after the boot-time apk install)
        if _wait_ssh_ready(dseq, key):
            run_check("ssh", lambda: _check_ssh(dseq, key))
            run_check("connect", lambda: _check_connect(dseq, key))
        else:
            results["ssh"] = results["connect"] = "FAIL"
            print(f"  {RED}ssh: FAIL{RESET} (no forwarded SSH port / sshd never came up)")
            _diag_once("no forwarded SSH port / sshd never came up")

        # ingress + update (need the exposed HTTP endpoint serving)
        uri = _ingress_uri(dseq)
        if uri:
            run_check(
                "ingress",
                lambda: _check_ingress(dseq, uri, diag=diagnostics.setdefault("ingress", {})),
            )
            # update restarts the container, so it runs last, after every other check
            run_check(
                "update",
                lambda: _check_update(
                    dseq, sdl_path, uri, diag=diagnostics.setdefault("update", {})
                ),
            )
        else:
            results["ingress"] = results["update"] = "FAIL"
            print(f"  {RED}ingress: FAIL{RESET} (no ingress URI assigned)")
            _diag_once("no ingress URI assigned")

        # QUALITY grade on the live lease — AFTER the feature matrix above is fully
        # recorded, so the benchmark's load can never mask a feature result. Only on
        # a healthy lease (deploy + ready PASS): grading a dead one is pointless.
        if (
            bench_records is not None
            and results.get("deploy") == "PASS"
            and results.get("ready") == "PASS"
            and dseq_ref["dseq"]
        ):
            rec = _benchmark_provider(dseq_ref["dseq"], provider)
            if rec is not None:
                bench_records.append(rec)

        return results
    finally:
        # Capture the dseq before cleanup clears the ref, so telemetry keeps it.
        _dseq = dseq_ref["dseq"]
        if _dseq:
            print(f"  cleanup: destroying {_dseq}...")
            # #376 review: an unverified close is escrow we may still be paying for. It
            # gates, before telemetry, whatever the provider scored (a NO-BID or even a
            # PASS); verified_cleanup keeps the receipt when it returns False.
            if not verified_cleanup(dseq_ref):
                results["deploy"] = "FAIL"
                print(
                    f"  {RED}cleanup: close of {_dseq} not verified{RESET} — deploy FAIL; "
                    "the receipt stays for the upload and the sweep"
                )
        # Emit telemetry even on an early return or a propagating error (the
        # finally runs in all cases), so a no-bid / never-ready / crashed provider
        # is still recorded with whatever was measured.
        if records is not None:
            records.extend(
                _provider_records(
                    provider,
                    _dseq,
                    results,
                    latencies,
                    diagnostics,
                    # pop (not get): telemetry emission is the sole consumer, so drop
                    # the entry here to keep the process-global cache from growing and
                    # to prevent any stale-state reuse if a dseq ever recurs.
                    frame_shape=_EXEC_FRAME_SHAPES.pop(_dseq, None),
                    exit_code_shapes=_EXEC_EXIT_CODE_SHAPES.pop(_dseq, None),
                )
            )


def _fmt_latency(ms: object) -> str:
    """A latency in ms as a compact cell suffix ('354ms', '1.6s'), or '' when the
    feature was never reached (skips carry no latency)."""
    # NaN/inf reach here from arbitrary JSON in the telemetry records, and both
    # slip past `ms < 0` (NaN compares False to everything) to render as "nans"
    # / "infs". A latency we cannot state is a blank cell, like any other.
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or not math.isfinite(ms) or ms < 0:
        return ""
    return f"{int(ms)}ms" if ms < 1000 else f"{ms / 1000:.1f}s"


def _latency_index(records: list | None) -> dict[tuple[str, str], object]:
    """``(provider, feature) -> latency_ms`` from the telemetry records.

    Read back from the records rather than threaded separately so the matrix and
    the telemetry can never disagree about how long something took — they are
    literally the same numbers.
    """
    index: dict[tuple[str, str], object] = {}
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        provider, feature = rec.get("provider"), rec.get("feature")
        if isinstance(provider, str) and isinstance(feature, str):
            index[(provider, feature)] = rec.get("latency_ms")
    return index


def _print_matrix(rows: dict, records: list | None = None) -> None:
    _hdr("SMOKE TEST MATRIX")
    latencies = _latency_index(records)
    # Truncate to the same 14 chars the accrued telemetry report uses, so a
    # provider reads identically in both tables. The full address is printed in
    # this run's per-provider header above, so nothing is lost.
    label = {p: p[:14] for p in rows}
    wp = max([len("provider")] + [len(v) for v in label.values()])

    def _cell(prov: str, feat: str) -> tuple[str, str]:
        """(text, color) for one cell — outcome plus how long it took."""
        v = rows.get(prov, {}).get(feat, "-")
        skips = ("-", "NO-BID", "NO-ROOM", "NO-CREDIT")
        color = GREEN if v == "PASS" else (YELLOW if v in skips else RED)
        # A FAILING feature keeps its latency: "failed after 45s" and "failed
        # instantly" are different problems, and the timing is the tell.
        t = _fmt_latency(latencies.get((prov, feat)))
        return (f"{v} {t}" if t else v), color

    # Size every column to its widest cell so the table stays aligned once the
    # timings vary in width (354ms vs 39.4s).
    widths = {f: max([len(f)] + [len(_cell(p, f)[0]) for p in rows] + [8]) for f in FEATURES}
    header = f"{'provider'.ljust(wp)}  " + " ".join(f.ljust(widths[f]) for f in FEATURES)
    print(header)
    print("-" * len(header))
    for prov in rows:
        cells = []
        for f in FEATURES:
            text, color = _cell(prov, f)
            cells.append(f"{color}{text.ljust(widths[f])}{RESET}")
        print(f"{label[prov].ljust(wp)}  " + " ".join(cells))


def _generate_keypair() -> str:
    """Create an ephemeral ed25519 keypair, export the public key via SSH_PUBKEY
    (which deploy substitutes into the SDL), and return the private key path."""
    key_dir = tempfile.mkdtemp(prefix="smoke-ssh-")
    key_path = os.path.join(key_dir, "id_ed25519")
    try:
        subprocess.run(
            ["ssh-keygen", "-t", "ed25519", "-N", "", "-f", key_path, "-C", "smoke-probe"],
            check=True,
            capture_output=True,
        )
        with open(f"{key_path}.pub") as f:
            os.environ["SSH_PUBKEY"] = f.read().strip()
    except Exception:
        # Don't leave a half-generated (unencrypted) private key on disk if keygen
        # or the pubkey read fails partway.
        shutil.rmtree(key_dir, ignore_errors=True)
        raise
    return key_path


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Provider capability smoke test.")
    ap.add_argument("--all", action="store_true", help="Test backup providers too")
    ap.add_argument(
        "--provider",
        action="append",
        dest="providers",
        help="Test only this provider (repeatable)",
    )
    ap.add_argument(
        "--no-sweep",
        action="store_true",
        help="Skip the startup sweep for probes leaked by a hard-killed prior run",
    )
    ap.add_argument(
        "--sweep-only",
        action="store_true",
        help="Only reap leaked probes (no deploy), then exit",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="With --sweep-only (or the default startup sweep): report leaked probes "
        "without destroying them",
    )
    ap.add_argument(
        "--min-age",
        type=float,
        default=MIN_ORPHAN_AGE_SECONDS,
        metavar="SECONDS",
        help="Only reap probes at least this old (default 3600s). Pass 0 for an "
        "end-of-job cleanup that reaps this run's own fresh leak -- safe only when "
        "no other run is concurrent (CI serializes runs).",
    )
    ap.add_argument(
        "--telemetry-file",
        metavar="PATH",
        default=os.environ.get("SMOKE_TELEMETRY_FILE"),
        help="Append one JSON line per (provider, feature) with outcome + latency "
        "(also settable via SMOKE_TELEMETRY_FILE). Foundation for percentile "
        "timeouts and latency-regression detection.",
    )
    ap.add_argument(
        "--volume-proof",
        action="store_true",
        help="Opt-in: run the persistent-volume update check instead of the matrix "
        "(one lease per provider: a 1Gi beta3 volume at /data must survive an "
        "in-place update with a changed marker, an update to a container that "
        "cannot start, and a rollback; the close is verified on chain). Default "
        "off: the daily smoke is unchanged. Start it only through the volume-proof "
        "workflow, never by hand.",
    )
    ap.add_argument(
        "--vp-result-file",
        metavar="PATH",
        default=os.environ.get("SMOKE_VP_RESULT_FILE"),
        help="Required with --volume-proof: write the JSON result (phase rows + timings) "
        "here (also settable via SMOKE_VP_RESULT_FILE).",
    )
    return ap


def _startup_sweep(args: argparse.Namespace) -> bool:
    """The startup orphan-probe sweep. Returns True for a --sweep-only run, which
    ends the command here."""
    # Sweep first (unless disabled): reap any probe a hard-killed earlier run
    # orphaned, before we deploy fresh ones. Self-healing across runs. The header
    # tracks dry-run so it can't read as "destruction happened" when it didn't.
    sweep_hdr = (
        "Scanning for probes leaked by a previous hard-killed run (dry-run)"
        if args.dry_run
        else "Reaping probes leaked by a previous hard-killed run"
    )
    if args.sweep_only:
        _hdr(sweep_hdr)
        sweep_orphan_probes(dry_run=args.dry_run, min_age_seconds=args.min_age)
        return True

    # Sweep before resolving providers, not after: the sweep scans all
    # deployments and does not depend on the provider list, so it must run even
    # when no providers are configured -- otherwise a no-providers run would
    # return below without reaping, defeating the self-healing guarantee.
    if not args.no_sweep:
        _hdr(sweep_hdr)
        sweep_orphan_probes(dry_run=args.dry_run, min_age_seconds=args.min_age)
    return False


def main() -> int:
    args = _build_parser().parse_args()

    if not os.environ.get("AKASH_API_KEY"):
        print("Error: AKASH_API_KEY not set.", file=sys.stderr)
        return 1

    if not math.isfinite(args.min_age) or args.min_age < 0:
        print("Error: --min-age must be a non-negative number of seconds.", file=sys.stderr)
        return 1

    if args.volume_proof:
        return _volume_proof_main(args)

    if _startup_sweep(args):
        return 0

    if args.providers:
        providers = args.providers
    else:
        preferred, backup, _ = resolve_tiers()
        providers = preferred + backup if args.all else preferred
    # #376 review: first-seen order, each provider once. A repeated --provider or a
    # preferred/backup overlap under --all ran A twice, and the second row (say NO-CREDIT)
    # replaced the first (a receipt-unknown FAIL) in rows before gating read it.
    providers = list(dict.fromkeys(providers))
    if not providers:
        print("No providers to test (set AKASH_PROVIDERS or pass --provider).", file=sys.stderr)
        return 1

    print(f"Smoke-testing {len(providers)} provider(s): one throwaway lease each.")
    key_path = _generate_keypair()
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
        f.write(PROBE_SDL)
        sdl_path = f.name

    # One timestamp for the whole run so every record shares a run key.
    run_ts = datetime.now(timezone.utc).isoformat()
    # Always collect records in memory (the gate reads their diag to demote a
    # quarantined provider's reliability failures); only WRITE them if asked.
    records: list = []
    # Hardware-quality records (separate schema from the per-feature latency rows):
    # one benchmark grade per healthy lease, written to SMOKE_BENCHMARK_FILE.
    bench_records: list = []
    quarantined = _quarantined_providers()

    rows: dict = {}
    credit_exhausted = False
    try:
        for provider in providers:
            try:
                rows[provider] = smoke_provider(
                    provider, sdl_path, key_path, records=records, bench_records=bench_records
                )
            except Exception as e:  # noqa: BLE001 — one provider's hard error must not abort the run
                print(f"  {RED}{provider} aborted: {type(e).__name__}: {e}{RESET}")
                rows[provider] = dict.fromkeys(FEATURES, "FAIL")
            # Insufficient credit is account-wide — every other provider would 402
            # too. Stop here and skip the run cleanly rather than churn 402s.
            if rows[provider].get("deploy") == "NO-CREDIT":
                credit_exhausted = True
                print(
                    f"  {YELLOW}insufficient Console credit — skipping remaining providers{RESET}"
                )
                break
    finally:
        os.unlink(sdl_path)
        # Remove the ephemeral keypair — the unencrypted private key must not be
        # left behind in the temp dir after the run.
        shutil.rmtree(os.path.dirname(key_path), ignore_errors=True)
        # Tag telemetry so the SLO report can track reliability: quarantined rows, and
        # a fleet-wide simultaneous lease death (the mass-lease-down manifest-bug tell).
        mass_ld = _mass_lease_down(rows)
        for rec in records:
            if rec.get("provider") in quarantined:
                rec["quarantined"] = True
            if mass_ld and rec.get("outcome") == LEASE_DOWN:
                rec["mass_lease_down"] = True
        if args.telemetry_file and records:
            _write_telemetry(args.telemetry_file, run_ts, _pkg_version(), records)
        # Hardware grades go to their own sink so the quality analyzer reads them
        # independently of the latency telemetry (they have different schemas).
        bench_file = os.environ.get("SMOKE_BENCHMARK_FILE", "").strip()
        if bench_file and bench_records:
            _write_telemetry(bench_file, run_ts, _pkg_version(), bench_records)

    _print_matrix(rows, records)
    print()

    # The gate trips only on a TOOLING regression (a feature broken on a healthy lease)
    # or the mass-lease-down safety valve. LEASE-DOWN is fleet-wide provider infra and
    # is NON-GATING (a quarantined provider's proven update stall is demoted too) — but
    # stays visible below + in telemetry. NO-BID / NO-ROOM / NO-CREDIT are skips.
    failed = _gating_providers(rows, records, quarantined)
    mass_ld = _mass_lease_down(rows)
    # Self-document every demoted (non-gating) reliability failure so a red matrix row
    # that didn't fail the run is never a silent mystery.
    for p in sorted(rows):
        r = rows.get(p, {})
        gating = failed.get(p, [])
        demoted = [f for f in FEATURES if r.get(f) in _FAILING_OUTCOMES and f not in gating]
        if demoted:
            print(
                f"{YELLOW}[NON-GATING]{RESET} {p}: {', '.join(demoted)} — provider-"
                "reliability failure (lease-down / quarantined stall), tracked but NOT gating"
            )
    # Insufficient credit is not a provider verdict at all — nothing more was tested.
    # Exit clean (0) so the scheduled run is a no-op, not a red failure — but only when
    # nothing tested BEFORE the credit ran out failed. #376 review: provider A's
    # receipt-unknown FAIL followed by provider B's NO-CREDIT returned 0 here, before A
    # was evaluated, which hid a create whose deployment may still exist.
    if credit_exhausted and not failed:
        print(f"{YELLOW}SMOKE TEST SKIPPED{RESET}: insufficient Console credit to deploy probes.")
        return 0
    if credit_exhausted:
        print(f"{YELLOW}insufficient Console credit{RESET}: later providers were not tested.")
    if failed:
        reason = (
            "fleet-wide simultaneous LEASE-DOWN — likely a just-akash manifest/deploy bug"
            if mass_ld
            else "broken features"
        )
        print(f"{RED}SMOKE TEST FAILED{RESET}: {len(failed)} provider(s) — {reason}:")
        for p, broken in failed.items():
            print(f"  {p}: {', '.join(broken)}")
        return 1
    print(f"{GREEN}SMOKE TEST PASSED{RESET}: all testable providers support every feature.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
