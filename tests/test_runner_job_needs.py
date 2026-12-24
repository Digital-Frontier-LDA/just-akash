"""`job-needs` of runner-pool.yml is checked before any lease (just-akash-wyjz).

The caller declares, per job id, what the job needs from the runner. The pool job checks the
map before anything is deployed. A map it can't read, a need the pool can't give, and more
memory or disk than the pool has each stop the run with no deployment. An empty map stops
nothing: the run says that nothing was declared and nothing was checked.

The check reads the declaration only. It tests nothing on a runner.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOC = yaml.safe_load((ROOT / ".github/workflows/runner-pool.yml").read_text(encoding="utf-8"))
CALL = (DOC.get("on") or DOC.get(True))["workflow_call"]
POOL = DOC["jobs"]["pool"]
STEPS = POOL["steps"]

NOTHING_DECLARED = "job-needs: nothing was declared and nothing was checked\n"
REFUSED = "::error title=job-needs::REFUSED before any lease: "
REFUSAL_OUTPUT = "deployment_outcome=no-deployment\n" + "failure_reason=JOB_NEEDS_REFUSED\n"


def _env(job_needs: str | None, memory: str, storage: str) -> dict[str, str]:
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(ROOT),
        "POOL_MEMORY": memory,
        "POOL_STORAGE": storage,
    }
    if job_needs is not None:
        env["JOB_NEEDS"] = job_needs
    return env


def check(
    job_needs: str | None, memory: str = "16Gi", storage: str = "30Gi"
) -> subprocess.CompletedProcess[str]:
    """The module as the workflow starts it. `-S` hides every installed package, because the
    hosted runner's own python3 has none of ours."""
    return subprocess.run(
        [sys.executable, "-S", "-m", "just_akash.runner_needs"],
        cwd=ROOT,
        env=_env(job_needs, memory, storage),
        capture_output=True,
        text=True,
        timeout=30,
    )


def refusals(result: subprocess.CompletedProcess[str]) -> list[str]:
    """The refusal lines of a refused run, without their common start."""
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout == ""
    lines = result.stderr.splitlines()
    assert lines
    assert all(line.startswith(REFUSED) for line in lines), result.stderr
    return [line.removeprefix(REFUSED) for line in lines]


# --------------------------------------------------------------------------
# The map itself
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,problem",
    [
        ('{"build": ', "it is not valid JSON (line 1 column"),
        ("build=memory:4Gi", "it is not valid JSON (line 1 column 1)"),
        ("[" * 9000, "it is not valid JSON"),
        ('["build"]', "it is not a JSON object"),
        ("null", "it is not a JSON object"),
        ('{"build": "exec-tmp", "build": "memory:4Gi"}', "'build' is in it twice"),
        ('{"build": ["exec-tmp"]}', "the needs of job 'build' are not a string"),
        ('{"build": ' + "1" * 5000 + "}", "the needs of job 'build' are not a string"),
        ('{"build": ""}', "job 'build' has no needs"),
        ('{"build": " , "}', "job 'build' has no needs"),
        ('{"": "exec-tmp"}', "'' is not a job id"),
        ('{"my job": "exec-tmp"}', "'my job' is not a job id"),
        (json.dumps({"build": "x" * 20_000}), "it is over 20000 characters"),
    ],
    ids=[
        "cut-off",
        "not-json",
        "too-deep",
        "a-list",
        "null",
        "job-twice",
        "needs-not-a-string",
        "a-huge-number",
        "no-needs",
        "only-commas",
        "empty-job-id",
        "not-a-job-id",
        "too-long",
    ],
)
def test_a_malformed_map_is_refused(raw, problem):
    [message] = refusals(check(raw))
    assert message.startswith("the job-needs map can't be used: ")
    assert problem in message
    # The remedy: the form that is accepted.
    assert '{"build": "memory:4Gi,disk:20Gi,exec-tmp"}' in message


@pytest.mark.parametrize("raw", [None, "", " \n ", "{}", "{ }"])
def test_an_empty_or_absent_map_refuses_nothing_and_says_nothing_was_checked(raw):
    result = check(raw)
    assert result.returncode == 0, result.stderr
    assert (result.stdout, result.stderr) == (NOTHING_DECLARED, "")


# --------------------------------------------------------------------------
# The needs in it
# --------------------------------------------------------------------------


