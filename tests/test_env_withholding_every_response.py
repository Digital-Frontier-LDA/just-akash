"""just-akash-5by round 5: every response field, and a failure at every remote call.

The real CLI runs ``deploy`` (with a receipt), ``deploy`` with a re-deploy round, ``update``
and ``inject`` against a fake Console (below ``AkashConsoleAPI``, at the HTTP request) and a
fake provider websocket. Two random markers are in play:

- USER: the ``--env`` value;
- REMOTE: planted by the fakes in every string of every response, plus one extra key in
  every object. Only the fields a command needs to go on (``KEEP``) stay valid, and the
  "values" / "keys" failures plant those too.

Each remote call fails in turn, in each of several ways, while the others succeed. No
8-character piece of either marker may reach stdout, stderr, a log line, the exception
(repr and full formatted traceback) or the receipt file.
"""

from __future__ import annotations

import base64
import errno
import json
import logging
import subprocess
import sys
import urllib.error
import urllib.parse
from http.client import BadStatusLine, IncompleteRead
from types import SimpleNamespace
from typing import Any

import pytest

from just_akash import _confidential
from just_akash import deploy as dp
from just_akash._confidential import active
from just_akash.api import AkashConsoleAPI
from just_akash.cli import main
from just_akash.deployment_receipt import outcome_complete_reported
from just_akash.sdl_validate import SDLValidationError
from just_akash.transport.lease_shell import (
    _FRAME_FAILURE,
    _FRAME_RESULT,
    _FRAME_STDERR,
    _FRAME_STDOUT,
    _QUIET_WS_LOGGER,
    LeaseShellTransport,
)
from tests.test_env_withholding import (
    FAKE_PROVIDER,
    FAKE_PROVIDER_2,
    OWNER,
    RUN_ID,
    _assert_absent,
    _body,
    _http_200,
    _http_error,
    _time_mock,
    _wallet_stub,
    _write_sdl,
)
from tests.test_env_withholding_boundary import _closed, _exc_text, _private_receipt
from tests.test_inject_off_url import FakeProvider, _Session

OPERATION = "op-test"
# Fields a command needs in order to reach its next call.
KEEP = frozenset({"dseq", "token", "provider", "owner", "hostUri", "state", "denom"})
_CLAIMS = base64.urlsafe_b64encode(json.dumps({"iss": OWNER}).encode()).decode().rstrip("=")
TOKEN = f"e30.{_CLAIMS}.sig"

JWT = "POST /v1/create-jwt-token"
CREATE = "POST /v1/deployments"
LISTING = "GET /v1/deployments"
BIDS = "GET /v1/bids"
PROVIDERS = "GET /v1/providers"
LEASE = "POST /v1/leases"

# The Console calls of each command when nothing fails, in order.
CALLS = {
    "deploy": [JWT, CREATE, BIDS, PROVIDERS, LEASE],
    "redeploy": [
        CREATE,
        BIDS,
        PROVIDERS,
        LEASE,
        "DELETE /v1/deployments/42",
        CREATE,
        BIDS,
        LEASE,
    ],
    "update": [JWT, "PUT /v1/deployments/42"],
    "update-charter": ["GET /v1/deployments/42", "PUT /v1/deployments/42"],
    "inject": ["GET /v1/deployments/42", PROVIDERS, JWT, JWT],
}
FAILURES = (
    "http-json",
    "http-text",
    "url",
    "timeout",
    "incomplete",
    "status-line",
    "text",
    "values",
    "keys",
)


def _plant(node: Any, text: str, keep: frozenset[str] = KEEP, keys: bool = False) -> Any:
    """`node` with every string replaced by `text` (except under a `keep` key), and one
    extra `text` key in every object. `keys` renames every key as well."""
    if isinstance(node, dict):
        planted: dict[str, Any] = {}
        for i, (key, value) in enumerate(node.items()):
            kept = key in keep and isinstance(value, str)
            name = f"{text}{i}" if keys else key
            planted[name] = value if kept else _plant(value, text, keep, keys)
        planted[text] = text
        return planted
    if isinstance(node, list):
        return [_plant(item, text, keep, keys) for item in node]
    return text if isinstance(node, str) else node


