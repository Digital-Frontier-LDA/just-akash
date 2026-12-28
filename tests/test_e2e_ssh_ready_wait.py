"""Step 6's SSH cross-check waits for the lease's sshd, and never retries an answer (#258).

The lease container starts sshd only after `apt-get install openssh-server`, so the
readiness gate (lease ready) can pass while nothing listens on port 22 yet. On
2026-12-28 the single 15 s attempt reached onidc's port during that window and got
"Connection closed by <host> port <port>" (rc=255) from a healthy lease. The fix
retries ONLY that connection stage, for a bounded time. These tests pin both halves:
the wait happens, and an auth refusal, a non-255 exit or a wrong answer is judged
on the first attempt.
"""

from __future__ import annotations

import ast
import pathlib
import subprocess

import pytest

from just_akash import test_shell_e2e as e2e

_SRC_PATH = pathlib.Path(e2e.__file__)
_SRC = _SRC_PATH.read_text(encoding="utf-8")

CMD = ["ssh", "-p", "30930", "root@host", "cat /tmp/e2e-test.env"]
CLOSED = "Connection closed by 213.146.212.69 port 30930\n"
REFUSED = "ssh: connect to host 213.146.212.69 port 30930: Connection refused\n"
DENIED = "root@213.146.212.69: Permission denied (publickey).\n"
GOOD = "KEY=injected_value\nOTHER=second_value\n"


class FakeTime:
    """A clock that only moves when an attempt runs or the loop sleeps."""

    def __init__(self, attempt_s: float = 0.5) -> None:
        self.now = 1000.0
        self.attempt_s = attempt_s
        self.sleeps: list[float] = []
        self.starts: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


def scripted(ft: FakeTime, outcomes):
    """A fake subprocess.run that plays `outcomes` in order (the last one repeats)."""
    calls = {"n": 0}

    def run(cmd, *, capture_output, text, timeout):
        assert cmd == CMD and capture_output and text and timeout == e2e.SSH_ATTEMPT_TIMEOUT_S
        ft.starts.append(ft.now)
        ft.now += ft.attempt_s
        i = min(calls["n"], len(outcomes) - 1)
        calls["n"] += 1
        out = outcomes[i]
        if out == "timeout":
            raise subprocess.TimeoutExpired(cmd, timeout)
        rc, stdout, stderr = out
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)

    return run, calls


def wait(ft: FakeTime, run, **kw):
    # Patched, not injected: the wait calls subprocess.run at its own call site so the
    # no-shell ratchet (tests/test_no_shell_subprocess.py) can judge it.
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(e2e.subprocess, "run", run)
        return e2e._ssh_until_listening(CMD, _sleep=ft.sleep, _clock=ft.clock, **kw)


def test_a_dropped_connection_is_retried_until_sshd_answers():
    ft = FakeTime()
    run, calls = scripted(ft, [(255, "", CLOSED), (255, "", REFUSED), (0, GOOD, "")])
    result, attempts, _ = wait(ft, run)
    assert result is not None and result.returncode == 0 and "injected_value" in result.stdout
    assert attempts == 3 and calls["n"] == 3
    assert ft.sleeps == [e2e.SSH_READY_INTERVAL_S] * 2


@pytest.mark.parametrize(
    "outcome",
    [
        (255, "", DENIED),  # sshd answered and refused the key: an answer
        (255, "", CLOSED + DENIED),  # a refusal wins even beside a connection message
        (1, "", "cat: /tmp/e2e-test.env: No such file or directory\n"),  # the command ran
        (0, "KEY=wrong\n", ""),  # wrong content is judged by the caller, not retried
    ],
)
def test_an_answer_is_returned_on_the_first_attempt(outcome):
    ft = FakeTime()
    run, calls = scripted(ft, [outcome, (0, GOOD, "")])
    result, attempts, _ = wait(ft, run)
    assert attempts == 1 and calls["n"] == 1 and ft.sleeps == []
    assert result is not None
    assert (result.returncode, result.stdout, result.stderr) == outcome


def test_the_wait_is_bounded_and_returns_the_last_failure():
    ft = FakeTime(attempt_s=0.5)
    run, calls = scripted(ft, [(255, "", CLOSED)])
    result, attempts, elapsed = wait(ft, run, deadline_s=30.0, interval_s=5.0)
    assert result is not None and result.returncode == 255 and "Connection closed" in result.stderr
    first = ft.starts[0]
    # every attempt starts within the deadline, and the next one would not
    assert all(s - first <= 30.0 for s in ft.starts)
    assert ft.starts[-1] - first + ft.attempt_s + 5.0 > 30.0
    assert attempts == calls["n"] == len(ft.starts) > 1
    assert elapsed <= 30.0


def test_a_timed_out_attempt_is_retried_and_reported_as_none_at_the_deadline():
    ft = FakeTime(attempt_s=e2e.SSH_ATTEMPT_TIMEOUT_S)
    run, _ = scripted(ft, ["timeout", (0, GOOD, "")])
    result, attempts, _ = wait(ft, run)
    assert result is not None and result.returncode == 0 and attempts == 2

    ft = FakeTime(attempt_s=e2e.SSH_ATTEMPT_TIMEOUT_S)
    run, _ = scripted(ft, ["timeout"])
    result, attempts, _ = wait(ft, run, deadline_s=60.0, interval_s=5.0)
    assert result is None and attempts > 1


def test_the_defaults_are_a_bounded_wait():
    assert 0 < e2e.SSH_READY_INTERVAL_S < e2e.SSH_READY_DEADLINE_S <= 300
    assert e2e.SSH_ATTEMPT_TIMEOUT_S == 15


def test_step_6_uses_the_wait_for_its_ssh_call():
    """The cross-check goes through the wait, and no direct ssh subprocess.run is left."""
    tree = ast.parse(_SRC)
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    calls = [n for n in ast.walk(main) if isinstance(n, ast.Call)]
    waits = [
        c
        for c in calls
        if isinstance(c.func, ast.Name)
        and c.func.id == "_ssh_until_listening"
        and c.args
        and isinstance(c.args[0], ast.Name)
        and c.args[0].id == "verify_cmd"
    ]
    assert waits, "step 6 no longer sends its ssh command through _ssh_until_listening"
    direct = [
        c
        for c in calls
        if isinstance(c.func, ast.Attribute)
        and c.func.attr == "run"
        and isinstance(c.func.value, ast.Name)
        and c.func.value.id == "subprocess"
        and c.args
        and isinstance(c.args[0], ast.Name)
        and c.args[0].id == "verify_cmd"
    ]
    assert not direct, "a direct subprocess.run(verify_cmd, ...) bypasses the sshd wait"
