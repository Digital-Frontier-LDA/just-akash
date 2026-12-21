# Akash Lease-Shell WebSocket Protocol

**Observed at:** 2026-04-19  
**Source:** akash-network/provider — `gateway/rest/router_shell.go`, `gateway/rest/constants.go`, `gateway/rest/client_shell.go`  
**Confidence:** HIGH (derived from provider Go source; binary frame constants confirmed)

---

## Endpoint

just-akash does not connect to the provider directly. It opens one WebSocket to the **Console provider-proxy**, which relays frames to the provider daemon that serves the lease shell (`just_akash/transport/lease_shell.py`):

```
wss://console.akash.network/provider-proxy-mainnet
```

The default is `TransportConfig.provider_proxy_url` (`https://...`); `_get_proxy_ws_url` swaps `https` for `wss` and refuses any plaintext (`http`/`ws`) endpoint.

The provider's shell URL is not dialled. It is sent to the proxy as the `url` field of each message (see Authentication):

```
{provider_hostUri}/lease/{dseq}/{gseq}/{oseq}/shell?{query}
```

**Path parameters:**

| Param | Description | Example |
|-------|-------------|---------|
| `dseq` | Deployment sequence number | `1234567` |
| `gseq` | Group sequence (usually `1`) | `1` |
| `oseq` | Order sequence (usually `1`) | `1` |

**Query parameters:**

| Param | Type | Description |
|-------|------|-------------|
| `cmd0`, `cmd1`, ... | `string` | Command to execute (non-interactive exec), one argv part per parameter, split with `shlex` and URL-encoded |
| `tty` | `1` / `0` | Enable TTY mode for interactive shell. The provider checks for the literal `1`; `true` reads as off |
| `service` | `string` | Target service name (from SDL) |
| `stdin` | `1` / `0` | Enable stdin channel (`1` / `0`, as for `tty`) |
| `podIndex` | `int` | Pod replica index (0-based, default 0) |

**Example URL:**
```
https://provider.us-east.akash.pub:8443/lease/1234567/1/1/shell?podIndex=0&service=app&tty=1&stdin=1
```

**HTTP Upgrade:** Standard WebSocket upgrade to the proxy via `GET` with `Connection: Upgrade` + `Upgrade: websocket` headers.

---

## Authentication

Authentication uses a **JWT** with `shell` permission scope, issued by the Console API (`POST /v1/create-jwt-token` with the API key). There is no `Authorization` header. The JWT travels inside the JSON envelope of **every** message sent to the proxy (the first one and each stdin or resize frame), together with the provider's shell URL and address:

```json
{
  "type": "websocket",
  "url": "<provider shell URL>",
  "providerAddress": "<akash1... provider address>",
  "auth": {"type": "jwt", "token": "<JWT>"},
  "isBase64": true,
  "data": "<base64 frame bytes, when sending stdin or resize>"
}
```

The proxy rejects a message without `url` and `providerAddress`. Its replies are JSON envelopes whose `message` carries the provider frame (base64 or a byte list).

**JWT claims include:**
- `scope`: must include `"shell"` permission
- `exp`: token expiry (finite TTL — typically 15–60 minutes)
- `dseq` / `leaseID`: scoped to a specific lease

**Critical:** JWT tokens expire. Long-running sessions MUST implement token refresh before expiry — see `PITFALLS.md` for implementation pattern.

**Provider address discovery:** two steps, both from the Console API.

1. The provider address is `leases[].id.provider` in the deployment status. It becomes the envelope's `providerAddress`.
2. The shell URL is built from the provider's `hostUri`. The lease carries it as `leases[].provider.hostUri` when the Console includes it; when it doesn't, look the provider up by its address (`GET /v1/providers/{address}`, `get_provider` in the client) and read `hostUri` there (`just_akash/transport/lease_shell.py`, `_resolve_host_uri`).

---

## Message Schema