class FakeConsole:
    """Answers AkashConsoleAPI._open_request. Call number `fail_at` fails with `failure`."""

    def __init__(self, remote: str, *, fail_at: int | None = None, failure: str = ""):
        self.text = f"remote-{remote}"
        self.fail_at = fail_at
        self.failure = failure
        self.failed = False
        self.no_lease_once = False
        self.calls: list[str] = []
        self.sent = ""

    def _payload(self, call: str) -> Any:
        if call == JWT:
            return {"data": {"token": TOKEN, "note": "x"}}
        if call == CREATE:
            return {"data": {"dseq": "42", "manifest": "m", "txhash": "x", "signTx": {"log": "x"}}}
        if call == BIDS:
            price = {"amount": 100, "denom": "uact"}
            bid = {"id": {"provider": FAKE_PROVIDER, "note": "x"}, "price": price, "state": "open"}
            return {"data": [bid]}
        if call == PROVIDERS:
            stats = {"cpu": {"available": "x", "active": "x"}, "memory": {"available": "x"}}
            return {
                "data": [
                    {
                        "owner": owner,
                        "hostUri": "https://provider.example.com:8443",
                        "isOnline": "x",
                        "isValidVersion": "x",
                        "uptime1d": "x",
                        "stats": stats,
                    }
                    for owner in (FAKE_PROVIDER, FAKE_PROVIDER_2)
                ]
            }
        if call == LISTING:
            # Read only after a failed create. The same row twice: an inconsistent listing.
            row = {"dseq": self.text, "deployment": {"state": "active"}, "leases": []}
            pagination = {"total": 2, "hasMore": False}
            return {"data": {"deployments": [row, dict(row)], "pagination": pagination}}
        if call.startswith("GET /v1/deployments/"):
            ssh = {"port": 22, "externalPort": 30022, "host": "x", "proto": "x"}
            lease = {
                "id": {"provider": FAKE_PROVIDER, "gseq": 1, "oseq": 1},
                "status": {
                    "services": {"web": {"ready_replicas": 1, "name": "x"}},
                    "forwarded_ports": {"web": [ssh]},
                },
            }
            return {"data": {"deployment": {"state": "active"}, "leases": [lease]}}
        assert call == LEASE or call.split()[0] in {"PUT", "DELETE"}, call
        return {"data": {"result": "x"}}

    def __call__(self, request: Any) -> Any:
        call = f"{request.get_method()} {urllib.parse.urlsplit(request.full_url).path}"
        number = len(self.calls)
        self.calls.append(call)
        self.sent += (request.data or b"").decode()
        payload = self._payload(call)
        if number == self.fail_at:
            self.failed = True
            return self._fail(request.full_url, payload)
        if call == LEASE and self.no_lease_once:
            self.no_lease_once = False
            body = {"message": f"no lease for deployment {self.text}", self.text: self.text}
            raise _http_error(request.full_url, 404, json.dumps(body))
        return _http_200(_plant(payload, self.text))

    def _fail(self, url: str, payload: Any) -> Any:
        text = self.text
        if self.failure == "http-json":
            body = {"message": "x", "error": "x", "error_name": "x", "data": [{"message": "x"}]}
            raise _http_error(url, 400, json.dumps(_plant(body, text)))
        if self.failure == "http-text":
            raise _http_error(url, 500, text)
        if self.failure == "url":
            raise urllib.error.URLError(OSError(errno.EIO, text, text))
        if self.failure == "timeout":
            raise TimeoutError(text)
        if self.failure == "status-line":
            raise BadStatusLine(text)
        if self.failure == "values":
            return _http_200(_plant(payload, text, frozenset()))
        if self.failure == "keys":
            return _http_200(_plant(payload, text, frozenset(), keys=True))
        response = _http_200({})
        if self.failure == "incomplete":
            response.read.side_effect = IncompleteRead(text.encode())
        else:
            assert self.failure == "text", self.failure
            response.read.return_value = text.encode()
        return response


