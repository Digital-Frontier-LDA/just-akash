"""ssh transport: nothing is sent to a host whose key cannot be verified (just-akash-xit).

The lease carries no trusted ssh host key, so the ssh transport refuses secret injection
and any piped or redirected input, before ssh starts. `exec` still runs when there is no
input to lose, always with ssh's own stdin closed; `connect` runs only with a terminal on
stdin, with a warning.

File descriptor 0 is really replaced in these tests; the ssh process never is started.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import pty
import select
import signal
import socket
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest

from just_akash.transport import SSHTransport, TransportConfig
from tests._creds import fake_api_key, fake_secret

SSH_INFO = {"host": "h", "port": 22}
SSH_CMD = ["ssh", "-p", "22", "root@h"]


def _make_transport() -> SSHTransport:
    t = SSHTransport(TransportConfig(dseq="123", api_key=fake_api_key()))
    t._ssh_info = dict(SSH_INFO)
    t._key_path = "/key"
    return t


@pytest.fixture
def spawned(monkeypatch) -> list[tuple[list[str], dict]]:
    """Every ssh process that would have been started, as (argv, kwargs)."""
    calls: list[tuple[list[str], dict]] = []

    def run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def execvp(_file, argv):
        calls.append((argv, {}))
        raise SystemExit(0)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "execvp", execvp)
    return calls


def _cli(monkeypatch, *args: str) -> object:
    """Run the real CLI on a deployment with no lease, so the default transport falls back."""
    from just_akash.cli import main

    monkeypatch.setattr(sys, "argv", ["just-akash", *args])
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    with (
        patch(
            "just_akash.wallet_pool.select_client_for_dseq",
            side_effect=lambda dseq, *, client_factory: client_factory("test-key"),
        ),
        patch("just_akash.api.AkashConsoleAPI") as api,
        patch("just_akash.cli._require_ssh", return_value=(dict(SSH_INFO), list(SSH_CMD))),
    ):
        api.return_value.get_deployment.return_value = {"leases": []}
        try:
            main()
        except SystemExit as e:
            return e.code
    return 0


def _flags(entry: str) -> list[str]:
    return ["--transport", "ssh"] if entry == "cli" else []


def _warnings(err: str) -> list[str]:
    return [line for line in err.splitlines() if line.startswith("Warning:")]


def _assert_refusal_text(err: str) -> None:
    for part in ("host key", "cannot be verified", "lease-shell", "status", "retry"):
        assert part in err, f"{part!r} missing from the refusal: {err!r}"


# ── exec: what file descriptor 0 is decides ───────────────────────────────────


@contextlib.contextmanager
def _stdin(kind: str, tmp_path: Path) -> Iterator[None]:
    """Make file descriptor 0 the given kind of input, and restore it afterwards."""
    peer = -1
    if kind == "missing":
        fd = -1
    elif kind == "file":
        path = tmp_path / "input"
        path.write_text("content")
        fd = os.open(path, os.O_RDONLY)
    elif kind == "devnull":
        fd = os.open(os.devnull, os.O_RDONLY)
    elif kind == "terminal":
        peer, fd = pty.openpty()
    elif kind.startswith("socket"):
        ours, theirs = socket.socketpair()
        if "shutdown" in kind:
            theirs.shutdown(socket.SHUT_WR)
        fd, peer = ours.detach(), theirs.detach()
    else:
        fd, peer = os.pipe()
    if "data" in kind:
        os.write(peer, b"content")
    if "closed" in kind:
        os.close(peer)
        peer = -1
    saved = os.dup(0)
    if fd >= 0:
        os.dup2(fd, 0)
    else:
        os.close(0)
    try:
        yield
    finally:
        os.dup2(saved, 0)
        for open_fd in (saved, fd, peer):
            if open_fd >= 0:
                os.close(open_fd)


@contextlib.contextmanager
def _time_limit(seconds: float = 5) -> Iterator[None]:
    def expire(*_):
        raise AssertionError("the command blocked on its stdin")

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _always_readable(rlist, _wlist, _xlist, _timeout=None):
    """A select that saw a byte, which another reader of the same pipe then took."""
    return rlist, [], []


def _exec(entry: str, kind: str, monkeypatch, capsys, tmp_path) -> tuple[object, str]:
    """Run `exec` through one entry point; return (exit code, everything on stderr)."""
    code: object = None
    raised = ""
    with _stdin(kind, tmp_path), _time_limit():
        if entry == "transport":
            try:
                code = _make_transport().exec("cat")
            except RuntimeError as e:
                code, raised = 1, str(e)
        else:
            code = _cli(monkeypatch, "exec", "--dseq", "123", *_flags(entry), "cat")
    return code, raised + capsys.readouterr().err


@pytest.mark.parametrize("entry", ["cli", "cli-fallback", "transport"])
class TestExecInput:
    @pytest.mark.parametrize("kind", ["file", "pipe-data", "pipe-data-closed", "socket-data"])
    def test_input_is_refused_before_ssh_starts(
        self, monkeypatch, capsys, tmp_path, spawned, entry, kind
    ):
        code, err = _exec(entry, kind, monkeypatch, capsys, tmp_path)
        assert spawned == [], "ssh was started although input was waiting"
        assert code == 1
        _assert_refusal_text(err)

    @pytest.mark.parametrize("kind", ["pipe-idle", "socket-idle"])
    def test_an_idle_open_pipe_runs_with_one_warning(
        self, monkeypatch, capsys, tmp_path, spawned, entry, kind
    ):
        """Common in CI: the pipe is open and nobody writes. It must not block."""
        code, err = _exec(entry, kind, monkeypatch, capsys, tmp_path)
        assert code == 0, err
        assert [kwargs.get("stdin") for _, kwargs in spawned] == [subprocess.DEVNULL]
        assert len(_warnings(err)) == 1, err
        assert "not sent" in _warnings(err)[0]

    @pytest.mark.parametrize("kind", ["pipe-idle", "socket-idle"])
    def test_a_byte_taken_by_another_reader_does_not_block(
        self, monkeypatch, capsys, tmp_path, spawned, entry, kind
    ):
        """The writer is still open, so a blocking read would wait for as long as it lives."""
        monkeypatch.setattr(select, "select", _always_readable)
        code, err = _exec(entry, kind, monkeypatch, capsys, tmp_path)
        assert code == 0, err
        assert [kwargs.get("stdin") for _, kwargs in spawned] == [subprocess.DEVNULL]
        assert len(_warnings(err)) == 1, err
        assert "not sent" in _warnings(err)[0]

    @pytest.mark.parametrize(
        "kind",
        ["pipe-closed", "socket-closed", "socket-shutdown", "devnull", "terminal", "missing"],
    )
    def test_no_input_runs_silently(self, monkeypatch, capsys, tmp_path, spawned, entry, kind):
        code, err = _exec(entry, kind, monkeypatch, capsys, tmp_path)
        assert code == 0, err
        assert [kwargs.get("stdin") for _, kwargs in spawned] == [subprocess.DEVNULL]
        assert _warnings(err) == []


@pytest.mark.parametrize("kind", ["pipe-data", "pipe-closed"])
@pytest.mark.parametrize(("module", "broken", "warnings"), [(os, "fstat", 0), (fcntl, "ioctl", 1)])
def test_exec_still_runs_when_stdin_cannot_be_inspected(
    monkeypatch, capsys, tmp_path, spawned, module, broken, warnings, kind
):
    """A closed stdin has no input; one whose waiting bytes can't be counted gets the warning."""

    def fail(*_):
        raise OSError(errno.EBADF, "bad file descriptor")

    with _stdin(kind, tmp_path), _time_limit(), monkeypatch.context() as patched:
        patched.setattr(module, broken, fail)
        code = _make_transport().exec("true")
    assert code == 0
    assert [kwargs.get("stdin") for _, kwargs in spawned] == [subprocess.DEVNULL]
    assert len(_warnings(capsys.readouterr().err)) == warnings


