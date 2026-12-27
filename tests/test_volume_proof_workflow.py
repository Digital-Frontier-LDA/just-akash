"""Exercise the manual proof's gates offline with stubbed API and proof commands."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from just_akash.owned_providers import OWNED_PROVIDERS
from just_akash.smoke_providers import VP_RUNTIME_LIMIT_S

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DOC = yaml.safe_load((WORKFLOWS / "volume-proof.yml").read_text(encoding="utf-8"))
ON = DOC.get("on", DOC.get(True))
PREFLIGHT = DOC["jobs"]["preflight"]
PROOF = DOC["jobs"]["proof"]
STEPS = PROOF["steps"]
OPTIONS = ON["workflow_dispatch"]["inputs"]["provider"]["options"]
DEFAULT = "${{ github.event.repository.default_branch }}"


def test_manual_only_with_owner_gate_and_wallet_lock():
    assert set(ON) == {"workflow_dispatch"}
    assert list(DOC["jobs"]) == ["preflight", "proof"]
    assert PROOF["needs"] == "preflight"
    assert "if" not in PROOF
    assert PROOF["environment"] == "volume-proof"
    assert DOC["concurrency"] == {"group": "akash-wallet", "cancel-in-progress": False}
    assert DOC["permissions"] == {"contents": "read"}
    assert "permissions" not in PROOF
    assert "strategy" not in PROOF


def test_default_ref_first_and_no_expressions_in_scripts():
    for job in (PREFLIGHT, PROOF):
        guard = job["steps"][0]
        assert guard["env"] == {"REF": "${{ github.ref }}", "DEFAULT": DEFAULT}
        assert 'if [ "$REF" != "refs/heads/$DEFAULT" ]; then' in guard["run"]
        assert "exit 1" in guard["run"]
        assert not job.get("continue-on-error")
        for step in job["steps"]:
            assert "${{" not in step.get("run", "")
            assert not step.get("continue-on-error")


def test_preflight_has_only_read_token():
    assert "environment" not in PREFLIGHT and "needs" not in PREFLIGHT
    assert "secrets" not in str(PREFLIGHT) and "env" not in DOC
    assert PREFLIGHT["permissions"] == {"actions": "read", "contents": "read"}
    guard, check = PREFLIGHT["steps"]
    assert "uses" not in guard and "uses" not in check
    assert "if" not in PREFLIGHT and "if" not in check
    assert check["env"] == {"GH_TOKEN": "${{ github.token }}", "DEFAULT": DEFAULT}


def _shell(script, **env):
    return subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "absent",
        "no-rule",
        "no-reviewers",
        "bad-reviewer",
        "missing-policy",
        "protected",
        "no-custom",
        "wrong-name",
        "tag",
        "extra",
        "truncated",
        "missing-type",
        "api-error",
        "bad-json",
    ],
)
def test_preflight_refuses_unverified_environment(case):
    reviewer = {"type": "User", "reviewer": {"id": 1}}
    rule = {"type": "required_reviewers", "reviewers": [reviewer]}
    policy = {"protected_branches": False, "custom_branch_policies": True}
    environment = {
        "name": "volume-proof",
        "protection_rules": [rule],
        "deployment_branch_policy": policy,
    }
    branch = {"type": "branch", "name": "trunk"}
    policies = {"total_count": 1, "branch_policies": [branch]}
    if case == "no-rule":
        environment["protection_rules"] = []
    elif case == "no-reviewers":
        rule["reviewers"] = []
    elif case == "bad-reviewer":
        rule["reviewers"] = [{}]
    elif case == "missing-policy":
        del environment["deployment_branch_policy"]
    elif case == "protected":
        policy["protected_branches"] = True
    elif case == "no-custom":
        policy["custom_branch_policies"] = False
    elif case == "wrong-name":
        branch["name"] = "*"
    elif case == "tag":
        branch["type"] = "tag"
    elif case == "extra":
        policies["branch_policies"].append(branch)
    elif case == "truncated":
        policies["total_count"] = 2
    elif case == "missing-type":
        del branch["type"]
    stub = """
    gh() {
      case "$*" in
        "api repos/test/repo/environments/volume-proof")
          [ "$CASE" != absent ] || return 1
          echo "$ENVIRONMENT" ;;
        "api repos/test/repo/environments/volume-proof/deployment-branch-policies")
          echo "$POLICIES"
          [ "$CASE" != api-error ] ;;
        *) return 1 ;;
      esac
    }
    """
    result = _shell(
        stub + PREFLIGHT["steps"][1]["run"],
        GITHUB_REPOSITORY="test/repo",
        DEFAULT="trunk",
        CASE=case,
        ENVIRONMENT=json.dumps(environment),
        POLICIES="{" if case == "bad-json" else json.dumps(policies),
    )
    assert (result.returncode == 0) == (case == "valid"), result.stderr


def test_smoke_action_pins_and_sops_before_proof():
    smoke = yaml.safe_load((WORKFLOWS / "provider-smoke.yml").read_text(encoding="utf-8"))
    setup = smoke["jobs"]["smoke"]["steps"][1:7]
    assert [s.get("uses") for s in STEPS[1:7]] == [s.get("uses") for s in setup]
    assert STEPS[6]["uses"] == "./.github/actions/sops-env"
    assert STEPS[6]["with"] == setup[-1]["with"]
    assert all("uses" not in step for step in STEPS[7:])


def test_fixed_owned_choices_and_single_proof(tmp_path):
    inputs = ON["workflow_dispatch"]["inputs"]
    assert list(inputs) == ["provider"]
    assert inputs["provider"]["type"] == "choice" and inputs["provider"]["required"] is True
    assert OPTIONS == [f"p{i}" for i in range(1, len(OWNED_PROVIDERS) + 1)]
    assert STEPS[7]["env"] == {"CHOICE": "${{ inputs.provider }}"}
    stub = """
    uv() {
      command="run python -m just_akash.smoke_providers --volume-proof"
      args="--provider $EXPECTED --vp-result-file $RUNNER_TEMP/result.json"
      [ "$*" = "$command $args" ] || return 1
      echo called >> "$RUNNER_TEMP/calls"
      echo "$EXPECTED" >&2
      echo "$EXPECTED"
    }
    """
    calls = tmp_path / "calls"
    for alias, address in zip(OPTIONS, OWNED_PROVIDERS, strict=True):
        for choice, configured, allowed in [
            (alias, f"other, {address} ", True),
            (alias, "other", False),
            (alias, "", False),
            (address, address, False),
            ("p0", address, False),
        ]:
            calls.write_text("")
            result = _shell(
                stub + STEPS[7]["run"],
                CHOICE=choice,
                AKASH_PROVIDERS=configured,
                AKASH_PROVIDERS_BACKUP=address,
                EXPECTED=address,
                RUNNER_TEMP=str(tmp_path),
            )
            assert (result.returncode == 0) == allowed
            assert calls.read_text() == ("called\n" if allowed else "")
            assert not (result.stdout or result.stderr)


def test_step_budgets_and_unconditional_verified_sweep():
    proof, cleanup, summary = STEPS[7:]
    assert "if" not in proof
    assert VP_RUNTIME_LIMIT_S == 7200 and proof["timeout-minutes"] == 125
    assert PROOF["timeout-minutes"] >= sum(s["timeout-minutes"] for s in STEPS) + 5
    assert cleanup["if"] == summary["if"] == "always()"
    assert cleanup["timeout-minutes"] == 20
    assert "just_akash.smoke_providers --sweep-only --min-age 0" in cleanup["run"]
    assert "verified_cleanup(" in cleanup["run"]
    for step in (proof, cleanup):
        assert f"+ {step['timeout-minutes']} * 60 - 240" in step["run"]


@pytest.mark.parametrize(
    ("message", "ok"),
    [
        ("orphan sweep: no leaked probes found", True),
        ("orphan sweep: reaped 1/1 leaked probe(s)", True),
        ("orphan sweep skipped: list failed", False),
        ("orphan sweep INCOMPLETE: unreadable", False),
        ("orphan sweep: 1 probe(s) could NOT be destroyed", False),
    ],
)
def test_sweep_cannot_hide_a_failed_audit(tmp_path, message, ok):
    (tmp_path / "proof-started").touch()
    stub = """
    uv() {
      [ "$*" = "run python -m just_akash.smoke_providers --sweep-only --min-age 0" ] || return 1
      echo "$MESSAGE"
    }
    """
    result = _shell(stub + STEPS[8]["run"], RUNNER_TEMP=str(tmp_path), MESSAGE=message)
    assert (result.returncode == 0) == ok
    assert message not in result.stdout + result.stderr


@pytest.mark.parametrize("verdict", ["PASSED", "FAILED", "INCONCLUSIVE"])
def test_summary_only_reports_pass_fail_and_seconds(tmp_path, verdict):
    result = {"verdict": verdict, "run_s": 1.5, "phases": ["private"]}
    (tmp_path / "result.json").write_text(json.dumps(result))
    summary = tmp_path / "summary"
    run = _shell(STEPS[-1]["run"], RUNNER_TEMP=str(tmp_path), GITHUB_STEP_SUMMARY=str(summary))
    assert run.returncode == 0 and not (run.stdout or run.stderr)
    assert summary.read_text() == ("PASS 1.5s\n" if verdict == "PASSED" else "FAIL 1.5s\n")