All messages are **binary WebSocket frames**. Each frame begins with a **1-byte type code** followed by the payload.

```
[type: uint8 (1 byte)] [payload: bytes (remaining)]
```

**Type constants** (from `gateway/rest/constants.go`):

| Code | Constant | Direction | Payload |
|------|----------|-----------|---------|
| `100` | `LeaseShellCodeStdout` | Server → Client | Raw bytes (stdout from container) |
| `101` | `LeaseShellCodeStderr` | Server → Client | Raw bytes (stderr from container) |
| `102` | `LeaseShellCodeResult` | Server → Client | Protobuf/JSON — exit code + message |
| `103` | `LeaseShellCodeFailure` | Server → Client | UTF-8 error message string |
| `104` | `LeaseShellCodeStdin` | Client → Server | Raw bytes (stdin to container) |
| `105` | `LeaseShellCodeTerminalResize` | Client → Server | Big-endian uint16 rows + uint16 cols (4 bytes) |

### Frame encoding

**Stdin (code 104):**
```python
import struct
frame = bytes([104]) + user_input_bytes
```

**Stdout / Stderr (codes 100, 101):**
```python
code = frame[0]   # 100 or 101
data = frame[1:]  # raw bytes — write to stdout.buffer or stderr.buffer
```

**Result (code 102):**
The payload encodes the remote exit code. Parse as little-endian int32 or JSON depending on provider version:
```python
code = frame[0]   # 102
# Payload may be: 4-byte little-endian exit code, or JSON {"exit_code": N}
exit_code = int.from_bytes(frame[1:5], byteorder='little')
```

**Failure (code 103):**
```python
code = frame[0]   # 103
error_msg = frame[1:].decode('utf-8', errors='replace')
raise RuntimeError(f"Provider error: {error_msg}")
```

**Terminal resize (code 105):**
```python
import struct
rows, cols = 24, 80
frame = bytes([105]) + struct.pack('>HH', rows, cols)  # big-endian uint16 pairs
```

---

## Connection Lifecycle

The diagrams show the provider frames. Every arrow goes through the Console provider-proxy, wrapped in the JSON envelope above.

### Non-interactive exec (`cmd0`, `cmd1`, ... query params)

```
Client                          Provider (via proxy)
  |                                 |
  |-- WebSocket UPGRADE (proxy) --->|
  |-- envelope: url=...shell?       |
  |   service=app&cmd0=echo&cmd1=hello
  |   auth.token=<jwt>              |
  |                                 |
  |<-- [100] stdout: "hello\n" -----|
  |<-- [102] result: exit_code=0 ---|
  |<-- WebSocket CLOSE -------------|
  |-- WebSocket CLOSE ACK --------->|
```

### Interactive shell (`tty=1`, `stdin=1`)

```
Client                          Provider (via proxy)
  |                                 |
  |-- WebSocket UPGRADE (proxy) --->|
  |-- envelope: url=...shell?       |
  |   service=app&tty=1&stdin=1     |
  |   auth.token=<jwt>              |
  |                                 |
  |-- [104] stdin: "ls\n" --------->|
  |<-- [100] stdout: "bin etc\n" ---|
  |<-- [100] stdout: "..." ---------|
  |-- [104] stdin: "exit\n" ------->|
  |<-- [102] result: exit_code=0 ---|
  |<-- WebSocket CLOSE -------------|
  |-- WebSocket CLOSE ACK --------->|
```

### Graceful close

The **server closes first** after sending a `LeaseShellCodeResult` (102) frame. Client must acknowledge with a close frame within 5 seconds or force-close.

```python
# Client-side close (always use a timeout):
try:
    await asyncio.wait_for(ws.close(), timeout=5.0)
except asyncio.TimeoutError:
    ws.transport.close()  # force-close
```

---

## Provider Address Discovery

The provider host and port are not fixed — they are resolved from the deployment's lease information via the Console API:

