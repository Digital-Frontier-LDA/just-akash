"""update accepts sealed secrets like create.

Every value here is made up. A seal is opaque to just-akash: these tests build one with a
readable header and placeholder parts, and nothing is encrypted.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import pathlib
import traceback
import urllib.error
from email.message import Message
from unittest.mock import Mock, call

import pytest

from just_akash import deploy as dp
from just_akash._confidential import active
from just_akash.api import AkashAPIError, AkashConsoleAPI

MARK = "fake-seal-part"
PLAIN_MAP = json.dumps({"FAKE_ONE": "x"})
UNREADABLE = "a.b.c.d.e"
CHARTER = "ch-0123456789"

SDL = """version: "2.0"
services:
  web:
    image: python:3.13-slim
    env:
      - MODE=demo
      - APP_VALUE=ac-secret://FAKE_ONE
    expose:
      - port: 80
        as: 80
        to:
          - global: true
"""
SDL_REGISTRY = SDL.replace(
    "    expose:",
    "    credentials:\n      host: docker.io\n      username: fake\n"
    "      password: ac-secret://FAKE_TWO\n    expose:",
)
SDL_PLACED = (
    SDL
    + """profiles:
  placement:
    flynn-web:
      pricing:
        web:
          denom: uact
          amount: 1
deployment:
  web:
    flynn-web:
      profile: web
      count: 1
