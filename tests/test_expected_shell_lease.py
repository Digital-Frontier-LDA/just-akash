"""The Console grant and provider route must identify the same active lease."""

import base64
from copy import deepcopy
import json
import sys
import time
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
    monkeypatch.setattr(client, "get_deployment", lambda dseq: {"leases": [first, row()]})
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
    monkeypatch.setattr(cli, "_resolve_deployment_client", lambda d: (client, d))
    monkeypatch.setattr("just_akash.transport.lease_shell.CIConsoleAPI", lambda key: client)
    monkeypatch.setattr(cli, "_require_ssh", lambda *args: pytest.fail("unexpected SSH"))

    def observe(transport, *args):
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
    monkeypatch.setattr(sys, "argv", argv + (["hostname"] if command == "exec" else []))
    if command == "exec":
        with pytest.raises(SystemExit) as result:
            cli.main()
        assert result.value.code == 0
    else:
        cli.main()
    assert len(grants) == 1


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
