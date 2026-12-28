"""The CI loops that run paid creates must outlive a create's read-back (#266).

provider-smoke.yml loops every owned provider in one step, and provider-canary.yml
creates its canaries one after another in one job. A create can end in an upstream
timeout followed by a wait, a read-back and one more POST, and a caller that runs a
create as a child bounds that whole tail at PAID_CREATE_TIMEOUT_S
(tests/test_paid_create_timeout.py). A step or job timeout below that worst case
KILLS a run mid-create: the smoke step then hands a half-deployed probe to its reap
step with no settled receipt, and a canary job killed mid-create publishes neither
the orphan report nor the telemetry the workflow exists to publish.

As in tests/test_bid_probe_budget.py the numbers are DERIVED, never re-declared: the
provider counts come from the modules that define the fleets, the per-create budget
from the constant that bounds a paid create, and the sibling step timeouts are read
off the workflows.
"""

from __future__ import annotations

import re
from pathlib import Path

from canary.ensure import PROVIDER_NAMES
from just_akash.owned_providers import OWNED_PROVIDERS
from just_akash.paid_create import PAID_CREATE_TIMEOUT_S

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# The smoke's setup steps (ref check, checkout, toolchains, secret load) — the
# workflow's own job comment allows ~5m for them.
SMOKE_SETUP_ALLOWANCE_MIN = 5
# The canary's non-create steps: setup, prior state, resolve, the credit read, and
# after the deploys the collect + publish. Measured ~6m.
CANARY_SETUP_AND_COLLECT_ALLOWANCE_MIN = 6
# Headroom the smoke JOB backstop keeps over its steps, so it can never fire in the
# last moments of the always()-reap step, whose only job is closing a leaked probe.
SMOKE_JOB_REAP_HEADROOM_MIN = 5
# Per-provider headroom inside the smoke step: the old budget carried the same
# 1m-per-provider margin over the creates' worst case (40m over 5 x 420s = 35m).
SMOKE_STEP_HEADROOM_PER_PROVIDER_S = 60


def _step_timeout(text: str, name: str) -> int:
    start = text.find(f"- name: {name}")
    assert start != -1, f"step {name!r} not found — if it was renamed, fix this marker"
    end = text.find("\n      - name:", start + 1)
    segment = text[start : end if end != -1 else len(text)]
    m = re.search(r"timeout-minutes: (\d+)", segment)
    assert m, f"step {name!r} lost its timeout-minutes"
    return int(m.group(1))


def _job_timeout(text: str) -> int:
    m = re.search(r"^    timeout-minutes: (\d+)$", text, re.M)
    assert m, "no job-level timeout-minutes found"
    return int(m.group(1))


def _smoke_text() -> str:
    return (WORKFLOWS / "provider-smoke.yml").read_text(encoding="utf-8")


def _canary_text() -> str:
    return (WORKFLOWS / "provider-canary.yml").read_text(encoding="utf-8")


def test_smoke_step_covers_every_owned_create_at_the_child_budget():
    """--all probes every owned provider, each create bounded by PAID_CREATE_TIMEOUT_S.
    The step must outlive every one of them at that bound, with the per-provider margin
    the old budget carried."""
    text = _smoke_text()
    step = _step_timeout(text, "Run provider smoke test")
    creates_min = len(OWNED_PROVIDERS) * PAID_CREATE_TIMEOUT_S / 60
    required = creates_min + len(OWNED_PROVIDERS) * SMOKE_STEP_HEADROOM_PER_PROVIDER_S / 60
    assert step >= required, (
        f"smoke step timeout {step}m is under {required:.1f}m: {len(OWNED_PROVIDERS)} "
        f"owned creates at the {PAID_CREATE_TIMEOUT_S}s child budget "
        f"({creates_min:.0f}m) plus the per-provider margin. A kill mid-create hands a "
        "half-deployed probe to the reap step with no settled receipt."
    )


def test_smoke_job_backstop_covers_every_step_and_its_reap():
    """The job timeout is a backstop only: it must sit over setup + the whole smoke step
    + the credit snapshot + the whole reap step, with headroom, or it cancels the
    always()-reap step and leaks a live probe until the next day's sweep."""
    text = _smoke_text()
    job = _job_timeout(text)
    needed = (
        SMOKE_SETUP_ALLOWANCE_MIN
        + _step_timeout(text, "Run provider smoke test")
        + _step_timeout(text, "Snapshot deploy credit")
        + _step_timeout(text, "Reap any leaked probe")
        + SMOKE_JOB_REAP_HEADROOM_MIN
    )
    assert job >= needed, (
        f"job backstop {job}m is under {needed}m (setup {SMOKE_SETUP_ALLOWANCE_MIN}m + "
        "the smoke step + the credit snapshot + the reap step + headroom): a slow run "
        "cancels the always()-reap step before it can close a leaked probe"
    )


