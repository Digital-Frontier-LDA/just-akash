"""just-akash-5by round 2: every output that can carry an --env / --env-file value
goes through one redactor.

The VALUE part of every ``--env`` / ``--env-file`` entry (the whole entry when it
has no ``=``) is input the operator may not see on its way out. A value can reach
output through a YAML parser error that quotes the offending source line, through
an exception's ``str()``/``repr()``, through a CLI error line, a log line or a
traceback. This module drives a fresh random marker through every command
(``inject`` over both transports, ``deploy``, ``deploy --charter``,
``deploy --receipt-path``, ``update``) and every failure path, then asserts the
marker appears in NO output: stdout, stderr, the text of the raised exception,
and the receipt file. A value split over lines must lose every one of its lines.

The tests fail on the pre-redactor tree: ``update`` and ``deploy --charter``
raise an ``SDLValidationError`` whose message quotes the value's line, ``deploy
--receipt-path`` leaks the parser error unsanitized, ``inject`` accepts an empty
key, and the missing-env-file error names the ``--env-file`` argument.
"""

from __future__ import annotations

import io
import json
import secrets
import stat
import sys
import urllib.error
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from just_akash._confidential import sanitize_exception
from just_akash.api import AkashAPIError, AkashConsoleAPI
from just_akash.charter import Charter
from just_akash.sdl_validate import SDLValidationError

OWNER = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"
RUN_ID = "abc123def456"
CHARTER_ID = "ch-" + "a" * 10
FAKE_PROVIDER = "akash1" + "0" * 38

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


def _body() -> str:
    """A fresh random marker (16 hex chars). The part every assertion keeps out."""
    return secrets.token_hex(8)


def _value(shape: str, body: str) -> str:
    if shape == "newline":  # a PEM-shaped value: breaks YAML on the first line
        return f"{body}-part-one\n{body}-part-two"
    if shape == "tab":  # a tab anywhere in the value is enough to break YAML
        return f"part-one\t{body}-part-two"
    if shape == "colon-spaces":  # ': ' twice: the value parses as a nested mapping
        return f"alpha: {body}-part: omega"
    if shape == "multiline":  # three lines, each one a value in its own right
        return f"{body}-line-one\n{body}-line-two\n{body}-line-three"
    if shape == "short":  # the redactor must catch a 4-character value too
        return body[:4]
    return f"plain-{body}"  # "valid": well-formed, delivered on purpose


def _pairs(shape: str, body: str) -> list[str]:
    if shape == "empty-key":
        return [f"=empty-key-{body}"]
    if shape == "no-equals":
        return [f"bare-{body}"]
    return [f"KEY={_value(shape, body)}"]


def _assert_absent(body: str, value: str, *chunks: str) -> None:
    """The marker must appear in no output, in full, as any 8-char run of it, or (for a
    value split over lines) as a single one of its lines."""
    text = "".join(c for c in chunks if isinstance(c, str))
    if body:
        assert body not in text, f"marker echoed in output: {text!r}"
    for i in range(len(body) - 8 + 1):
        assert body[i : i + 8] not in text, f"8-char run of marker echoed: {text!r}"
    if value and "\n" in value:
        for line in value.splitlines():
            assert line not in text, f"a line of the split value was echoed: {text!r}"


def _exc_text(exc: BaseException) -> list[str]:
    return [str(exc), repr(exc), *(a for a in exc.args if isinstance(a, str))]


@dataclass(frozen=True)
class Case:
    id: str
    run: str  # inject | deploy | deploy-charter | deploy-receipt | update-run | update-charter
    shape: str
    transport: str = "lease-shell"
    env_file_missing: bool = False


