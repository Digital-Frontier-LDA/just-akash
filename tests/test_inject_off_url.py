"""#67: inject() must deliver the payload over the stdin channel, never the proxy URL.

The provider-proxy logs every connect/frame URL (`cmd0..cmdN` query params). inject()
used to run `echo <base64> | base64 -d > path`, so the trivially reversible secret
rode the logged URL. The 104 stdin frame is the non-URL channel, but stdin sent
before the provider has attached the exec stream was silently dropped (measured
live: `head -c` read 0 bytes and the file was written EMPTY).

FakeProvider models that: it drops stdin that arrives before it has emitted the
command's first stdout frame, delivers it afterwards, and answers each command
with its exit code. The tests require: nothing secret in any URL, the exact bytes
delivered, stdin only after the ready marker, and a loud failure (never a silent
empty file) when the channel or the size check fails.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import urllib.parse
from unittest.mock import patch

import pytest
from websockets.exceptions import ConnectionClosedOK

from just_akash.transport import LeaseShellTransport, TransportConfig
from just_akash.transport.lease_shell import _FRAME_RESULT, _FRAME_STDIN, _FRAME_STDOUT
from tests._creds import fake_api_key, fake_secret


def _transport() -> LeaseShellTransport:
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


def _command_of(url: str) -> str:
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    return " ".join(qs[k][0] for k in sorted(qs) if k.startswith("cmd"))


def _want(command: str | None) -> int:
    m = re.search(r"head -c (\d+)", command or "")
    assert m is not None, command
    return int(m.group(1))


class FakeProvider:
    """One websocket session per connect(); see the module docstring."""

    def __init__(self, *, deliver_stdin: bool = True, size_check_rc: int | None = None):
        self.deliver_stdin = deliver_stdin
        self.size_check_rc = size_check_rc
        self.urls: list[str] = []  # every URL the client sent, connect and frames
        self.delivered: dict[str, bytes] = {}  # command -> stdin bytes the container saw

    def connect(self, *a, **k):
        return _Session(self)


class _Session:
    def __init__(self, provider: FakeProvider):
        self.p = provider
        self.command: str | None = None
        self.queue: list[bytes] = []
        self.ready_emitted = False
        self.stdin = b""
        self.done = False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.p.urls.append(msg.get("url", ""))
        if "data" not in msg:  # the connect message
            self.command = _command_of(msg["url"])
            m = re.search(r"(JA_STDIN_READY_[0-9a-f]+)", self.command)
            if m:  # the command prints its ready marker as soon as it runs
                self.queue.append(bytes([_FRAME_STDOUT]) + (m.group(1) + "\n").encode())
            if "head -c" not in self.command:
                self.queue.append(bytes([_FRAME_RESULT]) + (0).to_bytes(4, "little"))
            return
        frame = base64.b64decode(msg["data"])
        if frame[:1] != bytes([_FRAME_STDIN]):
            return
        if not self.ready_emitted or not self.p.deliver_stdin:
            return  # the live bug: stdin before the exec stream is attached is lost
        self.stdin += frame[1:]
        want = _want(self.command)
        if len(self.stdin) >= want and not self.done:
            self.done = True
            self.p.delivered[self.command or ""] = self.stdin
            rc = 0 if self.p.size_check_rc is None else self.p.size_check_rc
            self.queue.append(bytes([_FRAME_RESULT]) + rc.to_bytes(4, "little"))

    def recv(self, timeout=None):
        if self.queue:
            frame = self.queue.pop(0)
            if frame[0] == _FRAME_STDOUT:
                self.ready_emitted = True
            return frame
        if self.command and "head -c" in self.command and not self.done:
            want = _want(self.command)
            if want == 0:
                self.done = True
                self.p.delivered[self.command] = b""
                return bytes([_FRAME_RESULT]) + (0).to_bytes(4, "little")
            raise TimeoutError("head -c is still waiting for its input")
        raise ConnectionClosedOK(None, None)


def _inject(provider: FakeProvider, path: str, content: str):
    t = _transport()
    t._config.recv_timeout = 2
    with (
        patch.object(t, "_fetch_jwt", return_value="jwt"),
        patch("just_akash.transport.lease_shell.connect", side_effect=provider.connect),
    ):
        t.inject(path, content)


PAYLOAD = "APP_VALUE=" + fake_secret("inject") + "\nSECOND=two words; $(not run)\n"


def test_no_url_carries_the_secret_or_its_base64():
    p = FakeProvider()
    _inject(p, "/run/secrets/app.env", PAYLOAD)
    b64 = base64.b64encode(PAYLOAD.encode()).decode()
    for url in p.urls:
        cmd = urllib.parse.unquote(url)
        assert fake_secret("inject") not in cmd
        assert b64 not in cmd and b64[:24] not in cmd, "the base64 payload rode the URL"


def test_the_container_receives_exactly_the_content():
    p = FakeProvider()
    _inject(p, "/run/secrets/app.env", PAYLOAD)
    writes = [v for k, v in p.delivered.items() if "head -c" in k]
    assert writes == [PAYLOAD.encode("utf-8")]


def test_stdin_is_sent_only_after_the_ready_marker():
    # FakeProvider drops early stdin, so delivering the bytes at all proves the order.
    p = FakeProvider()
    _inject(p, "/tmp/x.env", "K=v\n")
    assert [v for k, v in p.delivered.items() if "head -c" in k] == [b"K=v\n"]


def test_the_write_command_is_private_and_size_checked():
    p = FakeProvider()
    _inject(p, "/tmp/x.env", "K=v\n")
    cmd = next(c for c in (_command_of(u) for u in p.urls) if "head -c" in c)
    assert cmd.index("umask 077") < cmd.index("head -c 4")
    assert "chmod 600" in cmd and "wc -c" in cmd


def test_a_channel_that_never_delivers_fails_loudly_not_empty():
    p = FakeProvider(deliver_stdin=False)
    with pytest.raises(RuntimeError):
        _inject(p, "/tmp/x.env", "K=v\n")


def test_a_failed_size_check_raises():
    p = FakeProvider(size_check_rc=1)
    with pytest.raises(RuntimeError, match="/tmp/x.env"):
        _inject(p, "/tmp/x.env", "K=v\n")


def test_empty_content_writes_an_empty_file_without_stdin():
    p = FakeProvider()
    _inject(p, "/tmp/empty.env", "")
    assert [v for k, v in p.delivered.items() if "head -c 0" in k] == [b""]


def test_the_secret_never_reaches_logs_or_stdout(caplog, capsys):
    caplog.set_level(logging.DEBUG)
    _inject(FakeProvider(), "/tmp/x.env", PAYLOAD)
    out = capsys.readouterr()
    blob = caplog.text + out.out + out.err
    assert fake_secret("inject") not in blob
    assert base64.b64encode(PAYLOAD.encode()).decode()[:24] not in blob
