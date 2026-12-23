"""just-akash-5by round 3: with --env / --env-file input, withhold — don't match
(GA ruling D-20261222-301).

An explicit switch turns error-withholding on whenever ``--env`` or ``--env-file``
supplies at least one value, without looking at the content, in every entry that
takes ``--env`` (``deploy``, ``update``, ``inject``). While it is on:

- error and log text that could carry the input is withheld; the HTTP status,
  just-akash's own diagnostic codes and the DSEQ are still shown;
- an SDL YAML error is fixed text plus line and column, raised from None so a
  chained parser error cannot print the offending source line;
- ``inject`` errors name the position or the option only, and a remote failure
  prints the exit code and a fixed phrase, never the remote text;
- a Console "message" of any JSON type (null, number, list, object, string) is
  converted to text before use, so the create-failure and orphan handling
  always runs (no TypeError);
- the retry decisions that match Console phrases ("already exists",
  "no longer open", "no lease for deployment", "jwt has invalid claims", the
  402 credit phrases) keep working, because those phrases survive withholding;
- the switch is reset when the command ends, so a library caller's next public
  command stays public.

These tests drive a fresh random marker through ``deploy()``, ``update()`` and
the inject CLI and assert the marker appears in NO output: stdout, stderr,
captured logs, the full exception chain (str/repr/args of the exception and of
every ``__cause__``/``__context__``), or the receipt file.

RED at 0bb01a64 (the value-matching redactor):

- 2 KB single-line value / PEM-like multi-line value through ``update``: the
  redactor matches a complete value or a complete line, and PyYAML's truncated
  snippet passes through it;
- Console message null / number: the redactor raises TypeError before the
  create-failure handling runs; list / object / escaped: never stringified,
  never withheld;
- the no-DSEQ create response is logged and raised verbatim;
- the stale-bid retry does not run with ``--env MODE=open`` (the redactor
  rewrites "no longer open" to "no longer <redacted>");
- DEBUG logging prints a Console echo inside the create response verbatim;
- the in-run state assertions: withholding was never turned on for an ordinary
  name such as ``HF_TOKEN``.

Green on both trees (controls): runs without ``--env`` keep their messages
exactly; the receipt identity parse raises its fixed message and the receipt
file holds names and digests only; the connection-error path never carries the
value at all; the retry phrases survive the withheld boundary.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import re
import secrets
import stat
import subprocess
import sys
import urllib.error
from email.message import Message
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import pytest

from just_akash import deploy as dp
from just_akash._confidential import active
from just_akash.api import AkashAPIError, AkashConsoleAPI
from just_akash.cli import main
from just_akash.sdl_validate import SDLValidationError

OWNER = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"
RUN_ID = "abc123def456"
CHARTER_ID = "ch-" + "a" * 10
FAKE_PROVIDER = "akash1" + "0" * 38
FAKE_PROVIDER_2 = "akash1" + "1" * 38

DEPLOY_FIXTURE = {
    "leases": [
        {
            "provider": {"hostUri": "https://provider.example.com:8443"},
            "status": {"services": {"web": {"ready_replicas": 1, "total": 1}}},
        }
    ]
}


def _sdl(placement_key: str) -> str:
    """One valid SDL per placement key. The key appears twice (placement + deployment
    reference) so the run/charter stamps rewrite both, as on a real fleet SDL."""
    return f"""version: '2.0'
services:
  web:
    image: nginx:1.25
    expose:
      - port: 80
        to:
          - global: true
profiles:
  compute:
    web:
      resources:
        cpu:
          units: 0.5
        memory:
          size: 512Mi
        storage:
          size: 1Gi
  placement:
    {placement_key}:
      pricing:
        web:
          denom: uact
          amount: 1000
deployment:
  web:
    {placement_key}:
      profile: web
      count: 1
