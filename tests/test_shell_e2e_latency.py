"""#391: a spent 30s budget is a PROVIDER-LATENCY outcome, not an exec defect.

Ruling D-20261223-099: when a lease-shell exec call in the E2E hits its timeout,
the run must fail with a distinct, named outcome saying the provider did not
answer within the budget — command label and budget, never command output or env
values — separate from a real exec failure (non-zero exit, bad output, transport
error). No retry, no budget change.

The E2E it covers needs live Akash credentials, so the claim is tested two ways:
the translation (timeout => typed outcome; real failure => untouched) as a unit,
and `main()` driven to the step-4 exec with a scripted `subprocess.run` — exactly
the #389 failure mode, a `stat` the provider simply did not answer in time.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from just_akash import test_shell_e2e as shell_e2e
from just_akash.test_shell_e2e import ProviderLatencyTimeout, run_labeled

#: The dseq of the run that failed on #389.
_DSEQ = "1789770299555"


def test_a_spent_budget_is_the_latency_outcome(monkeypatch):
    """A TimeoutExpired from the transport becomes the typed latency outcome,
    carrying the command label and the budget."""

    def _hangs(argv, **kwargs):
        raise subprocess.TimeoutExpired(cmd="just-akash exec", timeout=30)

    monkeypatch.setattr(shell_e2e.subprocess, "run", _hangs)
    with pytest.raises(ProviderLatencyTimeout) as exc_info:
        run_labeled(
            shell_e2e._cmd_exec("stat -c %a /tmp/e2e-test.env", _DSEQ),
            operation="exec: stat -c %a /tmp/e2e-test.env",
            timeout=30,
        )
    e = exc_info.value
    assert e.operation == "exec: stat -c %a /tmp/e2e-test.env"
    assert e.budget_s == 30
    assert str(e) == (
        "provider latency: exec: stat -c %a /tmp/e2e-test.env did not answer within the 30s budget"
    )
    # The TimeoutExpired is replaced, not chained under the typed outcome: it
    # carries the partial output flushed before the kill, and the outcome exists
    # precisely to report the budget with no output. `from None` is proven by
    # the suppressed context — a plain `raise` also leaves `__cause__` None but
    # would still chain and render the TimeoutExpired (and its output) under
    # the typed outcome.
    assert e.__cause__ is None
    assert e.__suppress_context__ is True


def test_the_latency_outcome_never_carries_output_or_env_values(monkeypatch):
    """The TimeoutExpired CARRIES partial output flushed before the kill. The
    typed outcome reports label and budget only — never that output, never env
    values, even when the hung command's partial streams held them."""

    def _hangs(argv, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd="just-akash exec",
            timeout=30,
            output="PARTIAL_OUTPUT=must_not_appear\n",
            stderr="PARTIAL_STDERR=must_not_appear\n",
        )

    monkeypatch.setattr(shell_e2e.subprocess, "run", _hangs)
    with pytest.raises(ProviderLatencyTimeout) as exc_info:
        run_labeled(
            shell_e2e._cmd_exec("cat /tmp/e2e-test.env", _DSEQ),
            operation="exec: cat /tmp/e2e-test.env",
            timeout=30,
        )
    rendered = str(exc_info.value)
    for token in ("must_not_appear", "PARTIAL_OUTPUT", "PARTIAL_STDERR"):
        assert token not in rendered, f"{token!r} leaked into: {rendered!r}"


def test_a_real_exec_failure_is_not_the_latency_outcome(monkeypatch):
    """A non-zero exit is a real exec failure: it passes through untouched, so
    the verdicts that judge it (rc, output) still get their evidence."""
    result = subprocess.CompletedProcess(
        ["just-akash", "exec"], returncode=1, stdout="", stderr="provider error"
    )
    monkeypatch.setattr(shell_e2e.subprocess, "run", lambda *a, **k: result)
    assert (
        run_labeled(
            shell_e2e._cmd_exec("stat -c %a /tmp/e2e-test.env", _DSEQ),
            operation="exec: stat -c %a /tmp/e2e-test.env",
            timeout=30,
        )
        is result
    )


def test_a_transport_error_is_not_the_latency_outcome(monkeypatch):
    """A transport error (no process answer at all) is a real failure, not
    latency — it passes through untouched."""

    def _missing(argv, **kwargs):
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr(shell_e2e.subprocess, "run", _missing)
    with pytest.raises(FileNotFoundError):
        run_labeled(
            shell_e2e._cmd_exec("echo hello from lease-shell", _DSEQ),
            operation="exec: echo hello from lease-shell",
            timeout=30,
        )


