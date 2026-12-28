"""Exercise the manual proof's gates offline with stubbed API and proof commands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from just_akash.deployment_receipt import (
    mark_create_response_received,
    mark_submitting,
    prepare_receipt,
)
from just_akash.owned_providers import OWNED_PROVIDERS
from just_akash.paid_create import receipt_environment
from just_akash.smoke_providers import VP_RUNTIME_LIMIT_S

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
DOC = yaml.safe_load((WORKFLOWS / "volume-proof.yml").read_text(encoding="utf-8"))
ON = DOC.get("on", DOC.get(True))
PREFLIGHT = DOC["jobs"]["preflight"]
PROOF = DOC["jobs"]["proof"]
STEPS = PROOF["steps"]
PROOF_INDEX = next(i for i, step in enumerate(STEPS) if step["name"] == "Run one volume proof")
OPTIONS = ON["workflow_dispatch"]["inputs"]["provider"]["options"]
DEFAULT = "${{ github.event.repository.default_branch }}"


def test_manual_only_with_owner_gate_and_wallet_lock():
    assert set(ON) == {"workflow_dispatch"}
    assert list(DOC["jobs"]) == ["preflight", "gate", "proof"]
    gate = DOC["jobs"]["gate"]
    assert gate["needs"] == "preflight"
    assert gate["environment"] == "volume-proof"
    assert gate["steps"] == [PREFLIGHT["steps"][1]]
    assert gate["permissions"] == PREFLIGHT["permissions"]
    assert "if" not in gate and not gate.get("continue-on-error")
    assert all("concurrency" not in scope for scope in (DOC, PREFLIGHT, gate))
    assert PROOF["needs"] == "gate"
    assert "environment" not in PROOF
    assert PROOF["concurrency"] == {"group": "akash-wallet", "cancel-in-progress": False}
    assert DOC["permissions"] == {"contents": "read"}
    assert PROOF["permissions"] == PREFLIGHT["permissions"]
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


def test_paid_job_rechecks_protection_before_checkout_or_secrets():
    assert STEPS[1] == PREFLIGHT["steps"][1]
    assert "secrets" not in str(STEPS[:3])
    assert all("if" not in step for step in STEPS[: PROOF_INDEX + 1])


def _shell(script, **env):
    return subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=ROOT,
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
    )


def test_paid_job_requires_named_gate_success():
    assert PROOF["needs"] == "gate"
    assert PROOF.get("if") == "needs.gate.result == 'success'"


def _dispatch_guard(attempt="1", workflow_sha="a" * 40, sha="a" * 40):
    guard = STEPS[2]
    return _shell(guard["run"], ATTEMPT=attempt, WORKFLOW_SHA=workflow_sha, DISPATCH_SHA=sha)


def test_paid_job_accepts_only_first_attempt():
    assert STEPS[2].get("env", {}).get("ATTEMPT") == "${{ github.run_attempt }}"
    assert _dispatch_guard().returncode == 0
    for attempt in ("2", "3", "0", "01", "", "invalid"):
        assert _dispatch_guard(attempt=attempt).returncode != 0


def test_paid_job_checks_its_own_default_branch_ref():
    guard = STEPS[0]
    assert "if" not in guard
    assert _shell(guard["run"], REF="refs/heads/main", DEFAULT="main").returncode == 0
    for ref in ("refs/heads/other", "refs/tags/main", ""):
        assert _shell(guard["run"], REF=ref, DEFAULT="main").returncode != 0


def test_paid_job_requires_workflow_commit_to_match_dispatch():
    env = STEPS[2].get("env", {})
    assert env.get("WORKFLOW_SHA") == "${{ github.workflow_sha }}"
    assert env.get("DISPATCH_SHA") == "${{ github.sha }}"
    assert _dispatch_guard().returncode == 0
    assert _dispatch_guard(workflow_sha="b" * 40).returncode != 0
    assert _dispatch_guard(workflow_sha="", sha="").returncode != 0


def test_refused_second_attempt_still_runs_cleanup():
    assert PROOF.get("if") == "needs.gate.result == 'success'"
    assert _dispatch_guard(attempt="2").returncode != 0
    close, sweep, prepare, upload = STEPS[PROOF_INDEX + 1 : -1]
    assert "verified_cleanup(" in close["run"]
    assert "--sweep-only" in sweep["run"]
    assert upload["uses"].startswith("actions/upload-artifact@")
    for step in (close, sweep, prepare, upload):
        assert step["if"] == "always()"
        assert "attempt" not in step.get("run", "").lower()
        assert "steps." not in str(step.get("env", {}))


def _protection_responses():
    reviewer = {"type": "User", "reviewer": {"id": 1}}
    rule = {"type": "required_reviewers", "reviewers": [reviewer]}
    policy = {"protected_branches": False, "custom_branch_policies": True}
    environment = {
        "name": "volume-proof",
        "can_admins_bypass": False,
        "protection_rules": [rule],
        "deployment_branch_policy": policy,
    }
    branch = {"type": "branch", "name": "trunk"}
    return environment, {"total_count": 1, "branch_policies": [branch]}


def _check_protection(job, environment, policies, case=""):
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
    return _shell(
        stub + DOC["jobs"][job]["steps"][1]["run"],
        GITHUB_REPOSITORY="test/repo",
        DEFAULT="trunk",
        CASE=case,
        ENVIRONMENT=environment,
        POLICIES=policies,
    )


def _mutated_json(value):
    # Keep duplicate keys on the wire, including inside nested objects.
    yield "wrong-type", "true" if type(value) is int else "0"
    if isinstance(value, dict):
        yield "extra", json.dumps({**value, "unexpected": True})
        for key, child in value.items():
            rest = value.copy()
            del rest[key]
            yield f"{key}.removed", json.dumps(rest)
            prefix = json.dumps(rest)[:-1] + (", " if rest else "") + json.dumps(key) + ": "
            field = json.dumps(key) + ": " + json.dumps(child)
            yield f"{key}.duplicate", json.dumps(value)[:-1] + ", " + field + "}"
            for path, replacement in _mutated_json(child):
                yield f"{key}.{path}", prefix + replacement + "}"
    elif isinstance(value, list):
        yield "empty", "[]"
        yield "duplicate", json.dumps(value * 2)
        for path, replacement in _mutated_json(value[0]):
            yield f"item.{path}", f"[{replacement}]"


def _protection_mutations():
    environment, policies = _protection_responses()
    for path, payload in _mutated_json(environment):
        yield pytest.param(payload, json.dumps(policies), id=f"environment.{path}")
    for path, payload in _mutated_json(policies):
        yield pytest.param(json.dumps(environment), payload, id=f"policies.{path}")


@pytest.mark.parametrize("job", ["preflight", "proof"])
@pytest.mark.parametrize(("environment", "policies"), list(_protection_mutations()))
def test_protection_rejects_each_field_mutation(job, environment, policies):
    assert _check_protection(job, environment, policies).returncode != 0


@pytest.mark.parametrize("job", ["preflight", "proof"])
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "mixed-valid",
        "metadata-valid",
        "admin-bypass",
        "reviewer-user-team-contradiction",
        "duplicate-reviewer-id",
        "duplicate-reviewer-node-id",
        "duplicate-review-rule",
        "invalid-reviewer-id",
        "invalid-reviewer-node-id",
        "invalid-environment-id",
        "invalid-policy-id",
        "invalid-policy-node-id",
        "invalid-reviewer-metadata",
        "invalid-team-parent",
        "invalid-team-permissions",
        "fractional-count",
        "conflicting-timers",
        "duplicate-timer",
        "duplicate-branch",
        "conflicting-id",
        "conflicting-node-id",
        "empty-rule",
        "empty-type",
        "unknown-type",
        "missing-timer",
        "fractional-timer",
        "bad-branch-rule",
        "bad-reviewer-rule",
        "absent",
        "no-rule",
        "no-reviewers",
        "too-many-reviewers",
        "duplicate-reviewer",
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
def test_preflight_refuses_unverified_environment(job, case):
    environment, policies = _protection_responses()
    rule = environment["protection_rules"][0]
    reviewer = rule["reviewers"][0]["reviewer"]
    policy = environment["deployment_branch_policy"]
    branch = policies["branch_policies"][0]
    team = {"type": "Team", "reviewer": {"type": "Team", "id": 2, "node_id": "team"}}
    timer = {"type": "wait_timer", "wait_timer": 5, "id": 1, "node_id": "timer"}
    branch_rule = {"type": "branch_policy", "id": 2, "node_id": "node"}
    mixed = {
        "mixed-valid": [{"type": "wait_timer", "wait_timer": 5}, branch_rule],
        "duplicate-review-rule": [{"type": "required_reviewers", "reviewers": [team]}],
        "conflicting-timers": [timer, {**timer, "wait_timer": 10}],
        "duplicate-timer": [timer, {"type": "wait_timer", "wait_timer": 5}],
        "duplicate-branch": [branch_rule, {**branch_rule, "id": 3, "node_id": "other"}],
        "conflicting-id": [timer, {**branch_rule, "id": 1}],
        "conflicting-node-id": [timer, {**branch_rule, "node_id": "timer"}],
        "empty-rule": [{}],
        "empty-type": [{"type": ""}],
        "unknown-type": [{"type": "other"}],
        "missing-timer": [{"type": "wait_timer"}],
        "fractional-timer": [{"type": "wait_timer", "wait_timer": 1.5}],
        "bad-branch-rule": [{"type": "branch_policy", "id": False, "node_id": "node"}],
        "bad-reviewer-rule": [{"type": "required_reviewers", "reviewers": [None]}],
    }
    if case in mixed:
        environment["protection_rules"].extend(mixed[case])
    elif case == "metadata-valid":
        environment.update(id=10, node_id="env")
        rule.update(id=11, node_id="rule", prevent_self_review=True)
        reviewer.update(type="User", node_id="user", login="example", site_admin=False)
        team["reviewer"].update(name="Reviewers", slug="reviewers", parent=None)
        rule["reviewers"].append(team)
        branch.update(id=12, node_id="branch")
    elif case == "admin-bypass":
        environment["can_admins_bypass"] = True
    elif case == "reviewer-user-team-contradiction":
        reviewer["type"] = "Team"
    elif case == "duplicate-reviewer-id":
        team["reviewer"]["id"] = reviewer["id"]
        rule["reviewers"].append(team)
    elif case == "duplicate-reviewer-node-id":
        reviewer["node_id"] = "team"
        rule["reviewers"].append(team)
    elif case == "invalid-reviewer-id":
        reviewer["id"] = 1.5
    elif case == "invalid-reviewer-node-id":
        reviewer["node_id"] = ""
    elif case == "invalid-environment-id":
        environment["id"] = False
    elif case == "invalid-policy-id":
        branch["id"] = -1
    elif case == "invalid-policy-node-id":
        branch["node_id"] = 1
    elif case == "invalid-reviewer-metadata":
        reviewer["site_admin"] = 1
    elif case == "invalid-team-parent":
        team["reviewer"]["parent"] = {"id": 3, "unexpected": True}
        rule["reviewers"].append(team)
    elif case == "invalid-team-permissions":
        team["reviewer"]["permissions"] = {"push": "false"}
        rule["reviewers"].append(team)
    elif case == "fractional-count":
        policies["total_count"] = 1.0
    elif case == "no-rule":
        environment["protection_rules"] = []
    elif case == "no-reviewers":
        rule["reviewers"] = []
    elif case == "too-many-reviewers":
        # GitHub allows at most six required reviewers; seven distinct ones is not a
        # response it can give, so it is refused like any other odd shape.
        first = rule["reviewers"][0]
        rule["reviewers"] = [
            {**first, "reviewer": {**first["reviewer"], "id": i}} for i in range(1, 8)
        ]
    elif case == "duplicate-reviewer":
        rule["reviewers"] = rule["reviewers"][:1] * 2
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
    payload = "{" if case == "bad-json" else json.dumps(policies)
    result = _check_protection(job, json.dumps(environment), payload, case)
    allowed = case in {"valid", "mixed-valid", "metadata-valid"}
    assert (result.returncode == 0) == allowed, result.stderr


def test_smoke_action_pins_and_sops_before_proof():
    smoke = yaml.safe_load((WORKFLOWS / "provider-smoke.yml").read_text(encoding="utf-8"))
    setup = smoke["jobs"]["smoke"]["steps"][1:7]
    assert [s.get("uses") for s in STEPS[3:PROOF_INDEX]] == [s.get("uses") for s in setup]
    assert STEPS[PROOF_INDEX - 1]["uses"] == "./.github/actions/sops-env"
    assert STEPS[PROOF_INDEX - 1]["with"] == setup[-1]["with"]
    smoke_upload = next(
        s
        for s in smoke["jobs"]["smoke"]["steps"]
        if s.get("with", {}).get("name", "").startswith("provider-smoke-deployment-receipts-")
    )
    assert [s for s in STEPS[PROOF_INDEX:] if "uses" in s] == [STEPS[-2]]
    upload = STEPS[-2]
    assert STEPS[-4]["id"] == "sweep"
    assert upload["if"] == "always()"
    assert upload["uses"] == smoke_upload["uses"]
    assert upload["with"] == {
        **smoke_upload["with"],
        "name": "volume-proof-deployment-receipts-${{ github.run_id }}-${{ github.run_attempt }}",
        "path": "${{ runner.temp }}/volume-proof-dseq.json",
        "retention-days": 1,
    }


def test_public_receipt_expires_after_one_day():
    assert STEPS[-2]["with"]["retention-days"] == 1


def _submitting_receipt(tmp_path, monkeypatch):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    path, operation, _ = receipt_environment("provider-smoke", unique=True)
    return mark_submitting(
        *prepare_receipt(
            str(path),
            operation_id=operation,
            owner="akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee",
            sdl_content="profiles: {placement: {probe: {}}}\ndeployment: {app: {probe: {}}}",
        )
    )


def test_public_receipt_contains_only_dseq(tmp_path, monkeypatch):
    submitting = _submitting_receipt(tmp_path, monkeypatch)
    path = submitting[0]
    upload = STEPS[-2]["with"]
    assert upload["path"] == "${{ runner.temp }}/volume-proof-dseq.json"
    public = tmp_path / "volume-proof-dseq.json"

    def prepare():
        stub = 'uv() { shift 2; "$PYTHON" "$@"; }\n'
        result = _shell(stub + STEPS[-3]["run"], RUNNER_TEMP=str(tmp_path), PYTHON=sys.executable)
        assert not (result.stdout or result.stderr)
        return result.returncode

    assert prepare() == 0
    assert not public.exists()
    mark_create_response_received(*submitting, dseq="42", deployment_response={})
    private = path.read_bytes()
    assert prepare() == 0
    assert json.loads(public.read_text()) == {"dseq": "42"}
    assert path.read_bytes() == private
    public.unlink()
    path.write_text(json.dumps({**json.loads(private), "dseq": "private"}))
    assert prepare() != 0
    assert not public.exists()
    path.unlink()
    assert prepare() == 0
    assert not public.exists()


def test_provider_env_only_emits_fixed_aliases():
    # Runner headers include env values before the shell starts.
    mapping = " || ".join(f"inputs.provider == '{alias}' && '{alias}'" for alias in OPTIONS)
    assert STEPS[PROOF_INDEX]["env"] == {"CHOICE": "${{ " + mapping + " || '' }}"}
    assert str(DOC).count("inputs.provider") == len(OPTIONS)
    assert "github.event.inputs" not in str(DOC)


def test_fixed_owned_choices_and_single_proof(tmp_path):
    inputs = ON["workflow_dispatch"]["inputs"]
    assert list(inputs) == ["provider"]
    assert inputs["provider"]["type"] == "choice" and inputs["provider"]["required"] is True
    assert [f"p{i}" for i in range(1, len(OWNED_PROVIDERS) + 1)] == OPTIONS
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
            ("", address, False),
            (address, address, False),
            ("p0", address, False),
        ]:
            calls.write_text("")
            result = _shell(
                stub + STEPS[PROOF_INDEX]["run"],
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
    proof, receipt, sweep, prepare, upload, summary = STEPS[PROOF_INDEX:]
    assert "if" not in proof
    assert VP_RUNTIME_LIMIT_S == 7200 and proof["timeout-minutes"] == 125
    assert PROOF["timeout-minutes"] >= sum(s["timeout-minutes"] for s in STEPS) + 5
    assert all(s["if"] == "always()" for s in (receipt, sweep, prepare, upload, summary))
    assert receipt["timeout-minutes"] == sweep["timeout-minutes"] == 20
    for step in (proof, receipt, sweep):
        assert f"+ {step['timeout-minutes']} * 60 - 240" in step["run"]


@pytest.mark.parametrize("case", ["stopped", "failed-audit", "submitting"])
def test_receipt_close_and_audit_before_slow_sweep(tmp_path, monkeypatch, case):
    submitting = _submitting_receipt(tmp_path, monkeypatch)
    path = submitting[0]
    if case != "submitting":
        mark_create_response_received(*submitting, dseq="42", deployment_response={})

    # Run the workflow's stdin script with the real receipt decoder, verified_cleanup
    # and robust_destroy. Replace the external readers, credential lookup and close.
    harness = """
