"""just-akash-pgo6: a direct private Console call withholds a malformed HTTP response.

The payload carries credentials, so the client withholds without any command around it.
http.client errors were not covered: a malformed status line is in the error's own text, and
a truncated body is kept in one of its fields. A fresh random marker stands for that text.
"""

from __future__ import annotations

import errno
import io
import json
import logging
import ssl
import urllib.error
from email.message import Message
from http.client import BadStatusLine, IncompleteRead, RemoteDisconnected
from typing import Any

import pytest

from just_akash._confidential import WithheldError, sanitize_exception, withheld_scope
from just_akash.api import AkashAPIError, AkashConsoleAPI, CIConsoleAPI
from just_akash.deployment_receipt import outcome_complete_reported
from just_akash.owner_lookup import (
    OWNER_LOOKUP_ATTEMPTS,
    OWNER_LOOKUP_UNREACHABLE,
    OwnerLookupUnresolved,
    is_transport_error,
)
from just_akash.wallet_pool import select_client_for_dseq
from tests.test_env_withholding import FAKE_PROVIDER, _assert_absent, _body
from tests.test_env_withholding_boundary import _exc_text
from tests.test_env_withholding_every_response import CREATE, OPERATION, FakeConsole, _run

PRIVATE_SDL = "credentials: {host: docker.io}\n"
CALLS: list[tuple[Any, str, tuple]] = [
    (AkashConsoleAPI, "create_deployment", (PRIVATE_SDL,)),
    (AkashConsoleAPI, "update_deployment", ("42", PRIVATE_SDL)),
    (AkashConsoleAPI, "create_lease", ("42", FAKE_PROVIDER, PRIVATE_SDL)),
    (CIConsoleAPI, "create_deployment", (PRIVATE_SDL,)),
]


@pytest.mark.parametrize("failure", ["status-line", "truncated"])
@pytest.mark.parametrize(("client_class", "method", "args"), CALLS)
def test_malformed_response_is_withheld(
    monkeypatch, capsys, caplog, client_class, method, args, failure
):
    caplog.set_level(logging.DEBUG)
    body = _body()
    text = f"remote-{body}"

    def open_request(request, **_kwargs):
        raise BadStatusLine(text) if failure == "status-line" else IncompleteRead(text.encode())

    client = client_class("test-key")
    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises(Exception) as caught:  # noqa: B017 - the type is checked below
        getattr(client, method)(*args)
    out, err = capsys.readouterr()
    error = caught.value
    _assert_absent(body, out, err, caplog.text, repr(vars(error)), *_exc_text(error))
    assert isinstance(error, WithheldError) and "withheld" in str(error), type(error)
    assert error.__cause__ is None and error.__context__ is None


class _CutOff(io.BytesIO):
    """An HTTP error's body that fails while it is read."""

    def __init__(self, error: Exception):
        super().__init__()
        self.error = error

    def read(self, *_args) -> bytes:
        raise self.error


def _cut_off_error(url: str, error: Exception) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, 503, "Error", Message(), _CutOff(error))


@pytest.mark.parametrize("failure", ["truncated", "reset"])
@pytest.mark.parametrize(("client_class", "method", "args"), CALLS)
def test_unreadable_error_body_keeps_only_the_status(
    monkeypatch, capsys, caplog, client_class, method, args, failure
):
    caplog.set_level(logging.DEBUG)
    body = _body()
    text = f"remote-{body}"

    def open_request(request, **_kwargs):
        if failure == "truncated":
            raise _cut_off_error(request.full_url, IncompleteRead(text.encode()))
        raise _cut_off_error(request.full_url, ConnectionResetError(errno.ECONNRESET, text))

    client = client_class("test-key")
    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises(Exception) as caught:  # noqa: B017 - the type is checked below
        getattr(client, method)(*args)
    out, err = capsys.readouterr()
    error = caught.value
    _assert_absent(body, out, err, caplog.text, repr(vars(error)), *_exc_text(error))
    assert isinstance(error, AkashAPIError), type(error)
    assert error.status == 503 and str(error).startswith("API Error (503): ")
    assert error.body == "" and error.__cause__ is None


# ── the owner lookup still tells an outage from an answer ─────────────────────

TRANSPORT_ERRORS: dict[str, Any] = {
    "truncated": lambda text: IncompleteRead(text.encode()),
    "reset": lambda text: ConnectionResetError(errno.ECONNRESET, text),
    "disconnected": RemoteDisconnected,
    "timeout": TimeoutError,
    "tls": lambda text: ssl.SSLError(1, text),
    "url": urllib.error.URLError,
}


