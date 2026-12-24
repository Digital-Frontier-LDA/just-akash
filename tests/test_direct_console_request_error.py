"""just-akash-pgo6: a direct private Console call withholds an error raised before sending.

The payload carries credentials, so the client withholds without any command around it. An
error can also come up while the request is being built; it must not hold the request's own
values. The real ``_open_request`` runs here. A fresh random marker stands for the key.
"""

from __future__ import annotations

import logging

import pytest

from just_akash.api import AkashConsoleAPI
from tests.test_env_withholding import FAKE_PROVIDER, _assert_absent, _body
from tests.test_env_withholding_boundary import _exc_text

PRIVATE_SDL = "credentials: {host: docker.io}\n"


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [("\n", ValueError), ("\u20ac", UnicodeError)],
    ids=["line-break", "not-latin-1"],
)
@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("create_deployment", (PRIVATE_SDL,)),
        ("update_deployment", ("42", PRIVATE_SDL)),
        ("create_lease", ("42", FAKE_PROVIDER, PRIVATE_SDL)),
    ],
)
def test_an_error_before_sending_is_withheld(
    monkeypatch, capsys, caplog, method, args, suffix, expected
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.delenv("AKASH_CONSOLE_URL", raising=False)
    connections: list[tuple] = []

    def connect(*address, **_kwargs):
        connections.append(address)
        raise OSError("no network in this test")

    monkeypatch.setattr("socket.create_connection", connect)
    body = _body()
    client = AkashConsoleAPI(f"{body}{suffix}")
    with pytest.raises(ValueError) as caught:
        getattr(client, method)(*args)
    out, err = capsys.readouterr()
    error = caught.value
    assert connections == [], "the request must fail before any connection"
    _assert_absent(body, out, err, caplog.text, repr(vars(error)), *_exc_text(error))
    assert type(error) is expected and "withheld" in str(error)
    assert error.__cause__ is None and error.__context__ is None


def test_a_public_call_still_raises_the_original_error(monkeypatch):
    """Control."""
    error = ValueError("x")

    def open_request(request, **_kwargs):
        raise error

    client = AkashConsoleAPI("test-key")
    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises(ValueError) as caught:
        client.get_deployment("42")
    assert caught.value is error and error.args == ("x",)