def test_an_unknown_need_is_refused():
    [message] = refusals(check('{"build": "exec-tmp,widgets"}'))
    assert message.startswith("job 'build': unknown need 'widgets'; known: ")


@pytest.mark.parametrize(
    "need",
    ["memory", "disk", "memory:0Gi", "memory:4GiB", "memory:4096", "disk:1.5Gi", "exec-tmp:1Gi"],
)
def test_a_malformed_need_is_refused(need):
    [message] = refusals(check(json.dumps({"build": need})))
    assert message.startswith(f"job 'build': malformed need '{need}'")


@pytest.mark.parametrize(
    "need",
    [
        "container-build",
        "container-run",
        "compose",
        "user-namespace",
        "mount-namespace",
        "kvm",
        "fuse",
        "docker-socket",
    ],
)
def test_a_need_the_pool_cannot_give_is_refused_with_a_remedy_that_works(need):
    [message] = refusals(check(json.dumps({"build": f"memory:4Gi,{need}"})))
    assert message.startswith(f"job 'build': the runner pool can't give '{need}'")
    assert "run this job on ubuntu-latest" in message
    assert "declaring the need does not change that" in message


@pytest.mark.parametrize(
    "need,memory,storage,limit",
    [
        ("memory:17Gi", "16Gi", "30Gi", "16Gi (the 'memory' input)"),
        ("memory:16385Mi", "16Gi", "30Gi", "16Gi (the 'memory' input)"),
        ("disk:31Gi", "16Gi", "30Gi", "30Gi (the 'storage' input)"),
        # In the SDL, G is 1000^3 bytes, so this pool has less than 16Gi.
        ("memory:16Gi", "16G", "30Gi", "16G (the 'memory' input)"),
    ],
)
def test_more_than_the_pool_has_is_refused(need, memory, storage, limit):
    [message] = refusals(check(json.dumps({"build": need}), memory, storage))
    expected = f"job 'build' needs {need}, but each runner of this pool has {limit}"
    assert message.startswith(expected)


@pytest.mark.parametrize("size", ["lots", "", "1.5Ti"])
def test_a_pool_size_that_cannot_be_read_refuses_the_need_it_would_bound(size):
    [message] = refusals(check('{"build": "memory:1Gi"}', memory=size))
    assert f"the pool's 'memory' input is '{size}'" in message
    assert "can't be compared" in message
    assert check('{"build": "exec-tmp"}', memory=size).returncode == 0


def test_every_job_with_a_problem_is_named():
    raw = '{"build": "kvm", "lint": "memory:1Gi", "test": "disk:99Gi"}'
    messages = refusals(check(raw))
    assert [message.split("'")[1] for message in messages] == ["build", "test"]


@pytest.mark.parametrize(
    "needs,memory",
    [
        ("memory:4Gi,disk:20Gi,exec-tmp", "16Gi"),
        ("memory:16Gi, disk:30Gi", "16Gi"),
        ("memory:16384Mi,disk:30720Mi", "16Gi"),
        ("memory:16G,disk:30G", "16Gi"),
        ("memory:16Gi", "18G"),
        ("exec-tmp,", "16Gi"),
    ],
)
def test_needs_up_to_the_pools_own_size_are_accepted(needs, memory):
    result = check(json.dumps({"build": needs}), memory)
    assert (result.returncode, result.stderr) == (0, "")


def test_an_accepted_map_claims_no_more_than_was_checked():
    result = check('{"build": "memory:4Gi", "test": "exec-tmp"}')
    assert result.returncode == 0, result.stderr
    [line] = result.stdout.splitlines()
    assert "build, test" in line
    assert "nothing was tested on a runner" in line
    assert "a job that is not in the map is unknown to this check" in line


def test_a_value_from_the_map_cannot_open_a_workflow_command():
    raw = json.dumps({"build": "x\n::set-output name=a::b%0A::error::c"})
    [message] = refusals(check(raw))
    assert "\\x0a::set-output" in message
    assert "%250A" in message


@pytest.mark.parametrize(
    "memory,problem",
    [("16Gi", "each runner of this pool has 16Gi"), ("lots", "can't be compared")],
)
def test_a_newline_in_an_amount_is_escaped_in_the_size_refusals(memory, problem):
    # Space around an amount is allowed, a newline included, so this need is well formed.
    [message] = refusals(check(json.dumps({"build": "memory:\n17Gi"}), memory))
    assert message.startswith("job 'build' needs memory:\\x0a17Gi, but ")
    assert problem in message