@pytest.mark.parametrize("blocking", [True, False])
@pytest.mark.parametrize("kind", ["pipe-data", "pipe-idle", "pipe-closed"])
def test_exec_leaves_the_stdin_flags_as_they_were(monkeypatch, tmp_path, spawned, kind, blocking):
    """The flags belong to the open pipe, which other processes may share."""
    monkeypatch.setattr(select, "select", _always_readable)
    with _stdin(kind, tmp_path), _time_limit():
        os.set_blocking(0, blocking)
        before = fcntl.fcntl(0, fcntl.F_GETFL)
        with contextlib.suppress(RuntimeError):
            _make_transport().exec("true")
        after = fcntl.fcntl(0, fcntl.F_GETFL)
    assert after == before


@pytest.mark.parametrize("kind", ["pipe-data", "pipe-idle", "pipe-closed"])
def test_exec_never_sets_the_stdin_flags(monkeypatch, tmp_path, spawned, kind):
    """Restoring them is not enough: another process may change them in between."""
    changes: list[tuple] = []
    real_fcntl, real_set_blocking = fcntl.fcntl, os.set_blocking

    def record_fcntl(fd, op, *args):
        if op == fcntl.F_SETFL:
            changes.append((fd, op, *args))
        return real_fcntl(fd, op, *args)

    def record_set_blocking(fd, blocking):
        changes.append((fd, "set_blocking", blocking))
        real_set_blocking(fd, blocking)

    monkeypatch.setattr(select, "select", _always_readable)
    with _stdin(kind, tmp_path), _time_limit(), monkeypatch.context() as patched:
        patched.setattr(fcntl, "fcntl", record_fcntl)
        patched.setattr(os, "set_blocking", record_set_blocking)
        with contextlib.suppress(RuntimeError):
            _make_transport().exec("true")
    assert changes == []


