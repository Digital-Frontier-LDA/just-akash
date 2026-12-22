"""In-process fake of the Akash Console HTTP API + provider-proxy WebSocket.

Lets the full just-akash CLI run end-to-end in pytest WITHOUT credentials or
network: real ``urllib`` HTTP hits a localhost Console stub, and the real
``websockets`` lease-shell client exchanges real proxy-envelope frames with a
localhost WS stub that interprets a tiny shell command set.

This is an INTEGRATION harness, not a mock farm: ``api._request``, the JWT fetch,
the binary frame protocol (codes 100/102/103), ``_decode_payload``, and
``_pump_frames`` all run for real. The only seams bypass production TLS guards
(both of which are themselves unit-tested):

  * ``LeaseShellTransport._get_proxy_ws_url`` is redirected to the local ``ws://``
    stub (the real method rejects plaintext — a security guard, not logic).
  * ``lease_shell.connect`` strips its mandatory ``ssl=`` for ``ws://`` (the real
    client always passes a TLS context).

Nothing about the frame protocol, the API request/response shaping, or the CLI
dispatch is mocked.
"""

from __future__ import annotations

import base64
import json
import re
import shlex
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from websockets.sync.server import serve

# Frame codes — mirror just_akash/transport/lease_shell.
_STDOUT = 100
_RESULT = 102
_FAILURE = 103
_STDIN = 104

# A provider address of the shape the Console's JWT schema accepts (^akash1[a-z0-9]{38}$):
# the strict JWT check below refuses any other, as the real one does.
_PROVIDER = "akash1fakeprovider00000000000000000000000000"
_HOST_URI = "https://provider.fake:8443"
#: The account behind the fake API key, and the Console user it belongs to.
FAKE_OWNER = "akash1fakeowner00000000000000000000000000000"
# account_address()'s wallet-wide identity probe (1tm.15), and the token a wallet key gets
# for it: only its ``iss`` claim is ever read.
WALLET_WIDE_PROBE = {"data": {"ttl": 300, "leases": {"access": "scoped", "scope": ["shell"]}}}
WALLET_PROBE_TOKEN = (
    "head."
    + base64.urlsafe_b64encode(json.dumps({"iss": FAKE_OWNER}).encode()).decode().rstrip("=")
    + ".sig"
)
#: What the fake answers a granular grant it accepts: a JWT whose iss is the wallet,
#: as the live Console's is, so account_address(dseq)'s status-token read can use it.
GRANULAR_TOKEN = (
    "head."
    + base64.urlsafe_b64encode(json.dumps({"iss": FAKE_OWNER, "granular": True}).encode())
    .decode()
    .rstrip("=")
    + ".sig"
)
FAKE_USER_ID = "00000000-0000-4000-8000-00000000f00d"

#: openmix-q2mfu: what the live Console answered on 2026-11-19 (df-cicd akash-lease runs
#: 44522018790 and 44522346315) to the dseq-0 owner probe (a top-level ``scoped`` grant):
#: HTTP 403 with this message. The job log records the status and the message only, so
#: the fake answers with exactly those and nothing it would have to invent.
JWT_REFUSED_STATUS = 403
JWT_REFUSED_BODY = {"message": "Name the deployments the token is for"}
_JWT_SCOPES = frozenset(
    {
        "send-manifest",
        "get-manifest",
        "logs",
        "shell",
        "events",
        "status",
        "restart",
        "hostname-migrate",
        "ip-migrate",
        "attestation",
    }
)
_ADDRESS_RE = re.compile(r"akash1[a-z0-9]{38}")