import os, sys, time
from pathlib import Path
from types import SimpleNamespace
from just_akash import _e2e, chain, wallet_pool

root = Path(os.environ["RUNNER_TEMP"])
time.time = lambda: int((root / "now").read_text())
time.sleep = lambda seconds: None
def record(action, dseq):
    with (root / "calls").open("a") as log:
        print(action, dseq, os.environ["OWNER_LOOKUP_STEP_DEADLINE_AT"], file=log)
    print(action, dseq)
def audit(dseq, owner, *args, **kwargs):
    record("audit", dseq)
    (root / "now").write_text("1100")
    return {"closed": os.environ["CASE"] == "stopped"}
client = SimpleNamespace(close_deployment=lambda dseq: record("destroy", dseq))
chain.corroborated_deployment_group_population = lambda owner, dseq, groups: groups
wallet_pool.configured_api_keys = lambda: []
_e2e._select_owner_credential = lambda *args, **kwargs: (client, None)
_e2e.closure_verdict = audit
exec(sys.stdin.read())
"""
    # A stopped deployment is invisible even after a 17-minute scan.
    stub = """
    date() { cat "$RUNNER_TEMP/now"; }
    uv() {
      if [ "$3" = "-" ]; then
        "$PYTHON" -c "$HARNESS" "$4"
      elif [ "$5" = "--volume-proof" ]; then
        [ -f "$RUNNER_TEMP/proof-started" ] && echo started >> "$RUNNER_TEMP/calls"
        return 1
      else
        [ "$*" = "run python -m just_akash.smoke_providers --sweep-only --min-age 0" ] || return 1
        echo $(( $(date +%s) + 17 * 60 )) > "$RUNNER_TEMP/now"
        echo "sweep $OWNER_LOOKUP_STEP_DEADLINE_AT" >> "$RUNNER_TEMP/calls"
        echo "orphan sweep: no leaked probes found"
      fi
    }
    """
    (tmp_path / "now").write_text("1000")
    results = []
    for step in STEPS[PROOF_INDEX : PROOF_INDEX + 3]:
        run = _shell(
            stub + step["run"],
            CHOICE=OPTIONS[0],
            AKASH_PROVIDERS=f"other, {next(iter(OWNED_PROVIDERS))}",
            RUNNER_TEMP=str(tmp_path),
            PYTHON=sys.executable,
            HARNESS=harness,
            CASE=case,
        )
        assert not (run.stdout or run.stderr)
        results.append(run.returncode == 0)
    expected = ["started"]
    if case != "submitting":
        expected.extend(["destroy 42 1960", "audit 42 1960"])
    expected.append("sweep 1960" if case == "submitting" else "sweep 2060")
    assert (tmp_path / "calls").read_text().splitlines() == expected
    assert results == [False, case == "stopped", True]
    assert path.exists() == (case != "stopped")


@pytest.mark.parametrize(
    ("message", "exit_code", "ok"),
    [
        ("orphan sweep: no leaked probes found", 0, True),
        ("orphan sweep: no leaked probes found", 1, False),
        ("orphan sweep: reaped 1/1 leaked probe(s)", 0, True),
        ("orphan sweep: reaped 1/2 leaked probe(s)", 0, False),
        ("orphan sweep skipped: list failed", 0, False),
        ("orphan sweep INCOMPLETE: unreadable", 0, False),
        ("orphan sweep: 1 probe(s) could NOT be destroyed", 0, False),
    ],
)
def test_sweep_cannot_hide_a_failed_audit(tmp_path, message, exit_code, ok):
    (tmp_path / "proof-started").touch()
    stub = """
    uv() {
      [ "$*" = "run python -m just_akash.smoke_providers --sweep-only --min-age 0" ] || return 1
      echo "$MESSAGE"
      return "$EXIT_CODE"
    }
    """
    result = _shell(
        stub + STEPS[PROOF_INDEX + 2]["run"],
        RUNNER_TEMP=str(tmp_path),
        MESSAGE=message,
        EXIT_CODE=str(exit_code),
    )
    assert (result.returncode == 0) == ok
    assert message not in result.stdout + result.stderr


def _report(tmp_path, failed_step=None):
    (tmp_path / "proof-started").touch()
    summary = tmp_path / "summary"
    outcomes = {
        name: "failure" if name == failed_step else "success"
        for name in ("PROOF_OUTCOME", "CLOSE_OUTCOME", "SWEEP_OUTCOME")
    }
    run = _shell(
        STEPS[-1]["run"], RUNNER_TEMP=str(tmp_path), GITHUB_STEP_SUMMARY=str(summary), **outcomes
    )
    assert not (run.stdout or run.stderr)
    return run.returncode, summary.read_text()


@pytest.mark.parametrize("verdict", ["PASSED", "FAILED", "INCONCLUSIVE"])
def test_summary_only_reports_pass_fail_and_seconds(tmp_path, verdict):
    result = {"verdict": verdict, "run_s": 1.5, "phases": ["private"]}
    (tmp_path / "result.json").write_text(json.dumps(result))
    assert _report(tmp_path) == (0, "PASS 1.5s\n" if verdict == "PASSED" else "FAIL 1.5s\n")


@pytest.mark.parametrize("failed_step", ["CLOSE_OUTCOME", "SWEEP_OUTCOME", "PROOF_OUTCOME"])
def test_summary_cannot_pass_after_step_failure(tmp_path, failed_step):
    (tmp_path / "result.json").write_text(json.dumps({"verdict": "PASSED", "run_s": 1.5}))
    code, line = _report(tmp_path, failed_step)
    assert code != 0
    assert line == "FAIL 1.5s\n"
    proof, close, sweep = STEPS[PROOF_INDEX : PROOF_INDEX + 3]
    report = STEPS[-1]
    assert [proof["id"], close["id"], sweep["id"]] == ["proof_run", "close", "sweep"]
    assert report["env"] == {
        "PROOF_OUTCOME": "${{ steps.proof_run.outcome }}",
        "CLOSE_OUTCOME": "${{ steps.close.outcome }}",
        "SWEEP_OUTCOME": "${{ steps.sweep.outcome }}",
    }


@pytest.mark.parametrize("run_s", [None, -1, "private"])
def test_summary_fails_on_missing_result_or_invalid_duration(tmp_path, run_s):
    if run_s is not None:
        (tmp_path / "result.json").write_text(json.dumps({"verdict": "PASSED", "run_s": run_s}))
    code, line = _report(tmp_path)
    assert code != 0
    assert line == "FAIL\n"
