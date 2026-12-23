"""just-akash-kesk: the wallet lookup of update and inject withholds the Console's text.

Both commands look up which configured wallet holds the deployment before they do anything
else. The fake Console sits below ``AkashConsoleAPI``, at the HTTP request, so the real
lookup runs. A fresh random marker stands for the Console's text.
"""

from __future__ import annotations

import logging
import sys
from http.client import BadStatusLine
from typing import Any

import pytest

from just_akash._confidential import active
from just_akash.api import AkashConsoleAPI
from just_akash.cli import main
from tests.test_env_withholding import _assert_absent, _body, _http_200, _write_sdl
from tests.test_env_withholding_boundary import _exc_text

COMMANDS = ("update", "inject")


def _run(monkeypatch, tmp_path, command: str, answer: Any, *extra: str) -> BaseException | None:
    """Run `command` through the CLI; `answer(request)` is the Console. Return what it raised."""
    for name in (
        "AKASH_API_KEYS",
        "AKASH_CONSOLE_URL",
        "OWNER_LOOKUP_DEADLINE_AT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.setattr("time.sleep", lambda *_: None)
    monkeypatch.setattr("just_akash.api._load_tags", lambda: {})
    monkeypatch.setattr(AkashConsoleAPI, "_open_request", lambda self, request: answer(request))
    argv = ["just-akash", command, "--env", "MODE=open", *extra]
    if command == "update":
        argv += ["--sdl", _write_sdl(tmp_path, "just-akash-web")]
    monkeypatch.setattr(sys, "argv", argv)
    try:
        main()
    except BaseException as e:  # noqa: BLE001 - the point is what came out
        return e
    return None


@pytest.mark.parametrize("command", COMMANDS)
def test_malformed_status_line_is_withheld(monkeypatch, tmp_path, capsys, caplog, command):
    """Without --dseq the lookup lists deployments; this error is not a RuntimeError."""
    caplog.set_level(logging.DEBUG)
    body = _body()

    def answer(request):
        raise BadStatusLine(f"remote-{body}")

    exc = _run(monkeypatch, tmp_path, command, answer)
    out, err = capsys.readouterr()
    assert isinstance(exc, BaseException), "the command must fail"
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert "withheld" in err + str(exc)
    assert not active(), "withholding must be reset after the command"


@pytest.mark.parametrize("command", COMMANDS)
def test_inconsistent_listing_warning_is_withheld(monkeypatch, tmp_path, capsys, caplog, command):
    """Without --dseq: the warning names the repeated DSEQ, which is the Console's text."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    row = {"dseq": f"remote-{body}", "deployment": {"state": "active"}, "leases": []}
    pagination = {"total": 2, "hasMore": False}
    listing = {"data": {"deployments": [row, row], "pagination": pagination}}

    exc = _run(monkeypatch, tmp_path, command, lambda request: _http_200(listing))
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert "inconsistent" in err, "the warning itself is kept"
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert not active()
