"""Unit tests for LeaseShellTransport.inject() and _exec_with_stdin() — Phase 8."""

import base64
import json
import shlex
from unittest.mock import patch

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from just_akash.transport import LeaseShellTransport, TransportConfig
from just_akash.transport.lease_shell import _FRAME_STDIN
from tests._creds import fake_api_key, fake_secret


def _make_transport() -> LeaseShellTransport:
    config = TransportConfig(
        dseq="123",
        api_key=fake_api_key(),
        deployment={
            "leases": [
                {
                    "provider": {"hostUri": "https://provider.example.com:8443"},
                    "status": {"services": {"web": {"ready_replicas": 1, "total": 1}}},
                }
            ]
        },
    )
    t = LeaseShellTransport(config)
    t._provider_host_uri = "https://provider.example.com:8443"
    t._service = "web"
    return t


class FakeWebSocket:
    def __init__(self, frames):
        self._frames = iter(frames)
        self.sent_messages: list = []

    def recv(self, timeout=None):
        try:
            return next(self._frames)
        except StopIteration:
            from websockets.exceptions import ConnectionClosedOK

            raise ConnectionClosedOK(None, None) from None

    def send(self, data):
        self.sent_messages.append(data)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


class TestExecWithStdin:
    def test_exec_with_stdin_sends_stdin_frame(self):
        t = _make_transport()
        stdin_data = b"aGVsbG8="
        frames = [bytes([102]) + (0).to_bytes(4, "little")]

        with (
            patch.object(t, "_fetch_jwt", return_value="jwt"),
            patch("just_akash.transport.lease_shell.connect") as mock_connect,
        ):
            fake_ws = FakeWebSocket(frames)
            mock_connect.return_value = fake_ws
            exit_code = t._exec_with_stdin("base64 -d > /tmp/f", stdin_data)

        assert exit_code == 0
        assert len(fake_ws.sent_messages) == 2

        connect_msg = json.loads(fake_ws.sent_messages[0])
        assert "stdin=1" in connect_msg["url"]

        stdin_msg = json.loads(fake_ws.sent_messages[1])
        assert stdin_msg["type"] == "websocket"
        decoded_frame = base64.b64decode(stdin_msg["data"])
        assert decoded_frame[0] == _FRAME_STDIN
        assert decoded_frame[1:] == stdin_data

    def test_exec_with_stdin_returns_exit_code(self):
        t = _make_transport()
        frames = [bytes([102]) + (1).to_bytes(4, "little")]

        with (
            patch.object(t, "_fetch_jwt", return_value="jwt"),
            patch("just_akash.transport.lease_shell.connect") as mock_connect,
        ):
            mock_connect.return_value = FakeWebSocket(frames)
            exit_code = t._exec_with_stdin("cat", b"data")

        assert exit_code == 1

    def test_exec_with_stdin_reconnects_on_auth_expiry(self):
        t = _make_transport()

        class FakeWSExpired:
            def recv(self, timeout=None):
                raise ConnectionClosedError(rcvd=Close(code=4001, reason=""), sent=None)

            def send(self, data):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        fake_ws_ok = FakeWebSocket([bytes([102]) + (0).to_bytes(4, "little")])

        with (
            patch.object(t, "_fetch_jwt", return_value="jwt") as mock_jwt,
            patch("just_akash.transport.lease_shell.connect") as mock_connect,
        ):
            mock_connect.side_effect = [FakeWSExpired(), fake_ws_ok]
            exit_code = t._exec_with_stdin("cmd", b"data")

        assert exit_code == 0
        assert mock_jwt.call_count == 2

    def test_exec_with_stdin_raises_after_max_reconnects(self):
        t = _make_transport()

        class FakeWSExpired:
            def recv(self, timeout=None):
                raise ConnectionClosedError(rcvd=Close(code=4001, reason=""), sent=None)

            def send(self, data):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                pass

        with (
            patch.object(t, "_fetch_jwt", return_value="jwt"),
            patch("just_akash.transport.lease_shell.connect") as mock_connect,
        ):
            mock_connect.side_effect = [FakeWSExpired() for _ in range(10)]
            with pytest.raises(RuntimeError, match="Failed to re-authenticate"):
                t._exec_with_stdin("cmd", b"data")

    def test_exec_with_stdin_empty_data(self):
        t = _make_transport()
        frames = [bytes([102]) + (0).to_bytes(4, "little")]

        with (
            patch.object(t, "_fetch_jwt", return_value="jwt"),
            patch("just_akash.transport.lease_shell.connect") as mock_connect,
        ):
            fake_ws = FakeWebSocket(frames)
            mock_connect.return_value = fake_ws
            exit_code = t._exec_with_stdin("cat", b"")

        assert exit_code == 0
        stdin_msg = json.loads(fake_ws.sent_messages[1])
        decoded_frame = base64.b64decode(stdin_msg["data"])
        assert decoded_frame == bytes([_FRAME_STDIN])