CASES = [
    # inject: both transports, every value shape, and the entry-validation failures.
    Case("inject-newline-lease", "inject", "newline"),
    Case("inject-tab-lease", "inject", "tab"),
    Case("inject-colon-lease", "inject", "colon-spaces"),
    Case("inject-multiline-lease", "inject", "multiline"),
    Case("inject-short-lease", "inject", "short"),
    Case("inject-valid-lease", "inject", "valid"),
    Case("inject-empty-key-lease", "inject", "empty-key"),
    Case("inject-no-equals-lease", "inject", "no-equals"),
    Case("inject-newline-ssh", "inject", "newline", transport="ssh"),
    Case("inject-empty-key-ssh", "inject", "empty-key", transport="ssh"),
    Case("inject-no-equals-ssh", "inject", "no-equals", transport="ssh"),
    Case("inject-missing-env-file", "inject", "valid", env_file_missing=True),
    # deploy (plain): entry validation plus the value reaching the (mocked) create.
    Case("deploy-no-equals", "deploy", "no-equals"),
    Case("deploy-empty-key", "deploy", "empty-key"),
    Case("deploy-newline", "deploy", "newline"),
    Case("deploy-tab", "deploy", "tab"),
    Case("deploy-colon", "deploy", "colon-spaces"),
    Case("deploy-valid", "deploy", "valid"),
    # deploy --charter: the charter validate runs on the post-injection SDL.
    Case("deploy-charter-newline", "deploy-charter", "newline"),
    Case("deploy-charter-tab", "deploy-charter", "tab"),
    Case("deploy-charter-colon", "deploy-charter", "colon-spaces"),
    Case("deploy-charter-multiline", "deploy-charter", "multiline"),
    # deploy --receipt-path: the receipt identity parse runs on the post-injection SDL.
    Case("deploy-receipt-newline", "deploy-receipt", "newline"),
    Case("deploy-receipt-tab", "deploy-receipt", "tab"),
    Case("deploy-receipt-colon", "deploy-receipt", "colon-spaces"),
    Case("deploy-receipt-valid", "deploy-receipt", "valid"),
    # update: the run re-stamp (just-akash-*) and charter re-stamp (flynn-*) each
    # re-validate the post-injection SDL.
    Case("update-run-newline", "update-run", "newline"),
    Case("update-run-tab", "update-run", "tab"),
    Case("update-run-colon", "update-run", "colon-spaces"),
    Case("update-run-multiline", "update-run", "multiline"),
    Case("update-charter-newline", "update-charter", "newline"),
    Case("update-charter-tab", "update-charter", "tab"),
    Case("update-charter-colon", "update-charter", "colon-spaces"),
    Case("update-no-equals", "update-run", "no-equals"),
    Case("update-empty-key", "update-run", "empty-key"),
]


def _time_mock():
    counter = [0.0]

    def advance() -> float:
        counter[0] += 1
        return counter[0]

    return advance


def _run_cli(
    monkeypatch,
    argv,
    *,
    patch_deploy_api: bool = False,
    mock_post_charter: bool = False,
    mock_time: bool = False,
    api_holder: dict | None = None,
):
    """Run `just-akash <argv>` with ownership, wallet, transport and (optionally) the
    deploy-side Console API stubbed out, the way test_cli_dispatch does. The deploy-side
    API mock is stored in `api_holder` when `patch_deploy_api` is set, because a
    SystemExit out of main() would swallow the return value."""
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    monkeypatch.delenv("JUST_AKASH_CHARTER_JSON", raising=False)
    monkeypatch.setattr("just_akash.deploy._check_wallet_credit", lambda *a, **k: None)
    from just_akash.cli import main

    deploy_api = None
    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "just_akash.wallet_pool.select_client_for_dseq",
                side_effect=lambda dseq, *, client_factory: client_factory("test-key"),
            )
        )
        mock_api = stack.enter_context(patch("just_akash.api.AkashConsoleAPI"))
        mock_api.return_value.get_deployment.return_value = DEPLOY_FIXTURE
        fake_transport = stack.enter_context(patch("just_akash.transport.make_transport"))
        fake_transport.return_value.validate.return_value = True
        if patch_deploy_api:
            deploy_api = stack.enter_context(patch("just_akash.deploy.AkashConsoleAPI"))
            if api_holder is not None:
                api_holder["api"] = deploy_api
            deploy_api.return_value.account_address.return_value = OWNER
            deploy_api.return_value.create_deployment.return_value = {
                "dseq": "12345",
                "manifest": "abc",
            }
            deploy_api.return_value.get_bids.return_value = []
        if mock_post_charter:
            post = stack.enter_context(patch("just_akash.deploy._post_charter"))
            post.return_value = (MagicMock(), CHARTER_ID)
        if mock_time:
            mocked = stack.enter_context(patch("just_akash.deploy.time"))
            mocked.time.side_effect = _time_mock()
        main()


def _write_sdl(tmp_path: Path, placement_key: str, name: str = "sdl.yaml") -> str:
    path = tmp_path / name
    path.write_text(_sdl(placement_key))
    return str(path)


def _charter() -> Charter:
    return Charter(
        bead="5by",
        owner="tester",
        why="redaction test lease",
        kind="job",
        max_hours=10.0,
        max_act=50.0,
        wallet_label="console-1",
    )


def _run_direct(fn):
    """Call a deploy/update function directly; return the raised exception, if any."""
    try:
        fn()
    except BaseException as e:  # noqa: BLE001 — the point is what came out, and with what text
        return e
    return None