def test_run_labeled_makes_exactly_one_call_with_the_budget(monkeypatch):
    """⛔ No retry, no budget change — pinned INSIDE the wrapper, where the
    other tests in this file cannot see. A retry loop around the call, or a
    dropped `timeout=` (spending run's 60s default while the outcome says 30s),
    would survive every other test here.
    """
    calls: list[tuple[list[str], dict]] = []

    def _record(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(shell_e2e, "run", _record)
    result = run_labeled(
        shell_e2e._cmd_exec("echo hello from lease-shell", _DSEQ),
        operation="exec: echo hello from lease-shell",
        timeout=30,
    )
    assert len(calls) == 1, f"run_labeled retried the exec: {len(calls)} calls to run"
    _argv, kwargs = calls[0]
    assert kwargs.get("timeout") == 30, (
        f"run_labeled did not pass the 30s budget to run: {kwargs!r} — the 60s "
        "default would be spent while the outcome reports a 30s budget"
    )
    assert result.returncode == 0


def test_run_labeled_does_not_retry_a_spent_budget(monkeypatch):
    """⛔ The retry the ruling forbids fires AFTER a failure, so the no-retry pin
    must count calls on the failing path: one TimeoutExpired, one call, then the
    typed outcome. A loop that retries on timeout would spend 60s while reporting 30s.
    """
    calls: list[list[str]] = []

    def _hangs(argv, **kwargs):
        calls.append(argv)
        raise subprocess.TimeoutExpired(cmd="just-akash exec", timeout=30)

    monkeypatch.setattr(shell_e2e, "run", _hangs)
    with pytest.raises(ProviderLatencyTimeout):
        run_labeled(
            shell_e2e._cmd_exec("stat -c %a /tmp/e2e-test.env", _DSEQ),
            operation="exec: stat -c %a /tmp/e2e-test.env",
            timeout=30,
        )
    assert len(calls) == 1, f"run_labeled retried a spent budget: {len(calls)} calls"


def test_run_labeled_does_not_retry_a_real_failure(monkeypatch):
    """A non-zero exit is a real exec failure: returned untouched, after ONE call."""
    calls: list[list[str]] = []

    def _fails(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    monkeypatch.setattr(shell_e2e, "run", _fails)
    result = run_labeled(
        shell_e2e._cmd_exec("echo hello from lease-shell", _DSEQ),
        operation="exec: echo hello from lease-shell",
        timeout=30,
    )
    assert result.returncode == 1
    assert len(calls) == 1, f"run_labeled retried a real failure: {len(calls)} calls"


def test_every_lease_shell_exec_and_inject_call_translates_its_own_timeout():
    """⛔ THE WIRING, NOT THE SAMPLE. Driving main() to step 4 proves the echo
    exec; the inject, cat and stat calls are only reached when the run is going
    well. So assert the structure: every `_cmd_exec`/`_cmd_inject` call in main
    goes through `run_labeled` — a bare `run` there would let a spent budget
    escape as an untyped TimeoutExpired, the exact "Unexpected error ... timed
    out after 30 seconds" misattribution this file removes.

    The status probes stay on bare `run`: their timeout is a deliberately spent
    ATTEMPT in a poll loop, which the loop's own except already handles.
    """
    import ast
    import pathlib

    src = pathlib.Path(shell_e2e.__file__).read_text(encoding="utf-8")
    tree = ast.parse(src)
    main_fn = next(
        n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "main"
    )
    bare = []
    for node in ast.walk(main_fn):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id != "run":
            continue
        seg = ast.get_source_segment(src, node) or ""
        if "_cmd_exec(" in seg or "_cmd_inject(" in seg:
            bare.append(f"line {node.lineno}: {seg}")
    assert not bare, (
        "a lease-shell exec/inject call still goes through bare run — a timeout "
        f"there reports as an unexpected error, not the latency outcome: {bare}"
    )

    # Positive control: the wiring test above only forbids bare run. Moving a
    # call to `subprocess.run` directly, or removing it, would stay green
    # without these. Assert the four run_labeled calls with their operation
    # labels and their 30s budgets — one each of echo, inject, cat, stat.
    labeled = []
    for node in ast.walk(main_fn):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "run_labeled"
        ):
            continue
        kwargs = {k.arg: k.value for k in node.keywords}
        timeout = kwargs.get("timeout")
        operation = kwargs.get("operation")
        labeled.append(
            (
                (ast.get_source_segment(src, operation) or "") if operation is not None else "",
                timeout.value if isinstance(timeout, ast.Constant) else None,
            )
        )
    assert len(labeled) == 4, (
        "expected the four lease-shell operations (echo, inject, cat, stat) "
        f"through run_labeled in main; found {len(labeled)}: {labeled}"
    )
    for marker in (
        "exec: echo hello from lease-shell",
        "inject",
        "exec: cat ",
        "exec: stat -c %a",
    ):
        assert sum(1 for op, _ in labeled if marker in op) == 1, (
            f"the {marker!r} operation is missing or duplicated among the "
            f"run_labeled calls: {labeled}"
        )
    assert all(timeout == 30 for _, timeout in labeled), (
        f"a lease-shell operation lost its 30s budget in main: {[t for _, t in labeled]}"
    )


def _drive_main_to_the_exec_step(monkeypatch, tmp_path, capsys, exec_result):
    """Drive `main()` through deploy + lease readiness to the step-4 exec.

    `exec_result` is what the step-4 `just-akash exec` subprocess does: raise
    (the #389 mode) or return a CompletedProcess (a real result). Everything the
    run would otherwise spend real money or real seconds on is scripted.
    """
    import time as _time

    def fake_subprocess_run(argv, **kwargs):
        subcommand = argv[3]  # ["uv", "run", "just-akash", <subcommand>, ...]
        if subcommand == "status":
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps(
                    {
                        "status": "ready",
                        "provider": "203.0.113.7",
                        "ssh_host": "203.0.113.7",
                        "ssh_port": "2222",
                    }
                ),
                "",
            )
        if subcommand == "exec":
            return exec_result(argv, kwargs)
        # logs / events: the diagnostic battery — nothing to say
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("AKASH_API_KEY", "configured")
    monkeypatch.setenv("AKASH_PROVIDERS", "203.0.113.7")
    monkeypatch.setenv("SSH_PUBKEY", "ssh-ed25519 AAAATEST test@example")
    monkeypatch.setattr(shell_e2e, "resolve_tiers", lambda: ([], ["203.0.113.7"], []))
    monkeypatch.setattr(shell_e2e, "assert_provider_in_tiers", lambda *a: True)
    monkeypatch.setattr(shell_e2e, "install_signal_cleanup", lambda _ref: None)
    # Real monotonic/time, no sleep: the 10s propagation wait is a constant the
    # verdict does not depend on.
    monkeypatch.setattr(
        shell_e2e,
        "time",
        type(
            "time",
            (),
            {
                "sleep": staticmethod(lambda _s: None),
                "monotonic": staticmethod(_time.monotonic),
                "time": staticmethod(_time.time),
            },
        ),
    )
    monkeypatch.setattr(
        shell_e2e,
        "receipt_environment",
        lambda _label: (str(tmp_path / "receipt.json"), "e2e-op-latency", {}),
    )
    monkeypatch.setattr(
        shell_e2e,
        "receipt_identity",
        lambda _path, _op: (
            {
                "expected_owner": "akash1owner",
                "group_population": ["group-one"],
                "credential_binding": None,
            },
            _DSEQ,
        ),
    )
    monkeypatch.setattr(
        shell_e2e,
        "run_process_group",
        lambda *a, **k: (
            subprocess.CompletedProcess(["just", "up"], 0, f"DSEQ: {_DSEQ}\n", ""),
            False,
        ),
    )
    monkeypatch.setattr(shell_e2e, "verified_cleanup", lambda _ref: True)
    monkeypatch.setattr(shell_e2e.subprocess, "run", fake_subprocess_run)

    with pytest.raises(SystemExit) as excinfo:
        shell_e2e.main()
    assert excinfo.value.code == 1
    return capsys.readouterr().out


