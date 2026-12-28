"""update accepts sealed secrets like create.

Every value here is made up. A seal is opaque to just-akash: these tests build one with a
readable header and placeholder parts, and nothing is encrypted. The check tables below are one
per rule of the two contracts, and each row is a case with its expected refusal or pass.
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
#: The same file with one reference more or one less, for the one-read cases.
SDL_AFTER_SWAP_ADDED = SDL.replace(
    "      - APP_VALUE=ac-secret://FAKE_ONE\n",
    "      - APP_VALUE=ac-secret://FAKE_ONE\n      - EXTRA=ac-secret://FAKE_ONE\n",
)
SDL_AFTER_SWAP_REMOVED = SDL.replace("      - APP_VALUE=ac-secret://FAKE_ONE\n", "")


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _seal(sdl: str | None) -> str:
    """A seal-shaped string bound to ``sdl``, or to no text at all for None."""
    header = {"alg": "fake", "enc": "fake"}
    if sdl is not None:
        header["sdlHash"] = _b64u(hashlib.sha256(sdl.encode()).digest())
    return ".".join([_b64u(json.dumps(header).encode()), MARK, MARK, MARK, MARK])


def _seal_parts(header: object, *parts: str) -> str:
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


#: A header that names an alg and an enc, and a seal that is complete against every rule:
#: five parts, all in the unpadded base64url alphabet, no empty part, no sdlHash.
HDR = {"alg": "dir", "enc": "A256GCM"}
VALID_SEAL = _seal_parts(HDR, MARK, MARK, MARK, MARK)

#: A JWE whose first part is raw, deeply nested JSON text: the base64url decode succeeds and
#: json.loads fails with RecursionError, so the row drives the except clause, not the
#: not-an-object check. Since CPython 3.12 the C scanner's nesting counts against a fixed
#: C-recursion budget (10000 at most, per platform), so 100000 levels overrun it everywhere
#: (3000 no longer raises on 3.13); the pure scanner hits its limit at far less depth.
NESTED_HEADER = _b64u(b"[" * 100000 + b"]" * 100000)
RECURSION_SEAL = ".".join([NESTED_HEADER, MARK, MARK, MARK, MARK])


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


_TOGETHER = "sealed_secrets and sealed_names must be given together; no update submitted"
_UNLISTED = "the SDL references a secret that sealed_names does not list; no update submitted"
_ENV = "an --env name is also a sealed secret; no update submitted"
_SHAPE = "sealed_secrets is not a compact JWE; no update submitted"
_OTHER_SDL = "sealed_secrets is bound to a different SDL text; no update submitted"


def _run_seal_case(client, tmp_path, seal: str, expected: str | None) -> None:
    """One row of a seal table, through update(): the fixed refusal with no submission, or
    the seal submitted unchanged."""
    if expected is None:
        dp.update("42", _file(tmp_path), sealed_secrets=seal, sealed_names=["FAKE_ONE"])
        assert client.update_deployment.call_args == call("42", SDL, sealed_secrets=seal)
        return
    with pytest.raises(RuntimeError) as caught:
        dp.update("42", _file(tmp_path), sealed_secrets=seal, sealed_names=["FAKE_ONE"])
    assert str(caught.value) == expected
    client.update_deployment.assert_not_called()


# ── the seal contract, one table per rule ────────────────────────────


@pytest.mark.parametrize(
    "seal, expected",
    [
        ({"FAKE_ONE": "x"}, _SHAPE),
        (None, _SHAPE),
        (123, _SHAPE),
        (b"a.b.c.d.e", _SHAPE),
        (["a", "b", "c", "d", "e"], _SHAPE),
        (VALID_SEAL, None),
    ],
    ids=[
        "a-json-map",
        "a-null",
        "a-number",
        "bytes",
        "a-list",
        "a-string-passes",
    ],
)
def test_check_seal_refuses_a_value_that_is_not_a_string(seal, expected):
    """The value is a string; a non-string is the fixed refusal, and nothing else is
    checked about it."""
    if expected is None:
        assert dp._check_seal(seal, SDL) == seal
        return
    with pytest.raises(RuntimeError) as caught:
        dp._check_seal(seal, SDL)
    assert str(caught.value) == expected


@pytest.mark.parametrize(
    "seal, expected",
    [
        (_seal_parts(HDR, MARK, MARK, MARK), _SHAPE),
        (_seal_parts(HDR, MARK, MARK, MARK, MARK, MARK), _SHAPE),
        ("onepart", _SHAPE),
        ("", _SHAPE),
        (VALID_SEAL, None),
    ],
    ids=["four-parts", "six-parts", "one-part", "no-parts", "five-parts-pass"],
)
def test_check_seal_refuses_a_part_count_other_than_five(client, tmp_path, seal, expected):
    """The value splits on the dot into exactly five parts."""
    _run_seal_case(client, tmp_path, seal, expected)


@pytest.mark.parametrize(
    "seal, expected",
    [
        (UNREADABLE, _SHAPE),
        ("a." + ".".join([MARK, MARK, MARK, MARK]), _SHAPE),
        (_seal_parts(HDR, MARK, "fake+part", MARK, MARK), _SHAPE),
        (_seal_parts(HDR, MARK, MARK, MARK, "##"), _SHAPE),
        (_seal_parts(HDR, MARK, "aaaaa", MARK, MARK), _SHAPE),
        (_seal_parts(HDR, MARK, MARK, MARK, "aaaaa"), _SHAPE),
        (RECURSION_SEAL, _SHAPE),
        (VALID_SEAL, None),
    ],
    ids=[
        "an-undecodable-header",
        "a-header-of-length-one-mod-4",
        "a-body-character-outside-the-alphabet",
        "a-last-part-outside-the-alphabet",
        "an-iv-of-length-one-mod-4",
        "a-tag-of-length-one-mod-4",
        "a-header-whose-json-nesting-overruns-the-recursion-limit",
        "all-parts-decode",
    ],
)
def test_check_seal_refuses_a_part_that_does_not_decode_as_unpadded_base64url(
    client, tmp_path, seal, expected
):
    """Every part decodes as unpadded base64url through the one helper, and a decode
    failure (ValueError, RecursionError) is the fixed refusal and never another
    exception."""
    if seal == RECURSION_SEAL:
        # The header really does fail with RecursionError, so the row drives the except
        # clause: removing RecursionError from it makes this row fail.
        with pytest.raises(RecursionError):
            header_part = seal.split(".")[0]
            json.loads(base64.urlsafe_b64decode(header_part + "=" * (-len(header_part) % 4)))
    _run_seal_case(client, tmp_path, seal, expected)


@pytest.mark.parametrize(
    "seal, expected",
    [
        (".".join(["", MARK, MARK, MARK, MARK]), _SHAPE),
        (_seal_parts(HDR, MARK, "", MARK, MARK), _SHAPE),
        (_seal_parts(HDR, MARK, MARK, "", MARK), _SHAPE),
        (_seal_parts(HDR, MARK, MARK, MARK, ""), _SHAPE),
        (_seal_parts({"alg": "dir", "enc": "A256GCM"}, "", MARK, MARK, MARK), None),
        (_seal_parts({"alg": "ECDH-ES", "enc": "A256GCM"}, "", MARK, MARK, MARK), None),
        (_seal_parts({"alg": "A256KW", "enc": "A256GCM"}, "", MARK, MARK, MARK), None),
        (_seal_parts({"alg": "ECDH-ES+A128KW", "enc": "A256GCM"}, "", MARK, MARK, MARK), None),
        (VALID_SEAL, None),
    ],
    ids=[
        "an-empty-header",
        "an-empty-iv",
        "an-empty-ciphertext",
        "an-empty-tag",
        "an-empty-key-with-dir",
        "an-empty-key-with-ecdh-es",
        "an-empty-key-with-a256kw",
        "an-empty-key-with-an-ecdh-es-key-wrap",
        "no-empty-parts",
    ],
)
def test_check_seal_keeps_every_part_non_empty_except_the_key(client, tmp_path, seal, expected):
    """Every part is non-empty except the second, the encrypted key, which may be empty
    for any algorithm: the Console unseals and judges the rest."""
    _run_seal_case(client, tmp_path, seal, expected)


@pytest.mark.parametrize(
    "header, body, expected",
    [
        ({}, (MARK, MARK, MARK, MARK), _SHAPE),
        ({"enc": "A256GCM"}, (MARK, MARK, MARK, MARK), _SHAPE),
        ({"alg": "dir"}, (MARK, MARK, MARK, MARK), _SHAPE),
        (["dir", "A256GCM"], (MARK, MARK, MARK, MARK), _SHAPE),
        (None, (MARK, MARK, MARK, MARK), _SHAPE),
        ("dir", (MARK, MARK, MARK, MARK), _SHAPE),
        ({"alg": "", "enc": "A256GCM"}, (MARK, MARK, MARK, MARK), _SHAPE),
        ({"alg": "dir", "enc": ""}, (MARK, MARK, MARK, MARK), _SHAPE),
        ({"alg": None, "enc": "A256GCM"}, (MARK, MARK, MARK, MARK), _SHAPE),
        ({"alg": 123, "enc": "A256GCM"}, (MARK, MARK, MARK, MARK), _SHAPE),
        ({"alg": [], "enc": "A256GCM"}, ("", MARK, MARK, MARK), _SHAPE),
        ({"alg": {}, "enc": "A256GCM"}, ("", MARK, MARK, MARK), _SHAPE),
        (HDR, (MARK, MARK, MARK, MARK), None),
    ],
    ids=[
        "an-empty-object",
        "a-missing-alg",
        "a-missing-enc",
        "an-array",
        "a-null",
        "a-string",
        "an-empty-alg",
        "an-empty-enc",
        "a-null-alg",
        "a-number-alg",
        "a-list-alg-with-an-empty-key",
        "an-object-alg-with-an-empty-key",
        "an-object-naming-an-alg-and-an-enc-passes",
    ],
)
def test_check_seal_refuses_a_header_that_is_not_an_object_naming_an_alg_and_an_enc(
    client, tmp_path, header, body, expected
):
    """The first part decodes to a JSON object with a non-empty string alg and a
    non-empty string enc; nothing about the header may raise another exception."""
    _run_seal_case(client, tmp_path, _seal_parts(header, *body), expected)


@pytest.mark.parametrize(
    "seal, expected",
    [
        (VALID_SEAL, None),
        (_seal(SDL), None),
        (_seal("other"), _OTHER_SDL),
        (_seal_parts({**HDR, "sdlHash": "deadbeef"}, MARK, MARK, MARK, MARK), _OTHER_SDL),
        (_seal_parts({**HDR, "sdlHash": 12345}, MARK, MARK, MARK, MARK), _OTHER_SDL),
        (_seal_parts({**HDR, "sdlHash": None}, MARK, MARK, MARK, MARK), _OTHER_SDL),
    ],
    ids=[
        "no-hash",
        "a-hash-of-the-text-that-is-sent",
        "a-hash-of-other-text",
        "a-hash-that-is-not-one",
        "a-hash-that-is-not-a-string",
        "a-null-hash",
    ],
)
def test_check_seal_checks_the_sdl_hash(client, tmp_path, seal, expected):
    """A header sdlHash, if present, equals the base64url SHA-256 of the text that is
    sent; its absence is allowed, as it is for the Console."""
    _run_seal_case(client, tmp_path, seal, expected)


# ── the --env rule and the coverage check, one table per rule ────────


@pytest.mark.parametrize(
    "env_vars, sealed_names, swapped_to, expected, absent",
    [
        (["APP_VALUE=x"], ["FAKE_ONE"], None, _ENV, None),
        (["FAKE_ONE=x"], ["FAKE_ONE"], None, _ENV, None),
        (["MODE=test"], ["FAKE_ONE"], None, None, None),
        (["APP_VALUE=ac-secret://FAKE_TWO"], ["FAKE_ONE", "FAKE_TWO"], None, None, None),
        (["APP_VALUE=ac-secret://FAKE_TWO"], ["FAKE_ONE"], None, _UNLISTED, None),
        (["FAKE_ONE=ac-secret://FAKE_ONE"], ["FAKE_ONE"], None, None, None),
        (["FAKE_ONE=ac-secret://FAKE_TWO"], ["FAKE_ONE"], None, _UNLISTED, None),
        (["NEW=ac-secret://FAKE_ONE"], ["FAKE_ONE"], None, None, None),
        (["APP_VALUE=ac-secret://FAKE_ONE #plain-text"], ["FAKE_ONE"], None, _ENV, None),
        (["APP_VALUE=ac-secret://FAKE_ONE\n      - OTHER=z"], ["FAKE_ONE"], None, _ENV, None),
        (
            ["APP_VALUE=ac-secret://FAKE_ONE\n      - APP_VALUE=plain"],
            ["FAKE_ONE"],
            None,
            _ENV,
            None,
        ),
        (["APP_VALUE=x"], ["FAKE_ONE"], SDL_AFTER_SWAP_REMOVED, _ENV, None),
        (["EXTRA=x"], ["FAKE_ONE"], SDL_AFTER_SWAP_ADDED, None, "EXTRA=ac-secret://"),
    ],
    ids=[
        "a-plain-value-takes-a-reference-s-place",
        "a-plain-value-under-a-sealed-name",
        "a-plain-value-under-its-own-name",
        "a-reference-value-takes-a-reference-s-place-its-name-is-listed",
        "a-reference-value-takes-a-reference-s-place-its-name-is-not-listed",
        "a-reference-value-under-a-sealed-name-its-name-is-listed",
        "a-reference-value-under-a-sealed-name-its-name-is-not-listed",
        "a-reference-value-under-a-new-name-its-name-is-listed",
        "a-reference-value-followed-by-a-space-and-a-comment",
        "a-reference-value-followed-by-a-newline-and-another-entry",
        "a-reference-value-followed-by-a-newline-and-more-text",
        "a-plain-value-and-the-file-loses-the-reference-after-the-read",
        "a-plain-value-and-the-file-gains-a-reference-after-the-read",
    ],
)
def test_update_checks_env_entries_against_the_one_read_of_the_sdl(
    client, tmp_path, monkeypatch, env_vars, sealed_names, swapped_to, expected, absent
):
    """One --env rule: an entry is refused when its value is not a whole ac-secret://NAME
    reference and its variable is set to a reference in the SDL as read, or is itself one
    of the sealed names. A value that is a reference is allowed; the name it names is
    checked against sealed_names on the prepared text. The file is read once."""
    if swapped_to is not None:
        path = _file(tmp_path)

        class _SwappingPath:
            def __init__(self, p):
                self._real = pathlib.Path(p)

            def __fspath__(self):
                return str(self._real)

            def exists(self):
                return self._real.exists()

            def read_text(self):
                return swapped_to

        monkeypatch.setattr(dp, "Path", _SwappingPath)
    else:
        path = _file(tmp_path)
    if expected is None:
        dp.update(
            "42",
            path,
            env_vars=env_vars,
            sealed_secrets=_seal,
            sealed_names=sealed_names,
        )
        submitted = client.update_deployment.call_args.args[1]
        for entry in env_vars:
            assert entry in submitted
        if absent is not None:
            assert absent not in submitted
        return
    with pytest.raises(RuntimeError) as caught:
        dp.update(
            "42",
            path,
            env_vars=env_vars,
            sealed_secrets=_seal,
            sealed_names=sealed_names,
        )
    assert str(caught.value) == expected
    client.update_deployment.assert_not_called()


@pytest.mark.parametrize(
    "sdl, sealed_names, expected",
    [
        (SDL, ["FAKE_ONE"], None),
        (SDL, ["OTHER"], _UNLISTED),
        (SDL_REGISTRY, ["FAKE_ONE"], _UNLISTED),
    ],
    ids=[
        "every-reference-is-listed",
        "an-env-reference-is-not-listed",
        "a-registry-reference-is-not-listed",
    ],
)
def test_update_refuses_a_reference_the_prepared_text_carries_that_is_not_listed(
    client, tmp_path, sdl, sealed_names, expected
):
    """The coverage check runs on the prepared text, the text that gets submitted: a
    reference it carries must be listed in sealed_names."""
    if expected is None:
        dp.update("42", _file(tmp_path, sdl), sealed_secrets=_seal, sealed_names=sealed_names)
        assert client.update_deployment.call_args == call("42", sdl, sealed_secrets=_seal(sdl))
        return
    with pytest.raises(RuntimeError) as caught:
        dp.update("42", _file(tmp_path, sdl), sealed_secrets=_seal, sealed_names=sealed_names)
    assert str(caught.value) == expected
    client.update_deployment.assert_not_called()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sealed_secrets": _seal(SDL)},
        {"sealed_names": ["FAKE_ONE"]},
    ],
    ids=["seal-without-names", "names-without-seal"],
)
def test_update_requires_the_seal_and_the_names_together(client, tmp_path, kwargs):
    with pytest.raises(RuntimeError) as caught:
        dp.update("42", _file(tmp_path), **kwargs)
    assert str(caught.value) == _TOGETHER
    client.update_deployment.assert_not_called()


# ── end to end ───────────────────────────────────────────────────────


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