def granular_names_its_deployments(body: dict) -> bool:
    """True only for the one JWT body a project-limited key may mint: ``granular``, every
    permission ``granular`` and naming its deployments one by one (dseq >= 1, a scope, the
    services), in the Console schema's exact shape (no extra keys). Anything else -- the
    top-level ``scoped`` grant, a provider-wide ``scoped`` or ``full`` permission, a
    deployment entry without a dseq -- is what the live Console refused with 403."""
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, dict) or set(data) != {"ttl", "leases"}:
        return False
    ttl, leases = data["ttl"], data["leases"]
    if type(ttl) is not int or ttl <= 0 or not isinstance(leases, dict):
        return False
    if set(leases) != {"access", "permissions"} or leases["access"] != "granular":
        return False
    permissions = leases["permissions"]
    if not isinstance(permissions, list) or not permissions:
        return False
    for perm in permissions:
        if not isinstance(perm, dict) or set(perm) != {"provider", "access", "deployments"}:
            return False
        provider = perm["provider"]
        if perm["access"] != "granular" or not isinstance(provider, str):
            return False
        if not _ADDRESS_RE.fullmatch(provider):
            return False
        deployments = perm["deployments"]
        if not isinstance(deployments, list) or not deployments:
            return False
        for dep in deployments:
            if not isinstance(dep, dict) or not {"dseq", "scope", "services"} <= set(dep):
                return False
            if not set(dep) <= {"dseq", "gseq", "oseq", "scope", "services"}:
                return False
            if type(dep["dseq"]) is not int or dep["dseq"] < 1:
                return False
            for seq in ("gseq", "oseq"):
                if seq in dep and (type(dep[seq]) is not int or dep[seq] < 0):
                    return False
            scope, services = dep["scope"], dep["services"]
            if not isinstance(scope, list) or not scope:
                return False
            if not all(isinstance(s, str) and s in _JWT_SCOPES for s in scope):
                return False
            if not isinstance(services, list) or not services:
                return False
            if not all(isinstance(s, str) and s for s in services):
                return False
    return True


class FakeShell:
    """A tiny command interpreter backing the fake provider-proxy.

    Enough to exercise exec / inject / readback round-trips: argv
    ``echo``/``cat``/``mkdir``/``chmod``/``true``/``false``, and ``sh -c`` scripts
    covering the inject write (the stdin form ``printf <ready>; umask 077; head -c N >
    path && …``, fed by 104 frames, see FakeProviderProxy; and the legacy
    ``echo <b64> | base64 -d > path``) and a bare ``cat <path>``.
    ``script_overrides`` returns canned stdout for any script containing a known
    substring.
    """

    def __init__(self) -> None:
        self.fs: dict[str, bytes] = {}
        # File modes the inject write left (#67): set to 0o600 only by a write that was
        # made private (umask 077, then ": > path && chmod 600 path") before any byte.
        self.modes: dict[str, int] = {}
        self.script_overrides: dict[str, bytes] = {}
        # Regression knobs (off by default):
        # close_without_result: proxy closes with NO result frame (the closed-lease
        #   silent-success path — must surface as an error, not exit 0).
        # failure_message: proxy sends a failure(103) frame with this text.
        self.close_without_result = False
        self.failure_message: str | None = None

    def run_argv(self, argv: list[str]) -> tuple[bytes, int]:
        if not argv:
            return b"", 0
        cmd, args = argv[0], argv[1:]
        if cmd == "echo":
            return (" ".join(args) + "\n").encode(), 0
        if cmd == "cat":
            if not args:
                return b"", 1
            return self.fs.get(args[0], b""), 0
        if cmd in ("mkdir", "chmod", "touch", "ls", "test"):
            return b"", 0
        if cmd == "true":
            return b"", 0
        if cmd == "false":
            return b"", 1
        return b"", 0  # permissive stub: unknown argv succeeds silently

    _B64_WRITE = re.compile(r"echo\s+([A-Za-z0-9+/=]+)\s*\|\s*base64\s+-d\s*>\s*(\S+)")

    def run_script(self, script: str) -> tuple[bytes, int]:
        for needle, stdout in self.script_overrides.items():
            if needle in script:
                return stdout, 0
        m = self._B64_WRITE.search(script)  # inject write
        if m:
            try:
                self.fs[m.group(2)] = base64.b64decode(m.group(1))
            except Exception:
                return b"", 1
            return b"", 0
        m2 = re.match(r"\s*cat\s+(\S+)\s*$", script)  # bare cat via sh -c
        if m2:
            return self.fs.get(m2.group(1), b""), 0
        return b"", 0  # mkdir/chmod/noop scripts succeed silently