"""
)


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _seal(sdl: str | None) -> str:
    """A seal-shaped string bound to ``sdl``, or to no text at all for None."""
    header = {"alg": "fake", "enc": "fake"}
    if sdl is not None:
        header["sdlHash"] = _b64u(hashlib.sha256(sdl.encode()).digest())
    return ".".join([_b64u(json.dumps(header).encode()), MARK, MARK, MARK, MARK])


def _seal_parts(header: dict, *parts: str) -> str:
    """A compact JWE whose header and parts are exactly as given (nothing hashed)."""
    return ".".join([_b64u(json.dumps(header).encode()), *parts])


def _visible(error, caplog, capsys) -> str:
    captured = capsys.readouterr()
    return (
        caplog.text
        + captured.out
        + captured.err
        + "".join(traceback.format_exception(error))
        + repr(error.args)
        + repr(vars(error))
    )


# ── AkashConsoleAPI ──────────────────────────────────────────────────


def test_update_deployment_sends_the_seal_unchanged(monkeypatch):
    client = AkashConsoleAPI("fake-key")
    request = Mock(return_value={"data": {"dseq": "42"}})
    monkeypatch.setattr(client, "_request", request)
    assert client.update_deployment("42", SDL, sealed_secrets=_seal(SDL)) == {"dseq": "42"}
    request.assert_called_once_with(
        "PUT", "/v1/deployments/42", {"data": {"sdl": SDL, "sealedSecrets": _seal(SDL)}}
    )


def test_create_deployment_sends_the_seal_unchanged(monkeypatch):
    client = AkashConsoleAPI("fake-key")
    request = Mock(return_value={"data": {"dseq": "42"}})
    monkeypatch.setattr(client, "_request", request)
    client.create_deployment(SDL, deposit=1.0, sealed_secrets=_seal(SDL))
    request.assert_called_once_with(
        "POST",
        "/v1/deployments",
        {"data": {"sdl": SDL, "deposit": 1.0, "sealedSecrets": _seal(SDL)}},
    )


@pytest.mark.parametrize(
    "method, args", [("create_deployment", (SDL,)), ("update_deployment", ("42", SDL))]
)
def test_a_direct_call_withholds_the_seal(monkeypatch, caplog, capsys, method, args):
    caplog.set_level(logging.DEBUG)
    seal = _seal(SDL)
    client = AkashConsoleAPI("fake-key")

    def answer(request, **_kwargs):
        body = json.dumps({"message": f"rejected {seal}"}).encode()
        raise urllib.error.HTTPError(request.full_url, 400, seal, Message(), io.BytesIO(body))

    monkeypatch.setattr(client, "_open_request", answer)
    with pytest.raises(AkashAPIError) as caught:
        getattr(client, method)(*args, sealed_secrets=seal)
    assert caught.value.status == 400
    assert MARK not in _visible(caught.value, caplog, capsys)


# ── update() ─────────────────────────────────────────────────────────


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("AKASH_API_KEY", "fake-key")
    console = Mock()
    console.update_deployment.return_value = {"dseq": "42"}
    monkeypatch.setattr(dp, "AkashConsoleAPI", Mock(return_value=console))
    return console


def _file(tmp_path, content: str = SDL) -> str:
    path = tmp_path / "s.yaml"
    path.write_text(content)
    return str(path)


@pytest.mark.parametrize("bound_to", [SDL, None])
def test_update_passes_the_seal_on(client, tmp_path, bound_to):
    seal = _seal(bound_to)
    dp.update("42", _file(tmp_path), sealed_secrets=seal, sealed_names=["FAKE_ONE"])
    assert client.update_deployment.call_args == call("42", SDL, sealed_secrets=seal)


def test_update_seals_the_text_it_submits(client, tmp_path):
    """The image override and the charter stamp both change the text after it is read."""
    seen = []

    def sealer(sdl: str) -> str:
        seen.append(sdl)
        return _seal(sdl)

    dp.update(
        "42",
        _file(tmp_path, SDL_PLACED),
        image="repo/app:v2",
        charter_id=CHARTER,
        sealed_secrets=sealer,
        sealed_names=["FAKE_ONE"],
    )
    (submitted,) = seen
    assert "image: repo/app:v2" in submitted and f"flynn-web.{CHARTER}" in submitted
    assert client.update_deployment.call_args == call(
        "42", submitted, sealed_secrets=_seal(submitted)
    )


def test_update_accepts_a_seal_beside_another_env_name(client, tmp_path):
    dp.update(
        "42",
        _file(tmp_path),
        env_vars=["MODE=test"],
        sealed_secrets=_seal,
        sealed_names=["FAKE_ONE"],
    )
    submitted = client.update_deployment.call_args.args[1]
    assert "MODE=test" in submitted and "APP_VALUE=ac-secret://FAKE_ONE" in submitted


def test_update_accepts_a_dir_seal_with_an_empty_key(client, tmp_path):
    """The encrypted key part may be empty where the algorithm (dir) does not wrap one."""
    seal = _seal_parts({"alg": "dir", "enc": "A256GCM"}, "", MARK, MARK, MARK)
    dp.update("42", _file(tmp_path), sealed_secrets=seal, sealed_names=["FAKE_ONE"])
    assert client.update_deployment.call_args == call("42", SDL, sealed_secrets=seal)


def test_update_accepts_an_ecdh_es_seal_with_an_empty_key(client, tmp_path):
    """Direct key agreement (ECDH-ES) wraps no key: the encrypted key part is empty."""
    seal = _seal_parts({"alg": "ECDH-ES", "enc": "A256GCM"}, "", MARK, MARK, MARK)
    dp.update("42", _file(tmp_path), sealed_secrets=seal, sealed_names=["FAKE_ONE"])
    assert client.update_deployment.call_args == call("42", SDL, sealed_secrets=seal)


def test_update_accepts_an_env_value_that_is_itself_a_reference(client, tmp_path):
    """An --env value that is itself a reference is no conflict: no plain value takes the
    place of a sealed one, and the name it names is listed in sealed_names."""
    dp.update(
        "42",
        _file(tmp_path),
        env_vars=["NEW=ac-secret://FAKE_ONE"],
        sealed_secrets=_seal,
        sealed_names=["FAKE_ONE"],
    )
    submitted = client.update_deployment.call_args.args[1]
    assert "NEW=ac-secret://FAKE_ONE" in submitted


def test_update_checks_the_submitted_sdl_not_a_replaced_file(client, tmp_path, monkeypatch):
    """A writer replaces the file after the SDL is prepared: a reference only the replaced
    file carries cannot refuse the update, because the checks see the submitted text."""
    path = _file(tmp_path)
    replaced = SDL.replace(
        "      - APP_VALUE=ac-secret://FAKE_ONE\n",
        "      - APP_VALUE=ac-secret://FAKE_ONE\n      - EXTRA=ac-secret://FAKE_ONE\n",
    )

    class _SwappingPath:
        def __init__(self, p):
            self._real = pathlib.Path(p)

        def __fspath__(self):
            return str(self._real)

        def exists(self):
            return self._real.exists()

        def read_text(self):
            return replaced

    monkeypatch.setattr(dp, "Path", _SwappingPath)
    dp.update(
        "42",
        path,
        env_vars=["EXTRA=x"],
        sealed_secrets=_seal,
        sealed_names=["FAKE_ONE"],
    )
    submitted = client.update_deployment.call_args.args[1]
    assert "EXTRA=x" in submitted and "EXTRA=ac-secret://" not in submitted


def test_update_refuses_when_the_reference_is_removed_after_the_read(
    client, tmp_path, monkeypatch
):
    """The conflict check is bound to the one read of the file: a writer removes the
    reference from the file after the read, but the update is still refused, because the
    read text carries it and the --env value takes its place."""
    path = _file(tmp_path)
    shrunk = SDL.replace("      - APP_VALUE=ac-secret://FAKE_ONE\n", "")

    class _SwappingPath:
        def __init__(self, p):
            self._real = pathlib.Path(p)

        def __fspath__(self):
            return str(self._real)

        def exists(self):
            return self._real.exists()

        def read_text(self):
            return shrunk

    monkeypatch.setattr(dp, "Path", _SwappingPath)
    with pytest.raises(RuntimeError) as caught:
        dp.update(
            "42",
            path,
            env_vars=["APP_VALUE=x"],
            sealed_secrets=_seal,
            sealed_names=["FAKE_ONE"],
        )
    assert str(caught.value) == _ENV
    client.update_deployment.assert_not_called()


_TOGETHER = "sealed_secrets and sealed_names must be given together; no update submitted"
_UNLISTED = "the SDL references a secret that sealed_names does not list; no update submitted"
_ENV = "an --env name is also a sealed secret; no update submitted"
_SHAPE = "sealed_secrets is not a compact JWE; no update submitted"
_OTHER_SDL = "sealed_secrets is bound to a different SDL text; no update submitted"


@pytest.mark.parametrize(
    "sdl, kwargs, message",
    [
        (SDL, {"sealed_secrets": _seal(SDL)}, _TOGETHER),
        (SDL, {"sealed_names": ["FAKE_ONE"]}, _TOGETHER),
        (SDL, {"sealed_secrets": _seal(SDL), "sealed_names": ["OTHER"]}, _UNLISTED),
        (
            SDL_REGISTRY,
            {"sealed_secrets": _seal(SDL_REGISTRY), "sealed_names": ["FAKE_ONE"]},
            _UNLISTED,
        ),
        (
            SDL,
            {"env_vars": ["FAKE_ONE=x"], "sealed_secrets": _seal, "sealed_names": ["FAKE_ONE"]},
            _ENV,
        ),
        (
            SDL,
            {"env_vars": ["APP_VALUE=x"], "sealed_secrets": _seal, "sealed_names": ["FAKE_ONE"]},
            _ENV,
        ),
        (SDL, {"sealed_secrets": PLAIN_MAP, "sealed_names": ["FAKE_ONE"]}, _SHAPE),
        (SDL, {"sealed_secrets": UNREADABLE, "sealed_names": ["FAKE_ONE"]}, _SHAPE),
        (
            SDL,
            {
                "sealed_secrets": _seal_parts({"alg": "dir"}, MARK, MARK, MARK, MARK),
                "sealed_names": ["FAKE_ONE"],
            },
            _SHAPE,
        ),
        (
            SDL,
            {
                "sealed_secrets": _seal_parts({}, "!!", "###", "^^", "&&"),
                "sealed_names": ["FAKE_ONE"],
            },
            _SHAPE,
        ),
        (
            SDL,
            {
                "sealed_secrets": _seal_parts(
                    {"alg": "dir", "enc": "A256GCM"}, MARK, "fake+part", MARK, MARK
                ),
                "sealed_names": ["FAKE_ONE"],
            },
            _SHAPE,
        ),
        (
            SDL,
            {
                "sealed_secrets": _seal_parts(
                    {"alg": "A256KW", "enc": "A256GCM"}, "", MARK, MARK, MARK
                ),
                "sealed_names": ["FAKE_ONE"],
            },
            _SHAPE,
        ),
        (
            SDL,
            {
                "sealed_secrets": _seal_parts(
                    {"alg": "ECDH-ES+A128KW", "enc": "A256GCM"}, "", MARK, MARK, MARK
                ),
                "sealed_names": ["FAKE_ONE"],
            },
            _SHAPE,
        ),
        (SDL, {"sealed_secrets": _seal("other"), "sealed_names": ["FAKE_ONE"]}, _OTHER_SDL),
    ],
    ids=[
        "seal-without-names",
        "names-without-seal",
        "unlisted-env-reference",
        "unlisted-registry-reference",
        "env-uses-a-sealed-name",
        "env-replaces-a-reference",
        "plain-map",
        "unreadable-header",
        "header-without-enc",
        "header-is-an-empty-object",
        "body-not-base64url",
        "empty-key-with-wrapping-alg",
        "empty-key-with-ecdh-es-key-wrap",
        "other-sdl",
    ],
)
def test_update_refuses_before_submitting(client, tmp_path, sdl, kwargs, message):
    with pytest.raises(RuntimeError) as caught:
        dp.update("42", _file(tmp_path, sdl), **kwargs)
    assert str(caught.value) == message
    client.update_deployment.assert_not_called()


def test_update_withholds_the_seal_when_the_console_refuses(client, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    client.update_deployment.side_effect = RuntimeError(f"API Error (400): {_seal(SDL)}")
    with pytest.raises(RuntimeError) as caught:
        dp.update("42", _file(tmp_path), sealed_secrets=_seal(SDL), sealed_names=["FAKE_ONE"])
    assert str(caught.value).startswith("Failed to update deployment 42: API Error (400): ")
    assert MARK not in _visible(caught.value, caplog, capsys)
    assert not active()


def test_update_withholds_the_text_of_a_failed_sealer(client, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)

    def sealer(_sdl: str) -> str:
        raise ValueError(MARK)

    with pytest.raises(ValueError) as caught:
        dp.update("42", _file(tmp_path), sealed_secrets=sealer, sealed_names=["FAKE_ONE"])
    assert MARK not in _visible(caught.value, caplog, capsys)
    client.update_deployment.assert_not_called()


@pytest.mark.parametrize("sdl", [SDL, SDL.replace("ac-secret://FAKE_ONE", "plain")])
def test_update_without_a_seal_is_unchanged(client, tmp_path, sdl):
    """Control: passes before and after the change."""
    dp.update("42", _file(tmp_path, sdl))
    assert client.update_deployment.call_args == call("42", sdl)
