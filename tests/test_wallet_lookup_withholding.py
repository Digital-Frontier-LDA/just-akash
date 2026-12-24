"""just-akash-kesk: the wallet lookup of update and inject withholds the Console's text.

Both commands look up which configured wallet holds the deployment before they do anything
else. The fake Console sits below ``AkashConsoleAPI``, at the HTTP request, so the real
lookup runs. A fresh random marker stands for the Console's text.
"""

from __future__ import annotations

import base64
import json
import logging
import sys
from http.client import BadStatusLine
from typing import Any
from unittest.mock import Mock

import pytest

from just_akash._confidential import active
from just_akash.api import AkashConsoleAPI
from just_akash.cli import _resolve_deployment_client, main
from just_akash.owned_providers import OWNED_PROVIDERS
from tests.test_env_withholding import (
    _assert_absent,
    _body,
    _http_200,
    _http_error,
    _write_sdl,
)
from tests.test_env_withholding_boundary import _exc_text

COMMANDS = ("update", "inject")


def _run(
    monkeypatch, tmp_path, command: str, answer: Any, *extra: str, env: bool = True
) -> BaseException | None:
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
    argv = ["just-akash", command, *(("--env", "MODE=open") if env else ()), *extra]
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


def _listing(*dseqs: object) -> dict:
    rows = [{"dseq": d, "deployment": {"state": "active"}, "leases": []} for d in dseqs]
    pagination = {"total": len(rows), "hasMore": False}
    return {"data": {"deployments": rows, "pagination": pagination}}


@pytest.mark.parametrize("rows", ["only", "first", "last"])
@pytest.mark.parametrize(
    ("command", "env"), [("update", False), ("update", True), ("inject", True)]
)
def test_a_listed_dseq_that_is_not_one_is_refused(
    monkeypatch, tmp_path, capsys, caplog, command, env, rows
):
    """Without --dseq the DSEQ comes from the Console's listing. One that is not a DSEQ
    stops the command before it is picked, shown or put in a request, wherever it stands:
    dropping the row could leave one other deployment to be picked without a question."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    bad = f"remote-{body}"
    listing = _listing(*{"only": [bad], "first": [bad, "42"], "last": ["42", bad]}[rows])
    requests: list[str] = []
    picker = Mock(return_value=bad)
    monkeypatch.setattr("just_akash.api._interactive_pick", picker)
    monkeypatch.setattr("just_akash.deploy.chain.deployment_group_names", lambda *a, **k: [])

    def answer(request):
        requests.append(request.full_url)
        if len(requests) == 1:
            return _http_200(listing)
        raise _http_error(request.full_url, 404, "{}")

    exc = _run(monkeypatch, tmp_path, command, answer, env=env)
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert "Error: the Console listed a deployment without a valid DSEQ" in err
    picker.assert_not_called()
    assert len(requests) == 1, "nothing is asked about it"
    assert not active()


_NO_DSEQ: dict[str, dict] = {"missing": {}, "none": {"dseq": None}, "empty": {"dseq": ""}}


@pytest.mark.parametrize("rows", ["only", "first", "last"])
@pytest.mark.parametrize("kind", list(_NO_DSEQ))
@pytest.mark.parametrize("command", COMMANDS)
def test_a_listed_row_without_a_dseq_is_refused(
    monkeypatch, tmp_path, capsys, command, kind, rows
):
    """Skipping it could leave one other deployment to be picked without a question."""
    bad = {**_NO_DSEQ[kind], "deployment": {"state": "active"}, "leases": []}
    listing = _listing("42")
    listed = listing["data"]["deployments"]
    listing["data"]["deployments"] = {
        "only": [bad],
        "first": [bad, *listed],
        "last": [*listed, bad],
    }[rows]
    listing["data"]["pagination"]["total"] = len(listing["data"]["deployments"])
    requests: list[str] = []
    monkeypatch.setattr("just_akash.deploy.chain.deployment_group_names", lambda *a, **k: [])

    def answer(request):
        requests.append(request.full_url)
        if len(requests) == 1:
            return _http_200(listing)
        raise _http_error(request.full_url, 404, "{}")

    exc = _run(monkeypatch, tmp_path, command, answer)
    err = capsys.readouterr().err
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert "Error: the Console listed a deployment without a valid DSEQ" in err, err
    assert len(requests) == 1, "nothing is asked about the other deployment"
    assert not active()


def _empty_console(monkeypatch, address: str) -> Any:
    """A Console with an empty listing whose token names `address`; the chain counts 3."""
    chain_answer = {"deployments": [{}, {}, {}]}
    monkeypatch.setattr("just_akash.chain._lcd_get", lambda *_a, **_k: chain_answer)
    claims = base64.urlsafe_b64encode(json.dumps({"iss": address}).encode()).decode()

    def answer(request):
        if request.full_url.endswith("/v1/create-jwt-token"):
            return _http_200({"data": {"token": f"header.{claims}.signature"}})
        return _http_200(_listing())

    return answer


@pytest.mark.parametrize("command", COMMANDS)
def test_empty_listing_warning_withholds_an_unverified_address(
    monkeypatch, tmp_path, capsys, caplog, command
):
    """Without --dseq: the warning names the account, which is the Console's text."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    console = _empty_console(monkeypatch, f"akash1{body}")
    exc = _run(monkeypatch, tmp_path, command, console)
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert "DEGRADED" in err and "reports 3 ACTIVE" in err, "the warning itself is kept"
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert "for <withheld>," in err
    assert not active()


