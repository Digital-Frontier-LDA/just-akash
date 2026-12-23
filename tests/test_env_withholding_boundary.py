"""just-akash-5by round 4: one withholding boundary for deploy, update and inject.

With ``--env`` / ``--env-file`` input, whatever exception type a failure raises, no piece
of the value may reach stdout, stderr, a log line, the exception (str, repr, args, the
fields its class builds text from), the full formatted traceback, or the receipt file.
Every check looks for each 8-character run of a fresh random marker, not only for the
whole value. The control cases say so in their docstrings.
"""

from __future__ import annotations

import errno
import json
import logging
import stat
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from just_akash import _confidential
from just_akash import charter as charter_mod
from just_akash import deploy as dp
from just_akash._confidential import CREATE_ALREADY_EXISTS_UNRESOLVED, active, sdl_operation
from just_akash.api import AkashAPIError, AkashConsoleAPI
from just_akash.cli import main
from tests import _charter_harness as harness
from tests.test_env_withholding import (
    DEPLOY_FIXTURE,
    FAKE_PROVIDER,
    RUN_ID,
    _assert_absent,
    _body,
    _deploy_mocked,
    _exc_chain_text,
    _http_error,
    _make_bid,
    _update_mocked,
)
from tests.test_inject_off_url import FakeProvider, _Session
from tests.test_inject_off_url import _transport as _lease_shell
from tests.test_ssh_inject_private import _make_transport as _ssh_transport

# Fields that exception classes build their text from, or keep a payload in.
_CARRIER_FIELDS = (
    "object",
    "rcvd",
    "sent",
    "cmd",
    "output",
    "stderr",
    "body",
    "filename",
    # http.client keeps the remote status line / protocol in these (BadStatusLine,
    # UnknownProtocol); found by the kesk/j8qm read.
    "line",
    "version",
)


def _exc_text(exc: object) -> list[str]:
    """Everything a caller could print from an exception: the full formatted traceback,
    str/repr/args of the whole chain, and the payload-bearing fields of each link."""
    if not isinstance(exc, BaseException):
        return []
    out = ["".join(traceback.format_exception(type(exc), exc, exc.__traceback__))]
    out.extend(_exc_chain_text(exc))
    pending: list[BaseException | None] = [exc]
    seen: set[int] = set()
    while pending:
        link = pending.pop()
        if link is None or id(link) in seen:
            continue
        seen.add(id(link))
        out.extend(repr(getattr(link, name, None)) for name in _CARRIER_FIELDS)
        pending.extend((link.__cause__, link.__context__))
    return out


def _closed(reason: str) -> ConnectionClosedError:
    """A websocket close whose reason is remote text."""
    return ConnectionClosedError(Close(1011, reason), None)


def _private_receipt(tmp_path) -> Path:
    parent = tmp_path / "receipt"
    parent.mkdir()
    parent.chmod(stat.S_IRWXU)
    return parent / "receipt.json"


def _run_inject(
    monkeypatch,
    *args: str,
    transport: Any = None,
    provider: FakeProvider | None = None,
    ssh_run=None,
) -> BaseException | None:
    """Run `just-akash inject` through the real CLI; return what main() raised.

    `transport` replaces the lease-shell transport; `provider` is the websocket peer of a
    real one; `ssh_run` replaces subprocess.run and selects the ssh branch."""
    kind = "ssh" if ssh_run is not None else "lease-shell"
    argv = ["just-akash", "inject", "--dseq", "123", "--transport", kind, *args]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    if ssh_run is not None:
        monkeypatch.setattr(
            "just_akash.cli._require_ssh", lambda client, dseq, key: ("ssh", ["ssh", "host"])
        )
        monkeypatch.setattr("just_akash.cli.subprocess.run", ssh_run)
    if provider is not None:
        transport = _lease_shell()
        transport._config.recv_timeout = 2
        monkeypatch.setattr(transport, "_fetch_jwt", lambda: "jwt")
        monkeypatch.setattr("just_akash.transport.lease_shell.connect", provider.connect)
    monkeypatch.setattr("just_akash.transport.make_transport", lambda *a, **k: transport)
    with (
        patch(
            "just_akash.wallet_pool.select_client_for_dseq",
            side_effect=lambda dseq, *, client_factory: client_factory("test-key"),
        ),
        patch("just_akash.api.AkashConsoleAPI") as mock_api,
    ):
        mock_api.return_value.get_deployment.return_value = DEPLOY_FIXTURE
        try:
            main()
        except BaseException as e:  # noqa: BLE001 - the point is what came out
            return e
    return None


