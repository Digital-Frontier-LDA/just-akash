"""Render runner-pool.yml's `run:` blocks and smoke-test them with bash (#390).

A command a `run:` block invokes passes three rendering layers before bash
sees any of it: the YAML literal block's dedent, bash heredoc parsing (a
terminator must land at the column it would land at after the dedent), and
`set -euo pipefail` semantics (a failing `VAR=$(...)` aborts the block).
Direct-module unit tests exercise only the last of those, and in isolated
shape; two real defects got past all of them:

1. A heredoc terminator indented to the body column (`PYEOF`) never matched
   after the dedent; bash swallowed the rest of the block to EOF and died
   with `unexpected end of file` (41 CI tests failed).

2. `diag_last_code` without `return 0` made `DIAG_CODE=$(diag_last_code
   ...)` a failing simple command under `set -e`; the block aborted after
   attempt 1 (12 CI tests failed).

The layers here fail closed. Layer 1 pipes every rendered block through
`bash -n` and also rejects bash's "here-document ... delimited by
end-of-file" warning, which is all a top-level heredoc with an indented
terminator produces. Layer 2 pins the witness shape: inside a function (where a
mismatched terminator swallows the closing brace), only the column-0
terminator parses. Layer 3 runs the extracted `diag_last_code` and each
bare `VAR=$(diag_last_code ...)` site against a failing stub `uv`, and
requires every assignment to complete empty. The stub is an executable on
PATH in the same shape as tests/test_runner_pool_outcome_is_monotonic.py's
harness, never a mock.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github/workflows/runner-pool.yml"

UV_STUB = "#!/bin/bash\nexit 1\n"

FUNC_HEADER = "diag_last_code() {"


def modern_bash() -> str:
    """GitHub runners use bash 5. macOS /bin/bash is 3.2, where an EMPTY array
    expansion such as "${SELECT_ARGS[@]}" is an "unbound variable" error under
    set -u. A harness dying that way reports the workflow broken for the
    wrong reason, so the runner-pool tests share this check."""
    bash = shutil.which("bash")
    assert bash, "no bash on PATH"
    version = subprocess.run(
        [bash, "-c", 'echo "${BASH_VERSINFO[0]} ${BASH_VERSINFO[1]}"'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert (int(version[0]), int(version[1])) >= (4, 4), f"{bash} is bash {version}; need >= 4.4"
    return bash


def load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def step_label(step: dict, index: int) -> str:
    return str(step.get("id") or step.get("name") or f"step {index}")


def run_blocks() -> list[tuple[str, str]]:
    """Every step-level `run:` in the file, rendered by the YAML literal block
    rule. The parser applies the dedent, which is exactly what GitHub applies.
    Labels are `job/step`, so a `run:` block added to another job is covered
    too. (The teardown job today is a `uses:` call with no `run:` blocks.)"""
    doc = load()
    blocks: list[tuple[str, str]] = []
    for job_id, job in doc["jobs"].items():
        for i, step in enumerate(job.get("steps") or []):
            if "run" in step:
                blocks.append((f"{job_id}/{step_label(step, i)}", str(step["run"])))
    return blocks


def provision_run() -> str:
    steps = load()["jobs"]["pool"].get("steps") or []
    matches = [s for s in steps if s.get("id") == "provision"]
    assert len(matches) == 1, f"expected exactly one provision step, found {len(matches)}"
    return str(matches[0]["run"])


def bash_n(bash: str, script: str, tmp_path: Path, name: str) -> subprocess.CompletedProcess[str]:
    file = tmp_path / name
    file.write_text(script, encoding="utf-8")
    return subprocess.run(
        [bash, "-n", str(file)],
        capture_output=True,
        text=True,
        timeout=10,
    )


# bash's warning when a heredoc runs to end-of-file without its terminator.
# At top level it is ONLY a warning (exit 0): the rest of the block silently
# became heredoc text (CodeRabbit on #557).
HEREDOC_AT_EOF = re.compile(r"here-document at line \d+ delimited by end-of-file")


def layer1_rejects(proc: subprocess.CompletedProcess[str]) -> bool:
    """Whether a `bash -n` result fails Layer 1: a parse error, or a heredoc
    that ran to end-of-file, which bash reports only as a warning."""
    return proc.returncode != 0 or bool(HEREDOC_AT_EOF.search(proc.stderr))


def run_probe(bash: str, tmp_path: Path, script: str) -> subprocess.CompletedProcess[str]:
    """Run the probe the way GitHub runs a `run:` block: `bash -e`, a cwd with
    no `pyproject.toml` (the harness's `cwd=tmp_path`), and a PATH headed by
    the stub directory."""
    stubs = tmp_path / "bin"
    stubs.mkdir()
    stub = stubs / "uv"
    stub.write_text(UV_STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    work = tmp_path / "cwd"
    work.mkdir()
    env = {"PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}", "HOME": str(work)}
    return subprocess.run(
        [bash, "-e", "-c", script],
        capture_output=True,
        text=True,
        cwd=work,
        timeout=30,
        env=env,
    )


def extract_diag_function(run: str) -> str:
    """The rendered function verbatim, from `diag_last_code() {` to its
    closing brace on its own line."""
    lines = run.splitlines()
    assert FUNC_HEADER in lines, "diag_last_code() vanished from the provision block"
    start = lines.index(FUNC_HEADER)
    closers = [i for i in range(start + 1, len(lines)) if lines[i] == "}"]
    assert closers, "diag_last_code() lost its closing brace in rendering"
    return "\n".join(lines[start : closers[0] + 1])


def bare_diag_assignments(run: str) -> list[tuple[str, str]]:
    """The `VAR=$(diag_last_code ...)` sites whose exit status reaches
    `set -e`. Sites behind a `||` guard never reach it, so the probe skips
    them — that one (the archive walk) guards itself for a reason."""
    sites: list[tuple[str, str]] = []
    for line in run.splitlines():
        match = re.match(r"^\s*([A-Za-z_]\w*)=\$\(diag_last_code\b", line)
        # group(1) is typed str | None in the 3.13+ stubs; narrow through a
        # variable so the tuple append is sound on every stub version.
        var = match.group(1) if match else None
        if var and "||" not in line:
            sites.append((var, line))
    return sites


def assignment_probe(run: str, fail_open: bool) -> str:
    """The block's function plus every bare site, with a per-site check that
    the assignment completed empty. `fail_open=False` strips the `return
    0` — that is the defect 2 mutation."""
    func = extract_diag_function(run)
    if not fail_open:
        func = re.sub(r"(?m)^  return 0$", "", func, count=1)
    lines = ["set -uo pipefail", *func.splitlines()]
    for code, (var, site) in enumerate(bare_diag_assignments(run), start=91):
        lines.append(site)
        lines.append(f'[ "${{{var}}}" = "" ] || exit {code}')
    lines.append("echo probe-ok")
    return "\n".join(lines) + "\n"


def test_the_pool_job_exposes_twelve_run_blocks() -> None:
    """The smoke layers only matter against the full set. A walk that found a
    fragment of clean blocks would pass and pin nothing."""
    labels = [label for label, _ in run_blocks()]
    assert len(labels) == 12, f"expected 12 run: blocks, saw {len(labels)}: {labels}"
    assert "pool/job_needs" in labels, f"the job-needs check left the walk: {labels}"
    assert len(set(labels)) == len(labels), f"step labels must be unique: {labels}"


def test_every_rendered_run_block_passes_bash_n(tmp_path: Path) -> None:
    """Layer 1: all twelve blocks must parse under bash after the YAML
    dedent. This is the live-workflow check for the defect 1 class —
    re-embedding a helper as a body-column heredoc swallows the block to
    EOF and lands here, not in the 12-scenario harness where the symptom
    is one deploy instead of two."""
    bash = modern_bash()
    for i, (label, script) in enumerate(run_blocks(), start=1):
        proc = bash_n(bash, script, tmp_path, f"block-{i:02d}.sh")
        assert not layer1_rejects(proc), f"step {label!r} does not parse: {proc.stderr}"


def test_the_job_needs_block_reports_a_failed_check_under_set_e(tmp_path: Path) -> None:
    """The block's own check fails here (`python3` is a stub that exits 1). Under
    `bash -e` the block must still write both outcome lines before it stops, or the
    rollback teardown sees no outcome and holds."""
    bash = modern_bash()
    stubs = tmp_path / "bin"
    stubs.mkdir()
    stub = stubs / "python3"
    stub.write_text(UV_STUB, encoding="utf-8")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    output = tmp_path / "output"
    proc = subprocess.run(
        [bash, "-e", "-c", dict(run_blocks())["pool/job_needs"]],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        timeout=30,
        env={
            "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
        },
    )
    assert proc.returncode == 1, proc.stderr
    assert output.read_text(encoding="utf-8").splitlines() == [
        "deployment_outcome=no-deployment",
        "failure_reason=JOB_NEEDS_REFUSED",
    ]


def test_an_indented_top_level_heredoc_terminator_fails_layer_1(tmp_path: Path) -> None:
    """Layer 1, mutation (CodeRabbit on #557): the render step's `SDL` heredoc
    is at TOP level, where an indented terminator makes bash only WARN that the
    here-document hit end-of-file, and `bash -n` still exits 0 because the
    rest of the block silently became heredoc text. The live block must be
    rejected in that shape, so Layer 1 treats the warning as a failure."""
    bash = modern_bash()
    blocks = dict(run_blocks())
    render = blocks["pool/render"]
    lines = render.splitlines()
    assert lines.count("SDL") == 1, "expected exactly one column-0 SDL terminator in pool/render"
    mutant = "\n".join("  SDL" if line == "SDL" else line for line in lines) + "\n"
    clean = bash_n(bash, render, tmp_path, "render.sh")
    assert not layer1_rejects(clean), f"the live render block fails Layer 1: {clean.stderr}"
    proc = bash_n(bash, mutant, tmp_path, "render-mutant.sh")
    assert proc.returncode == 0, "bash -n now rejects this shape outright; revisit the docstring"
    assert layer1_rejects(proc), f"an indented SDL terminator passed Layer 1: {proc.stderr!r}"


def test_a_body_column_heredoc_terminator_fails_bash_n(tmp_path: Path) -> None:
    """Layer 2, bad witness (defect 1 shape). The function wrapper is what
    makes this fail: at top level bash only WARNS on a mismatched terminator
    and exits 0, but inside a function the unterminated heredoc swallows the
    closing brace and `bash -n` rejects the block before any of it runs.
    A top-level witness would pass here and pin nothing."""
    bad = "f() {\n  python3 - <<'PYEOF'\n  print('ok')\n    PYEOF\n}\n"
    proc = bash_n(modern_bash(), bad, tmp_path, "bad.sh")
    assert proc.returncode != 0, f"body-column terminator parsed cleanly: {proc.stderr!r}"


def test_a_column_zero_heredoc_terminator_passes_bash_n(tmp_path: Path) -> None:
    """Layer 2, good witness: with the same dedent rules, the column-0
    terminator matches and the same function parses."""
    good = "f() {\n  python3 - <<'PYEOF'\n  print('ok')\nPYEOF\n}\n"
    proc = bash_n(modern_bash(), good, tmp_path, "good.sh")
    assert proc.returncode == 0, f"column-zero terminator rejected: {proc.stderr}"


def test_a_caller_of_a_fail_open_diag_read_survives_set_e(tmp_path: Path) -> None:
    """Layer 3, base (defect 2 probe): with the helper's `uv` call failing,
    every bare site must still complete under `set -e` with an empty value,
    because `diag_last_code` rescues its own exit status with `return 0`.
    The probe is the extracted function — not a copy — so a shape change in
    the workflow is a shape change in the probe."""
    bash = modern_bash()
    run = provision_run()
    assert run.lstrip().startswith("set -uo pipefail"), (
        "extraction did not start at the block head"
    )
    assert "  return 0" in extract_diag_function(run), (
        "the fail-open `return 0` left diag_last_code()"
    )
    sites = [var for var, _ in bare_diag_assignments(run)]
    assert sorted(sites) == ["DIAG_CODE", "POST_DIAG"], f"unexpected bare sites: {sites}"
    probe = assignment_probe(run, fail_open=True)
    syntax = bash_n(bash, probe, tmp_path, "probe.sh")
    assert syntax.returncode == 0, f"the probe itself does not parse: {syntax.stderr}"
    proc = run_probe(bash, tmp_path, probe)
    assert proc.returncode == 0, (
        "a bare $(diag_last_code ...) aborted the block under set -e: "
        f"rc={proc.returncode} stderr={proc.stderr!r}"
    )
    assert "probe-ok" in proc.stdout


def test_removing_return_zero_from_diag_last_code_fails_the_assignment_probe(
    tmp_path: Path,
) -> None:
    """Layer 3, mutation (defect 2 check): strip `return 0` and the same probe
    goes red at the first bare site — a failing simple command that `set -e`
    kills. It must fail at RUNTIME with `bash -n` still clean: a syntactically
    valid, semantically fatal shape is exactly what the helper's unit tests
    could never see."""
    bash = modern_bash()
    run = provision_run()
    func = extract_diag_function(run)
    assert "  return 0" in func
    # The body comments NAME `return 0`, so check the STATED FORM (two-space
    # indent, newline-terminated), not the bare text.
    mutant = re.sub(r"(?m)^  return 0$", "", func, count=1)
    assert mutant != func, "the mutation changed nothing; the probe would be a no-op"
    assert "  return 0\n" not in mutant, "the fail-open statement survived the mutation"
    probe = assignment_probe(run, fail_open=False)
    syntax = bash_n(bash, probe, tmp_path, "mutant.sh")
    assert syntax.returncode == 0, f"the mutated probe does not parse: {syntax.stderr}"
    proc = run_probe(bash, tmp_path, probe)
    assert proc.returncode != 0, "without `return 0` the probe still passed; set -e not visible"
    assert "probe-ok" not in proc.stdout