def _deploy(monkeypatch, tmp_path: Path, sdl_key: str, **kwargs) -> BaseException | None:
    """Drive deploy() directly with the Console API stubbed. The create is answered with
    a DSEQ and no bids, so a deploy that survives the local failure paths dies at the
    auction with a fixed error. Returns the raised exception."""
    from just_akash import deploy as deploy_mod

    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    monkeypatch.setattr(deploy_mod, "_check_wallet_credit", lambda *a, **k: None)
    sdl_path = _write_sdl(tmp_path, sdl_key)
    with (
        patch("just_akash.deploy.time") as mocked_time,
        patch("just_akash.deploy.AkashConsoleAPI") as mock_api,
    ):
        mocked_time.time.side_effect = _time_mock()
        client = mock_api.return_value
        client.account_address.return_value = OWNER
        client.create_deployment.return_value = {"dseq": "12345", "manifest": "abc"}
        client.get_bids.return_value = []
        if "charter" in kwargs:
            with patch("just_akash.deploy._post_charter") as post:
                post.return_value = (MagicMock(), CHARTER_ID)
                return _run_direct(lambda: deploy_mod.deploy(sdl_path=sdl_path, **kwargs))
        return _run_direct(lambda: deploy_mod.deploy(sdl_path=sdl_path, **kwargs))


def _update_with_env(
    monkeypatch,
    tmp_path: Path,
    sdl_key: str,
    pairs: list[str],
    *,
    group_names: list[str] | None = None,
    deployment_doc: dict | None = None,
) -> BaseException | None:
    from just_akash import deploy as deploy_mod

    monkeypatch.setattr(
        "just_akash.deploy.chain.deployment_group_names",
        lambda *a, **k: list(group_names or []),
    )
    sdl_path = _write_sdl(tmp_path, sdl_key)
    with patch("just_akash.deploy.AkashConsoleAPI") as mock_api:
        if deployment_doc is not None:
            mock_api.return_value.get_deployment.return_value = deployment_doc
        return _run_direct(
            lambda: deploy_mod.update(
                dseq="123", sdl_path=sdl_path, env_vars=pairs, api_key="test-key"
            )
        )


@pytest.mark.parametrize("case", CASES, ids=[c.id for c in CASES])
def test_env_value_never_reaches_error_output(case, tmp_path, monkeypatch, capsys):
    body = _body()
    pairs = _pairs(case.shape, body)
    value = "" if case.shape in ("empty-key", "no-equals") else _value(case.shape, body)

    if case.run == "inject":
        argv = [
            "just-akash",
            "inject",
            "--dseq",
            "123",
            "--transport",
            case.transport,
            "--env",
            pairs[0],
        ]
        if case.env_file_missing:
            argv += ["--env-file", f"/no/such/file-{body}"]
        code = None
        try:
            _run_cli(monkeypatch, argv)
        except SystemExit as e:
            code = e.code
        out, err = capsys.readouterr()
        _assert_absent(body, value, out, err)
        if case.shape in ("empty-key", "no-equals") or case.env_file_missing:
            assert code == 1, f"expected exit 1, got {code!r}"
        if case.shape in ("empty-key", "no-equals"):
            assert "Invalid --env" in out + err
            assert "expected KEY=VALUE" in out + err
        if case.env_file_missing:
            assert "Env file not found" in out + err
        return

    if case.run == "deploy":
        argv = [
            "just-akash",
            "deploy",
            "--sdl",
            _write_sdl(tmp_path, "just-akash-web"),
            "--env",
            pairs[0],
            "--provider",
            FAKE_PROVIDER,
        ]
        code = None
        api_holder: dict = {}
        try:
            _run_cli(
                monkeypatch, argv, patch_deploy_api=True, mock_time=True, api_holder=api_holder
            )
        except SystemExit as e:
            code = e.code
        out, err = capsys.readouterr()
        _assert_absent(body, value, out, err)
        assert code == 1, f"expected exit 1, got {code!r} (out={out!r} err={err!r})"
        if case.shape in ("empty-key", "no-equals"):
            assert "expected KEY=VALUE" in err
        if case.shape == "valid":
            # Not vacuous: the value belongs in the submitted SDL, so the create must
            # have carried it — the assertion is that it went NOWHERE ELSE.
            assert pairs[0] in api_holder["api"].return_value.create_deployment.call_args[0][0]
        return

    if case.run == "deploy-charter":
        exc = _deploy(monkeypatch, tmp_path, "flynn-web", env_vars=pairs, charter=_charter())
        out, err = capsys.readouterr()
        assert isinstance(exc, SDLValidationError), f"expected SDLValidationError, got {exc!r}"
        _assert_absent(body, value, out, err, *_exc_text(exc))
        return

    if case.run == "deploy-receipt":
        parent = tmp_path / "receipt"
        parent.mkdir()
        parent.chmod(stat.S_IRWXU)
        receipt = parent / "receipt.json"
        exc = _deploy(
            monkeypatch,
            tmp_path,
            "receipt-web",
            env_vars=pairs,
            receipt_path=str(receipt),
            receipt_operation_id="op-test",
        )
        out, err = capsys.readouterr()
        receipt_text = receipt.read_text() if receipt.exists() else ""
        _assert_absent(body, value, out, err, receipt_text)
        if case.shape in ("newline", "tab", "colon-spaces"):
            assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
            _assert_absent(body, value, *_exc_text(exc))
        else:
            # A well-formed value is delivered: the receipt file holds names and digests
            # only, so the marker must be absent from it in the state it was left in.
            assert receipt.exists(), "receipt was not written"
        return

    # update: the run re-stamp (just-akash-*) or the charter re-stamp (flynn-*)
    # re-validates the post-injection SDL.
    if case.run == "update-run":
        exc = _update_with_env(
            monkeypatch,
            tmp_path,
            "just-akash-web",
            pairs,
            group_names=[f"just-akash-web.{RUN_ID}"],
        )
    else:
        exc = _update_with_env(
            monkeypatch,
            tmp_path,
            "flynn-web",
            pairs,
            deployment_doc={"profiles": {"deployment": {"web": [f"flynn-web.{CHARTER_ID}"]}}},
        )
    out, err = capsys.readouterr()
    _assert_absent(body, value, out, err)
    if case.shape in ("newline", "tab", "colon-spaces", "multiline"):
        assert isinstance(exc, SDLValidationError), f"expected SDLValidationError, got {exc!r}"
        _assert_absent(body, value, *_exc_text(exc))
    else:
        assert isinstance(exc, RuntimeError), f"expected RuntimeError, got {exc!r}"
        _assert_absent(body, value, *_exc_text(exc))