def _fake_transport(error: BaseException) -> MagicMock:
    transport = MagicMock()
    transport.validate.return_value = True
    transport.inject.side_effect = error
    return transport


def _ssh_ok(cmd, **kwargs):
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


# ── 1. the same value through every command ───────────────────────────────────


@pytest.mark.parametrize("command", ["deploy", "update", "inject"])
def test_one_value_through_every_command(monkeypatch, tmp_path, capsys, caplog, command):
    """The remote side echoes the value in an exception whose text ignores `args`; deploy
    also gets it back as a transaction id, which would go into the receipt."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    value = f"plain-{body}"
    pair = f"HF_TOKEN={value}"
    receipt = _private_receipt(tmp_path)
    exc: Any
    if command == "deploy":
        exc, client, _ = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [pair],
            create_response={"dseq": "42", "manifest": "m", "txhash": value},
            bids=[_make_bid(FAKE_PROVIDER, 100)],
            lease_error=_closed(value),
            receipt_path=str(receipt),
            receipt_operation_id="op-test",
        )
        client.create_lease.assert_called()
        assert json.loads(receipt.read_text())["state"] == "create_response_received"
    elif command == "update":
        exc, client = _update_mocked(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            [pair],
            group_names=[f"just-akash-web.{RUN_ID}"],
            update_error=_closed(value),
        )
        client.update_deployment.assert_called()
    else:
        transport = _fake_transport(_closed(value))
        exc = _run_inject(monkeypatch, "--env", pair, transport=transport)
        assert value in transport.inject.call_args.args[1], "the payload itself is unchanged"
        assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)
    out, err = capsys.readouterr()
    assert isinstance(exc, BaseException), f"{command} did not fail: {exc!r}"
    assert "withheld" in err + str(exc)
    receipt_text = receipt.read_text() if receipt.exists() else ""
    _assert_absent(body, out, err, caplog.text, receipt_text, *_exc_text(exc))
    assert not active(), "withholding must be reset after the command"


# ── 2. inject: --env-file that cannot be used ─────────────────────────────────


@pytest.mark.parametrize("case", ["over-long", "unreadable", "directory", "non-utf8"])
def test_inject_unusable_env_file_names_the_option_only(
    monkeypatch, tmp_path, capsys, caplog, case
):
    caplog.set_level(logging.DEBUG)
    body = _body()
    path = tmp_path / f"secrets-{body}"
    argument = str(path)
    if case == "over-long":
        argument = "HF_TOKEN=" + body * 20  # one path component over 255 bytes
    elif case == "directory":
        path.mkdir()
    elif case == "non-utf8":
        path.write_bytes(b"HF_TOKEN=" + body.encode() + b"\xff\n")
    else:
        path.write_text(f"HF_TOKEN={body}\n")
        original = Path.read_text

        def refuse(self, *args, **kwargs):  # chmod 0 does not stop a privileged user
            if self == path:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", refuse)
    transport = MagicMock()
    exc = _run_inject(monkeypatch, "--env-file", argument, transport=transport)
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, repr(exc)[:80]
    assert "--env-file" in out + err
    transport.inject.assert_not_called()
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert not active()


# ── 3. inject: values and failures past the parsing ───────────────────────────


@pytest.mark.parametrize("branch", ["lease-shell", "ssh"])
def test_inject_non_utf8_env_value(monkeypatch, capsys, caplog, branch):
    """A non-UTF-8 byte in argv arrives as a surrogate and cannot be encoded."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    pair = f"HF_TOKEN={body}\udcff"
    if branch == "ssh":
        exc = _run_inject(monkeypatch, "--env", pair, ssh_run=_ssh_ok)
    else:
        exc = _run_inject(monkeypatch, "--env", pair, provider=FakeProvider())
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, type(exc)
    assert "withheld" in err
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert not active()


