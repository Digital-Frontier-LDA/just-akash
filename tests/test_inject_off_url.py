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
import re
import time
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

    def __init__(
        self,
        *,
        deliver_stdin: bool = True,
        size_check_rc: int | None = None,
        unknown_result: bool = False,
        error_after_stdin: str | None = None,
        chatter_s: float = 0.0,
        ready_chatter_s: float = 0.0,
        combined_markers: bool = False,
        result_first: bool = False,
    ):
        self.deliver_stdin = deliver_stdin
        self.size_check_rc = size_check_rc
        # The #85 shim: a result frame whose exit code is null reads as exit 0.
        self.unknown_result = unknown_result
        self.stdin_frames = 0  # 104 frames that carried data
        # After the payload: a proxy error frame with this text (e.g. one that reads
        # like an auth expiry), or chatter (stdout frames, never a completion) for
        # this many seconds before a bare exit-0 result.
        self.error_after_stdin = error_after_stdin
        self.chatter_s = chatter_s
        # Before the ready marker: stdout chatter (no marker) for this many seconds.
        self.ready_chatter_s = ready_chatter_s
        # A command with no stdin (the empty write): both markers in ONE stdout frame,
        # or its result frame ahead of its stdout (the cold-stdout race, #12).
        self.combined_markers = combined_markers
        self.result_first = result_first
        self.payload_commands = 0  # connects whose command reads stdin (head -c)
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
        self.done_token: str | None = None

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
                if self.p.ready_chatter_s:
                    self.ready_chatter_until = time.monotonic() + self.p.ready_chatter_s
            d = re.search(r"(JA_STDIN_DONE_[0-9a-f]+)", self.command)
            self.done_token = d.group(1) if d else None
            if "head -c" in self.command:
                self.p.payload_commands += 1
            else:  # a command with no stdin (mkdir, the empty write): it just runs
                rc = 0 if self.p.size_check_rc is None else self.p.size_check_rc
                d0 = re.search(r"(JA_STDIN_DONE_[0-9a-f]+)", self.command)
                if rc == 0 and d0:
                    self.queue.append(bytes([_FRAME_STDOUT]) + (d0.group(1) + "\n").encode())
                if self.p.unknown_result:
                    self.queue.append(
                        bytes([_FRAME_RESULT]) + json.dumps({"exit_code": None}).encode()
                    )
                else:
                    self.queue.append(bytes([_FRAME_RESULT]) + rc.to_bytes(4, "little"))
                if self.p.combined_markers and len(self.queue) >= 3:
                    a, b = self.queue[0], self.queue[1]
                    self.queue[:2] = [a + b[1:]]
                if self.p.result_first:
                    self.queue.sort(key=lambda f: f[:1] != bytes([_FRAME_RESULT]))
            return
        frame = base64.b64decode(msg["data"])
        if frame[:1] != bytes([_FRAME_STDIN]):
            return
        if not self.ready_emitted or not self.p.deliver_stdin:
            return  # the live bug: stdin before the exec stream is attached is lost
        if len(frame) > 1:
            self.p.stdin_frames += 1
        self.stdin += frame[1:]
        want = _want(self.command)
        if len(self.stdin) >= want and not self.done:
            self.done = True
            self.p.delivered[self.command or ""] = self.stdin
            rc = 0 if self.p.size_check_rc is None else self.p.size_check_rc
            if self.p.error_after_stdin is not None:
                self.queue.append(self.p.error_after_stdin)  # type: ignore[arg-type]
                return
            if self.p.chatter_s:
                self.chatter_until = time.monotonic() + self.p.chatter_s
                return
            if rc == 0 and self.done_token:
                self.queue.append(bytes([_FRAME_STDOUT]) + (self.done_token + "\n").encode())
            if self.p.unknown_result:
                self.queue.append(
                    bytes([_FRAME_RESULT]) + json.dumps({"exit_code": None}).encode()
                )
            else:
                self.queue.append(bytes([_FRAME_RESULT]) + rc.to_bytes(4, "little"))

    chatter_until = 0.0
    ready_chatter_until = 0.0

    def recv(self, timeout=None):
        if self.ready_chatter_until:
            if time.monotonic() < self.ready_chatter_until:
                time.sleep(0.02)
                return bytes([_FRAME_STDOUT]) + b"."
            self.ready_chatter_until = 0.0
        if self.chatter_until:
            if time.monotonic() < self.chatter_until:
                time.sleep(0.02)
                return bytes([_FRAME_STDOUT]) + b"."
            self.chatter_until = 0.0
            return bytes([_FRAME_RESULT]) + (0).to_bytes(4, "little")
        if self.queue:
            frame = self.queue.pop(0)
            if isinstance(frame, str):  # a proxy error envelope
                return frame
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


# ONE value: the URL check must look for the very secret the payload carries
# (fake_secret() makes a new random value on every call).
SECRET = fake_secret("inject")
PAYLOAD = "APP_VALUE=" + SECRET + "\nSECOND=two words; $(not run)\n"


def _assert_no_url_carries(urls: list[str], secret: str, payload: str) -> None:
    b64 = base64.b64encode(payload.encode()).decode()
    for url in urls:
        cmd = urllib.parse.unquote(url)
        assert secret not in cmd, "the plaintext secret rode the URL"
        assert b64 not in cmd and b64[:24] not in cmd, "the base64 payload rode the URL"