def test_update_charter_restamp_reaches_the_validator(monkeypatch, tmp_path):
    """The flynn-* re-stamp path (charter id read back from the deployment) must actually
    run validate_sdl on the post-injection SDL: a YAML-breaking value raises, not passes."""
    body = _body()
    pairs = _pairs("newline", body)
    exc = _update_with_env(
        monkeypatch,
        tmp_path,
        "flynn-web",
        pairs,
        deployment_doc={"profiles": {"deployment": {"web": [f"flynn-web.{CHARTER_ID}"]}}},
    )
    assert isinstance(exc, SDLValidationError), f"the re-stamp did not validate: {exc!r}"


def test_sanitize_exception_clears_yaml_error_fields():
    """A MarkedYAMLError rebuilds its text from context/problem and the marks (ignoring
    args), and a mark re-quotes the offending source line: sanitize must clear them."""
    body = _body()
    doc = f"a: 1\nb:\n\t- {body}\n"
    with pytest.raises(yaml.YAMLError) as caught:
        yaml.safe_load(doc)
    error = caught.value
    assert body in str(error), "premise: the parser error quotes the offending line"
    sanitize_exception(error)
    args_text = [a for a in error.args if isinstance(a, str)]
    _assert_absent(body, "", str(error), repr(error), *args_text)


def test_sanitize_exception_keeps_a_stable_yaml_error_text():
    body = _body()
    with pytest.raises(yaml.YAMLError) as caught:
        yaml.safe_load(f"a: 1\nb:\n\t- {body}\n")
    error = caught.value
    sanitize_exception(error)
    assert str(error).strip(), "a sanitized YAML error must still say something"
    assert "details withheld" in str(error)


def test_console_error_text_is_redacted(monkeypatch, capsys):
    """The Console's error message goes into the raised exception verbatim; when it
    echoes the submitted SDL (and its --env values) the marker must not survive."""
    body = _body()
    value = _value("tab", body)
    from just_akash._redact import install, reset

    token = install([f"KEY={value}"])
    try:
        api = AkashConsoleAPI("test-key")
        error_body = json.dumps({"message": f"rejected: {value}"}).encode()
        http_error = urllib.error.HTTPError(
            "https://console-api.akash.network/v1/deployments",
            400,
            "Bad Request",
            {},
            io.BytesIO(error_body),
        )
        sdl = f"version: '2.0'\nenv:\n  - KEY={value}\n"
        with (
            patch.object(api, "_open_request", side_effect=http_error),
            pytest.raises(AkashAPIError) as caught,
        ):
            api.create_deployment(sdl)
    finally:
        reset(token)
    _assert_absent(body, value, *_exc_text(caught.value))
