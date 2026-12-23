"""just-akash-j8qm: LeaseShellTransport.inject withholds remote text without the CLI.

A Python caller of the transport gets the same boundary as the inject command: no text from
the provider or the Console in the output, the log or the exception. A fresh random marker
stands for the remote text, another for the injected value.
"""

from __future__ import annotations

import contextlib
import json
import logging
from http.client import BadStatusLine
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from websockets.exceptions import ConnectionClosedOK

from just_akash._confidential import active
from just_akash.api import AkashConsoleAPI
from just_akash.transport import LeaseShellTransport
from just_akash.transport.lease_shell import (
    _FRAME_FAILURE,
    _FRAME_RESULT,
    _FRAME_STDOUT,
    _QUIET_WS_LOGGER,
    _STDIN_READY,
)
from tests.test_env_withholding import FAKE_PROVIDER, _assert_absent, _body, _http_error
from tests.test_env_withholding_boundary import _closed, _exc_text
from tests.test_env_withholding_every_response import PROVIDER_OPERATIONS, RemoteProvider
from tests.test_inject_off_url import _transport

PATH = "/run/secrets/app.env"


def _inject(transport: LeaseShellTransport, content: str, path: str = PATH) -> Exception | None:
    """Call inject() directly; return what it raised."""
    transport._config.recv_timeout = 2
    try:
        transport.inject(path, content)
    except Exception as e:  # noqa: BLE001 - the point is what came out
        return e
    return None


def _with_provider(monkeypatch, provider: RemoteProvider) -> LeaseShellTransport:
    transport = _transport()
    monkeypatch.setattr(transport, "_fetch_jwt", lambda: "jwt")
    monkeypatch.setattr("just_akash.transport.lease_shell.connect", provider.connect)
    return transport


def test_remote_output_is_withheld_when_nothing_fails(monkeypatch, capsys, caplog):
    """The directory command prints to both streams and returns a null exit code."""
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    provider = RemoteProvider(remote)
    exc = _inject(_with_provider(monkeypatch, provider), f"HF_TOKEN={user}\n")
    out, err = capsys.readouterr()
    assert exc is None, type(exc)
    assert provider.operations == PROVIDER_OPERATIONS
    assert user.encode() in b"".join(provider.delivered.values()), "the payload is unchanged"
    for marker in (user, remote):
        _assert_absent(marker, out, err, caplog.text)
    assert provider.loggers == [_QUIET_WS_LOGGER, _QUIET_WS_LOGGER]
    assert not active(), "withholding must be reset after the call"


@pytest.mark.parametrize("failure", ["closed", "proxy-error", "failure-frame"])
@pytest.mark.parametrize("fail_at", range(len(PROVIDER_OPERATIONS)))
def test_each_provider_operation_fails(monkeypatch, capsys, caplog, fail_at, failure):
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    provider = RemoteProvider(remote, fail_at=fail_at, failure=failure)
    exc = _inject(_with_provider(monkeypatch, provider), f"HF_TOKEN={user}\n")
    out, err = capsys.readouterr()
    assert provider.failed, f"operation {fail_at} was never made: {provider.operations}"
    assert exc is not None, "the failure must still raise"
    for marker in (user, remote):
        _assert_absent(marker, out, err, caplog.text, *_exc_text(exc))
    assert not active()