"""


def _write_sdl(tmp_path, placement_key: str, name: str = "sdl.yaml") -> str:
    path = tmp_path / name
    path.write_text(_sdl(placement_key))
    return str(path)


def _body() -> str:
    """A fresh random marker (24 hex chars). The part every assertion keeps out."""
    return secrets.token_hex(12)


def _assert_absent(body: str, *chunks: object) -> None:
    """The marker must appear in no output, in full or as any 8-char run of it."""
    text = "".join(c for c in chunks if isinstance(c, str))
    if body:
        assert body not in text, f"marker echoed in output: {text!r}"
    for i in range(len(body) - 8 + 1):
        assert body[i : i + 8] not in text, f"8-char run of marker echoed: {text!r}"


def _exc_chain_text(exc: BaseException) -> list[str]:
    """str/repr/args of the exception and of every __cause__/__context__ in the chain."""
    out: list[str] = []
    seen: set[int] = set()

    def walk(e: BaseException | None) -> None:
        if e is None or id(e) in seen:
            return
        seen.add(id(e))
        out.extend([str(e), repr(e), *(a for a in e.args if isinstance(a, str))])
        walk(e.__cause__)
        walk(e.__context__)

    walk(exc)
    return out


def _time_mock():
    counter = [0.0]

    def advance() -> float:
        counter[0] += 1
        return counter[0]

    return advance


def _make_bid(provider: str, amount: int) -> dict:
    return {
        "id": {"provider": provider},
        "price": {"amount": amount, "denom": "uakt"},
        "state": "open",
    }


def _wallet_stub(client: object) -> SimpleNamespace:
    return SimpleNamespace(
        client=client,
        configured_keys=1,
        policy_version="test",
        account=OWNER,
        available_uact=10_000_000,
        distinct_accounts=1,
    )


# ── deploy()/update() harness: Console API mocked at the module boundary ─────


def _deploy_mocked(
    monkeypatch,
    tmp_path,
    placement_key: str,
    pairs: list[str],
    *,
    create_response: dict | None = None,
    create_error: BaseException | None = None,
    create_spy=None,
    bids: list | None = None,
    lease_error: BaseException | list | None = None,
    lease_response: dict | None = None,
    receipt_path: str | None = None,
    receipt_operation_id: str | None = None,
) -> tuple[Any, Mock, Mock]:
    """Drive deploy() with the Console client mocked. Returns (exception_or_None, client,
    orphan_report_mock). The create is answered with a DSEQ by default, so a deploy that
    survives its local failure paths dies at the auction with a fixed error."""
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    monkeypatch.delenv("AKASH_PROVIDERS_BACKUP", raising=False)
    monkeypatch.setattr(dp, "_check_wallet_credit", lambda *a, **k: None)
    orphan = Mock()
    monkeypatch.setattr(dp, "_report_suspected_orphans", orphan)
    monkeypatch.setattr(dp, "time", SimpleNamespace(time=_time_mock(), sleep=lambda *a: None))

    client = Mock()
    client.account_address.return_value = OWNER
    client.get_bids.return_value = bids or []
    if create_error is not None:
        client.create_deployment.side_effect = create_error
    elif create_spy is not None:
        client.create_deployment.side_effect = create_spy
    else:
        client.create_deployment.return_value = create_response or {"dseq": "42", "manifest": "m"}
    if lease_error is not None:
        client.create_lease.side_effect = lease_error
    else:
        client.create_lease.return_value = lease_response or {"data": {"lease": "created"}}

    monkeypatch.setattr(dp, "AkashConsoleAPI", Mock(return_value=client))
    monkeypatch.setattr(
        "just_akash.wallet_pool.select_client_for_create",
        lambda *a, **k: _wallet_stub(client),
    )

    kwargs: dict = dict(env_vars=pairs, bid_wait=2, bid_wait_retry=2)
    if receipt_path is not None:
        kwargs["receipt_path"] = receipt_path
        kwargs["receipt_operation_id"] = receipt_operation_id
    try:
        result = dp.deploy(sdl_path=_write_sdl(tmp_path, placement_key), **kwargs)
        return result, client, orphan
    except BaseException as e:  # noqa: BLE001 — the point is what came out, and with what text
        return e, client, orphan


def _update_mocked(
    monkeypatch,
    tmp_path,
    placement_key: str,
    pairs: list[str],
    *,
    group_names: list[str] | None = None,
    deployment_doc: dict | None = None,
    update_error: BaseException | None = None,
    update_spy=None,
) -> tuple[Any, Mock]:
    """Drive update() with the Console client mocked. The just-akash-* run re-stamp reads
    its group names from the patched chain call, so a post-injection SDL is re-validated."""
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.setattr(
        "just_akash.deploy.chain.deployment_group_names",
        lambda *a, **k: list(group_names or []),
    )
    client = Mock()
    client.account_address.return_value = OWNER
    if deployment_doc is not None:
        client.get_deployment.return_value = deployment_doc
    if update_error is not None:
        client.update_deployment.side_effect = update_error
    elif update_spy is not None:
        client.update_deployment.side_effect = update_spy
    else:
        client.update_deployment.return_value = {"result": "updated"}
    monkeypatch.setattr(dp, "AkashConsoleAPI", Mock(return_value=client))
    try:
        result = dp.update(
            dseq="42",
            sdl_path=_write_sdl(tmp_path, placement_key),
            env_vars=pairs,
            api_key="test-key",  # pragma: allowlist secret
        )
        return result, client
    except BaseException as e:  # noqa: BLE001
        return e, client


# ── real-HTTP deploy: the Console error path runs for real, the network is stubbed ──


def _real_http_deploy(
    monkeypatch, tmp_path, placement_key: str, pairs: list[str], open_request
) -> tuple[Any, AkashConsoleAPI, Mock]:
    """Drive deploy() with a REAL AkashConsoleAPI whose _open_request is stubbed, so the
    HTTP error handling (message parsing, withholding) runs exactly as in production."""
    client = AkashConsoleAPI("test-key")
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    monkeypatch.delenv("AKASH_PROVIDERS_BACKUP", raising=False)
    monkeypatch.setattr(dp, "_check_wallet_credit", lambda *a, **k: None)
    orphan = Mock()
    monkeypatch.setattr(dp, "_report_suspected_orphans", orphan)
    monkeypatch.setattr(dp, "time", SimpleNamespace(time=_time_mock(), sleep=lambda *a: None))
    monkeypatch.setattr(
        "just_akash.wallet_pool.select_client_for_create",
        lambda *a, **k: _wallet_stub(client),
    )
    monkeypatch.setattr(client, "_open_request", open_request)
    try:
        result = dp.deploy(
            sdl_path=_write_sdl(tmp_path, placement_key),
            env_vars=pairs,
            bid_wait=2,
            bid_wait_retry=2,
        )
        return result, client, orphan
    except BaseException as e:  # noqa: BLE001
        return e, client, orphan


def _http_200(payload) -> Mock:
    resp = Mock()
    resp.__enter__ = Mock(return_value=resp)
    resp.__exit__ = Mock(return_value=False)
    resp.status = 200
    resp.read.return_value = json.dumps(payload).encode()
    return resp


def _http_error(url: str, status: int, body: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "Error", Message(), io.BytesIO(body.encode()))


# ── inject CLI harness ────────────────────────────────────────────────────────


def _run_inject_cli(monkeypatch, argv, *, fake_transport=None, ssh_result=None) -> Any:
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    with (
        patch(
            "just_akash.wallet_pool.select_client_for_dseq",
            side_effect=lambda dseq, *, client_factory: client_factory("test-key"),
        ),
        patch("just_akash.api.AkashConsoleAPI") as mock_api,
        patch(
            "just_akash.transport.make_transport",
            return_value=fake_transport,
        )
        if fake_transport is not None
        else contextlib.nullcontext(),
    ):
        mock_api.return_value.get_deployment.return_value = DEPLOY_FIXTURE
        if ssh_result is not None:
            monkeypatch.setattr(
                "just_akash.cli._require_ssh", lambda client, dseq, key: ("ssh", ["ssh", "host"])
            )
            monkeypatch.setattr("just_akash.cli.subprocess.run", lambda *a, **k: ssh_result)
        try:
            main()
        except SystemExit as e:
            return e.code
    return None


def _inject_argv(transport: str, pair: str, extra: list[str] | None = None) -> list[str]:
    argv = ["just-akash", "inject", "--dseq", "123", "--transport", transport, "--env", pair]
    return argv + (extra or [])


# ── 1. value shapes through update: the re-stamp validator sees the post-injection SDL ──


class TestUpdateYamlValueShapes:
    def test_2kb_single_line_value_not_echoed(self, monkeypatch, tmp_path, capsys, caplog):
        """A 2 KB single-line value: PyYAML quotes a truncated piece of the line, which a
        whole-value/whole-line match cannot catch. Fixed text plus line and column only."""
        caplog.set_level(logging.DEBUG)
        body = _body()
        value = "x" * 1000 + body + "\t" + "y" * 1000  # one line, ~2 KB, tab breaks the YAML
        exc, client = _update_mocked(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            [f"HF_TOKEN={value}"],
            group_names=[f"just-akash-web.{RUN_ID}"],
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, SDLValidationError), f"expected SDLValidationError, got {exc!r}"
        assert re.search(r"not valid YAML: line \d+, column \d+", str(exc)), str(exc)
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active(), "withholding must be reset after the command"

    def test_pem_like_multiline_value_not_echoed(self, monkeypatch, tmp_path, capsys, caplog):
        """A PEM-like value: every 64-char key line is a value in its own right, and the
        parser quotes a truncated piece of it."""
        caplog.set_level(logging.DEBUG)
        body = _body()
        value = "\n".join(
            [
                "-----BEGIN PRIVATE KEY-----",  # pragma: allowlist secret
                body + "ab" * 20,  # 64 chars, the marker at the start of the line
                "cd" * 32,
                "-----END PRIVATE KEY-----",
            ]
        )
        exc, client = _update_mocked(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            [f"HF_TOKEN={value}"],
            group_names=[f"just-akash-web.{RUN_ID}"],
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, SDLValidationError), f"expected SDLValidationError, got {exc!r}"
        assert re.search(r"not valid YAML: line \d+, column \d+", str(exc)), str(exc)
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active(), "withholding must be reset after the command"


# ── 2. Console "message" of any JSON type: stringified before use, handling always runs ──


@pytest.mark.parametrize(
    "payload",
    [
        "null",  # {"message": null, "detail": "<marker>"}
        "number",  # {"message": 400, "detail": "<marker>"}
        "list",  # {"message": ["rejected", "<marker>"]}
        "object",  # {"message": {"detail": "<marker>"}}
        "escaped",  # a raw JSON string whose value carries escaped quotes
    ],
)
class TestConsoleMessageShapes:
    def test_create_failure_handling_runs_and_marker_is_withheld(
        self, monkeypatch, tmp_path, capsys, caplog, payload
    ):
        caplog.set_level(logging.DEBUG)
        body = _body()
        if payload == "null":
            error_body = json.dumps({"message": None, "detail": f"echo-{body}"})
        elif payload == "number":
            error_body = json.dumps({"message": 400, "detail": f"echo-{body}"})
        elif payload == "list":
            error_body = json.dumps({"message": ["rejected", body]})
        elif payload == "object":
            error_body = json.dumps({"message": {"detail": body}})
        else:  # escaped: a JSON STRING body (not an object), quotes escaped in the text
            error_body = json.dumps(f'rejected: "{body}"')

        def open_request(request, **_kwargs):
            raise _http_error(request.full_url, 400, error_body)

        exc, client, orphan = _real_http_deploy(
            monkeypatch, tmp_path, "cpu-web", [f"HF_TOKEN=plain-{body}"], open_request
        )
        out, err = capsys.readouterr()
        assert not isinstance(exc, TypeError), f"create-failure handling did not run: {exc!r}"
        assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
        assert "Failed to create deployment" in str(exc), str(exc)
        assert "(400)" in str(exc), f"the HTTP status must stay visible: {exc!r}"
        orphan.assert_called()
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active(), "withholding must be reset after the command"


# ── 3. no-DSEQ create response ────────────────────────────────────────────────


class TestNoDseq:
    def test_deploy_no_dseq_response_withheld(self, monkeypatch, tmp_path, capsys, caplog):
        caplog.set_level(logging.DEBUG)
        monkeypatch.setenv("AKASH_DIAGNOSTICS", "json")  # our diagnostic codes stay visible
        body = _body()
        value = f"plain-{body}"
        # The Console can echo the submitted SDL (and its --env values) in the response.
        exc, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [f"HF_TOKEN={value}"],
            create_response={"echo": value},  # no dseq
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
        assert "NO_DSEQ_RETURNED" in err, "our own diagnostic code must stay visible"
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active(), "withholding must be reset after the command"


# ── 4. HTTP 400 whose message carries a truncated echo of the value ───────────


class TestHttp400Echo:
    def test_deploy_http_400_truncated_echo_withheld(self, monkeypatch, tmp_path, capsys, caplog):
        caplog.set_level(logging.DEBUG)
        body = _body()
        value = body + "A" * 40
        echoed = f"rejected {value[:40]}..."  # the Console truncates its echo
        exc, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [f"HF_TOKEN={value}"],
            create_error=AkashAPIError(f"API Error (400): {echoed}", status=400),
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
        assert "Failed to create deployment" in str(exc), str(exc)
        assert "(400)" in str(exc), f"the HTTP status must stay visible: {exc!r}"
        orphan.assert_called()
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active(), "withholding must be reset after the command"

    def test_update_http_400_truncated_echo_withheld(self, monkeypatch, tmp_path, capsys, caplog):
        caplog.set_level(logging.DEBUG)
        body = _body()
        value = body + "A" * 40
        echoed = f"rejected {value[:40]}..."
        exc, client = _update_mocked(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            [f"HF_TOKEN={value}"],
            group_names=[f"just-akash-web.{RUN_ID}"],
            update_error=AkashAPIError(f"API Error (400): {echoed}", status=400),
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
        assert "Failed to update deployment 42" in str(exc), str(exc)
        assert "(400)" in str(exc), f"the HTTP status must stay visible: {exc!r}"
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active(), "withholding must be reset after the command"


# ── 5. the stale-bid retry decision still runs with --env MODE=open ───────────


class TestStaleBidRetryWithEnv:
    def test_retry_runs_and_succeeds(self, monkeypatch, tmp_path, capsys, caplog):
        """--env MODE=open used to turn "no longer open" into "no longer <redacted>" and
        kill the retry. With withholding the phrase (a retry marker) survives."""
        caplog.set_level(logging.DEBUG)
        bids = [_make_bid(FAKE_PROVIDER, 100), _make_bid(FAKE_PROVIDER_2, 200)]
        lease_providers: list[str] = []

        def open_request(request, **_kwargs):
            url = request.full_url
            if url.endswith("/v1/leases"):
                lease_providers.append(json.loads(request.data)["leases"][0]["provider"])
                if len(lease_providers) == 1:
                    raise _http_error(
                        url, 400, json.dumps({"message": "The selected bid is no longer open"})
                    )
                return _http_200({"data": {"lease": "created"}})
            if "/v1/bids" in url:
                return _http_200({"data": bids})
            if "/v1/account" in url:
                return _http_200({"address": OWNER})
            if url.endswith("/v1/deployments"):
                return _http_200({"dseq": "42", "manifest": "m"})
            return _http_200({})

        result, client, orphan = _real_http_deploy(
            monkeypatch, tmp_path, "cpu-web", ["MODE=open"], open_request
        )
        out, err = capsys.readouterr()
        assert result is not None and result.get("dseq") == "42", (
            f"the stale-bid retry must run and the deploy must succeed; got {result!r} "
            f"(err={err!r})"
        )
        assert len(lease_providers) == 2, f"expected a stale-bid retry, leases={lease_providers}"
        assert set(lease_providers) == {FAKE_PROVIDER, FAKE_PROVIDER_2}, lease_providers
        assert not active(), "withholding must be reset after the command"


# ── 6. DEBUG logging: a Console echo inside the create response ───────────────


class TestDebugLogging:
    def test_withholds_response_echo_and_stays_on_during_the_run(
        self, monkeypatch, tmp_path, caplog, capsys
    ):
        caplog.set_level(logging.DEBUG)
        body = _body()
        value = f"plain-{body}"
        seen: dict = {}

        def create_spy(*_args, **_kwargs):
            seen["active_during_create"] = active()
            return {"dseq": "42", "manifest": "m", "echo": value}

        result, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [f"HF_TOKEN={value}"],
            create_spy=create_spy,
            bids=[_make_bid(FAKE_PROVIDER, 100)],
        )
        out, err = capsys.readouterr()
        assert result is not None and result.get("dseq") == "42", (result, err)
        assert seen["active_during_create"] is True, (
            "withholding must be on while the command holds the value"
        )
        assert "DSEQ=42" in out, "the DSEQ must stay visible"
        _assert_absent(body, out, err, caplog.text)
        assert not active(), "withholding must be reset after the command"


# ── 7. connection errors: the classification stays, the value was never in the URL ──


class TestConnectionError:
    def test_deploy_connection_error_keeps_classification(
        self, monkeypatch, tmp_path, capsys, caplog
    ):
        caplog.set_level(logging.DEBUG)
        body = _body()
        exc, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [f"HF_TOKEN=plain-{body}"],
            create_error=RuntimeError("Connection error: <urlopen error timed out>"),
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, RuntimeError)
        assert "Connection error" in str(exc), str(exc)
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active()

    def test_update_connection_error_keeps_classification(
        self, monkeypatch, tmp_path, capsys, caplog
    ):
        caplog.set_level(logging.DEBUG)
        body = _body()
        exc, client = _update_mocked(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            [f"HF_TOKEN=plain-{body}"],
            group_names=[f"just-akash-web.{RUN_ID}"],
            update_error=RuntimeError("Connection error: <urlopen error timed out>"),
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, RuntimeError)
        assert "Connection error" in str(exc), str(exc)
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active()


# ── 8. receipt path: fixed parse message; the receipt file holds names/digests only ──


class TestReceiptPath:
    def test_yaml_broken_value_gives_fixed_message_and_no_file(
        self, monkeypatch, tmp_path, capsys, caplog
    ):
        caplog.set_level(logging.DEBUG)
        body = _body()
        value = "part-one\t" + body
        parent = tmp_path / "receipt"
        parent.mkdir()
        parent.chmod(stat.S_IRWXU)
        receipt = parent / "receipt.json"
        exc, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [f"HF_TOKEN={value}"],
            receipt_path=str(receipt),
            receipt_operation_id="op-test",
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
        assert "receipt SDL is not valid YAML" in str(exc), str(exc)
        assert not receipt.exists(), "nothing may be written before the parse refuses"
        _assert_absent(body, out, err, caplog.text, *_exc_chain_text(exc))
        assert not active()

    def test_valid_value_receipt_holds_no_marker(self, monkeypatch, tmp_path, capsys, caplog):
        caplog.set_level(logging.DEBUG)
        body = _body()
        value = f"plain-{body}"
        parent = tmp_path / "receipt"
        parent.mkdir()
        parent.chmod(stat.S_IRWXU)
        receipt = parent / "receipt.json"
        exc, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [f"HF_TOKEN={value}"],
            receipt_path=str(receipt),
            receipt_operation_id="op-test",
        )
        out, err = capsys.readouterr()
        assert receipt.exists(), "the receipt must be written and durably transitioned"
        record = json.loads(receipt.read_text())
        assert record["state"] == "create_response_received" and record["dseq"] == "42"
        chain = _exc_chain_text(exc) if isinstance(exc, BaseException) else []
        _assert_absent(body, out, err, caplog.text, receipt.read_text(), *chain)
        assert not active()


# ── 9. the switch is on while the command holds the value, and reset when it ends ──


class TestWithholdingLifecycle:
    def test_deploy_active_during_run_and_reset_after(self, monkeypatch, tmp_path, capsys, caplog):
        caplog.set_level(logging.DEBUG)
        body = _body()
        seen: dict = {}

        def create_spy(*_args, **_kwargs):
            seen["active"] = active()
            return {"dseq": "42", "manifest": "m"}

        result, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [f"HF_TOKEN=plain-{body}"],
            create_spy=create_spy,
            bids=[_make_bid(FAKE_PROVIDER, 100)],
        )
        assert result is not None, (result, capsys.readouterr())
        assert seen["active"] is True, "withholding must be on while deploy holds the value"
        assert not active(), "withholding must be reset after the command"

    def test_update_active_during_run_and_reset_after(self, monkeypatch, tmp_path, capsys):
        body = _body()
        seen: dict = {}

        def update_spy(*_args, **_kwargs):
            seen["active"] = active()
            return {"result": "updated"}

        result, client = _update_mocked(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            [f"HF_TOKEN=plain-{body}"],
            group_names=[f"just-akash-web.{RUN_ID}"],
            update_spy=update_spy,
        )
        assert result is not None, (result, capsys.readouterr())
        assert seen["active"] is True, "withholding must be on while update holds the value"
        assert not active(), "withholding must be reset after the command"

    def test_inject_active_during_injection_and_reset_after(self, monkeypatch, capsys):
        body = _body()
        seen: dict = {}
        fake_transport = MagicMock()
        fake_transport.validate.return_value = True

        def inject_spy(remote_path: str, content: str) -> None:
            seen["active"] = active()
            seen["content"] = content

        fake_transport.inject.side_effect = inject_spy
        code = _run_inject_cli(
            monkeypatch,
            _inject_argv("lease-shell", f"HF_TOKEN={body}"),
            fake_transport=fake_transport,
        )
        out, err = capsys.readouterr()
        assert code in (0, None), (
            f"expected a clean inject, got exit {code!r} (out={out!r} err={err!r})"
        )
        assert seen["active"] is True, "withholding must be on while inject holds the value"
        assert f"HF_TOKEN={body}" in seen["content"], "the delivered payload is unchanged"
        assert not active(), "withholding must be reset after the command"
        _assert_absent(body, out, err)


# ── 10. the retry/decision phrases survive the withheld boundary ──────────────


@pytest.mark.parametrize(
    "phrase",
    [
        "already exists",
        "no longer open",
        "no lease for deployment",
        "jwt has invalid claims",
        "insufficient credit",
        "insufficient balance",
        "payment required",
        "http 402",
        "status 402",
        "status_code=402",
        "(402)",
    ],
)
class TestDecisionPhrasesSurvive:
    def test_phrase_survives_env_withholding(self, monkeypatch, tmp_path, phrase):
        """Every phrase that drives a decision must survive the withheld boundary: with an
        env-bearing update, the phrase in the Console error is still matchable downstream."""
        body = _body()
        exc, client = _update_mocked(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            [f"HF_TOKEN={body}"],
            group_names=[f"just-akash-web.{RUN_ID}"],
            update_error=RuntimeError(f"console: {phrase} (truncated tail {body})"),
        )
        assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
        assert phrase in str(exc), f"decision phrase lost at the boundary: {exc!r}"
        _assert_absent(body, *_exc_chain_text(exc))
        assert not active()


# ── 11. runs WITHOUT --env: messages unchanged ─────────────────────────────────


class TestPublicRunUnchanged:
    def test_deploy_error_text_verbatim_without_env(self, monkeypatch, tmp_path, capsys):
        seen: dict = {}

        def create_spy(*_args, **_kwargs):
            seen["active"] = active()
            raise AkashAPIError("API Error (400): SDL rejected: bad image", status=400)

        exc, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [],  # no --env at all
            create_spy=create_spy,
        )
        out, err = capsys.readouterr()
        assert isinstance(exc, RuntimeError)
        assert "SDL rejected: bad image" in str(exc), str(exc)
        assert "withheld" not in str(exc), f"a public run must not withhold: {exc!r}"
        assert seen["active"] is False, "a run without --env must not enter withheld mode"
        assert not active()

    def test_no_dseq_response_printed_verbatim_without_env(self, monkeypatch, tmp_path, capsys):
        exc, client, orphan = _deploy_mocked(
            monkeypatch,
            tmp_path,
            "cpu-web",
            [],  # no --env at all
            create_response={"note": "no dseq here"},
        )
        assert isinstance(exc, RuntimeError)
        assert 'Response: {"note": "no dseq here"}' in str(exc), str(exc)
        assert not active()


# ── 12. inject: remote stderr prints the exit code and a fixed phrase, never the text ──


class TestInjectRemoteStderr:
    def test_ssh_remote_stderr_exit_code_and_fixed_phrase(self, monkeypatch, capsys):
        body = _body()
        ssh_result = subprocess.CompletedProcess(
            args=["ssh"], returncode=1, stdout="", stderr=f"REMOTEFAIL {body}"
        )
        code = _run_inject_cli(
            monkeypatch,
            _inject_argv("ssh", f"HF_TOKEN={body}"),
            ssh_result=ssh_result,
        )
        out, err = capsys.readouterr()
        text = out + err
        assert code == 1, f"expected exit 1, got {code!r} (out={out!r} err={err!r})"
        assert "REMOTEFAIL" not in text, f"remote stderr text was printed: {text!r}"
        assert "exit 1" in text, f"the remote exit code must be printed: {text!r}"
        _assert_absent(body, text)
        assert not active()

    def test_missing_env_file_names_the_option_only(self, monkeypatch, capsys):
        body = _body()
        code = _run_inject_cli(
            monkeypatch,
            _inject_argv(
                "lease-shell", f"HF_TOKEN={body}", ["--env-file", f"/no/such/file-{body}"]
            ),
        )
        out, err = capsys.readouterr()
        text = out + err
        assert code == 1
        assert "Env file not found" in text, text
        _assert_absent(body, text)
        assert not active()