# --------------------------------------------------------------------------
# The step in the workflow
# --------------------------------------------------------------------------


def _index(step_id: str) -> int:
    found = [index for index, step in enumerate(STEPS) if step.get("id") == step_id]
    assert len(found) == 1, f"expected one step with id {step_id}, found {len(found)}"
    return found[0]


def _run_step(tmp_path, job_needs: str, python: str = sys.executable):
    """The step's own script, then a command that stands for the rest of the job."""
    output, reached = tmp_path / "output", tmp_path / "reached"
    script = STEPS[_index("job_needs")]["run"].replace("python3", python)
    env = _env(job_needs, "16Gi", "30Gi")
    env.update(GITHUB_OUTPUT=str(output), REACHED=str(reached))
    result = subprocess.run(
        ["bash", "-e", "-c", script + '\n: > "$REACHED"\n'],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result, output.read_text() if output.exists() else "", reached.exists()


def test_the_input_is_optional_and_empty_by_default():
    spec = CALL["inputs"]["job-needs"]
    assert (spec["required"], spec["type"], spec["default"]) == (False, "string", "")


def test_the_step_gets_the_map_and_the_size_the_sdl_is_rendered_with():
    step = STEPS[_index("job_needs")]
    assert step["env"] == {
        "JOB_NEEDS": "${{ inputs.job-needs }}",
        "POOL_MEMORY": "${{ inputs.memory }}",
        "POOL_STORAGE": "${{ inputs.storage }}",
    }
    render = STEPS[_index("render")]["env"]
    assert (render["MEMORY"], render["STORAGE"]) == (
        step["env"]["POOL_MEMORY"],
        step["env"]["POOL_STORAGE"],
    )
    # Caller text reaches the shell through env only.
    assert "${{" not in step["run"]


def test_the_step_always_runs_and_precedes_everything_that_leads_to_a_lease():
    index = _index("job_needs")
    assert "if" not in STEPS[index]
    assert "continue-on-error" not in STEPS[index]
    assert _index("pat") < index
    for later in ("public_profile", "private_profile", "candidates", "render", "provision"):
        assert index < _index(later), later


def test_no_later_step_but_the_file_cleanup_runs_after_a_refusal():
    despite_a_failure = ("always()", "failure()", "cancelled()")
    survivors = [
        step
        for step in STEPS[_index("job_needs") + 1 :]
        if any(word in str(step.get("if", "")) for word in despite_a_failure)
    ]
    assert [step["run"] for step in survivors] == [
        "rm -f -- /tmp/runner-sdl.yaml /tmp/runner-sdl.minted.yaml"
    ]


@pytest.mark.parametrize(
    "raw",
    ['{"build": ', '{"build": "widgets"}', '{"build": "kvm"}', '{"build": "memory:17Gi"}'],
    ids=["malformed", "unknown", "impossible", "too-much"],
)
def test_a_refusal_ends_the_step_with_no_deployment(tmp_path, raw):
    result, output, reached = _run_step(tmp_path, raw)
    assert result.returncode == 1
    assert output == REFUSAL_OUTPUT
    assert not reached
    assert REFUSED in result.stderr


def test_a_check_that_cannot_run_is_a_refusal_too(tmp_path):
    result, output, reached = _run_step(tmp_path, "", python="false")
    assert result.returncode == 1
    assert output == REFUSAL_OUTPUT
    assert not reached


@pytest.mark.parametrize("raw", ["", '{"build": "memory:4Gi,disk:20Gi,exec-tmp"}'])
def test_an_empty_or_accepted_map_lets_the_job_go_on(tmp_path, raw):
    result, output, reached = _run_step(tmp_path, raw)
    assert result.returncode == 0, result.stderr
    assert output == ""
    assert reached
    assert (result.stdout == NOTHING_DECLARED) is (raw == "")


@pytest.mark.parametrize("key", ["deployment_outcome", "failure_reason"])
def test_the_refusal_reaches_the_caller_and_never_hides_a_provision_result(key):
    expression = POOL["outputs"][key]
    provision, job_needs = f"steps.provision.outputs.{key}", f"steps.job_needs.outputs.{key}"
    assert expression.index(provision) < expression.index(job_needs)