def test_console_token_error_keeps_only_the_status(monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()

    def refuse(self, request):
        raise _http_error(request.full_url, 400, json.dumps({"message": f"remote-{remote}"}))

    monkeypatch.setattr(AkashConsoleAPI, "_open_request", refuse)
    transport = _transport()
    transport._provider_address = FAKE_PROVIDER
    exc = _inject(transport, f"HF_TOKEN={user}\n")
    out, err = capsys.readouterr()
    assert str(exc).startswith("API Error (400): "), type(exc)
    for marker in (user, remote):
        _assert_absent(marker, out, err, caplog.text, *_exc_text(exc))
    assert not active()


def test_console_error_while_inject_prepares_is_withheld(monkeypatch, capsys, caplog):
    """inject() resolves the provider itself when prepare() was not called."""
    caplog.set_level(logging.DEBUG)
    remote = _body()

    def refuse(self, request):
        raise BadStatusLine(f"remote-{remote}")

    monkeypatch.setattr(AkashConsoleAPI, "_open_request", refuse)
    transport = _transport()
    transport._service = transport._provider_host_uri = None
    transport._config.deployment = {
        "leases": [{"id": {"provider": FAKE_PROVIDER}, "status": {"services": {"web": {}}}}]
    }
    exc = _inject(transport, "MODE=open\n")
    out, err = capsys.readouterr()
    assert "withheld" in str(exc), type(exc)
    _assert_absent(remote, out, err, caplog.text, *_exc_text(exc))
    assert not active()


# ── controls: the transport's own messages still show ─────────────────────────

_NONCE = "0" * 16
_READY = bytes([_FRAME_STDOUT]) + f"{_STDIN_READY}{_NONCE}\n".encode()
_FAILURE = bytes([_FRAME_FAILURE]) + b"x"
_EXIT_1 = bytes([_FRAME_RESULT]) + (1).to_bytes(4, "little")
_CLOSED_OK = ConnectionClosedOK(None, None)


@pytest.mark.parametrize(
    ("path", "received", "shown"),
    [
        ("app.env", [_CLOSED_OK], "closed the session before the stdin channel was ready"),
        ("app.env", [TimeoutError()], "never became ready (no ready marker from the remote"),
        ("app.env", [_EXIT_1], "the remote command exited before its stdin channel was ready"),
        ("app.env", [_FAILURE], "the provider reported a failure before stdin was ready"),
        ("app.env", [_READY, _closed("x")], "its outcome is unknown, so retry the inject"),
        ("app.env", [_READY, _FAILURE], "the provider reported a failure while writing stdin"),
        ("app.env", [_READY, TimeoutError()], "the write was never confirmed"),
        ("app.env", [_READY, _EXIT_1], "Failed to write app.env over the stdin channel: exit 1"),
        ("app.env", [_closed("jwt expired")] * 3, "Failed to re-authenticate after 3 attempts."),
        (PATH, [_closed("jwt expired")] * 3, "Check that AKASH_API_KEY is valid"),
        (PATH, [_EXIT_1, _CLOSED_OK], f"Failed to create directory for {PATH}: exit 1"),
        (PATH, [_CLOSED_OK], "without sending a result (exit-code) frame"),
        (PATH, [TimeoutError()], "provider-proxy sent nothing for 2s."),
    ],
)
def test_own_messages_are_kept(monkeypatch, path, received, shown):
    """Control. `received` is what each websocket recv returns or raises, in order."""
    transport = _transport()
    monkeypatch.setattr(transport, "_fetch_jwt", lambda: "jwt")
    monkeypatch.setattr(
        "just_akash.transport.lease_shell.secrets", SimpleNamespace(token_hex=lambda _n: _NONCE)
    )
    ws = MagicMock()
    ws.recv.side_effect = list(received)
    monkeypatch.setattr(
        "just_akash.transport.lease_shell.connect", lambda *a, **k: contextlib.nullcontext(ws)
    )
    exc = _inject(transport, "MODE=open\n", path)
    assert isinstance(exc, RuntimeError), type(exc)
    assert shown in str(exc) and "withheld" not in str(exc), str(exc)
    assert not active()


@pytest.mark.parametrize(
    ("deployment", "shown"),
    [
        ({}, "No leases found for deployment 123."),
        ({"leases": [{}]}, "Cannot resolve provider hostUri: no provider address found"),
        (
            {"leases": [{"provider": {"hostUri": "https://provider.example.com:8443"}}]},
            "Deployment 123 has not reported any service in its lease status yet",
        ),
    ],
)
def test_own_messages_while_inject_prepares_are_kept(deployment, shown):
    """Control."""
    transport = _transport()
    transport._service = transport._provider_host_uri = None
    transport._config.deployment = deployment
    exc = _inject(transport, "MODE=open\n")
    assert isinstance(exc, RuntimeError) and shown in str(exc), str(exc)
    assert "withheld" not in str(exc)


def test_plaintext_proxy_refusal_is_kept(monkeypatch):
    """Control."""
    transport = _transport()
    monkeypatch.setattr(transport, "_fetch_jwt", lambda: "jwt")
    transport._config.provider_proxy_url = "http://proxy.example.com"
    exc = _inject(transport, "MODE=open\n")
    assert "must use a TLS scheme (https/wss); got 'http'" in str(exc), str(exc)
    assert not active()