class RemoteProvider(FakeProvider):
    """The websocket peer. Every frame carries the marker; the directory command also
    writes to stderr and reports a null exit code. Operation `fail_at` (a connect, send or
    recv) fails with `failure`."""

    def __init__(self, remote: str, *, fail_at: int | None = None, failure: str = ""):
        super().__init__()
        self.text = f"remote-{remote}"
        self.fail_at = fail_at
        self.failure = failure
        self.failed = False
        self.operations: list[str] = []
        self.loggers: list[object] = []

    def connect(self, *a, **k):
        self.loggers.append(k.get("logger"))
        self.step("connect")
        return _RemoteSession(self)

    def step(self, operation: str) -> str | bytes | None:
        number = len(self.operations)
        self.operations.append(operation)
        if number != self.fail_at:
            return None
        self.failed = True
        if self.failure == "closed":
            raise _closed(self.text)
        if operation != "recv":
            raise OSError(errno.EIO, self.text, self.text)
        if self.failure == "failure-frame":
            return bytes([_FRAME_FAILURE]) + self.text.encode()
        detail = {"path": [self.text], "message": self.text}
        return json.dumps(
            {"type": "websocket", "message": self.text, "error": "x", "errors": [detail]}
        )


class _RemoteSession(_Session):
    def __init__(self, provider: RemoteProvider):
        super().__init__(provider)
        self.remote = provider

    def send(self, raw: str) -> None:
        self.remote.step("send")
        super().send(raw)
        if "data" not in json.loads(raw) and "JA_STDIN" not in (self.command or ""):
            result = json.dumps({"exit_code": None, self.remote.text: self.remote.text})
            self.queue = [
                bytes([_FRAME_STDOUT]),
                bytes([_FRAME_STDERR]) + self.remote.text.encode(),
                bytes([_FRAME_RESULT]) + result.encode(),
            ]

    def recv(self, timeout=None):
        failure = self.remote.step("recv")
        if failure is not None:
            return failure
        frame = super().recv(timeout)
        if frame[0] == _FRAME_STDOUT:
            frame += self.remote.text.encode()
        return frame


PROVIDER_OPERATIONS = [
    *("connect", "send", "recv", "recv", "recv", "recv"),  # mkdir: out, err, result, close
    *("connect", "send", "recv", "send", "recv"),  # the write: ready, payload, done
]


