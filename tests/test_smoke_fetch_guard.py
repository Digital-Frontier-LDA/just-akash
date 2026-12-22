"""just-akash-817: the ingress fetch in the provider smoke is guarded like #255 and n6p.

`smoke_providers._fetch(uri)` fetches the provider-assigned ingress host (from the
lease status, so provider-controlled) from the CI runner. It only checked the
host[:port] shape, then let urllib connect and follow any 30x, so a provider could
aim its ingress host at, or redirect it into, our CGNAT mesh or private space.
Now the host must resolve public and every redirect is checked (n6p's opener).

Our own providers' ingress names (h4i, h6i, hetzner_hel) resolve to public
addresses only (public DNS, 2026-12-22), so the guard needs no exception.
"""

from __future__ import annotations

import http.server
import ssl
import threading
import urllib.request

import pytest

from just_akash import provider_capacity as pc
from just_akash import smoke_providers as sp


def _resolves_to(ip: str):
    family = 10 if ":" in ip else 2
    return lambda host, *a, **k: [(family, 1, 6, "", (ip, 0))]


@pytest.fixture
def no_network(monkeypatch):
    calls: list[str] = []

    def _record(req, *a, **k):
        calls.append(getattr(req, "full_url", req))
        raise AssertionError(f"a connection was attempted: {calls[-1]}")

    monkeypatch.setattr(urllib.request, "urlopen", _record)
    monkeypatch.setattr(pc._OPENER, "open", _record, raising=False)
    monkeypatch.setattr(sp._SMOKE_OPENER, "open", _record, raising=False)
    return calls


@pytest.mark.parametrize(
    "ip",
    [
        "100.99.2.139",
        "100.64.0.1",
        "10.0.0.5",
        "192.168.1.1",
        "127.0.0.1",
        "169.254.169.254",
        "::ffff:100.99.2.139",
        "::1",
    ],
)
def test_an_ingress_host_resolving_into_non_public_space_is_refused(ip, monkeypatch, no_network):
    monkeypatch.setattr(pc.socket, "getaddrinfo", _resolves_to(ip))
    with pytest.raises(pc.UnsafeProviderURL):
        sp._fetch("lease123.ingress.provider.example.com")
    assert no_network == [], "refused before any connection"


def test_the_refusal_is_a_ValueError_so_callers_keep_failing_closed() -> None:
    # The callers catch (URLError, OSError, ValueError) as "unreachable", keep
    # polling and FAIL at the cap: a refused host must land in that path.
    assert issubclass(pc.UnsafeProviderURL, ValueError)


def test_a_public_ingress_host_is_fetched_through_the_checked_opener(monkeypatch) -> None:
    monkeypatch.setattr(pc.socket, "getaddrinfo", _resolves_to("213.146.212.69"))
    seen: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"baseline-ok"

    def _open(req, *a, **k):
        seen.append(getattr(req, "full_url", req))
        return _Resp()

    monkeypatch.setattr(sp._SMOKE_OPENER, "open", _open, raising=False)
    assert sp._fetch("lease123.ingress.h4i-dedicated.eu-sw-2.digitalfrontier.so") == "baseline-ok"
    assert seen == ["http://lease123.ingress.h4i-dedicated.eu-sw-2.digitalfrontier.so/"]


def test_an_ingress_redirect_into_private_space_is_not_followed(monkeypatch) -> None:
    hits: list[str] = []
    redirect_to: list[str] = []

    class _Hop(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            if self.path == "/":
                self.send_response(302)
                self.send_header("Location", redirect_to[0])
                self.end_headers()
            else:
                body = b"followed"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, *a) -> None:
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), _Hop)
    redirect_to.append(f"http://127.0.0.2:{srv.server_port}/inner")
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    real = pc._is_public_host
    monkeypatch.setattr(pc, "_is_public_host", lambda h: h == "127.0.0.1" or real(h))
    try:
        with pytest.raises(pc.UnsafeProviderURL):
            sp._fetch(f"127.0.0.1:{srv.server_port}", timeout=5)
    finally:
        srv.shutdown()
        srv.server_close()
    assert hits == ["/"], hits


def test_the_ingress_fetch_verifies_tls_certificates() -> None:
    """CodeRabbit on #559: provider_capacity's opener deliberately skips certificate
    checks (capacity endpoints are self-signed and carry no secret). The smoke's
    ingress fetch used plain urlopen, which verifies, so an HTTPS redirect from the
    ingress must still meet a verifying context, and keep n6p's redirect check."""
    opener = sp._SMOKE_OPENER
    assert opener is not pc._OPENER
    handlers = getattr(opener, "handlers")  # noqa: B009 (OpenerDirector's untyped list)
    https = [h for h in handlers if isinstance(h, urllib.request.HTTPSHandler)]
    assert https, "no HTTPS handler"
    for h in https:
        ctx = getattr(h, "_context", None)
        if ctx is not None:
            assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
    assert any(isinstance(h, pc._CheckedRedirects) for h in handlers)


def test_the_ingress_fetch_does_not_use_the_unverified_capacity_opener(monkeypatch) -> None:
    monkeypatch.setattr(pc.socket, "getaddrinfo", _resolves_to("213.146.212.69"))

    def _unverified(*a, **k):
        raise AssertionError("the smoke fetched through the non-verifying capacity opener")

    monkeypatch.setattr(pc._OPENER, "open", _unverified, raising=False)

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"marker"

    monkeypatch.setattr(sp._SMOKE_OPENER, "open", lambda req, timeout=None: _Resp(), raising=False)
    assert sp._fetch("lease123.ingress.provider.example.com") == "marker"
