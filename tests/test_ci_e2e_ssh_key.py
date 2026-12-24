"""The lease-shell E2E job must hold the private key its SSH cross-check uses (#258).

test_shell_e2e's step 6 reads the injected file back over SSH, and skips "non-fatal" when no
private key is present. The `E2E lease-shell transport` job loaded only SOPS, which carries
SSH_PUBKEY (the public half), so the guard was always true, the cross-check never ran in CI,
and the job reported success on a check it never made.

The fix mirrors `E2E secrets injection`: generate a throwaway keypair AFTER the SOPS load, so
its SSH_PUBKEY overrides the encrypted one (the later $GITHUB_ENV write wins) and deploy.py
puts that public half in the lease, and export SSH_KEY_PATH for the cross-check. These tests
pin each part, so removing or reordering the step fails here instead of silently restoring
the skip.
"""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"
# job id -> the E2E module its run step invokes. Built from the module names, so no line pairs a
# "...secrets" key with a string literal (detect-secrets' keyword rule reads that as a secret).
_E2E_MODULES = ("just_akash.test_shell_e2e", "just_akash.test_secrets_e2e")
JOBS_WITH_SSH_CROSSCHECK = {
    "e2e-" + module.removeprefix("just_akash.test_").removesuffix("_e2e"): module
    for module in _E2E_MODULES
}


def _steps(job_id: str) -> list[dict]:
    document = yaml.safe_load(WORKFLOW.read_text())
    job = document["jobs"][job_id]
    return [step for step in job["steps"] if isinstance(step, dict)]


def _index(steps: list[dict], predicate) -> int:
    hits = [i for i, step in enumerate(steps) if predicate(step)]
    assert len(hits) == 1, hits
    return hits[0]


def _is_keygen(step: dict) -> bool:
    return "ssh-keygen" in str(step.get("run", ""))


def _is_sops_load(step: dict) -> bool:
    return step.get("uses") == "./.github/actions/sops-env"


def test_each_cross_checking_job_generates_exactly_one_keypair() -> None:
    for job_id in JOBS_WITH_SSH_CROSSCHECK:
        _index(_steps(job_id), _is_keygen)


def test_the_keypair_is_generated_after_sops_and_before_the_e2e_run() -> None:
    for job_id, module in JOBS_WITH_SSH_CROSSCHECK.items():
        steps = _steps(job_id)
        sops = _index(steps, _is_sops_load)
        keygen = _index(steps, _is_keygen)
        run = _index(steps, lambda step, m=module: m in str(step.get("run", "")))
        # After SOPS, or the encrypted SSH_PUBKEY (no private half here) wins.
        assert sops < keygen, f"{job_id}: keygen at {keygen} must follow the SOPS load at {sops}"
        # Before the run, or the cross-check sees no key and skips.
        assert keygen < run, f"{job_id}: keygen at {keygen} must precede the E2E run at {run}"


def test_the_keypair_step_exports_both_halves_to_later_steps() -> None:
    for job_id in JOBS_WITH_SSH_CROSSCHECK:
        steps = _steps(job_id)
        script = str(steps[_index(steps, _is_keygen)]["run"])
        # BatchMode=yes in the cross-check cannot answer a passphrase prompt.
        assert '-N ""' in script, f"{job_id}: the throwaway key must have no passphrase"
        for line in ("SSH_KEY_PATH=", "SSH_PUBKEY=$(cat ~/.ssh/id_ed25519.pub)"):
            exported = [
                row for row in script.splitlines() if line in row and '>> "$GITHUB_ENV"' in row
            ]
            assert exported, f"{job_id}: {line!r} is not written to $GITHUB_ENV"


def test_no_later_step_overrides_the_generated_public_key() -> None:
    for job_id, module in JOBS_WITH_SSH_CROSSCHECK.items():
        steps = _steps(job_id)
        keygen = _index(steps, _is_keygen)
        run = _index(steps, lambda step, m=module: m in str(step.get("run", "")))
        for step in steps[keygen + 1 : run + 1]:
            assert "SSH_PUBKEY" not in str(step.get("env", {})), (
                f"{job_id}: step {step.get('name')!r} sets SSH_PUBKEY after the keygen"
            )
            assert not _is_sops_load(step), f"{job_id}: a second SOPS load restores the old key"