def _run(
    monkeypatch,
    tmp_path,
    command: str,
    user: str,
    console: FakeConsole,
    *,
    provider: RemoteProvider | None = None,
    ssh_run: Any = None,
    entry: Any = main,
) -> BaseException | None:
    """Run `command` through the CLI against the fakes; return what the entry point raised."""
    for name in (
        "AKASH_API_KEYS",
        "AKASH_CONSOLE_URL",
        "AKASH_PROVIDERS",
        "AKASH_PROVIDERS_BACKUP",
        "AKASH_QUIET_WALLET",
        "JUST_AKASH_CHARTER_JSON",
        "JUST_AKASH_TRACE_FRAMES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.setenv("AKASH_DIAGNOSTICS", "json")
    monkeypatch.setenv("JUST_AKASH_REDEPLOY_BACKUP_COURTESY_S", "0")
    monkeypatch.setattr("time.sleep", lambda *_: None)
    monkeypatch.setattr(dp, "time", SimpleNamespace(time=_time_mock(), sleep=lambda *_: None))
    monkeypatch.setattr(dp, "_check_wallet_credit", lambda *a, **k: None)
    monkeypatch.setattr(
        "just_akash.deploy.chain.deployment_group_names",
        lambda *a, **k: [f"just-akash-web.{RUN_ID}"],
    )
    monkeypatch.setattr(AkashConsoleAPI, "_open_request", lambda self, request: console(request))
    monkeypatch.setattr(
        "just_akash.wallet_pool.select_client_for_create",
        lambda *a, **k: _wallet_stub(AkashConsoleAPI("test-key")),
    )
    monkeypatch.setattr(
        "just_akash.wallet_pool.select_client_for_dseq",
        lambda dseq, *, client_factory: client_factory("test-key"),
    )
    peer = provider or RemoteProvider(console.text)
    monkeypatch.setattr("just_akash.transport.lease_shell.connect", peer.connect)

    def ssh_ok(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=console.text, stderr=console.text)

    # Never a real ssh: a lease without a provider address falls back to it.
    monkeypatch.setattr("just_akash.cli.subprocess.run", ssh_run or ssh_ok)

    pair = ["--env", f"HF_TOKEN={user}"]
    if command in ("deploy", "redeploy"):
        argv = ["deploy", "--sdl", _write_sdl(tmp_path, "cpu-web"), *pair]
        argv += ["--bid-wait", "2", "--bid-wait-retry", "2"]
        argv += ["--provider", FAKE_PROVIDER, "--provider", FAKE_PROVIDER_2]
        if command == "deploy":
            receipt = str(_private_receipt(tmp_path))
            argv += ["--receipt-path", receipt, "--receipt-operation-id", OPERATION]
        console.no_lease_once = command == "redeploy"
    elif command in ("update", "update-charter"):
        placement = "just-akash-web" if command == "update" else "fleet-web"
        argv = ["update", "--dseq", "42", "--sdl", _write_sdl(tmp_path, placement), *pair]
    else:
        assert command == "inject", command
        key = tmp_path / "ssh-identity"
        key.write_text("")
        kind = "ssh" if ssh_run is not None else "lease-shell"
        argv = ["inject", "--dseq", "42", "--key", str(key), "--transport", kind, *pair]
    monkeypatch.setattr(sys, "argv", ["just-akash", *argv] if entry is main else argv)
    try:
        entry()
    except BaseException as e:  # noqa: BLE001 - the point is what came out
        return e
    return None


def _check_nothing_left(
    capsys, caplog, tmp_path, exc: BaseException | None, *markers: str
) -> tuple[str, str]:
    out, err = capsys.readouterr()
    receipt = tmp_path / "receipt" / "receipt.json"
    receipt_text = receipt.read_text() if receipt.exists() else ""
    for marker in markers:
        _assert_absent(marker, out, err, caplog.text, receipt_text, *_exc_text(exc))
    assert not active(), "withholding must be reset after the command"
    return out, err


# ── 1. nothing fails: the call lists below are the real ones ──────────────────


@pytest.mark.parametrize("command", list(CALLS))
def test_every_response_planted_and_nothing_fails(monkeypatch, tmp_path, capsys, caplog, command):
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    console, provider = FakeConsole(remote), RemoteProvider(remote)
    exc = _run(monkeypatch, tmp_path, command, user, console, provider=provider)
    assert exc is None or isinstance(exc, SystemExit) and exc.code == 0, repr(exc)
    assert console.calls == CALLS[command]
    if command == "inject":
        assert provider.operations == PROVIDER_OPERATIONS
        assert user.encode() in b"".join(provider.delivered.values())
        assert provider.loggers == [_QUIET_WS_LOGGER, _QUIET_WS_LOGGER]
    else:
        assert user in console.sent, "the value itself must still be sent"
    _check_nothing_left(capsys, caplog, tmp_path, exc, user, remote)


# ── 2. each Console call fails in turn ────────────────────────────────────────


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize(
    ("command", "fail_at"),
    [(command, number) for command, calls in CALLS.items() for number in range(len(calls))],
)
def test_each_console_call_fails(monkeypatch, tmp_path, capsys, caplog, command, fail_at, failure):
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    console = FakeConsole(remote, fail_at=fail_at, failure=failure)
    exc = _run(monkeypatch, tmp_path, command, user, console)
    assert console.failed, f"call {fail_at} was never made: {console.calls}"
    _check_nothing_left(capsys, caplog, tmp_path, exc, user, remote)


@pytest.mark.parametrize(("command", "fail_at"), [("deploy", 1), ("redeploy", 0), ("redeploy", 5)])
def test_failed_create_then_a_listing_with_a_repeated_dseq(
    monkeypatch, tmp_path, capsys, caplog, command, fail_at
):
    """The orphan check after a failed create really lists the deployments."""
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    console = FakeConsole(remote, fail_at=fail_at, failure="http-json")
    exc = _run(monkeypatch, tmp_path, command, user, console)
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)
    assert console.calls.count(LISTING) == AkashConsoleAPI.LIST_ATTEMPTS
    _, err = _check_nothing_left(capsys, caplog, tmp_path, exc, user, remote)
    assert "dseq <withheld> repeated at skip=0" in err


# ── 3. each provider operation fails in turn ──────────────────────────────────


