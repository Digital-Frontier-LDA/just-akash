# The capture folder, version 1

A capture is what is kept of one trial deployment after its lease is closed. It must be enough to
name the step that failed, and why, without the lease and without a server login.

- Checked by: `just_akash/capture_schema.py`, `validate(folder)`. An empty list means valid.
- Scope: `validate` and `just-akash diagnose` check a folder that nobody writes to while the command runs. The walk never follows a link, but each file is read again by path afterwards, so a folder changed during the run can be read differently from what was checked. A result of "valid" holds only for such a folder.
- Examples: `tests/fixtures/capture/`, one healthy and one per fault, all synthetic.
- This repository is public: no real capture is ever committed here.

## Who does what

| Role | Part |
|---|---|
| **Runner** | creates the lease, collects the folder, redacts it, stores it, closes the lease |
| **Workload** | runs in the container, writes the files under `artifacts/` |
| **Dashboards** | supplies `links.json` |
| **Reader** | `just-akash diagnose`; also supplies the code of the live looks |

## Running diagnose in a job

The guard prevents accidental runs in a public repository's job. A hostile workflow can
bypass it because whoever writes the job controls its environment, its event file and its
log. The check is offline and makes no API call.

When `GITHUB_ACTIONS` is set, even to an empty value, `JUST_AKASH_REPO_VISIBILITY` must be
exactly `private` or `internal`. The event file named by `GITHUB_EVENT_PATH` must be outside
the capture. Its `repository.visibility` must match that value and `repository.private` must
be the JSON boolean `true`. Missing, unreadable, malformed or conflicting information causes
the command to refuse before reading the capture. Outside a job the check is skipped.

## Layout

```
capture/
  capture.json            runner       the list of files and the state of each
  create.json             runner       result of the create
  bids.json               runner       who made an offer, who did not
  diag.jsonl              runner       just-akash diagnostic lines (docs/diagnostics.md)
  status.json             runner       last lease status
  events.jsonl            runner       Kubernetes events
  logs.txt                runner       container log, from its first line
  artifacts/phases.jsonl  workload     start, heartbeat and end of each phase
  artifacts/engine.log    workload     the engine's own output
  artifacts/numbers.json  workload     every number measured
  live/001.json ...       runner       one file per live look (the reader's code)
  links.json              dashboards   where to look further
```

- `artifacts/` is stored unpacked. An archive can't be scanned, so it is never stored.
- The runner reads status, events, logs and artifacts every 5 minutes and once before the close:
  old events disappear, and a closed lease returns nothing. Repeated events are written once.
- All files are UTF-8. `.jsonl` is one JSON object per line. Times are `2026-01-01T00:00:00Z`.
- Unknown extra fields are allowed and ignored. Removing a field, or changing what one means,
  needs version 2.

## State of each file

`capture.json` lists all ten fixed files, whatever happened, plus each live look.

| State | Meaning | File in the folder | `reason` |
|---|---|---|---|
| `ok` | read completely | yes, with content | no |
| `empty` | read worked, and there was nothing | no, or 0 bytes | required |
| `failed` | could not be read | no | required |
| `cut` | a part is missing; only `.jsonl`, `.txt`, `.log`, and only whole lines | yes, with content | required |
| `withheld` | dropped by redaction | no | required |

- **A command that returns code 0 with no output is `failed`, not `empty`,** unless a marker
  printed around the content proves that the read worked.
- `reason` is one short word group, such as `no_lease`, `container_not_started`,
  `container_exited`, `timeout`, `size_limit`, `lease_closed`, `not_written`, `redaction_hit`.

## Fields

*Optional* fields are in italics. Everything else is required.

| File | Fields |
|---|---|
| `capture.json` | `version` (1), `name`, `outcome` (ok, failed, running, unknown), `opened_at`, `captured_at`, `redaction` {`self_test` (passed, failed), `rules`}, `files` {file: {`state`, `reason`}}, *`dseq`*, *`closed`* {`at`, `by` (create, trial, close, expiry, unknown), `reason`}; no `closed` means still open |
| `create.json` | `result` (leased, no_bid, failed, unknown), `started_at`, `finished_at`, *`reason_code`* (a just-akash code), *`cost`* {`amount`, `unit`} |
| `bids.json` | `requested_at`, `window_s`, `bids` [{`provider`, `owned`}], `non_bidders` [{`provider`, `reason`}]; `provider` is a short label, never an address; `reason` is one of the `PROVIDER_*` codes |
| `diag.jsonl` | `type`, `level`, `code`, `message`, *`dseq`*, *`context`* |
| `status.json` | `read_at`, `lease_state` (active, closed, unknown), `services` [{`name`, `available`, `total`, *`exit_code`*, *`exit_reason`*}] |
| `events.jsonl` | `at` (when first read), `reason`, `note`, *`type`*, *`object`*, *`service`*; in the order received |
| `logs.txt`, `artifacts/engine.log` | plain text |
| `artifacts/phases.jsonl` | `at`, `kind` (start, heartbeat, end), `phase`, `budget_s`, `elapsed_s`; on an end line also `result` (ok, failed); on a failed one also `cause` |
| `artifacts/numbers.json` | `numbers` [{`name`, `value`, `unit`, *`phase`*}] |
| `live/NNN.json` | `read_at`, `trigger` (interval, over_budget, before_close), `lease_state_after`, `sections`: `gpu`, `processes`, `memory`, `disk`, `model_folders`, `trial_log`, `engine_log`, `health`, each {`state` (ok, unknown), `text`}; blank text is `unknown` |
| `links.json` | `links` [{`kind` (dashboard, logs), `title`, `path`}]; `path` starts with `/`, without a host; the reader adds the host from its own settings |