class FakeProviderProxy:
    """WebSocket stub speaking the Console provider-proxy envelope protocol."""

    def __init__(self, shell: FakeShell) -> None:
        self.shell = shell
        self._server = None
        self.port = 0

    def _handle(self, conn) -> None:  # noqa: ANN001 (websockets calls this)
        try:
            raw = conn.recv(timeout=5)
        except Exception:
            return
        try:
            url = json.loads(raw).get("url", "") if isinstance(raw, str) else ""
        except Exception:
            url = ""
        argv, script = _parse_connect_url(url)

        if self.shell.failure_message is None and not self.shell.close_without_result:
            m = self._STDIN_WRITE.search(script or "")
            self._script = script or ""
            if m:  # #67: the inject write is fed over stdin, after the ready marker
                self._stdin_write(conn, m.group(1), int(m.group(2)), m.group(3))
                return
            r = self._READY.search(self._script)
            if r:  # a marker-wrapped command with no stdin (the empty write)
                e = re.search(r": > ('(?:[^']|'\"'\"')*'|\S+)", self._script)
                ok = e is not None and _private_write(self._script, e.group(1), 0)
                if ok and e is not None:
                    path = shlex.split(e.group(1))[0]
                    self.shell.fs[path] = b""
                    self.shell.modes[path] = 0o600
                conn.send(_envelope(bytes([_STDOUT]) + (r.group(1) + "\n").encode()))
                done = self._DONE.search(self._script)
                if done and ok:
                    conn.send(_envelope(bytes([_STDOUT]) + (done.group(1) + "\n").encode()))
                rc = 0 if ok else 1
                conn.send(_envelope(bytes([_RESULT]) + json.dumps({"exit_code": rc}).encode()))
                return

        if self.shell.failure_message is not None:
            conn.send(_envelope(bytes([_FAILURE]) + self.shell.failure_message.encode()))
            return
        if self.shell.close_without_result:
            return  # close immediately, no result frame
        stdout, rc = (
            self.shell.run_script(script) if script is not None else self.shell.run_argv(argv)
        )
        if stdout:
            conn.send(_envelope(bytes([_STDOUT]) + stdout))
        conn.send(_envelope(bytes([_RESULT]) + json.dumps({"exit_code": rc}).encode()))
        # Returning closes the connection — the normal terminator.

    _STDIN_WRITE = re.compile(
        r"printf '%s\\n' (JA_STDIN_READY_[0-9a-f]+);.*?head -c (\d+) > ('(?:[^']|'\"'\"')*'|\S+)"
    )
    _DONE = re.compile(r"(JA_STDIN_DONE_[0-9a-f]+)")
    _READY = re.compile(r"printf '%s\\n' (JA_STDIN_READY_[0-9a-f]+);")
    # Like a real provider, stdin that arrives before the exec stream is attached is
    # lost: the fake attaches (and prints the ready marker) only after this delay.
    ATTACH_DELAY_S = 0.3

    def _stdin_write(self, conn, token: str, want: int, path: str) -> None:  # noqa: ANN001
        deadline = time.monotonic() + self.ATTACH_DELAY_S
        while (left := deadline - time.monotonic()) > 0:  # not attached yet: drop it
            try:
                conn.recv(timeout=left)
            except TimeoutError:
                break
            except Exception:
                return
        conn.send(_envelope(bytes([_STDOUT]) + (token + "\n").encode()))
        data = b""
        while len(data) < want:
            try:
                raw = conn.recv(timeout=5)
            except Exception:
                return  # never fed: close with no result, which the client must surface
            frame = base64.b64decode(json.loads(raw).get("data", ""))
            if frame[:1] == bytes([_STDIN]):
                data += frame[1:]
        # Like the real command: refused unless made private first and size-checked.
        rc = 0 if len(data) == want and _private_write(self._script, path, want) else 1
        if rc == 0:
            self.shell.fs[shlex.split(path)[0]] = data[:want]
            self.shell.modes[shlex.split(path)[0]] = 0o600
        done = self._DONE.search(self._script)
        if rc == 0 and done:
            conn.send(_envelope(bytes([_STDOUT]) + (done.group(1) + "\n").encode()))
        conn.send(_envelope(bytes([_RESULT]) + json.dumps({"exit_code": rc}).encode()))

    def start(self) -> None:
        self._server = serve(self._handle, "127.0.0.1", 0, close_timeout=2)
        self.port = self._server.socket.getsockname()[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()


def _private_write(script: str, path: str, want: int) -> bool:
    """Whether an inject write script makes ``path`` private before any byte and, for
    a payload, checks the byte count: umask 077, then ": > path && chmod 600 path",
    then (want > 0) "head -c want > path" and the wc -c check. Anything less is the
    regression the fake must refuse, not quietly accept (#67)."""
    empty, chmod = f": > {path}", f"chmod 600 {path}"
    steps = ["umask 077", f"{empty} && {chmod}"]
    if want:
        steps += [f"head -c {want} > {path}", f"wc -c < {path}", f'= "{want}" ]']
    at = 0
    for step in steps:
        i = script.find(step, at)
        if i < 0:
            return False
        at = i + len(step)
    return True


def _envelope(frame: bytes) -> str:
    return json.dumps({"type": "websocket", "message": base64.b64encode(frame).decode()})


def _parse_connect_url(url: str) -> tuple[list[str], str | None]:
    """Turn the proxy connect message's ``url`` query string back into an argv
    (cmd0, cmd1, …) or, for the ``sh -c`` path, the whole script."""
    q = parse_qs(urlparse(url).query)
    toks: list[str] = []
    i = 0
    while f"cmd{i}" in q:
        toks.append(q[f"cmd{i}"][0])
        i += 1
    if len(toks) >= 3 and toks[0] == "sh" and toks[1] == "-c":
        return [], toks[2]
    return toks, None


class _ConsoleApp:
    def __init__(self) -> None:
        self._next = 1000
        self.deployments: dict[str, dict] = {}
        self.bids = [_bid()]
        self.provider_record = {"owner": _PROVIDER, "hostUri": _HOST_URI, "isOnline": True}
        # Escrow-side record for the charter tests (just-akash-3sq). `events` is a plain
        # list a test may REPLACE with one it shares with other fakes, so a single log
        # shows the order of calls across Console, Flynn and the credit probe.
        self.events: list[tuple] = []
        self.created_deposits: list[float | None] = []
        self.deposits: list[tuple[str, float | None]] = []
        self.closed: list[str] = []
        self.settings: dict[str, dict] = {}
        # Every /v1/create-jwt-token body, in order, refused or not (openmix-q2mfu).
        self.jwt_requests: list[dict] = []
        # 1tm.15: a wallet key may still mint the wallet-wide iss probe (account_address's
        # first read); a project-limited key may not. Off = the strict, project-limited key.
        self.wallet_wide_probe_allowed = False
        self.user_me_reads = 0
        # The services every lease status reports; {} models a lease that reports none yet.
        self.lease_services: dict = {"web": {"ready_replicas": 1, "total": 1}}
        # Knobs (off by default):
        # lease_errors: (status, message) answered by successive lease POSTs, then success.
        # deposit_error: (status, message) answered by every deposit-deployment POST.
        # settings_ignore_writes: accept a settings write but keep the old value (the
        #   "write accepted, not honoured" shape set_auto_top_up reads back for).
        self.lease_errors: list[tuple[int, str]] = []
        self.deposit_error: tuple[int, str] | None = None
        self.settings_ignore_writes = False

    def create_deployment(self, body: dict) -> dict:
        dseq = str(self._next)
        self._next += 1
        data = body.get("data") or {}
        sdl = data.get("sdl", "")
        self.created_deposits.append(data.get("deposit"))
        self.events.append(("create_deployment", dseq, data.get("deposit")))
        self.deployments[dseq] = {"dseq": dseq, "manifest": sdl, "sdl": sdl}
        return {"dseq": dseq, "manifest": sdl}

    def get_deployment(self, dseq: str) -> dict:
        return {
            "deployment": {"state": "active", "id": {"dseq": dseq, "owner": FAKE_OWNER}},
            "leases": [
                {
                    "id": {
                        "owner": FAKE_OWNER,
                        "dseq": dseq,
                        "gseq": 1,
                        "oseq": 1,
                        "provider": _PROVIDER,
                    },
                    "provider": {"hostUri": _HOST_URI},
                    "status": {"services": dict(self.lease_services)},
                }
            ],
        }

    def list_deployments(self) -> list:
        return [
            {"deployment": {"state": "active", "dseq": d}, "dseq": d, "leases": []}
            for d in self.deployments
        ]

    def close_deployment(self, dseq: str) -> None:
        self.closed.append(dseq)
        self.events.append(("close_deployment", dseq))
        self.deployments.pop(dseq, None)

    def create_lease(self, body: dict) -> tuple[int, dict]:
        dseq = str(((body.get("leases") or [{}])[0]).get("dseq", ""))
        if self.lease_errors:
            status, message = self.lease_errors.pop(0)
            self.events.append(("create_lease_failed", dseq))
            return status, {"message": message}
        self.events.append(("create_lease", dseq))
        return 200, {"data": {"lease": "created"}}

    def deposit_deployment(self, body: dict) -> tuple[int, dict]:
        data = body.get("data") or {}
        dseq, amount = str(data.get("dseq")), data.get("deposit")
        self.events.append(("deposit_deployment", dseq, amount))
        if self.deposit_error is not None:
            status, message = self.deposit_error
            return status, {"message": message}
        self.deposits.append((dseq, amount))
        return 200, {"data": {"dseq": dseq}}

    def write_settings(self, dseq: str, enabled) -> dict:
        self.events.append(("set_auto_top_up", dseq, enabled))
        current = self.settings.setdefault(dseq, {"dseq": dseq, "autoTopUpEnabled": True})
        if not self.settings_ignore_writes:
            current["autoTopUpEnabled"] = enabled
        return current


def _bid() -> dict:
    return {
        "bid": {"id": {"provider": _PROVIDER}},
        "id": {"provider": _PROVIDER},
        "price": {"amount": 10, "denom": "uact"},
        "state": "open",
    }


class _ConsoleHandler(BaseHTTPRequestHandler):
    def log_message(self, *a) -> None:  # silence the default request logging
        pass

    def _send(self, code: int, payload: dict | list) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json_body(self) -> dict:
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw) if raw else {}
        except Exception:
            return {}

    def do_GET(self) -> None:
        app: _ConsoleApp = self.server.app  # type: ignore[attr-defined]
        path = urlparse(self.path).path
        if path == "/v1/deployments":
            self._send(200, {"data": app.list_deployments()})
        elif path == "/v1/user/me":
            app.user_me_reads += 1
            self._send(200, {"data": {"id": FAKE_USER_ID, "userId": FAKE_USER_ID}})
        elif path == "/v1/wallets":
            user_id = (parse_qs(urlparse(self.path).query).get("userId") or [""])[0]
            wallets = (
                [{"id": 1, "userId": FAKE_USER_ID, "address": FAKE_OWNER, "denom": "uact"}]
                if user_id == FAKE_USER_ID
                else []
            )
            self._send(200, {"data": wallets})
        elif path.startswith("/v2/deployment-settings/"):
            dseq = path.rsplit("/", 1)[-1]
            app.events.append(("get_deployment_settings", dseq))
            if dseq in app.settings:
                self._send(200, {"data": app.settings[dseq]})
            else:
                self._send(404, {"message": "not found"})
        elif path.startswith("/v1/deployments/"):
            self._send(200, {"data": app.get_deployment(path.rsplit("/", 1)[-1])})
        elif path == "/v1/bids":
            self._send(200, {"data": app.bids})
        elif path == "/v1/providers":
            self._send(200, {"data": [app.provider_record]})
        else:
            self._send(404, {"message": "not found"})

    def do_POST(self) -> None:
        app: _ConsoleApp = self.server.app  # type: ignore[attr-defined]
        path = urlparse(self.path).path
        body = self._json_body()
        if path == "/v1/deployments":
            self._send(200, {"data": app.create_deployment(body)})
        elif path == "/v1/leases":
            status, payload = app.create_lease(body)
            self._send(status, payload)
        elif path == "/v1/deposit-deployment":
            status, payload = app.deposit_deployment(body)
            self._send(status, payload)
        elif path == "/v2/deployment-settings":
            data = body.get("data") or {}
            self._send(
                200,
                {"data": app.write_settings(str(data.get("dseq")), data.get("autoTopUpEnabled"))},
            )
        elif path == "/v1/create-jwt-token":
            app.jwt_requests.append(body)
            if app.wallet_wide_probe_allowed and body == WALLET_WIDE_PROBE:
                self._send(200, {"data": {"token": WALLET_PROBE_TOKEN}})
            elif granular_names_its_deployments(body):
                self._send(200, {"data": {"token": GRANULAR_TOKEN}})
            else:
                self._send(JWT_REFUSED_STATUS, JWT_REFUSED_BODY)
        else:
            self._send(404, {"message": "not found"})

    def do_PATCH(self) -> None:
        app: _ConsoleApp = self.server.app  # type: ignore[attr-defined]
        path = urlparse(self.path).path
        body = self._json_body()
        if path.startswith("/v2/deployment-settings/"):
            dseq = path.rsplit("/", 1)[-1]
            enabled = (body.get("data") or {}).get("autoTopUpEnabled")
            self._send(200, {"data": app.write_settings(dseq, enabled)})
        else:
            self._send(404, {"message": "not found"})

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/v1/deployments/"):
            self.server.app.close_deployment(path.rsplit("/", 1)[-1])  # type: ignore[attr-defined]
            self._send(200, {"data": {}})
        else:
            self._send(404, {"message": "not found"})


