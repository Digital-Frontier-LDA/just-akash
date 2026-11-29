"""The Console grant and provider route must identify the same active lease."""

import base64
import json
import sys
import time
from copy import deepcopy
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from just_akash import cli
from just_akash.api import CIConsoleAPI
from just_akash.shell_target import ShellLease
from just_akash.transport import LeaseShellTransport
from tests._creds import fake_api_key

OWNER = "akash1" + "q" * 38
PROVIDER = "akash1" + "f" * 38
LEASE = f"{OWNER}/1870000000000/3/2/{PROVIDER}"
TARGET = ShellLease.parse(LEASE)
SERVICE = "inference-router"
ORIGIN = "https://winning.example:8443"


def row():
    return {
        "id": {"owner": OWNER, "dseq": TARGET.dseq, "gseq": 3, "oseq": "2", "provider": PROVIDER},
        "state": "active",
        "status": {"services": {SERVICE: {"replicas": 1}}},
        "provider": {"hostUri": "https://stale.example"},
    }


def encoded_token(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"fixture.{payload}.fixture"


@pytest.mark.parametrize("command", ["exec", "connect"])
def test_cli_uses_the_same_winning_tuple_for_the_grant_and_provider(command, monkeypatch):
    client = CIConsoleAPI(fake_api_key())
    first = row()
    first["id"]["gseq"] = 1
    monkeypatch.setattr(
        client,
        "get_deployment",
        lambda dseq: {
            "deployment": {"id": {"owner": OWNER, "dseq": dseq}},
            "leases": [first, row()],
        },
    )
    monkeypatch.setattr(
        client, "get_provider", lambda provider: {"hostUri": ORIGIN, "owner": provider}
    )
    grants = []

    def respond(method, path, body):
        assert (method, path) == ("POST", "/v1/create-jwt-token")
        grant = body["data"]["leases"]
        grants.append(grant)
        now = int(time.time())
        assert body["data"]["ttl"] == 300
        return {
            "data": {
                "token": encoded_token(
                    {
                        "version": "v1",
                        "iss": OWNER,
                        "iat": now,
                        "nbf": now,
                        "exp": now + 300,
                        "leases": grant,
                    }
                )
            }
        }

    monkeypatch.setattr(client, "_request", respond)
    other = Mock(api_key=fake_api_key())
    other.get_deployment.return_value = {
        "deployment": {"id": {"dseq": TARGET.dseq, "owner": PROVIDER}}
    }
    monkeypatch.setattr(
        "just_akash.wallet_pool.configured_api_keys", lambda: [other.api_key, client.api_key]
    )
    monkeypatch.setattr(
        "just_akash.api.CIConsoleAPI", lambda key: other if key == other.api_key else client
    )
    monkeypatch.delenv("AKASH_CONSOLE_URL", raising=False)
    monkeypatch.setattr("just_akash.transport.lease_shell.CIConsoleAPI", lambda key: client)
    monkeypatch.setattr(cli, "_require_ssh", lambda *args: pytest.fail("unexpected SSH"))

    def observe(transport, *args):
        assert transport._config.single_attempt is (command == "exec")
        assert transport._fetch_jwt()
        expected = {
            "access": "granular",
            "permissions": [
                {
                    "provider": PROVIDER,
                    "access": "granular",
                    "deployments": [
                        {
                            "dseq": int(TARGET.dseq),
                            "gseq": 3,
                            "oseq": 2,
                            "services": [SERVICE],
                            "scope": ["shell"],
                        }
                    ],
                }
            ],
        }
        assert grants == [expected]
        url = urlsplit(transport._build_provider_shell_url("hostname"))
        assert f"{url.scheme}://{url.netloc}" == ORIGIN
        assert url.path == f"/lease/{TARGET.dseq}/3/2/shell"
        assert parse_qs(url.query)["service"] == [SERVICE]
        assert parse_qs(url.query)["podIndex"] == ["0"]
        assert urlsplit(transport._build_shell_url_sh_c("hostname")).path == url.path
        return 0

    monkeypatch.setattr(LeaseShellTransport, command, observe)
    argv = ["just-akash", command, "--expected-lease", LEASE, "--service", SERVICE]
    if command == "exec":
        argv.extend(["--single-attempt", "hostname"])
    monkeypatch.setattr(sys, "argv", argv)
    if command == "exec":
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == 0
    else:
        cli.main()
    assert len(grants) == 1
    other.get_deployment.assert_called_once_with(TARGET.dseq)


@pytest.mark.parametrize(
    "fault",
    [
        "closed",
        "other owner",
        "other provider",
        "other dseq",
        "other group",
        "other order",
        "duplicate",
        "missing service",
        "wrong console",
        "missing registry",
        "wrong registry owner",
        "plain http",
        "uri credentials",
        "empty query",
        "empty fragment",
    ],
)
def test_mismatch_stops_before_shell(fault):
    live = row()
    rows = [live]
    client = Mock(base_url="https://console-api.akash.network")
    origin = ORIGIN
    if fault == "closed":
        live["state"] = "closed"
    elif fault.startswith("other "):
        field = {"other group": "gseq", "other order": "oseq"}.get(fault, fault.split()[1])
        live["id"][field] = "changed"
    elif fault == "duplicate":
        rows.append(deepcopy(live))
    elif fault == "missing service":
        live["status"]["services"] = {}
    elif fault == "wrong console":
        client.base_url = "http://localhost:3000"
    elif fault == "missing registry":
        origin = None
    elif fault == "plain http":
        origin = "http://winning.example"
    elif fault == "uri credentials":
        origin = "https://hidden@winning.example"
    elif fault == "empty query":
        origin = ORIGIN + "?"
    elif fault == "empty fragment":
        origin = ORIGIN + "#"
    client.get_deployment.return_value = {"leases": rows}
    client.get_provider.return_value = {
        "owner": OWNER if fault == "wrong registry owner" else PROVIDER,
        "hostUri": origin,
    }
    with pytest.raises(RuntimeError):
        TARGET.provider_origin(client, SERVICE)
    client.create_jwt.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "different owner",
        "extra service",
        "wrong tuple",
        "bool sequence",
        "wrong scope",
        "full",
        "expired",
        "overlong",
        "future start",
        "malformed",
    ],
)
def test_unexpected_returned_token_is_withheld(fault):
    now = int(time.time())
    grant = {
        "access": "granular",
        "permissions": [
            {
                "provider": PROVIDER,
                "access": "granular",
                "deployments": [
                    {
                        "dseq": int(TARGET.dseq),
                        "gseq": 3,
                        "oseq": 1,
                        "scope": ["shell"],
                        "services": [SERVICE],
                    }
                ],
            }
        ],
    }
    claims = {
        "version": "v1",
        "iss": OWNER,
        "iat": now,
        "nbf": now,
        "exp": now + 300,
        "leases": deepcopy(grant),
    }
    deployment = claims["leases"]["permissions"][0]["deployments"][0]
    if fault == "different owner":
        claims["iss"] = PROVIDER
    elif fault == "extra service":
        deployment["services"].append("different")
    elif fault == "wrong tuple":
        deployment["gseq"] = 1
    elif fault == "bool sequence":
        deployment["oseq"] = True
    elif fault == "wrong scope":
        deployment["scope"] = ["logs"]
    elif fault == "full":
        claims["leases"] = {"access": "full"}
    elif fault == "expired":
        claims.update(iat=now - 600, nbf=now - 600, exp=now - 300)
    elif fault == "overlong":
        claims["exp"] = now + 301
    elif fault == "future start":
        claims["nbf"] = now + 120
    token = "invalid-fixture" if fault == "malformed" else encoded_token(claims)
    with pytest.raises(RuntimeError, match="outside the expected lease grant") as stopped:
        TARGET.check_grant(token, grant, 300)
    assert token not in str(stopped.value)