**Phases.** Four names are fixed: `boot`, `weights`, `engine_start`, `trial`. Others are allowed.

- The start script writes the `boot` start line before it does anything else.
- A heartbeat comes every minute while a phase runs.
- A failed `weights` phase has the cause `size_mismatch` or `checksum_mismatch` when that is why.
- The workload also prints each phase line, unchanged, to the container log. When the container is
  gone and `artifacts/` can't be read, `logs.txt` still shows how far it came.

## Redaction: fails closed

1. Before each capture the redactor is tested on planted fake values. If that fails,
   `self_test` is `failed` and no file may be `ok` or `cut`.
2. Keys, tokens, account and provider addresses, hosts and IPs are replaced by `[redacted:key]`,
   `[redacted:address]`, `[redacted:host]` or `[redacted:ip]`. Loopback (`localhost`,
   `127.0.0.1`) and `0.0.0.0` may stay.
3. Each file is then scanned with `findings()`. On a hit, or if the redactor or the scan fails,
   the file is dropped and marked `withheld`. It is never stored "for later".
4. `validate()` runs last, on the whole folder. If it returns any problem, the folder isn't stored.

Write checksums as `sha256:<hex>`: a long bare hex string counts as a key. Process lists have no
arguments, because arguments can hold keys. The scan knows common shapes, not every possible
secret, so the workload must not print secrets in the first place.

## Reason codes

The reader tries the codes in this order, and the first match wins.

| Code | Fault | Signal that names it |
|---|---|---|
| `NO_BIDS_RECEIVED` | no offer | `create.json` result `no_bid`, and no entry with `owned` true in `bids.json`; `non_bidders` says why |
| `NO_ROOM` | no room | event `FailedScheduling`, with no later `Scheduled` |
| `IMAGE_PULL_FAILED` | pull image failed | event reason `ErrImagePull` or `ImagePullBackOff`, or a note containing exactly that reason with an optional `Error: ` prefix. With no such signal, a `Failed` or `BackOff` note about pulling an image counts unless it describes a container restart. A later `Pulled` clears the failure. |
| `MEMORY_FULL` | memory full | a service `exit_reason` containing `OOMKilled` or `OOMKilling`, then an event with either reason. With neither signal, an out-of-memory error in an event note or `engine.log` counts. An error count alone does not. |
| `START_SCRIPT_FAILED` | wrong start script | the container exited (event `BackOff` after `Started`, or an `exit_code` above 0), and no phase line in `phases.jsonl` or `logs.txt`; the first log lines are the evidence |
| `WEIGHTS_INVALID` | wrong weights | phase `weights` ended `failed` with `size_mismatch` or `checksum_mismatch` |
| `ENGINE_START_FAILED` | engine does not start | phase `weights` ended `ok`, phase `engine_start` ended `failed`, no memory signal; the end of `engine.log` is the evidence |
| `PHASE_OVER_BUDGET` | too slow | a phase without an end line has `elapsed_s` above `budget_s`, and its last heartbeat is at most 3 minutes before `captured_at` |

For image pulls and memory failures, the reader uses wording only when the corresponding
structured signal is absent. In that case the evidence row says `from the wording` and the
JSON evidence item has `"basis": "from the wording"`.

**Presence and absence.** A signal that is there counts from an `ok` or `cut` file. A signal that
must *not* be there counts only from an `ok` or `empty` file: a missing or cut file proves nothing.
For the phase lines, one such file of the two (`phases.jsonl`, `logs.txt`) is enough.
The reader scans decoded JSON keys and values in both logs. If a line is withheld, the
reader never quotes it or counts it as evidence. That log can no longer prove absence.
For example, only a complete phase artifact can then show that no phase started.

**`UNKNOWN`** is the answer when the outcome is not `ok` and no code matches. It always names the
missing signal: the file, its state and reason, and what was looked for. For example:
`UNKNOWN: events.jsonl is failed (timeout); looked for image and scheduling events`. If every file
is `ok` and still nothing matches, it says so.

The eight codes above are the reader's own vocabulary; they do not join the deploy-time
`_diagnostics.Code` (which is bound to the workflow case-guards). `NO_BIDS_RECEIVED` shares its
name with a deploy-time code, because the two name the same fault from the same signal.
