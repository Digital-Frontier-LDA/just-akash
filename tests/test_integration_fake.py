"""End-to-end integration tests against a local fake Akash (HTTP + WebSocket).

These drive the REAL CLI through ``cli.main`` against the in-process
``FakeAkash`` (tests/_fake_akash.py): real urllib HTTP to a localhost Console
stub, real websockets lease-shell frames to a localhost provider-proxy stub, no
credentials, no network. The frame protocol, JWT fetch, API request shaping, and
CLI dispatch all run unmodified — see _fake_akash.py for the three TLS-bypass
seams (the only things patched).
"""

import sys
from unittest.mock import patch

import pytest


def _run_cli(args: list[str]):
    # Patch sys.argv (not bare assignment) so it is always restored, even when
    # cli.main raises SystemExit — a leak would make later tests order-dependent.
    with patch.object(sys, "argv", args):
        from just_akash.cli import main

        return main()


@pytest.fixture
def fake_akash(monkeypatch):
    import just_akash.transport as transport
    import just_akash.transport.lease_shell as lease_shell
    from tests._fake_akash import FakeAkash

    fa = FakeAkash()

    # Seam 1 — the transport's internal API client defaults to the REAL Console
    # URL (hardcoded in TransportConfig.console_url, not env-overridable). Inject
    # the stub URL when the CLI builds a transport.
    real_make = transport.make_transport

    def _make(name, **kw):
        kw.setdefault("console_url", fa.console_url)
        return real_make(name, **kw)

    monkeypatch.setattr(transport, "make_transport", _make)

    # Seam 2 — redirect the lease-shell socket to the local ws:// stub (the real
    # _get_proxy_ws_url rejects plaintext by design).
    monkeypatch.setattr(
        lease_shell.LeaseShellTransport, "_get_proxy_ws_url", lambda self: fa.proxy_url
    )

    # Seam 3 — the production connect() always passes ssl=, which ws:// rejects.
    real_connect = lease_shell.connect

    def _connect(url, **kw):
        if str(url).startswith("ws://"):
            kw.pop("ssl", None)
        return real_connect(url, **kw)

    monkeypatch.setattr(lease_shell, "connect", _connect)

    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.setenv("AKASH_CONSOLE_URL", fa.console_url)
    try:
        yield fa
    finally:
        fa.stop()


class TestExecEndToEnd:
    def test_echo_round_trip(self, fake_akash, capsys):
        with pytest.raises(SystemExit) as exc:
            _run_cli(["just-akash", "exec", "--dseq", "1234", "echo hello world"])
        assert exc.value.code == 0
        assert "hello world" in capsys.readouterr().out

    def test_propagates_remote_exit_code(self, fake_akash):
        with pytest.raises(SystemExit) as exc:
            _run_cli(["just-akash", "exec", "--dseq", "1234", "false"])
        assert exc.value.code == 1

    def test_failure_frame_exits_one(self, fake_akash, capsys):
        fake_akash.shell.failure_message = "container out of memory"
        with pytest.raises(SystemExit) as exc:
            _run_cli(["just-akash", "exec", "--dseq", "1234", "echo hi"])
        assert exc.value.code == 1

    def test_closed_without_result_now_errors_not_exit_zero(self, fake_akash):
        """Regression for the silent false-success fix (ed7a26a): a proxy that
        closes cleanly WITHOUT a result frame must surface exit 1, not exit 0."""
        fake_akash.shell.close_without_result = True
        with pytest.raises(SystemExit) as exc:
            _run_cli(["just-akash", "exec", "--dseq", "1234", "echo hi"])
        assert exc.value.code == 1


class TestInjectEndToEnd:
    def test_inject_then_cat_round_trip(self, fake_akash, capsys):
        """The lease-shell secrets round-trip that regressed silently in v1.29.0
        (the head -c path wrote EMPTY files): inject writes the secret over the
        proxy, and a subsequent ``cat`` reads it back through the real transport."""
        rc = _run_cli(["just-akash", "inject", "--dseq", "1234", "--env", "SECRET=s3cret"])
        assert rc is None  # success path does not sys.exit
        assert "Injected 1 secret" in capsys.readouterr().out

        with pytest.raises(SystemExit) as exc:
            _run_cli(["just-akash", "exec", "--dseq", "1234", "cat /run/secrets/.env"])
        assert exc.value.code == 0
        assert "s3cret" in capsys.readouterr().out

    def test_inject_empty_content_round_trip(self, fake_akash, capsys):
        """Empty content: no stdin, but the same ready/completion markers (#67)."""
        rc = _run_cli(["just-akash", "inject", "--dseq", "1234", "--env", "EMPTY="])
        assert rc is None
        assert "Injected 1 secret" in capsys.readouterr().out

    def test_inject_does_not_log_the_payload_at_debug(self, fake_akash, caplog):
        """AKASH_DEBUG=1 turns on DEBUG logging, and the websockets library logs every
        outgoing frame at DEBUG. The stdin frame carries the payload, so the real
        library (not a stub) must not log it (#67)."""
        import base64
        import logging

        caplog.set_level(logging.DEBUG)
        probe = "LOGPROBE_" + "q7" * 20
        rc = _run_cli(["just-akash", "inject", "--dseq", "1234", "--env", f"S={probe}"])
        assert rc is None
        frame = bytes([104]) + f"S={probe}\n".encode()
        b64 = base64.b64encode(frame).decode()
        # The fake provider's own websockets server logs what it RECEIVES; that is the
        # stand-in for the provider's side, not this process's client, so skip it.
        text = "\n".join(
            r.getMessage() for r in caplog.records if not r.name.startswith("websockets.server")
        )
        assert any(r.name.startswith("websockets.server") for r in caplog.records), (
            "DEBUG frame logging was not active, so this test would prove nothing"
        )
        assert probe not in text
        for i in range(0, len(b64) - 12, 6):
            assert b64[i : i + 12] not in text, "the stdin frame was logged"
