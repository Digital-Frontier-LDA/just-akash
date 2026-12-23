"""just-akash-pgo6: a direct private Console call withholds a malformed HTTP response.

The payload carries credentials, so the client withholds without any command around it.
http.client errors were not covered: a malformed status line is in the error's own text, and
a truncated body is kept in one of its fields. A fresh random marker stands for that text.
"""

from __future__ import annotations

import logging
from http.client import BadStatusLine, IncompleteRead
from typing import Any

import pytest

from just_akash._confidential import WithheldError
from just_akash.api import AkashConsoleAPI, CIConsoleAPI
from tests.test_env_withholding import FAKE_PROVIDER, _assert_absent, _body
from tests.test_env_withholding_boundary import _exc_text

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