def test_a_timeout_in_the_e2e_is_reported_as_the_latency_outcome(monkeypatch, tmp_path, capsys):
    """The #389 mode: the provider does not answer the step-4 exec within the
    30s budget. The run reports the latency outcome — label and budget — not an
    "unexpected error", and not the raw TimeoutExpired text."""

    def _hangs(argv, kwargs):
        raise subprocess.TimeoutExpired(cmd="just-akash exec", timeout=30)

    out = _drive_main_to_the_exec_step(monkeypatch, tmp_path, capsys, _hangs)
    assert "provider latency" in out
    assert "exec: echo hello from lease-shell" in out
    assert "30s budget" in out
    assert "Unexpected error" not in out
    assert "timed out after" not in out


def test_a_real_failure_in_the_e2e_still_reports_an_exec_failure(monkeypatch, tmp_path, capsys):
    """A real exec failure (non-zero exit) still reports as an exec failure —
    with its evidence — and not as the latency outcome."""

    def _fails(argv, kwargs):
        return subprocess.CompletedProcess(argv, 1, "", "provider exec error")

    out = _drive_main_to_the_exec_step(monkeypatch, tmp_path, capsys, _fails)
    assert "provider latency" not in out
    assert "expected output not verified (rc=1)" in out
    assert "exec_output_unverified" in out
