"""SSH inject: the target is private before any secret byte, and every step is checked.

just-akash-lll (GA D-20261222-141). The SSH inject path used to run `cat > path`
FIRST and `chmod 600` after — and the CLI variant ignored the chmod exit code — so a
pre-existing world-readable file, or one owned by another user (which a non-root ssh
cannot chmod), left the secret readable while inject reported success. The fix mirrors
`LeaseShellTransport.inject`: `umask 077; : > path && chmod 600 path` before any secret
byte, failing on ANY error of those steps, then a byte-count-checked write of exactly N
bytes (an exit code alone is never success). The secret travels on ssh's stdin, never
in argv.
"""

import sys
from unittest.mock import MagicMock, patch

import pytest

from just_akash.transport import SSHTransport, TransportConfig
from tests._creds import fake_api_key, fake_secret

_KEY = fake_api_key()


def _make_transport() -> SSHTransport:
    t = SSHTransport(TransportConfig(dseq="123", api_key=_KEY))
    t._ssh_info = {"host": "h", "port": 22}
    t._key_path = "/key"
    return t


def _result(rc: int = 0, stderr: str = "") -> MagicMock:
    m = MagicMock()
    m.returncode = rc
    m.stderr = stderr
    m.stdout = ""
    return m


def _remote_cmds(mock_run) -> list[str]:
    """The trailing remote command string of every ssh subprocess call."""
    return [call.args[0][-1] for call in mock_run.call_args_list]


class TestPrivateBeforeWrite:
    """The target must be 0600 BEFORE the first secret byte exists on disk."""

    def test_preexisting_world_readable_file_ends_0600_before_any_secret_byte(self):
        """The lease-shell private step — `umask 077; : > path && chmod 600 path` —
        must run BEFORE the write: a pre-existing 0644 file is truncated (so the
        chmod runs on an empty file, before any secret byte) and a new file is
        created 0600 by the umask, then chmod'd. As in `LeaseShellTransport.inject`,
        the steps chain in one command with `&&`, so the write only runs when the
        private step succeeded."""
        t = _make_transport()
        content = f"KEY={fake_secret()}\n"
        path = "/tmp/secrets.env"
        import shlex

        quoted = shlex.quote(path)
        private = f"umask 077; : > {quoted} && chmod 600 {quoted}"

        with (
            patch("just_akash.transport.ssh._build_ssh_cmd", return_value=["ssh"]),
            patch("just_akash.transport.ssh.subprocess.run", return_value=_result()) as mock_run,
        ):
            t.inject(path, content)

        cmds = _remote_cmds(mock_run)
        private_idx = [i for i, c in enumerate(cmds) if private in c]
        assert private_idx, f"no pre-write private step {private!r} among: {cmds}"
        i = private_idx[0]
        # No command before the private one writes into the path.
        n = len(content.encode("utf-8"))
        write = f"head -c {n} > {quoted}"
        for earlier in cmds[:i]:
            assert write not in earlier, f"the write ran before the private step: {earlier!r}"
        # In the command that carries the private step, the write must come AFTER
        # it — never before — and the byte-count check after the write.
        cmd = cmds[i]
        first_write = cmd.find(write)
        assert first_write >= 0, f"the write step is missing: {cmd!r}"
        assert first_write > cmd.find(private), (
            f"the write runs before the private step in: {cmd!r}"
        )
        assert f"wc -c < {quoted}" in cmd and f'= "{n}" ]' in cmd[cmd.find(write) :], (
            f"no byte-count check after the write in: {cmd!r}"
        )

    def test_failed_private_step_fails_inject_and_writes_nothing(self):
        """If the pre-write private step fails (e.g. `chmod 600` refused on a file
        owned by another user), inject must raise and must not have sent a single
        secret byte over the wire."""
        t = _make_transport()
        calls: list[str] = []

        def fake_run(cmd, **kwargs):
            remote = cmd[-1]
            calls.append(remote)
            if ": >" in remote and "chmod 600" in remote:  # the private step
                return _result(1, "chmod: Operation not permitted")
            return _result(0)

        with (
            patch("just_akash.transport.ssh._build_ssh_cmd", return_value=["ssh"]),
            patch("just_akash.transport.ssh.subprocess.run", side_effect=fake_run),
            pytest.raises(RuntimeError, match="chmod 600"),
        ):
            t.inject("/tmp/secrets.env", "KEY=x\n")

        # The only command that writes secret bytes is the private+write command,
        # and its write is `&&`-chained AFTER the failed chmod — so it never ran.
        write_cmds = [c for c in calls if "head -c" in c]
        assert len(write_cmds) == 1, f"expected one private+write command, got: {calls}"
        write_cmd = write_cmds[0]
        assert write_cmd.index("chmod 600") < write_cmd.index("head -c"), (
            f"the write is not &&-chained after the (failed) chmod: {write_cmd!r}"
        )
        # Order alone is not enough: with "; " instead of " && " a failed chmod still
        # lets the write run (a real sh returns 0 with the bytes in a 0644 file). Pin
        # the exact chain (the reader's N1 on e3eaf95e).
        assert write_cmd.startswith(
            "umask 077; : > /tmp/secrets.env && chmod 600 /tmp/secrets.env && "
            "head -c 6 > /tmp/secrets.env && "
        ), f"the private step and the write are not one && chain: {write_cmd!r}"


