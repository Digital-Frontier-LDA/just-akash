# Troubleshooting

Failure modes indexed by what you ran, with the log line or env var that tells the
causes apart. Cross-references `exec-reliability-investigation.md` for the deep dives.

## `just deploy` fails

| Symptom | Likely cause | Fix |
|---|---|---|
| `No bids received within …s` | SDL unsatisfiable, providers offline, deposit too low, no capacity on allowed providers | check the SDL (`just-akash validate-sdl sdl/…`); lower the price ceiling; widen the allowlist |
| `Received N bid(s) but NONE from our providers` | bids arrived, all FOREIGN to your tiers | confirm `AKASH_PROVIDERS`/`AKASH_PROVIDERS_BACKUP` addresses; check provider on-chain status in the log |
| `… bid(s) from your providers … no longer open (states seen: …)` | bids aged past the ~5min expiry (issue #14) | retry — the re-deploy round usually recovers; if persistent, the providers are slow |
| `Create returned 'already exists'; the create outcome is unresolved` | a deployment with the same identity already exists, or this create committed and the reply was lost | find the blocking DSEQ and confirm it is yours, then `just destroy <dseq>`; `--recover-stale-on-conflict` opts in to the prefix-based stale recovery (human at a terminal only; refused in CI, agents, with a wallet pool or `--receipt-path`) |
| `Receipt-bound create already exists; reconcile the recorded operation before retrying` | the same, in receipt mode; the receipt now reads `create_unresolved` | reconcile the receipt's operation against the chain by exact DSEQ before any new create |
| `SDL validation failed: … signedBy … only … is allowed` | a `signedBy` address isn't the audit authority | use the authority address or drop `signedBy` |

## `just exec` returns nothing / wrong exit code

`rc=0` is **not** a trustworthy success signal — two distinct causes look identical
(`rc=0` + empty stdout). See `exec-reliability-investigation.md`.

| Symptom | Cause | Fix |
|---|---|---|
| `rc=0`, empty stdout, transient | cold-stdout race (issue #12): trailing stdout dropped as the stream tears down | retry; the `flaky-pass` stderr marker shows when the drain caught it |
| `rc=0`, empty stdout, persistent, lease `closed` | exec against a closed/dead lease returns a synthetic `{"exit_code":0}` | the lease is gone — redeploy (`just status` shows `state: closed`) |
| `provider-proxy sent nothing for Ns` | the command hung (silent) past `recv_timeout` | raise `TransportConfig.recv_timeout` if the command is legitimately long |
| `provider-proxy closed the connection without sending a result` | clean close before any result frame | the session ended early; retry, and check lease liveness |
| `Failed to re-authenticate after 3 attempts` | JWT minting keeps failing | confirm `AKASH_API_KEY` is valid and the deployment is active |

## `just inject` failed / wrote the wrong thing

- **`Error: Invalid --env format`** — a `--env` value lacked `=`. Use `KEY=VALUE`.
- **`Error: No secrets to inject`** — neither `--env` nor `--env-file` given.
- **Inject reports success but the file is empty** — the v1.29.0 regression: its
  `head -c` stdin path sent stdin before the provider attached the stream, which
  drops it. Since #67 the client waits for the command's ready marker before sending
  and treats the write as done only when the command prints its completion marker
  after a byte-count check, so an empty or short file is an error, not a success.
  The smoke `_inject_and_read` readback checks it too.
- **Secret visible in provider-proxy logs** — fixed in #67: `inject` sends the bytes
  in stdin frames; the URL carries only the path, the byte count and one-time markers.
  If you still see a base64 payload in a logged URL, you're on an old version — upgrade.
- **`inject` fails with "the stdin channel never became ready"** — the write command
  never printed its ready marker, so no secret byte was sent (the target file may
  already have been emptied). Retry. `chmod 600` does not revoke a descriptor that
  another process opened on the target before the inject; that process can still read
  what is written (just-akash-nr0).
- **`inject` fails with "the ssh host key cannot be verified"** — inject never sends a
  secret over ssh (just-akash-xit), because the lease carries no trusted host key.
  `--transport ssh` is always refused. If you didn't pass it, lease-shell is unavailable
  for this deployment (no active lease, or no provider hostUri), and inject does not work
  until it is back: a refused secret is better than a leaked one. Check
  `just-akash status` and retry.
- **`exec` over ssh fails with "input is not sent over ssh"** — stdin is a file or a pipe
  with data in it. `exec` over ssh never sends input. To send secrets, use `inject` over
  lease-shell. An open pipe with nothing in it only gets a warning, and data written to it
  later is not sent.
- **`connect` over ssh fails with "needs a terminal on stdin"** — stdin is a pipe, a file,
  `/dev/null` or closed. `connect` over ssh runs only from a terminal. For automation, use
  `exec` or `inject` over lease-shell.
- **What ssh is still good for** — `exec` never sends input; `connect` sends what you type in
  a terminal, to a host whose key can't be verified. That host also sees the `exec` command
  text, and its output can't be trusted. Keep secrets out of both.
- **`inject` fails with "the write was never confirmed"** — the payload was sent but
  the command's completion marker never came back. The file's state is unknown;
  retry (inject overwrites the whole file).

## `just connect` does nothing

- **Not a TTY** — `connect` needs an interactive terminal, over lease-shell (raw-mode
  full-duplex) and over ssh. Use `exec`/`inject` for automation.
- **Session dies after ~1h** — the interactive JWT is captured once and not refreshed
  (known; the streaming path does refresh). Reconnect.
- **Windows** — lease-shell `connect` is POSIX-only; use `--transport ssh` or WSL2.

## `just benchmark` returns no metrics

- **Via `exec` it produced nothing** — fixed in v1.30.0: `BENCH_SH` is a *script* and
  must run via `exec_shell_script` (`sh -c`), not `exec`'s argv path. If you see no
  `BENCH-` lines, you're on a pre-1.30 build.
- **`exit 1` with `complete: false`** — the probe didn't emit `BENCH-done=1`. Likely a
  minimal image missing a tool; every metric degrades to absent rather than erroring,
  but a truncated run is still graded incomplete.

## `just logs` / `just events` empty

- **`Error: no active lease / provider hostUri`** — the lease isn't active yet, or the
  Console hasn't populated `hostUri`. Check `just status`; the Console populates lease
  status lazily, so retry once it's running.
- **Empty stream on a live lease** — some providers stream each frame as plain-text
  JSON, not base64; `_decode_payload`'s `text_fallback` handles this. If still empty,
  check `lease.state` and container logs out-of-band.

## Smoke / telemetry

- **`UNDER-DELIVERING`** vs **`UNSTABLE`** — orthogonal: throttle/steal (cgroup) vs
  high variance across samples (noisy neighbour). Different remediations; see the
  `diag` fields in the telemetry row.
- **A provider that passes every feature but `UNDER-DELIVER`s** — responsive but
  capping CPU below spec; non-gating (it's a quality signal, not a feature failure).
- **`GATE DISABLED — no ceilings set`** — `analyze_telemetry --check` without
  `--max-p95`. The loud warning is intentional (a silently-disabled gate once hid an
  incident).
- **`NO-CREDIT` exits 0** — the scheduled run no-ops when the wallet is exhausted
  (correct for a cron), but a chronically-low balance silently no-ops indefinitely —
  monitor it.