@pytest.mark.parametrize("kind", ["pipe-data", "pipe-idle", "pipe-closed"])
def test_overlapping_probes_leave_the_shared_pipe_as_it_was(monkeypatch, tmp_path, spawned, kind):
    """Another process sharing the pipe made it non-blocking before our check started, and
    restores it while our check looks for data. Our check must not undo that restore."""
    restored: list[bool] = []

    def then_the_other_restores(real):
        def call(*args):
            try:
                return real(*args)
            finally:
                os.set_blocking(0, True)
                restored.append(True)

        return call

    monkeypatch.setattr(select, "select", _always_readable)
    with _stdin(kind, tmp_path), _time_limit():
        before = fcntl.fcntl(0, fcntl.F_GETFL)
        os.set_blocking(0, False)
        with monkeypatch.context() as patched:
            patched.setattr(os, "read", then_the_other_restores(os.read))
            patched.setattr(fcntl, "ioctl", then_the_other_restores(fcntl.ioctl))
            with contextlib.suppress(RuntimeError):
                _make_transport().exec("true")
        after = fcntl.fcntl(0, fcntl.F_GETFL)
    assert restored, "the two checks did not overlap"
    assert after == before, "the caller's pipe was left non-blocking"


# ── inject: always refused ────────────────────────────────────────────────────


class TestInjectRefused:
    @pytest.mark.parametrize("entry", ["cli", "cli-fallback"])
    def test_cli(self, monkeypatch, capsys, spawned, entry):
        secret = fake_secret()
        code = _cli(
            monkeypatch, "inject", "--dseq", "123", *_flags(entry), "--env", f"NAME={secret}"
        )
        out, err = capsys.readouterr()
        assert spawned == [], "ssh was started for a secret"
        assert code == 1
        _assert_refusal_text(err)
        assert "refused secret" in err, "the trade-off must be stated"
        assert "Falling back to SSH" not in err, "inject no longer falls back"
        assert "Injected" not in out
        assert secret not in out + err

    @pytest.mark.parametrize("prepared", [True, False])
    def test_transport(self, spawned, prepared):
        secret = fake_secret()
        transport = _make_transport()
        if not prepared:
            transport._ssh_info = transport._key_path = None
        with pytest.raises(RuntimeError) as caught:
            transport.inject("/run/secrets/.env", secret)
        assert spawned == [], "ssh was started for a secret"
        _assert_refusal_text(str(caught.value))
        assert secret not in str(caught.value)


# ── connect: only with a terminal on stdin, with one warning ──────────────────

CONNECT_ENTRIES = ["cli", "cli-fallback", "transport", "api"]


def _api_connect(monkeypatch) -> object:
    """Run the older `api connect` command, which starts ssh on its own."""
    from just_akash.api import api_main

    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.setattr(sys, "argv", ["api", "connect", "--dseq", "123"])
    with (
        patch("just_akash.api.AkashConsoleAPI"),
        patch("just_akash.api._extract_ssh_info", return_value=dict(SSH_INFO)),
        patch("just_akash.api._find_ssh_key", return_value="/key"),
    ):
        try:
            api_main()
        except SystemExit as e:
            return e.code
    return 0


def _connect(entry: str, kind: str, monkeypatch, capsys, tmp_path) -> tuple[object, str]:
    """Run `connect` through one entry point; return (exit code, all its output)."""
    code: object = None
    raised = ""
    with _stdin(kind, tmp_path), _time_limit():
        if entry == "transport":
            try:
                _make_transport().connect()
            except RuntimeError as e:
                code, raised = 1, str(e)
            except SystemExit as e:
                code = e.code
        elif entry == "api":
            code = _api_connect(monkeypatch)
        else:
            code = _cli(monkeypatch, "connect", "--dseq", "123", *_flags(entry))
    out, err = capsys.readouterr()
    return code, raised + out + err


@pytest.mark.parametrize("entry", CONNECT_ENTRIES)
class TestConnectNeedsATerminal:
    @pytest.mark.parametrize(
        "kind",
        [
            *("file", "devnull", "missing"),
            *("pipe-data", "pipe-data-closed", "pipe-idle", "pipe-closed"),
            *("socket-data", "socket-idle"),
        ],
    )
    def test_anything_else_is_refused_before_ssh_starts(
        self, monkeypatch, capsys, tmp_path, spawned, entry, kind
    ):
        code, text = _connect(entry, kind, monkeypatch, capsys, tmp_path)
        assert spawned == [], "ssh was started without a terminal on stdin"
        assert code == 1
        _assert_refusal_text(text)
        assert "terminal" in text
        assert "Connecting to" not in text

    def test_a_terminal_connects_with_one_warning(
        self, monkeypatch, capsys, tmp_path, spawned, entry
    ):
        code, text = _connect(entry, "terminal", monkeypatch, capsys, tmp_path)
        assert code == 0, text
        assert [argv[0] for argv, _ in spawned] == ["ssh"]
        assert len(_warnings(text)) == 1, text
        assert "not verified" in _warnings(text)[0] and "secret" in _warnings(text)[0]