class TestWriteIsByteCounted:
    """Success requires the command's own byte-count check, never an exit code alone."""

    def test_short_write_fails_on_byte_count_mismatch(self):
        """A short or lost write must fail the inject: the remote command's byte-count
        check (`wc -c` == N) is what makes the write count, so when it fails the
        transport raises instead of reporting success."""
        t = _make_transport()

        def fake_run(cmd, **kwargs):
            remote = cmd[-1]
            if "wc -c" in remote:  # simulate the short/lost write failing the check
                return _result(1, "short")
            return _result(0)

        with (
            patch("just_akash.transport.ssh._build_ssh_cmd", return_value=["ssh"]),
            patch("just_akash.transport.ssh.subprocess.run", side_effect=fake_run),
            pytest.raises(RuntimeError, match="byte-count"),
        ):
            t.inject("/tmp/secrets.env", "KEY=short\n")

    def test_secret_never_appears_in_ssh_argv(self):
        """The secret travels on ssh's stdin (the `input` kwarg), never in argv: the
        command line names only the path and the byte count, so it stays out of
        `ps`, shell history and provider-side argv logging."""
        t = _make_transport()
        secret = fake_secret()
        content = f"TOP={secret}\n"

        with (
            patch("just_akash.transport.ssh._build_ssh_cmd", return_value=["ssh"]),
            patch("just_akash.transport.ssh.subprocess.run", return_value=_result()) as mock_run,
        ):
            t.inject("/tmp/secrets.env", content)

        for call in mock_run.call_args_list:
            for arg in call.args[0]:
                assert isinstance(arg, str)
                assert secret not in arg, f"secret material in ssh argv: {arg!r}"
        # ...and it actually does arrive, on stdin (bytes or text — but the secret
        # bytes must be there, so a lost/empty stdin is not a pass).
        stdin_calls = [c for c in mock_run.call_args_list if c.kwargs.get("input")]

        def _as_bytes(value) -> bytes:
            return value if isinstance(value, bytes) else value.encode("utf-8")

        assert any(secret.encode("utf-8") in _as_bytes(c.kwargs["input"]) for c in stdin_calls), (
            "the secret never reached ssh's stdin"
        )


class TestCLISSHInjectFailsClosed:
    """The CLI's `inject --transport ssh` branch must fail closed the same way.

    It used to run `chmod 600` after `cat > path` and IGNORE its exit code, then print
    its success line regardless.
    """

    def _run_cli(self, monkeypatch, args):
        monkeypatch.setattr(sys, "argv", args)
        from just_akash.cli import main

        with patch(
            "just_akash.wallet_pool.select_client_for_dseq",
            side_effect=lambda dseq, *, client_factory: client_factory("test-key"),
        ):
            try:
                main()
                return 0
            except SystemExit as e:
                return e.code

    def test_cli_inject_exits_nonzero_when_the_private_step_fails(self, monkeypatch, capsys):
        """With the pre-write private step failing, the CLI must exit 1 and never
        print its success line."""
        monkeypatch.setenv("AKASH_API_KEY", "test-key")
        secret = fake_secret()

        def fake_run(cmd, **kwargs):
            remote = cmd[-1]
            if ": >" in remote and "chmod 600" in remote:  # the private step
                return _result(1, "chmod: Operation not permitted")
            return _result(0)

        with (
            patch("just_akash.api.AkashConsoleAPI"),
            patch(
                "just_akash.cli._require_ssh",
                return_value=({"host": "h", "port": 22}, ["ssh", "-p", "22", "root@h"]),
            ),
            patch("just_akash.cli.subprocess.run", side_effect=fake_run),
        ):
            rc = self._run_cli(
                monkeypatch,
                [
                    "just-akash",
                    "inject",
                    "--dseq",
                    "123",
                    "--env",
                    f"K={secret}",
                    "--transport",
                    "ssh",
                ],
            )
        out_err = capsys.readouterr()
        assert rc == 1, f"expected exit 1, got {rc}; out={out_err.out!r} err={out_err.err!r}"
        assert "Injected" not in out_err.out, "a failed inject reported success"