@pytest.mark.parametrize("kind", list(TRANSPORT_ERRORS))
def test_a_withheld_transport_error_is_still_one(monkeypatch, kind):
    """Only "truncated" was lost; the other kinds are controls."""
    body = _body()

    def open_request(request, **_kwargs):
        raise TRANSPORT_ERRORS[kind](f"remote-{body}")

    client = CIConsoleAPI("test-key")
    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises(Exception) as caught:  # noqa: B017 - the type is checked below
        client.get_deployment("42")
    assert is_transport_error(caught.value), type(caught.value)
    _assert_absent(body, repr(vars(caught.value)), *_exc_text(caught.value))


def test_the_boundary_keeps_a_truncated_answer_a_transport_error():
    body = _body()
    with pytest.raises(WithheldError) as caught, withheld_scope(True):
        raise IncompleteRead(f"remote-{body}".encode())
    assert is_transport_error(caught.value), type(caught.value)
    _assert_absent(body, repr(vars(caught.value)), *_exc_text(caught.value))


def _lookup(monkeypatch, error: Any) -> tuple[RuntimeError, int]:
    """Look up DSEQ 42 with a private client whose every answer is `error()`."""
    for name in ("AKASH_API_KEYS", "OWNER_LOOKUP_DEADLINE_AT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.setattr("time.sleep", lambda *_: None)
    requests: list[str] = []

    def open_request(self, request):
        requests.append(request.full_url)
        raise error()

    monkeypatch.setattr(CIConsoleAPI, "_open_request", open_request)
    with pytest.raises(RuntimeError) as caught:
        select_client_for_dseq("42", client_factory=CIConsoleAPI)
    return caught.value, len(requests)


def test_a_truncated_lookup_answer_is_retried_and_reported_as_an_outage(monkeypatch):
    body = _body()
    error, requests = _lookup(monkeypatch, lambda: IncompleteRead(f"remote-{body}".encode()))
    assert isinstance(error, OwnerLookupUnresolved), str(error)
    assert error.verdict == OWNER_LOOKUP_UNREACHABLE
    assert requests == OWNER_LOOKUP_ATTEMPTS
    _assert_absent(body, *_exc_text(error))


def test_a_malformed_status_line_is_not_an_outage(monkeypatch):
    """Control: the lookup never read this one as a transport error."""
    assert not is_transport_error(BadStatusLine("x"))
    assert not is_transport_error(sanitize_exception(BadStatusLine("x")))
    error, requests = _lookup(monkeypatch, lambda: BadStatusLine("x"))
    assert not isinstance(error, OwnerLookupUnresolved) and requests == 1
    assert "was not readable under any of 1 configured" in str(error)


# ── controls: public calls, and a create inside deploy ────────────────────────


def test_a_public_call_still_raises_the_original_error(monkeypatch):
    """Control."""
    error = BadStatusLine("x")

    def open_request(request, **_kwargs):
        raise error

    client = AkashConsoleAPI("test-key")
    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises(BadStatusLine) as caught:
        client.get_deployment("42")
    assert caught.value is error and getattr(error, "line") == "x"  # noqa: B009 (typeshed has no .line)


def test_a_create_inside_deploy_keeps_its_receipt_pending(monkeypatch, tmp_path, capsys):
    """Control: the create's outcome is unknown, so deploy prints no completion line."""
    remote = _body()
    console = FakeConsole(remote, fail_at=1, failure="status-line")
    exc = _run(monkeypatch, tmp_path, "deploy", "x", console)
    out, err = capsys.readouterr()
    assert console.calls[1] == CREATE and console.failed
    receipt = json.loads((tmp_path / "receipt" / "receipt.json").read_text())
    assert receipt["state"] == "submitting"
    assert not outcome_complete_reported(out, OPERATION)
    _assert_absent(remote, out, err, *_exc_text(exc))


def test_a_public_call_still_raises_an_unreadable_error_body(monkeypatch):
    """Control."""
    error = IncompleteRead(b"x")

    def open_request(request, **_kwargs):
        raise _cut_off_error(request.full_url, error)

    client = AkashConsoleAPI("test-key")
    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises(IncompleteRead) as caught:
        client.get_deployment("42")
    assert caught.value is error and error.partial == b"x"


def test_an_unreadable_error_body_inside_deploy_keeps_its_receipt_pending(
    monkeypatch, tmp_path, capsys
):
    """Control: the body could have said that the deployment already exists."""
    remote = _body()

    class Console(FakeConsole):
        def _fail(self, url: str, payload: Any) -> Any:
            raise _cut_off_error(url, IncompleteRead(self.text.encode()))

    console = Console(remote, fail_at=1)
    exc = _run(monkeypatch, tmp_path, "deploy", "x", console)
    out, err = capsys.readouterr()
    assert console.calls[1] == CREATE and console.failed
    receipt = json.loads((tmp_path / "receipt" / "receipt.json").read_text())
    assert receipt["state"] == "submitting"
    assert not outcome_complete_reported(out, OPERATION)
    _assert_absent(remote, out, err, *_exc_text(exc))