class _ClosingSession(_Session):
    """Closes with a remote reason when the first payload frame is sent."""

    def __init__(self, provider: FakeProvider, reason: str):
        super().__init__(provider)
        self.reason = reason

    def send(self, raw: str) -> None:
        if "data" in json.loads(raw):
            self.p.stdin_frames += 1
            raise _closed(self.reason)
        super().send(raw)


class _ClosingProvider(FakeProvider):
    def __init__(self, reason: str):
        super().__init__()
        self.reason = reason

    def connect(self, *a, **k):
        return _ClosingSession(self, self.reason)


def test_inject_connection_closed_while_sending(monkeypatch, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    body = _body()
    provider = _ClosingProvider(f"rejected {body}")
    exc = _run_inject(monkeypatch, "--env", f"HF_TOKEN={body}", provider=provider)
    out, err = capsys.readouterr()
    assert provider.stdin_frames == 1, "the payload send must be reached, once"
    assert isinstance(exc, SystemExit) and exc.code == 1, type(exc)
    assert "withheld" in err
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert not active()


@pytest.mark.parametrize("kind", ["runtime", "value", "os", "unicode", "process"])
def test_inject_transport_error_of_any_type(monkeypatch, capsys, caplog, kind):
    """`runtime` is the control: that type was already handled."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    errors: dict[str, Exception] = {
        "runtime": RuntimeError(f"remote said {body}"),
        "value": ValueError(f"remote said {body}"),
        "os": OSError(errno.EIO, f"remote said {body}", body),
        "unicode": UnicodeEncodeError("utf-8", body, 0, 1, "bad"),
        "process": subprocess.CalledProcessError(1, ["ssh", body], stderr=body),
    }
    exc = _run_inject(
        monkeypatch, "--env", f"HF_TOKEN={body}", transport=_fake_transport(errors[kind])
    )
    out, err = capsys.readouterr()
    assert isinstance(exc, SystemExit) and exc.code == 1, type(exc)
    assert "withheld" in err
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert not active()


@pytest.mark.parametrize("error", [KeyboardInterrupt(), SystemExit(3)])
def test_inject_interrupts_pass_through_with_the_switch_reset(monkeypatch, error):
    """Control: these are not errors, so they are neither caught nor rewritten."""
    exc = _run_inject(monkeypatch, "--env", "HF_TOKEN=x", transport=_fake_transport(error))
    assert exc is error
    assert not active()


def test_inject_ssh_write_failure_withholds_remote_output(monkeypatch, capsys, caplog):
    """Control for the write branch: mkdir succeeds, so the command that carries the value
    is the one that fails."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    payloads: list[bytes] = []

    def run(cmd, **kwargs):
        if "input" not in kwargs:
            return _ssh_ok(cmd)
        payloads.append(kwargs["input"])
        return subprocess.CompletedProcess(cmd, 7, stdout=b"", stderr=f"sh: {body}".encode())

    exc = _run_inject(monkeypatch, "--env", f"HF_TOKEN={body}", ssh_run=run)
    out, err = capsys.readouterr()
    assert payloads == [f"HF_TOKEN={body}\n".encode()], "the write must be reached"
    assert isinstance(exc, SystemExit) and exc.code == 1, type(exc)
    assert "Error writing secrets" in err and "exit 7" in err, err
    _assert_absent(body, out, err, caplog.text, *_exc_text(exc))
    assert not active()


# ── 4. SSHTransport.inject called directly ────────────────────────────────────


@pytest.mark.parametrize("case", ["mkdir", "encode", "write"])
def test_ssh_transport_inject_withholds_without_the_cli(case):
    body = _body()

    def run(cmd, **kwargs):
        if "input" in kwargs:
            return subprocess.CompletedProcess(cmd, 7, stdout=b"", stderr=body.encode())
        if case == "mkdir":
            raise subprocess.CalledProcessError(255, cmd, stderr=body)
        return _ssh_ok(cmd)

    content = f"HF_TOKEN={body}" + ("\udcff" if case == "encode" else "\n")
    with (
        patch("just_akash.transport.ssh._build_ssh_cmd", return_value=["ssh"]),
        patch("just_akash.transport.ssh.subprocess.run", side_effect=run),
        pytest.raises(Exception) as caught,  # noqa: B017 - the type is not the point
    ):
        _ssh_transport().inject("/run/secrets/app.env", content)
    assert "withheld" in str(caught.value)
    if case == "write":
        assert "exit 7" in str(caught.value)
    _assert_absent(body, *_exc_text(caught.value))
    assert not active()


# ── 5. the boundary cleans every exception class ──────────────────────────────


@pytest.mark.parametrize("kind", ["decode", "encode", "closed", "process", "yaml", "key", "os"])
def test_boundary_leaves_nothing_on_the_exception(kind):
    """`yaml`, `key` and `os` are controls. The built-in base class is kept."""
    body = _body()
    mark = yaml.Mark("sdl", 0, 0, 0, body, 0)
    errors: dict[str, tuple[Exception, type[Exception]]] = {
        "decode": (UnicodeDecodeError("utf-8", body.encode(), 0, 1, "bad"), UnicodeError),
        "encode": (UnicodeEncodeError("utf-8", body, 0, 1, "bad"), UnicodeError),
        "closed": (_closed(body), Exception),
        "process": (subprocess.CalledProcessError(1, [body], body, body), Exception),
        "yaml": (yaml.MarkedYAMLError(body, mark, body, mark), yaml.YAMLError),
        "key": (KeyError(body), KeyError),
        "os": (OSError(errno.EIO, body, body), OSError),
    }
    error, base = errors[kind]

    @sdl_operation
    def fail(env_vars):
        assert active()
        raise error from ValueError(body)

    with pytest.raises(base) as caught:
        fail(env_vars=[f"HF_TOKEN={body}"])
    assert caught.value.__cause__ is None and caught.value.__context__ is None
    assert "withheld" in str(caught.value)
    _assert_absent(body, *_exc_text(caught.value))
    assert not active()


# ── 6. Console text never matches our own fixed messages ──────────────────────


@pytest.mark.parametrize(
    "shape",
    [
        "receipt path already exists; refusing to overwrite: {}",
        "receipt parent does not exist: {}",
        "receipt SDL must contain exactly one mapping at {}",
    ],
)
def test_console_text_shaped_like_a_local_message_is_withheld(monkeypatch, capsys, caplog, shape):
    caplog.set_level(logging.DEBUG)
    body = _body()
    client = AkashConsoleAPI("test-key")

    def open_request(request, **_kwargs):
        raise _http_error(request.full_url, 400, json.dumps({"message": shape.format(body)}))

    monkeypatch.setattr(client, "_open_request", open_request)
    token = _confidential._ACTIVE.set(True)
    try:
        with pytest.raises(AkashAPIError) as caught:
            client._request("GET", "/v1/deployments")
    finally:
        _confidential._ACTIVE.reset(token)
    assert str(caught.value).startswith("API Error (400): ")
    out, err = capsys.readouterr()
    _assert_absent(body, out, err, caplog.text, *_exc_text(caught.value))


_REMOTE_DIGITS = "12345678" * 3
_REMOTE_API_PREFIX = f"API Error ({_REMOTE_DIGITS}): "
_PRIVATE_SDL = "credentials: {host: docker.io}\n"
_DIRECT_CALLS = [
    ("create_deployment", (_PRIVATE_SDL,)),
    ("update_deployment", ("42", _PRIVATE_SDL)),
    ("create_lease", ("42", FAKE_PROVIDER, _PRIVATE_SDL)),
]


def _direct_call_error(monkeypatch, method: str, args: tuple, message: str) -> AkashAPIError:
    """The error a direct client call raises when the Console answers 400 with `message`."""
    client = AkashConsoleAPI("test-key")

    def open_request(request, **_kwargs):
        raise _http_error(request.full_url, 400, json.dumps({"message": message}))

    monkeypatch.setattr(client, "_open_request", open_request)
    with pytest.raises(AkashAPIError) as caught:
        getattr(client, method)(*args)
    return caught.value


@pytest.mark.parametrize("method, args", _DIRECT_CALLS)
def test_only_the_real_http_status_is_shown(monkeypatch, capsys, caplog, method, args):
    """A status written in the Console's own message is not the response's status."""
    caplog.set_level(logging.DEBUG)
    error = _direct_call_error(monkeypatch, method, args, f"{_REMOTE_API_PREFIX}rejected")
    out, err = capsys.readouterr()
    for text in (str(error), repr(error), out, err, caplog.text, *_exc_text(error)):
        assert _REMOTE_DIGITS not in text
    assert error.status == 400
    assert str(error).startswith("API Error (400): ")
    # Our own wrapping of that error still shows the real status.
    assert _confidential.withheld_error(error).startswith("API Error (400): ")


@pytest.mark.parametrize("marker", _confidential._RETRY_MARKERS)
@pytest.mark.parametrize("method, args", _DIRECT_CALLS)
def test_retry_phrases_survive_a_console_status_prefix(monkeypatch, method, args, marker):
    """The phrase is a control; the absent digits are the change."""
    error = _direct_call_error(monkeypatch, method, args, f"{_REMOTE_API_PREFIX}{marker}")
    assert marker in str(error).lower()
    assert marker in _confidential.withheld_error(error).lower()
    assert _REMOTE_DIGITS not in str(error)


def test_lease_retry_runs_after_a_console_status_prefix(monkeypatch, tmp_path, capsys):
    """Control for the decision: the error a real create_lease raises is retried."""
    method, args = _DIRECT_CALLS[2]
    message = f"{_REMOTE_API_PREFIX}JWT has invalid claims"
    error = _direct_call_error(monkeypatch, method, args, message)
    result, client, _ = _deploy_mocked(
        monkeypatch,
        tmp_path,
        "cpu-web",
        ["MODE=open"],
        bids=[_make_bid(FAKE_PROVIDER, 100)],
        lease_error=[error, {"data": {"lease": "created"}}],
    )
    out, err = capsys.readouterr()
    assert client.create_lease.call_count == 2, repr(result)
    client.create_deployment.assert_called_once()
    assert _REMOTE_DIGITS not in out + err


@pytest.mark.parametrize(
    "status, kept",
    [
        ("400", True),
        (_REMOTE_DIGITS, False),
        ("\u0664\u0660\u0660", False),  # three digits, not ASCII
    ],
    ids=["real", "long", "non-ascii"],
)
def test_only_a_three_digit_ascii_status_prefix_is_kept(status, kept):
    """`real` is a control."""
    prefix = f"API Error ({status}): "
    fixed = "credential-bearing operation failed (details withheld)"
    shown = _confidential.withheld_error(f"{prefix}rejected")
    assert shown == (prefix + fixed if kept else fixed)


# ── the names just_akash.api has always exported ─────────────────────────────


def test_api_module_keeps_both_withholding_names():
    from just_akash.api import sanitize_exception, withheld_error

    body = _body()
    assert withheld_error(CREATE_ALREADY_EXISTS_UNRESOLVED) == CREATE_ALREADY_EXISTS_UNRESOLVED
    assert "already exists" in withheld_error(RuntimeError(f"already exists {body}"))
    for message in (body, f"receipt path already exists; refusing to overwrite: {body}"):
        _assert_absent(body, withheld_error(RuntimeError(message)))
    # A caller that ignores the return value still gets its own exception cleaned.
    for error in (
        RuntimeError(body),
        UnicodeEncodeError("utf-8", body, 0, 1, "bad"),
        subprocess.CalledProcessError(1, [body], body, body),
    ):
        error.__cause__ = ValueError(body)
        _assert_absent(body, *_exc_text(sanitize_exception(error)), repr(error.args))
        assert error.__cause__ is None and error.__context__ is None


# ── 7. receipt: only a 64-hex transaction id is stored, on every run ──────────


@pytest.mark.parametrize("with_env", [True, False])
@pytest.mark.parametrize(
    ("shape", "stored"),
    [
        ("marker", False),
        ("64-non-hex", False),
        ("65-hex", False),
        ("64-hex-newline", False),
        ("64-hex", True),
        ("64-hex-upper", True),
    ],
)
def test_receipt_stores_only_a_64_hex_transaction_id(
    monkeypatch, tmp_path, with_env, shape, stored
):
    """The stored shapes are controls."""
    body = _body()
    value = {
        "marker": f"plain-{body}",
        "64-non-hex": body + "z" * 40,
        "65-hex": body + "a" * 41,
        "64-hex-newline": body + "a" * 40 + "\n",
        "64-hex": body + "a" * 40,
        "64-hex-upper": (body + "a" * 40).upper(),
    }[shape]
    receipt = _private_receipt(tmp_path)
    _deploy_mocked(
        monkeypatch,
        tmp_path,
        "cpu-web",
        ["HF_TOKEN=x"] if with_env else [],
        create_response={"dseq": "42", "manifest": "m", "txhash": value},
        receipt_path=str(receipt),
        receipt_operation_id="op-test",
    )
    record = json.loads(receipt.read_text())
    assert record["state"] == "create_response_received"
    assert record["create_transaction_identifiers"] == ({"txhash": value} if stored else {})
    if not stored:
        _assert_absent(body, receipt.read_text())


# ── 8. bid fields in deploy's log lines ───────────────────────────────────────


def test_redeploy_line_withholds_a_malformed_provider(monkeypatch, tmp_path, capsys, caplog):
    """Also the "no lease for deployment" decision: the re-deploy must still run."""
    caplog.set_level(logging.DEBUG)
    body = _body()
    value = f"plain-{body}"
    result, client, _ = _deploy_mocked(
        monkeypatch,
        tmp_path,
        "cpu-web",
        [f"HF_TOKEN={value}"],
        bids=[_make_bid(value, 100)],
        lease_error=[
            AkashAPIError(f"API Error (404): no lease for deployment {value}", status=404),
            {"data": {"lease": "created"}},
        ],
    )
    out, err = capsys.readouterr()
    assert client.create_lease.call_count == 2, repr(result)
    assert "Preferring a provider other than" in out, out
    _assert_absent(body, out, err, caplog.text, *_exc_text(result))
    assert not active()


def test_charter_refusal_withholds_a_malformed_denom(monkeypatch, tmp_path, capsys, caplog):
    caplog.set_level(logging.DEBUG)
    body = _body()
    value = f"plain-{body}"
    h = harness.start(monkeypatch, tmp_path)
    try:
        h.set_bid_price(1000, denom=value)
        with pytest.raises(RuntimeError) as caught:
            dp.deploy(
                sdl_path=h.write_sdl("fleet-serve-qwen"),
                env_vars=[f"HF_TOKEN={value}"],
                bid_wait=1,
                bid_wait_retry=1,
                charter=charter_mod.load_charter(h.write_charter()),
            )
    finally:
        harness.stop(h)
    out, err = capsys.readouterr()
    assert "Bid priced in" in out, out
    _assert_absent(body, out, err, caplog.text, *_exc_text(caught.value))
    assert not active()


# ── 9. controls: decisions made from error text still run with --env ──────────


def test_jwt_claims_retry_runs_with_env(monkeypatch, tmp_path, capsys):
    """Control."""
    body = _body()
    result, client, _ = _deploy_mocked(
        monkeypatch,
        tmp_path,
        "cpu-web",
        [f"HF_TOKEN={body}"],
        bids=[_make_bid(FAKE_PROVIDER, 100)],
        lease_error=[
            AkashAPIError(f"API Error (400): JWT has invalid claims {body}", status=400),
            {"data": {"lease": "created"}},
        ],
    )
    out, err = capsys.readouterr()
    assert client.create_lease.call_count == 2, repr(result)
    client.create_deployment.assert_called_once()
    _assert_absent(body, out, err, *_exc_text(result))


def test_already_exists_stays_unresolved_with_env(monkeypatch, tmp_path, capsys):
    """Control."""
    body = _body()
    exc, client, _ = _deploy_mocked(
        monkeypatch,
        tmp_path,
        "cpu-web",
        [f"HF_TOKEN={body}"],
        create_error=AkashAPIError(f"API Error (409): already exists {body}", status=409),
    )
    out, err = capsys.readouterr()
    assert str(exc) == CREATE_ALREADY_EXISTS_UNRESOLVED
    client.create_deployment.assert_called_once()
    _assert_absent(body, out, err, *_exc_text(exc))
