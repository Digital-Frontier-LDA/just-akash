"""just-akash-5by: an --env / --env-file VALUE must never reach error output.

`inject --env`, `inject --env-file`, `deploy --env` and `update --env` all accept
KEY=VALUE pairs whose VALUE is a secret (or, for deploy/update, provider-visible
data that is still carried on the CLI and therefore logged by CI). The
malformed-pair handling used to embed the pair with ``{pair!r}`` / ``{var!r}``, so a
bare secret passed without ``=``, or an empty-key pair (``=value``), reached stdout
and any traceback.

These tests drive the real CLI (`cli.main`) and the real `deploy.update` /
`_prepare_sdl_content` with a canary VALUE and assert the canary's random body
appears in NO output: stdout, stderr, and the text of any raised exception. The
error may name the position (e.g. ``--env #2``) and the expected shape, never the
value or a prefix/suffix of it.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import sys
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from just_akash.deploy import _prepare_sdl_content, deploy, update

# A minimal SDL that passes validate_sdl and _stamp_run (no placement of ours), so
# the deploy()/update() paths reach the --env validation without a network round-trip.
SDL_YAML = """\
version: "2.0"
services:
  web:
    image: python:3.13-slim
    expose:
      - port: 80
        as: 80
        to:
          - global: true
"""

DEPLOY_FIXTURE = {
    "leases": [
        {
            "provider": {"hostUri": "https://provider.example.com:8443"},
            "status": {"services": {"web": {"ready_replicas": 1, "total": 1}}},
        }
    ]
}


def _body() -> str:
    """A fresh random secret body (24 hex chars, no '='). The part we assert stays out."""
    return secrets.token_hex(12)


def _assert_not_echoed(body: str, *chunks: str) -> None:
    """The secret body must appear in no output, in full or as any 8-char run of it
    (a prefix/suffix echo would still contain an 8-char run of random hex)."""
    text = "".join(chunks)
    assert body not in text, f"secret body echoed in output: {text!r}"
    for i in range(0, len(body) - 8 + 1):
        assert body[i : i + 8] not in text, f"partial secret echoed in output: {text!r}"


def _exc_text(exc: BaseException) -> str:
    args = "".join(a for a in exc.args if isinstance(a, str))
    return f"{str(exc)}\n{args}\n{exc!r}"


def _run_cli(monkeypatch, argv, *, patch_deploy_api: bool = False):
    """Run `just-akash <argv>` with ownership/wallet resolution stubbed out, the way
    test_cli_dispatch does. Returns nothing; main() exits via SystemExit on error."""
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("JUST_AKASH_CHARTER_JSON", raising=False)
    monkeypatch.delenv("JUST_AKASH_CHARTER", raising=False)
    from just_akash.cli import main

    with ExitStack() as stack:
        stack.enter_context(
            patch(
                "just_akash.wallet_pool.select_client_for_dseq",
                side_effect=lambda dseq, *, client_factory: client_factory("test-key"),
            )
        )
        mock_api = stack.enter_context(patch("just_akash.api.AkashConsoleAPI"))
        mock_api.return_value.get_deployment.return_value = DEPLOY_FIXTURE
        # A fake lease-shell transport keeps the inject lease-shell path deterministic and
        # network-free: validate() is True, inject() records without printing. The
        # no-equals cases never reach it (they exit in the validation loop first).
        fake_transport = stack.enter_context(
            patch("just_akash.transport.make_transport")
        )
        fake_transport.return_value.validate.return_value = True
        if patch_deploy_api:
            stack.enter_context(patch("just_akash.deploy.AkashConsoleAPI"))
        return main()


def _sdl_file(tmp_path, name="s.yaml"):
    f = tmp_path / name
    f.write_text(SDL_YAML)
    return str(f)


# ── inject --env ─────────────────────────────────────────────────────────────


class TestInjectEnvValueNotEchoed:
    @pytest.mark.parametrize("transport", ["lease-shell", "ssh"])
    def test_malformed_no_equals_value_not_echoed(self, monkeypatch, capsys, transport):
        """A bare secret (no '=') must not reach the printed error on either transport."""
        body = _body()
        pair = f"bare-{body}"
        argv = ["just-akash", "inject", "--dseq", "123", "--transport", transport, "--env", pair]
        with pytest.raises(SystemExit) as exc:
            _run_cli(monkeypatch, argv)
        assert exc.value.code == 1
        captured = capsys.readouterr()
        text = captured.out + captured.err
        _assert_not_echoed(body, text)
        # The error still names the problem and the expected shape, never the value.
        assert "Invalid --env" in text
        assert "expected KEY=VALUE" in text

    @pytest.mark.parametrize("transport", ["lease-shell", "ssh"])
    @pytest.mark.parametrize(
        "pair_of",
        [
            lambda body: f"=emptykey-{body}",  # empty key
            lambda body: f"NLKEY=nl-{body}\nsecond-line",  # value with a newline
            lambda body: f'QKEY=quotes-{body}"and\x27quote"',  # value with quotes
        ],
    )
    def test_value_shapes_not_echoed_in_output(self, monkeypatch, capsys, transport, pair_of):
        """Empty-key / newline / quote values: whether or not the command errors, none of
        the value may appear on stdout/stderr (it belongs only in the delivered payload)."""
        body = _body()
        pair = pair_of(body)
        argv = ["just-akash", "inject", "--dseq", "123", "--transport", transport, "--env", pair]
        with contextlib.suppress(SystemExit, RuntimeError, OSError):
            _run_cli(monkeypatch, argv)
        captured = capsys.readouterr()
        _assert_not_echoed(body, captured.out, captured.err)


# ── deploy / update --env (deploy.py:1093) ────────────────────────────────────


BAD_ENV = [
    # (label, pair-builder) — each yields a pair whose VALUE carries the body.
    ("no-equals", lambda body: f"bare-{body}"),  # no '=' at all
    ("empty-key", lambda body: f"=emptykey-{body}"),  # '=value'
]


class TestDeployEnvValueNotEchoed:
    @pytest.mark.parametrize("label, pair_of", BAD_ENV)
    def test_prepare_sdl_malformed_env_raises_without_value(self, tmp_path, label, pair_of):
        """The shared SDL preparation (deploy.py:1093) raises; the message must carry the
        position and shape only, never the value or a piece of it."""
        body = _body()
        pair = pair_of(body)
        with pytest.raises(RuntimeError) as exc:
            _prepare_sdl_content(_sdl_file(tmp_path), env_vars=[pair])
        text = _exc_text(exc.value)
        _assert_not_echoed(body, text)
        assert "expected KEY=VALUE" in str(exc.value)

    @pytest.mark.parametrize("label, pair_of", BAD_ENV)
    @patch("just_akash.deploy.AkashConsoleAPI")
    def test_update_malformed_env_raises_without_value(
        self, mock_api, tmp_path, monkeypatch, label, pair_of
    ):
        """`update --env <secret>`: the raised RuntimeError (and any traceback) must not
        carry the value."""
        body = _body()
        pair = pair_of(body)
        monkeypatch.setenv("AKASH_API_KEY", "test-key")
        with pytest.raises(RuntimeError) as exc:
            update(dseq="123", sdl_path=_sdl_file(tmp_path), env_vars=[pair])
        _assert_not_echoed(body, _exc_text(exc.value))
        assert "expected KEY=VALUE" in str(exc.value)

    @pytest.mark.parametrize("label, pair_of", BAD_ENV)
    def test_deploy_malformed_env_raises_without_value(
        self, monkeypatch, capsys, tmp_path, label, pair_of
    ):
        """`deploy --env <secret>` through the real CLI: the printed error must not carry
        the value."""
        body = _body()
        pair = pair_of(body)
        provider = "akash1" + "0" * 38
        argv = [
            "just-akash",
            "deploy",
            "--sdl",
            _sdl_file(tmp_path),
            "--env",
            pair,
            "--provider",
            provider,
        ]
        with pytest.raises(SystemExit) as exc:
            _run_cli(monkeypatch, argv, patch_deploy_api=True)
        assert exc.value.code == 1
        captured = capsys.readouterr()
        text = captured.out + captured.err
        _assert_not_echoed(body, text)
        assert "expected KEY=VALUE" in text


# ── inject --env-file ─────────────────────────────────────────────────────────


class TestInjectEnvFileNotEchoed:
    def test_env_file_malformed_line_not_echoed(self, monkeypatch, capsys, tmp_path):
        """A bare secret line in the env file is delivered, not printed: the value must not
        reach stdout/stderr."""
        body = _body()
        env_file = tmp_path / "secrets.env"
        env_file.write_text(f"bare-{body}\n")
        argv = ["just-akash", "inject", "--dseq", "123", "--env-file", str(env_file)]
        with contextlib.suppress(SystemExit, RuntimeError, OSError):
            _run_cli(monkeypatch, argv)
        captured = capsys.readouterr()
        _assert_not_echoed(body, captured.out, captured.err)

    def test_env_file_unreadable_does_not_echo_content(self, monkeypatch, capsys, tmp_path):
        """An unreadable env file surfaces a filesystem error naming the PATH only; the file
        contents must not appear in the raised error text."""
        body = _body()
        env_file = tmp_path / "secrets.env"
        env_file.write_text(f"hidden-{body}\n")
        try:
            os.chmod(env_file, 0)
        except OSError:
            pytest.skip("could not make the file unreadable")
        if os.access(env_file, os.R_OK):
            pytest.skip("file still readable (privileged user); cannot exercise the error")
        argv = ["just-akash", "inject", "--dseq", "123", "--env-file", str(env_file)]
        with pytest.raises((OSError, SystemExit)) as exc:
            _run_cli(monkeypatch, argv)
        _assert_not_echoed(body, _exc_text(exc.value))