```python
# 1. Get deployment from Console API
deployment = client.get_deployment(dseq)

# 2. Extract provider endpoint from lease
provider_url = deployment["leases"][0]["provider"]["hostUri"]
# e.g. "https://provider.us-east.akash.pub:8443"

# 3. Build the shell URL that goes in the envelope's "url" field
#    (not dialled: the socket goes to the Console provider-proxy)
shell_url = f"{provider_url}/lease/{dseq}/{gseq}/{oseq}/shell?{query}"
```

---

## TLS / mTLS

The connection to the Console provider-proxy uses **TLS with full certificate and hostname verification**. This is the only supported way to connect:

```python
import ssl
ssl_ctx = ssl.create_default_context()  # verifies the certificate and the hostname
```

Never turn verification off (`check_hostname = False`, `ssl.CERT_NONE`): the messages carry the JWT and, for secret injection, command data. A plaintext (`http`/`ws`) proxy endpoint is refused, not downgraded. An earlier design that connected to providers directly with verification off was abandoned.

---

## Python Implementation Notes

### WebSocket library

Use `websockets>=16.0` (async-first, RFC 6455 compliant):

```python
import base64
import json
import websockets

def provider_frame(reply: str | bytes) -> bytes | None:
    """The provider frame inside one proxy reply (a sketch of lease_shell's decoder)."""
    msg = json.loads(reply)
    message = msg.get("message")
    data = message.get("data") if isinstance(message, dict) else message
    if isinstance(data, list):
        return bytes(data)
    if isinstance(data, str):
        return base64.b64decode(data, validate=True)
    return None

async def connect_shell(proxy_url: str, shell_url: str, provider: str, jwt: str) -> None:
    envelope = {"type": "websocket", "url": shell_url, "providerAddress": provider,
                "auth": {"type": "jwt", "token": jwt}, "isBase64": True}
    async with websockets.connect(proxy_url, ssl=ssl_ctx) as ws:  # verified TLS
        await ws.send(json.dumps(envelope))
        # each reply is a JSON envelope; its "message" holds the provider frame
        async for reply in ws:
            frame = provider_frame(reply)  # base64 "data" (or a byte list) -> bytes
            if frame:
                await handle_binary_frame(frame)
```

### Recv pattern

```python
async def handle_binary_frame(frame: bytes) -> int | None:
    code = frame[0]
    payload = frame[1:]
    if code == 100:
        sys.stdout.buffer.write(payload); sys.stdout.buffer.flush()
    elif code == 101:
        sys.stderr.buffer.write(payload); sys.stderr.buffer.flush()
    elif code == 102:
        return int.from_bytes(payload[:4], 'little') if len(payload) >= 4 else 0
    elif code == 103:
        raise RuntimeError(payload.decode('utf-8', errors='replace'))
    return None
```

---

## Unconfirmed Fields

The following details are inferred from source patterns and require validation against a live provider:

| Field | Assumed | Must validate |
|-------|---------|---------------|
| `LeaseShellCodeResult` payload encoding | 4-byte LE int32 exit code | May be JSON or protobuf |
| JWT token endpoint | Console API `POST /v1/create-jwt-token` (used by `AkashConsoleAPI.create_jwt`) | Confirmed in code |
| `podIndex` default behaviour | Defaults to first available pod | Confirm with multi-replica deployment |
| `gseq` / `oseq` values | Always `1/1` for single-group deployments | Confirm with multi-group SDL |

---

## References

- Provider source: `github.com/akash-network/provider` — `gateway/rest/router_shell.go`, `constants.go`, `client_shell.go`
- Lease-shell CLI: `provider-services lease-shell --dseq <N> --provider <addr> <service> <cmd>`
- AEP-64 (JWT auth): `https://akash.network/roadmap/aep-64/`
- Deployment shell docs: `https://docs.akash.network/features/deployment-shell-access`