class TestLeaseShellTransportInject:
    """inject() = optional mkdir (_exec_shell_command), then ONE stdin-fed write
    (_exec_with_stdin_command) carrying the bytes off the URL (#67). Both are patched,
    so nothing here touches the network."""

    @staticmethod
    def _run(t, path, content, *, mkdir_rc=0, write_rc=0):
        with (
            patch.object(t, "_exec_shell_command", return_value=mkdir_rc) as sh,
            patch.object(t, "_exec_with_stdin_command", return_value=write_rc) as w,
        ):
            t.inject(path, content)
        return sh, w

    def test_inject_creates_parent_directory(self):
        sh, _ = self._run(_make_transport(), "/tmp/secrets.env", "KEY=value")
        mkdir_call = sh.call_args_list[0][0][0]
        assert "mkdir -p" in mkdir_call
        assert shlex.quote("/tmp") in mkdir_call

    def test_inject_sends_the_bytes_over_stdin(self):
        content = "SECRET=abc123\nMULTI=line\n"
        _, w = self._run(_make_transport(), "/tmp/secrets.env", content)
        cmd, data = w.call_args[0]
        assert data == content.encode("utf-8")
        assert f"head -c {len(data)}" in cmd
        assert shlex.quote("/tmp/secrets.env") in cmd

    def test_the_write_is_private_permissioned_and_size_checked(self):
        _, w = self._run(_make_transport(), "/tmp/secrets.env", "KEY=value")
        cmd = w.call_args[0][0]
        assert cmd.index("umask 077") < cmd.index("head -c")
        assert f"chmod 600 {shlex.quote('/tmp/secrets.env')}" in cmd
        assert "wc -c" in cmd and '= "9" ]' in cmd

    def test_no_command_carries_the_content_or_its_base64(self):
        secret_value = fake_secret("pw")
        content = f"PASSWORD={secret_value}\nX=$(cat /etc/shadow)\nY=`whoami`"
        sh, w = self._run(_make_transport(), "/tmp/secret.env", content)
        b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
        cmds = [c[0][0] for c in sh.call_args_list] + [w.call_args[0][0]]
        for cmd in cmds:
            assert secret_value not in cmd and b64 not in cmd, cmd
            assert "$(cat" not in cmd and "`whoami`" not in cmd, cmd

    def test_inject_raises_on_mkdir_failure(self):
        with pytest.raises(RuntimeError, match="Failed to create directory"):
            self._run(_make_transport(), "/tmp/secrets.env", "KEY=value", mkdir_rc=1)

    def test_inject_raises_on_write_failure(self):
        with pytest.raises(RuntimeError, match="Failed to write /tmp/secrets.env"):
            self._run(_make_transport(), "/tmp/secrets.env", "KEY=value", write_rc=1)

    def test_inject_escapes_path_with_shell_metacharacters(self):
        dangerous_path = "/tmp/test'; rm -rf /"
        _, w = self._run(_make_transport(), dangerous_path, "content")
        cmd = w.call_args[0][0]
        assert shlex.quote(dangerous_path) in cmd
        assert "'; rm -rf /" not in cmd.replace(shlex.quote(dangerous_path), "")

    def test_inject_calls_prepare_if_not_configured(self):
        t = _make_transport()
        t._provider_host_uri = None
        t._service = None
        with (
            patch.object(t, "prepare") as mock_prepare,
            patch.object(t, "_exec_shell_command", return_value=0),
            patch.object(t, "_exec_with_stdin_command", return_value=0),
        ):
            t.inject("/tmp/test.env", "KEY=val")
        mock_prepare.assert_called_once()

    def test_inject_with_empty_content_needs_no_stdin(self):
        # No bytes and no `head -c`, but still the marker-confirmed stdin path (#85 shim).
        _, w = self._run(_make_transport(), "/tmp/empty.env", "")
        cmd, data = w.call_args[0]
        assert data == b"" and "head -c" not in cmd
        assert ": > /tmp/empty.env" in cmd and "chmod 600 /tmp/empty.env" in cmd

    def test_inject_no_mkdir_for_top_level_path(self):
        sh, w = self._run(_make_transport(), "file.txt", "content")
        assert sh.call_count == 0
        assert w.call_count == 1

    def test_inject_root_level_absolute_path_still_runs_mkdir(self):
        """dirname('/file.txt') == '/' is truthy, so mkdir runs, then the write."""
        sh, w = self._run(_make_transport(), "/file.txt", "content")
        assert sh.call_count == 1 and "mkdir -p" in sh.call_args_list[0][0][0]
        assert w.call_count == 1

    def test_inject_mkdir_failure_prevents_the_write(self):
        t = _make_transport()
        with (
            patch.object(t, "_exec_shell_command", return_value=1),
            patch.object(t, "_exec_with_stdin_command", return_value=0) as w,
            pytest.raises(RuntimeError, match="Failed to create directory"),
        ):
            t.inject("/tmp/secrets.env", "KEY=value")
        assert w.call_count == 0