def test_console_override_stops_before_any_credential_lookup(monkeypatch, capsys):
    monkeypatch.setenv("AKASH_CONSOLE_URL", "http://127.0.0.1:9090")
    monkeypatch.setattr(
        "just_akash.wallet_pool.configured_api_keys", lambda: pytest.fail("looked up keys")
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["just-akash", "exec", "--expected-lease", LEASE, "--service", SERVICE, "hostname"],
    )
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 1
    assert "mainnet Console" in capsys.readouterr().err


@pytest.mark.parametrize(
    "frame",
    [
        bytes([103]) + b"private-fixture-marker",
        bytes([102]) + b'{"private-fixture-marker":true}',
        bytes([102]) + b'{"exit_code":256}',
        bytes([102]) + b'{"exit_code":-256}',
        json.dumps({"type": "error", "message": "private-fixture-marker"}),
    ],
)
def test_qualified_shell_withholds_error_frame_and_debug_payloads(frame):
    from just_akash.transport import TransportConfig

    config = TransportConfig(
        dseq=TARGET.dseq, api_key=fake_api_key(), service_name=SERVICE, expected_lease=TARGET
    )
    transport = LeaseShellTransport(config)
    ws = Mock()
    ws.recv.return_value = frame
    with pytest.raises(RuntimeError) as stopped:
        transport._recv_proxy_message(ws)
    assert "private-fixture-marker" not in str(stopped.value)
    assert transport._ws_log_options()["logger"].disabled


def test_duplicate_result_and_handshake_error_cannot_certify_exact_read(monkeypatch):
    from websockets.exceptions import InvalidHandshake

    from just_akash.transport import TransportConfig

    transport = LeaseShellTransport(
        TransportConfig(
            dseq=TARGET.dseq,
            api_key=fake_api_key(),
            service_name=SERVICE,
            expected_lease=TARGET,
        )
    )
    ws = Mock()
    ws.recv.side_effect = [bytes([102]) + json.dumps({"exit_code": n}).encode() for n in (1, 0)]
    with pytest.raises(RuntimeError, match="multiple result"):
        transport._pump_frames(ws)
    monkeypatch.setattr(
        "just_akash.transport.lease_shell.connect",
        Mock(side_effect=InvalidHandshake("private-fixture-marker")),
    )
    with (
        pytest.raises(RuntimeError, match="exact lease shell connection failed") as stopped,
        transport._connection("wss://fixture.invalid"),
    ):
        pytest.fail("failed handshake was accepted")
    assert "private-fixture-marker" not in str(stopped.value)