@pytest.mark.parametrize("failure", ["closed", "proxy-error", "failure-frame"])
@pytest.mark.parametrize("fail_at", range(len(PROVIDER_OPERATIONS)))
def test_each_provider_operation_fails(monkeypatch, tmp_path, capsys, caplog, fail_at, failure):
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    provider = RemoteProvider(remote, fail_at=fail_at, failure=failure)
    exc = _run(monkeypatch, tmp_path, "inject", user, FakeConsole(remote), provider=provider)
    assert provider.failed, f"operation {fail_at} was never made: {provider.operations}"
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)
    _check_nothing_left(capsys, caplog, tmp_path, exc, user, remote)


@pytest.mark.parametrize("failure", ["exit", "raise"])
@pytest.mark.parametrize("fail_at", [0, 1])
def test_each_ssh_step_fails(monkeypatch, tmp_path, capsys, caplog, fail_at, failure):
    """Control: the ssh branch already withheld remote output."""
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    steps: list[Any] = []

    def ssh_run(cmd, **kwargs):
        steps.append(kwargs.get("input"))
        failed = len(steps) - 1 == fail_at
        if failed and failure == "raise":
            raise OSError(errno.EIO, remote, remote)
        text: Any = remote.encode() if "input" in kwargs else remote
        return subprocess.CompletedProcess(cmd, 9 if failed else 0, stdout=text, stderr=text)

    exc = _run(monkeypatch, tmp_path, "inject", user, FakeConsole(remote), ssh_run=ssh_run)
    assert len(steps) == fail_at + 1
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)
    _check_nothing_left(capsys, caplog, tmp_path, exc, user, remote)


# ── 4. lease-shell frames: withheld while active, unchanged otherwise ─────────


@pytest.mark.parametrize("private", [True, False])
def test_frame_output_and_payload_sample(capsys, caplog, private):
    """The public case is the control: `exec` still prints output and logs the sample."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    payload = json.dumps({"exit_code": None, "note": body}).encode()
    token = _confidential._ACTIVE.set(private)
    try:
        for code in (_FRAME_STDOUT, _FRAME_STDERR):
            assert LeaseShellTransport._dispatch_frame(bytes([code]) + body.encode()) is None
        assert LeaseShellTransport._dispatch_frame(bytes([_FRAME_RESULT]) + payload) == 0
    finally:
        _confidential._ACTIVE.reset(token)
    out, err = capsys.readouterr()
    if private:
        _assert_absent(body, out, err, caplog.text)
        assert f"{len(payload)} bytes" in caplog.text
    else:
        assert body in out and body in err and body in caplog.text


# ── 5. the completion line keeps its meaning ──────────────────────────────────


@pytest.mark.parametrize("entry", [main, dp.deploy_main], ids=["cli", "deploy_main"])
@pytest.mark.parametrize(("failure", "complete"), [("incomplete", False), ("http-json", True)])
def test_no_completion_line_when_the_create_outcome_is_unknown(
    monkeypatch, tmp_path, capsys, caplog, entry, failure, complete
):
    """A response cut off during the create says nothing about its outcome, so the
    "submitting" receipt must stay pending. An HTTP refusal is the control."""
    caplog.set_level(logging.DEBUG)
    user, remote = _body(), _body()
    console = FakeConsole(remote, fail_at=1, failure=failure)
    exc = _run(monkeypatch, tmp_path, "deploy", user, console, entry=entry)
    assert console.calls[1] == CREATE and console.failed
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)
    receipt = json.loads((tmp_path / "receipt" / "receipt.json").read_text())
    assert receipt["state"] == "submitting"
    out, err = _check_nothing_left(capsys, caplog, tmp_path, exc, user, remote)
    assert "Error: " in err and "withheld" in err
    assert outcome_complete_reported(out, OPERATION) is complete


def test_no_completion_line_for_an_sdl_validation_error(monkeypatch, tmp_path, capsys):
    def refuse(**_kwargs):
        raise SDLValidationError("SDL is not valid YAML: line 1, column 1")

    monkeypatch.setattr(dp, "deploy", refuse)
    exc = _run(monkeypatch, tmp_path, "deploy", "x", FakeConsole("x"))
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)
    assert "Error: SDL is not valid YAML: line 1, column 1" in err
    assert not outcome_complete_reported(out, OPERATION)
