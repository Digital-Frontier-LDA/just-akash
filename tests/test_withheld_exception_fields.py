"""just-akash-ze8l: a withheld exception keeps no remote text in fields nobody prints.

The text of the exception was already fixed. These tests look at the rest of the object: its
own attributes, and the ``__cause__`` / ``__context__`` that ``from None`` only hides. A
fresh random marker stands for the remote text.
"""

from __future__ import annotations

import errno
import io
import json
import socket
import urllib.error
from email.message import Message
from http.client import BadStatusLine, RemoteDisconnected
from typing import Any

import pytest

from just_akash._confidential import WithheldError, active, sanitize_exception, withheld_scope
from just_akash.api import AkashAPIError, AkashConsoleAPI, CIConsoleAPI
from just_akash.chain import ChainCorroborationUnreachable
from just_akash.charter import CharterInvalid
from just_akash.owner_lookup import OWNER_LOOKUP_UNREACHABLE, OwnerLookupUnresolved
from tests.test_env_withholding import RUN_ID, _assert_absent, _body, _update_mocked
from tests.test_env_withholding_boundary import _exc_text

# Fields that built-in classes keep outside the instance's __dict__.
_SLOTS = ("name", "obj", "value", "object", "filename", "filename2", "strerror")


def _fields(exc: BaseException) -> list[str]:
    """Every attribute the exception object itself holds, as text."""
    return [repr(vars(exc)), *(repr(getattr(exc, name, None)) for name in _SLOTS)]


def _attribute_error(remote: str) -> AttributeError:
    """The error a malformed answer causes: it holds the answer as `obj`."""
    name = "missing"
    try:
        getattr(remote, name)
    except AttributeError as e:
        return e
    raise AssertionError("unreachable")


def _with_response(remote: str) -> RuntimeError:
    error = RuntimeError("request failed")
    vars(error)["response"] = {"text": remote}
    return error


ERRORS: dict[str, Any] = {
    "status-line": BadStatusLine,
    "json": lambda remote: json.JSONDecodeError("Expecting value", remote, 0),
    "attribute": _attribute_error,
    "attached": _with_response,
    "charter": lambda remote: CharterInvalid([remote]),
    "chain": lambda remote: ChainCorroborationUnreachable({"source-0": remote}),
}


@pytest.mark.parametrize("kind", list(ERRORS))
def test_the_boundary_drops_text_kept_in_fields(kind):
    body = _body()
    with pytest.raises(Exception) as caught, withheld_scope(True):  # noqa: B017
        raise ERRORS[kind](f"remote-{body}")
    assert "withheld" in str(caught.value)
    _assert_absent(body, *_fields(caught.value), *_exc_text(caught.value))
    assert not active()


@pytest.mark.parametrize("kind", [*ERRORS, "stop"])
def test_a_caller_that_ignores_the_return_value_gets_a_clean_object(kind):
    body = _body()
    error = StopIteration(body) if kind == "stop" else ERRORS[kind](f"remote-{body}")
    clean = sanitize_exception(error)
    for exc in (error, clean):
        _assert_absent(body, *_fields(exc), *_exc_text(exc))


def test_update_raises_a_replacement_for_a_malformed_status_line(monkeypatch, tmp_path):
    body = _body()
    exc, client = _update_mocked(
        monkeypatch,
        tmp_path,
        "just-akash-web",
        ["MODE=open"],
        group_names=[f"just-akash-web.{RUN_ID}"],
        update_error=BadStatusLine(f"remote-{body}"),
    )
    client.update_deployment.assert_called()
    assert isinstance(exc, WithheldError), type(exc)
    _assert_absent(body, *_fields(exc), *_exc_text(exc))


@pytest.mark.parametrize(
    ("client_class", "failure"),
    [
        (AkashConsoleAPI, "http"),
        (AkashConsoleAPI, "url"),
        (CIConsoleAPI, "http"),
        (CIConsoleAPI, "url"),
        (CIConsoleAPI, "timeout"),
    ],
)
def test_a_direct_console_call_keeps_no_hidden_context(monkeypatch, client_class, failure):
    """The SDL carries credentials, so the call is withheld without any command around it."""
    body = _body()
    text = f"remote-{body}"

    def open_request(request, **_kwargs):
        if failure == "http":
            answer = io.BytesIO(b"{}")
            raise urllib.error.HTTPError(request.full_url, 400, text, Message(), answer)
        raise urllib.error.URLError(text) if failure == "url" else TimeoutError(text)

    client = client_class("test-key")
    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises((RuntimeError, TimeoutError)) as caught:
        client.create_deployment("credentials: {host: docker.io}\n")
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    _assert_absent(body, *_fields(caught.value), *_exc_text(caught.value))


# ── controls: what callers decide on is kept ──────────────────────────────────


def test_api_error_metadata_is_kept():
    """Control."""
    error = AkashAPIError(
        "API Error (524): x",
        status=524,
        body="x",
        retryable=True,
        retry_after=0,
        error_name="origin_response_timeout",
    )
    with pytest.raises(AkashAPIError) as caught, withheld_scope(True):
        raise error
    kept = caught.value
    assert (kept.status, kept.retryable, kept.retry_after) == (524, True, 0)
    assert kept.is_upstream_timeout() and kept.error_name == "origin_response_timeout"
    assert kept.body == ""


def test_lookup_verdict_is_kept():
    """Control."""
    with pytest.raises(OwnerLookupUnresolved) as caught, withheld_scope(True):
        raise OwnerLookupUnresolved(OWNER_LOOKUP_UNREACHABLE, "x")
    assert caught.value.verdict == OWNER_LOOKUP_UNREACHABLE


@pytest.mark.parametrize(
    ("error", "base"),
    [
        (RemoteDisconnected("closed"), ConnectionError),
        (ConnectionResetError(errno.ECONNRESET, "x"), ConnectionResetError),
        (TimeoutError("x"), TimeoutError),
        (socket.gaierror(socket.EAI_NONAME, "x"), socket.gaierror),
    ],
)
def test_transport_errors_keep_their_kind_and_errno(error, base):
    """Control."""
    number = error.errno
    with pytest.raises(base) as caught, withheld_scope(True):
        raise error
    assert caught.value.errno == number


def test_a_public_run_is_unchanged(monkeypatch):
    """Control: outside withholding the object, its fields and its cause are untouched."""
    error = BadStatusLine("x")
    with pytest.raises(BadStatusLine) as caught, withheld_scope(False):
        raise error
    assert caught.value is error and getattr(error, "line") == "x"  # noqa: B009 (typeshed has no .line)

    def refuse(request, **_kwargs):
        raise urllib.error.HTTPError(request.full_url, 400, "x", Message(), io.BytesIO(b"{}"))

    client = AkashConsoleAPI("test-key")
    monkeypatch.setattr(client, "_open_request", refuse)
    with pytest.raises(AkashAPIError) as raised:
        client.get_deployment("42")
    assert isinstance(raised.value.__cause__, urllib.error.HTTPError)