@pytest.mark.parametrize("command", COMMANDS)
def test_empty_listing_warning_when_the_address_cannot_be_encoded(
    monkeypatch, tmp_path, capsys, command
):
    """The chain cannot be asked about it, so the empty listing is unconfirmed."""
    exc = _run(monkeypatch, tmp_path, command, _empty_console(monkeypatch, "akash1\ud800"))
    err = capsys.readouterr().err
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert "DEGRADED" in err and "UNCONFIRMED" in err, err
    assert not active()


# ── controls: what the lookup says itself still shows ─────────────────────────


@pytest.mark.parametrize("command", COMMANDS)
def test_empty_listing_warning_keeps_a_verified_address(monkeypatch, tmp_path, capsys, command):
    """Control."""
    address = next(iter(OWNED_PROVIDERS))
    exc = _run(monkeypatch, tmp_path, command, _empty_console(monkeypatch, address))
    err = capsys.readouterr().err
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert f"for {address}, but the chain reports 3 ACTIVE" in err, err


def test_empty_listing_warning_is_unchanged_on_a_public_run(monkeypatch, capsys):
    """Control."""
    answer = _empty_console(monkeypatch, "akash1test")
    monkeypatch.setattr("just_akash.wallet_pool.configured_api_keys", lambda: ["test-key"])
    monkeypatch.setattr(AkashConsoleAPI, "_open_request", lambda self, request: answer(request))
    with pytest.raises(SystemExit):
        _resolve_deployment_client(None)
    assert "for akash1test, but the chain reports 3 ACTIVE" in capsys.readouterr().err


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize(
    ("status", "shown"),
    [
        (400, "deployment 42 was not readable under any of 1 configured Console wallets"),
        (503, "OWNER_LOOKUP_UNREACHABLE: deployment 42 could not be read: at least one"),
    ],
)
def test_http_error_keeps_the_status_and_the_dseq(
    monkeypatch, tmp_path, capsys, caplog, command, status, shown
):
    """Control. With --dseq the error body was already dropped; the status is on the log line."""
    caplog.set_level(logging.DEBUG)
    body = _body()

    def answer(request):
        text = json.dumps({"message": f"remote-{body}", "error": body})
        raise _http_error(request.full_url, status, text)

    exc = _run(monkeypatch, tmp_path, command, answer, "--dseq", "42")
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert f"Error: {shown}" in err, err
    assert f"HTTP {status}" in caplog.text
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert not active()


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("case", ["deadline", "no-key"])
def test_lookup_refusals_before_any_answer_are_kept(monkeypatch, tmp_path, capsys, command, case):
    """Control."""
    if case == "deadline":
        monkeypatch.setattr("just_akash.owner_lookup.OWNER_LOOKUP_DEADLINE_SECONDS", 0.0)
        shown = "OWNER_LOOKUP_UNREACHABLE: deployment 42 could not be read: the owner-lookup"
    else:
        monkeypatch.setattr("just_akash.wallet_pool.configured_api_keys", lambda: [])
        shown = "AKASH_API_KEY or AKASH_API_KEYS must be set"

    def answer(request):
        raise AssertionError("no request may be sent")

    exc = _run(monkeypatch, tmp_path, command, answer, "--dseq", "42")
    err = capsys.readouterr().err
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert f"Error: {shown}" in err, err
    assert not active()


@pytest.mark.parametrize("listed", ["42", 42])
def test_a_listed_dseq_is_used(monkeypatch, listed):
    """Control."""
    monkeypatch.setattr("just_akash.wallet_pool.configured_api_keys", lambda: ["test-key"])
    monkeypatch.setattr(
        AkashConsoleAPI, "_open_request", lambda self, request: _http_200(_listing(listed))
    )
    _, dseq = _resolve_deployment_client(None)
    assert dseq == "42"