def test_no_url_carries_the_secret_or_its_base64():
    p = FakeProvider()
    _inject(p, "/run/secrets/app.env", PAYLOAD)
    _assert_no_url_carries(p.urls, SECRET, PAYLOAD)


@pytest.mark.parametrize("leak", ["plaintext", "urlencoded"])
def test_the_url_check_fails_when_the_plaintext_is_in_a_url(leak):
    # The check above must go red on a real leak, or it proves nothing.
    shown = SECRET if leak == "plaintext" else urllib.parse.quote(SECRET)
    urls = ["wss://p/lease/123/1/1/shell?stdin=1&cmd0=sh&cmd1=-c&cmd2=echo%20" + shown]
    with pytest.raises(AssertionError, match="plaintext secret"):
        _assert_no_url_carries(urls, SECRET, PAYLOAD)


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
    assert "wc -c" in cmd


def test_a_preexisting_file_is_made_private_before_any_byte_is_written():
    # `>` keeps an existing file's mode, so chmod must come BEFORE the write, on an
    # emptied file: otherwise a pre-existing 0644 file holds the secret readable.
    p = FakeProvider()
    _inject(p, "/tmp/x.env", "K=v\n")
    cmd = next(c for c in (_command_of(u) for u in p.urls) if "head -c" in c)
    assert ": > /tmp/x.env" in cmd
    assert cmd.index(": > /tmp/x.env") < cmd.index("chmod 600") < cmd.index("head -c 4")


def test_an_unknown_exit_code_is_not_taken_as_success():
    # The #85 shim reports a null exit code as 0; a short write must still raise.
    p = FakeProvider(size_check_rc=1, unknown_result=True)
    with pytest.raises(RuntimeError, match="/tmp/x.env"):
        _inject(p, "/tmp/x.env", "K=v\n")


def test_a_payload_over_one_chunk_arrives_whole_in_several_frames():
    big = ("X" * 1000 + "\n") * 80  # 80 080 bytes: three 32 KiB stdin frames
    p = FakeProvider()
    _inject(p, "/tmp/big.env", big)
    assert [v for k, v in p.delivered.items() if "head -c" in k] == [big.encode()]
    assert p.stdin_frames == 3


def test_a_channel_that_never_delivers_fails_loudly_not_empty():
    p = FakeProvider(deliver_stdin=False)
    with pytest.raises(RuntimeError):
        _inject(p, "/tmp/x.env", "K=v\n")


def test_a_failed_size_check_raises():
    p = FakeProvider(size_check_rc=1)
    with pytest.raises(RuntimeError, match="/tmp/x.env"):
        _inject(p, "/tmp/x.env", "K=v\n")


def test_empty_content_writes_an_empty_file_without_stdin():
    # `head -c 0` is not portable (BSD head refuses it): empty content needs no stdin.
    p = FakeProvider()
    _inject(p, "/tmp/empty.env", "")
    cmds = [_command_of(u) for u in p.urls if u]
    assert not any("head -c" in c for c in cmds), cmds
    assert any(": > /tmp/empty.env" in c and "chmod 600" in c for c in cmds), cmds
    assert p.stdin_frames == 0


def test_a_post_payload_error_that_reads_like_auth_expiry_never_resends():
    # The proxy's error prose is provider-controlled; "jwt expired" after the payload
    # went out must end the inject, not reconnect and send the secret again.
    err = json.dumps({"type": "websocket", "error": "jwt expired", "message": "jwt expired"})
    p = FakeProvider(error_after_stdin=err)
    with pytest.raises(RuntimeError):
        _inject(p, "/tmp/x.env", "K=v\n")
    assert p.payload_commands == 1, "the payload was sent more than once"


def test_the_empty_write_needs_its_completion_marker_too():
    # The #85 shim reads a null exit code as 0; the empty path must not trust it.
    p = FakeProvider(size_check_rc=1, unknown_result=True)
    with pytest.raises(RuntimeError, match="/tmp/empty.env"):
        _inject(p, "/tmp/empty.env", "")


def test_the_post_payload_wait_has_a_total_deadline():
    # A provider that keeps sending output and never completes must not hold the
    # client past its budget (recv_timeout, 2 s here), however chatty it is.
    p = FakeProvider(chatter_s=8.0)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError):
        _inject(p, "/tmp/x.env", "K=v\n")
    assert time.monotonic() - t0 < 6.0


def test_the_ready_wait_has_a_total_deadline():
    # Before any payload byte: a provider that keeps printing output but never the
    # ready marker must not hold the client past its budget (recv_timeout, 2 s here).
    p = FakeProvider(ready_chatter_s=8.0)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="never became ready"):
        _inject(p, "/tmp/x.env", "K=v\n")
    assert time.monotonic() - t0 < 6.0
    assert p.stdin_frames == 0, "a payload byte was sent before the ready marker"


def test_the_empty_write_accepts_both_markers_in_one_frame():
    # Empty content: the command prints READY and DONE milliseconds apart, and a
    # provider may relay both in one stdout frame. That is a good write.
    p = FakeProvider(combined_markers=True)
    _inject(p, "/tmp/empty.env", "")


def test_the_empty_write_accepts_its_result_before_its_stdout():
    # The cold-stdout race (#12): the result frame can arrive ahead of the stdout
    # that carries the markers. With no stdin to gate, that is a good write too.
    p = FakeProvider(result_first=True)
    _inject(p, "/tmp/empty.env", "")