class FakeConsole:
    """A localhost stand-in for console-api.akash.network."""

    def __init__(self) -> None:
        self.app = _ConsoleApp()
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), _ConsoleHandler)
        self._http.app = self.app  # type: ignore[attr-defined]
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self._http.server_address[1]}"

    def stop(self) -> None:
        self._http.shutdown()
        self._http.server_close()


class _FlynnHandler(BaseHTTPRequestHandler):
    def log_message(self, *a) -> None:
        pass

    def do_POST(self) -> None:
        flynn: FakeFlynn = self.server.flynn  # type: ignore[attr-defined]
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        path = urlparse(self.path).path
        flynn.auth.append(self.headers.get("Authorization"))
        m = re.fullmatch(r"/api/v1/leases/charters/(?P<cid>[^/]+)/bind", path)
        if path == "/api/v1/leases/charters":
            flynn.posts.append(body)
            flynn.events.append(("flynn.post",))
            status, payload = flynn.post_status, {"charter_id": flynn.charter_id}
        elif m:
            flynn.binds.append((m.group("cid"), body))
            flynn.events.append(("flynn.bind", m.group("cid"), body.get("dseq")))
            status = flynn.bind_statuses.pop(0) if flynn.bind_statuses else 200
            payload = {"charter_id": m.group("cid"), **body}
        else:
            status, payload = 404, {"detail": "not found"}
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class FakeFlynn:
    """A localhost stand-in for Flynn's lease-charter API (openmix-pvr6, 8943c379):
    POST /api/v1/leases/charters -> 201 {charter_id}, POST .../{id}/bind -> 200.

    Records every POST body and the Authorization header. Knobs: ``post_status`` (any
    non-201 refuses the deploy), ``charter_id`` (a malformed id must refuse it too),
    ``bind_statuses`` (answered by successive binds, then 200).
    """

    def __init__(self, events: list | None = None) -> None:
        self.events: list[tuple] = events if events is not None else []
        self.posts: list[dict] = []
        self.binds: list[tuple[str, dict]] = []
        self.auth: list[str | None] = []
        self.post_status = 201
        self.charter_id = "ch-0123456789"
        self.bind_statuses: list[int] = []
        self._http = ThreadingHTTPServer(("127.0.0.1", 0), _FlynnHandler)
        self._http.flynn = self  # type: ignore[attr-defined]
        threading.Thread(target=self._http.serve_forever, daemon=True).start()
        self.base_url = f"http://127.0.0.1:{self._http.server_address[1]}"

    def stop(self) -> None:
        self._http.shutdown()
        self._http.server_close()


class FakeAkash:
    """A running pair of (Console HTTP stub, provider-proxy WS stub).

    Use via the ``fake_akash`` pytest fixture in test_integration_fake.py, which
    wires the three TLS-bypass seams and the env vars.
    """

    def __init__(self) -> None:
        self.shell = FakeShell()
        self.console = FakeConsole()
        self.proxy = FakeProviderProxy(self.shell)
        self.proxy.start()

    @property
    def console_url(self) -> str:
        return self.console.base_url

    @property
    def proxy_url(self) -> str:
        return f"ws://127.0.0.1:{self.proxy.port}"

    def stop(self) -> None:
        self.proxy.stop()
        self.console.stop()
