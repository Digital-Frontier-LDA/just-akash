"""Match a caller's reviewed Akash lease to one active Console shell destination."""

import base64
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import urlsplit


@dataclass(frozen=True)
class ShellLease:
    owner: str
    dseq: str
    gseq: int
    oseq: int
    provider: str

    @classmethod
    def parse(cls, value: str):
        fields = value.split("/")
        if len(fields) != 5:
            raise ValueError("expected OWNER/DSEQ/GSEQ/OSEQ/PROVIDER")
        owner, dseq, group, order, provider = fields
        addresses = (owner, provider)
        if not all(re.fullmatch(r"akash1[ac-hj-np-z02-9]{38}", addr) for addr in addresses):
            raise ValueError("invalid Akash lease address")
        if not re.fullmatch(r"[1-9][0-9]{0,15}", dseq) or int(dseq) > 2**53 - 1:
            raise ValueError("invalid Akash deployment sequence")
        if not all(re.fullmatch(r"[1-9][0-9]{0,9}", s) and int(s) < 2**32 for s in (group, order)):
            raise ValueError("invalid Akash lease sequence")
        return cls(owner, dseq, int(group), int(order), provider)

    def provider_origin(self, client, service: str) -> str:
        from .api import CI_CONSOLE_ORIGIN

        # The CLI's provider proxy is the mainnet Console. Never mix its shell session
        # with another Console's fixture data or bearer.
        if client.base_url != CI_CONSOLE_ORIGIN:
            raise RuntimeError("The expected lease requires the mainnet Console origin.")
        deployment = client.get_deployment(self.dseq)
        rows = deployment.get("leases") if isinstance(deployment, dict) else None
        expected = (self.owner, self.dseq, str(self.gseq), str(self.oseq), self.provider)
        matches = []
        for lease in rows if isinstance(rows, list) else []:
            if not isinstance(lease, dict) or lease.get("state") != "active":
                continue
            identity = lease.get("id")
            fields = ("owner", "dseq", "gseq", "oseq", "provider")
            if (
                isinstance(identity, dict)
                and tuple(str(identity.get(k)) for k in fields) == expected
            ):
                matches.append(lease)
        if len(matches) != 1:
            raise RuntimeError("Expected exactly one active lease matching the supplied identity.")
        lease = matches[0]
        status = lease.get("status")
        services = status.get("services") if isinstance(status, dict) else None
        if not isinstance(services, dict) or service not in services:
            raise RuntimeError("The matched lease has not reported the requested service.")
        registered = client.get_provider(self.provider)
        if not isinstance(registered, dict) or registered.get("owner") != self.provider:
            raise RuntimeError("The provider registry does not identify the expected provider.")
        uri = registered.get("hostUri")
        try:
            if not isinstance(uri, str) or any(ord(c) <= 32 for c in uri) or "\\" in uri:
                raise ValueError()
            parts = urlsplit(uri)
            valid = (
                parts.scheme == "https"
                and parts.hostname
                and parts.username is None
                and parts.password is None
                and parts.port != 0
                and parts.path in ("", "/")
                and not parts.query
                and not parts.fragment
            )
        except ValueError:
            valid = False
        if not valid:
            raise RuntimeError("The matched provider has no verified HTTPS origin.")
        return uri.removesuffix("/")

    def check_grant(self, token: str, requested: dict, ttl: int) -> None:
        """Check Console response scope before forwarding. The provider verifies the JWT signature."""
        try:
            header, payload, signature = token.split(".")
            if not header or not signature:
                raise ValueError()
            raw = base64.b64decode(
                payload + "=" * (-len(payload) % 4), altchars=b"-_", validate=True
            )
            claims = json.loads(raw)
            issued, starts, expires = claims["iat"], claims["nbf"], claims["exp"]
            now = time.time()
            if (
                claims["iss"] != self.owner
                or claims["version"] != "v1"
                or any(type(n) is not int for n in (issued, starts, expires))
                or not issued <= starts < expires
                or starts > now + 30
                or not 0 < expires - issued <= ttl
                or expires <= now
                or json.dumps(claims["leases"], sort_keys=True)
                != json.dumps(requested, sort_keys=True)
            ):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise RuntimeError(
                "Console returned a token outside the expected lease grant."
            ) from None
