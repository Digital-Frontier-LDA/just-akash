"""just-akash-n6p: every redirect a provider answers with is checked again.

#558 checks the provider-advertised URL with `_require_safe_url` before the fetch,
but urllib's default opener follows http/https 30x responses without re-checking,
so a provider could answer `302 Location: http://100.99.2.139/` (our mesh) and the
fetch would follow it. Every redirect target must pass the same guard.
"""

from __future__ import annotations

import http.client
import http.server
import io
import threading
import urllib.request

import pytest

from just_akash import provider_capacity as pc


def _redirect(newurl: str):
    handler = pc._CheckedRedirects()
    req = urllib.request.Request("https://provider.example.com:8443/status")
    return handler.redirect_request(
        req, io.BytesIO(b""), 302, "Found", http.client.HTTPMessage(), newurl
    )


@pytest.mark.parametrize(
    "target",
    [
        "http://100.99.2.139/",  # CGNAT: the NetBird mesh
        "http://100.64.0.1:8443/status",  # CGNAT lower edge
        "http://10.0.0.5/",  # private
        "http://192.168.1.1/",  # private
        "http://127.0.0.1:8080/",  # loopback
        "http://169.254.169.254/latest/meta-data/",  # link-local (cloud metadata)
        "http://[::ffff:100.99.2.139]/",  # IPv4-mapped CGNAT
        "http://[::1]/",  # IPv6 loopback
        "file:///etc/passwd",  # a non-http scheme
    ],
)
def test_a_redirect_to_a_non_public_target_is_refused(target: str) -> None:
    with pytest.raises(pc.UnsafeProviderURL):
        _redirect(target)


@pytest.mark.parametrize(
    "target",
    [
        "http://127.0.0.1@provider2.example.com/",  # guard would read the public host
        "http://user@provider2.example.com/",
        "https://provider2.example.com@100.99.2.139/",
        # urllib percent-decodes the authority before it connects (Request._parse),
        # so an encoded host is a different target than the one the guard checks.
        "http://x%40attacker.tld/",
        "http://%31%30%30.99.2.139/",  # urllib connects to 100.99.2.139
        "http://100.99.2.139%2f.provider2.example.com/",
    ],
)
def test_a_url_carrying_userinfo_is_refused(target: str, monkeypatch) -> None:
    # urlparse(...).hostname drops userinfo but urllib connects to the netloc with it,
    # so the guard's approval would not describe the real connect target. A provider
    # URL never needs credentials in it: refuse any userinfo outright.
    monkeypatch.setattr(
        pc.socket,
        "getaddrinfo",
        lambda host, *a, **k: [(2, 1, 6, "", ("8.8.8.8", 0))],
    )
    with pytest.raises(pc.UnsafeProviderURL):
        pc._require_safe_url(target)
    with pytest.raises(pc.UnsafeProviderURL):
        _redirect(target)


def _resolver_like_the_real_one(host, *a, **k):
    # IP literals resolve to themselves, valid DNS names to a public address, and
    # anything else (a name holding "@", "%" or "/") fails as a real resolver does.
    import ipaddress
    import re
    import socket

    try:
        ip = ipaddress.ip_address(host)
        return [(10 if ip.version == 6 else 2, 1, 6, "", (str(ip), 0))]
    except ValueError:
        pass
    if re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.?", host or ""):
        return [(2, 1, 6, "", ("8.8.8.8", 0))]
    raise socket.gaierror(f"cannot resolve {host!r}")


@pytest.mark.parametrize(
    "target",
    [
        "http://%31%30%30.99.2.139/",  # dialled as 100.99.2.139
        "http://%31%30.0.0.5/",  # dialled as 10.0.0.5
        "http://100.99.2.139@provider2.example.com/",  # dialled as "100.99.2.139@provider2..."
        "http://x%40provider2.example.com/",  # dialled as "x@provider2.example.com"
    ],
)
def test_the_dialled_host_is_checked_even_without_the_denylist(target: str, monkeypatch) -> None:
    # Check what urllib dials, not what urlparse parsed: with the %/@ denylist
    # switched off, the Request's own host must still be refused, directly and on
    # a redirect (D-20261222-059).
    monkeypatch.setattr(pc, "_authority_is_plain", lambda netloc: True)
    monkeypatch.setattr(pc.socket, "getaddrinfo", _resolver_like_the_real_one)
    with pytest.raises(pc.UnsafeProviderURL):
        pc._require_safe_request(urllib.request.Request(target))
    with pytest.raises(pc.UnsafeProviderURL):
        _redirect(target)


def test_get_json_checks_the_request_it_opens(monkeypatch) -> None:
    monkeypatch.setattr(pc, "_authority_is_plain", lambda netloc: True)
    monkeypatch.setattr(pc.socket, "getaddrinfo", _resolver_like_the_real_one)
    opened: list[str] = []
    monkeypatch.setattr(pc._OPENER, "open", lambda req, *a, **k: opened.append(req.full_url))
    # The parsed host (provider2.example.com) is public, so only the dialled-host
    # check ("100.99.2.139@provider2.example.com") can stop this one.
    with pytest.raises(pc.UnsafeProviderURL):
        pc._get_json("http://100.99.2.139@provider2.example.com/status", timeout=5)
    assert opened == []


def test_a_redirect_to_a_public_target_is_followed(monkeypatch) -> None:
    monkeypatch.setattr(
        pc.socket,
        "getaddrinfo",
        lambda host, *a, **k: [(2, 1, 6, "", ("8.8.8.8", 0))],
    )
    new = _redirect("https://provider2.example.com:8443/status")
    assert new is not None
    assert new.full_url == "https://provider2.example.com:8443/status"


def test_get_json_does_not_follow_a_redirect_into_private_space(monkeypatch) -> None:
    """End to end: a real 302 from a local server to a loopback port is refused.

    The first URL is let through by allowing exactly its host; the redirect
    target goes through the real guard, so a follow would be an unchecked hop.
    """

    hits: list[str] = []
    redirect_to: list[str] = []

    class _Hop(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            hits.append(self.path)
            if self.path == "/status":
                self.send_response(302)
                self.send_header("Location", redirect_to[0])
                self.end_headers()
            else:
                body = b'{"followed": true}'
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
            pc._get_json(f"http://127.0.0.1:{srv.server_port}/status", timeout=5)
    finally:
        srv.shutdown()
        srv.server_close()
    assert hits == ["/status"], hits