def test_canary_job_covers_every_canary_create_at_the_child_budget():
    """The canary job creates its canaries in a loop; each timed-out create may wait,
    read back and POST once more, bounded by PAID_CREATE_TIMEOUT_S. The job must outlive
    every canary at that bound plus setup and collect, or it is killed mid-create with
    no orphan report and no telemetry published."""
    text = _canary_text()
    job = _job_timeout(text)
    creates_min = len(PROVIDER_NAMES) * PAID_CREATE_TIMEOUT_S / 60
    required = creates_min + CANARY_SETUP_AND_COLLECT_ALLOWANCE_MIN
    assert job >= required, (
        f"canary job timeout {job}m is under {required:.1f}m: {len(PROVIDER_NAMES)} "
        f"canary creates at the {PAID_CREATE_TIMEOUT_S}s budget ({creates_min:.0f}m) "
        "plus setup and collect. A kill mid-create publishes neither the orphan report "
        "nor the telemetry this workflow exists to publish."
    )


# Every workflow in akash-wallet today (grep "group: akash-wallet" .github/workflows).
WALLET_GROUP_WORKFLOWS = (
    "auto-topup-audit.yml",
    "bid-probe.yml",
    "cleanup-stale.yml",
    "close-orphans.yml",
    "provider-canary.yml",
    "provider-smoke.yml",
    "volume-proof.yml",
)


def _workflow_doc(name: str) -> dict:
    import yaml

    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_a_longer_canary_never_overlaps_or_is_cancelled_mid_create():
    """GA D-20261225-583: the canary starts every 30 minutes and may now run 45. Two
    canary runs must never spend at once, and a running one must never be cancelled
    mid-create. The scheduled and maintenance workflows on the CI wallet share the
    akash-wallet group with cancel-in-progress false, so a new start waits behind the
    running one instead of replacing it. The two E2E jobs in ci.yml are the deliberate
    exception: they hold their own lock, akash-ci-e2e, also never cancelled in progress
    (#267, tests/test_ci_e2e_lock.py); their deployments carry other names, so the
    read-back never takes one for a canary's or a smoke's.

    GitHub keeps one PENDING run per group: a third arrival replaces the waiting one.
    That can drop a waiting run; it never cancels a running one."""
    groups = {}
    for name in WALLET_GROUP_WORKFLOWS:
        doc = _workflow_doc(name)
        scope = doc["jobs"]["proof"] if name == "volume-proof.yml" else doc
        conc = scope.get("concurrency")
        assert isinstance(conc, dict), f"{name}: no wallet concurrency block"
        assert conc.get("cancel-in-progress") is False, (
            f"{name}: cancel-in-progress must be false, or a new start cancels a run "
            "holding a live lease mid-create"
        )
        groups[name] = conc.get("group")
    assert set(groups.values()) == {"akash-wallet"}, groups
    ci_jobs = _workflow_doc("ci.yml")["jobs"]
    e2e = {
        name: job.get("concurrency")
        for name, job in ci_jobs.items()
        if name in ("e2e-shell", "e2e-secrets")
    }
    assert e2e == {
        "e2e-shell": {"group": "akash-ci-e2e", "cancel-in-progress": False},
        "e2e-secrets": {"group": "akash-ci-e2e", "cancel-in-progress": False},
    }, e2e
    # The schedule really is every 30 minutes, so the 45-minute job DOES outlast it:
    # the shared group above is what keeps two from running at once.
    canary = _workflow_doc("provider-canary.yml")
    # PyYAML reads the bare key `on` as the boolean True.
    on = canary.get(True) or canary.get("on")
    assert isinstance(on, dict), "provider-canary.yml: no `on:` mapping"
    crons = [c["cron"] for c in on["schedule"]]
    assert crons == ["5,35 * * * *"], crons
    job = canary["jobs"]
    assert any(int(j.get("timeout-minutes", 0)) > 30 for j in job.values()), (
        "if the canary job ever fits in 30 minutes again, this test's premise changed"
    )
