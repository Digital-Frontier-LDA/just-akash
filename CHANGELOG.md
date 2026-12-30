# Changelog

All notable changes to this project will be documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).

---

## [Unreleased]

### Fixed (e2e cleanup)

- **A one-read miss no longer holds an e2e lease open.** The cleanup's two-source group check (`robust_destroy`) ran once, and the chain module folds every miss (an HTTP 5xx, a reset connection, a node that has not yet seen a deployment created a minute ago) into the same "not proven". On 2026-12-29 one such miss left a passed E2E lease-shell lease running (DSEQ 1798588405663, CI run 52640632277); the same check passed when replayed minutes later. The check is now retried after 5, 10 and 20 s, inside the cleanup's ceiling and never into its last minute. Every attempt is the full check, so a retry is another chance at the same proof, not a weaker one.
- **A hold names each source and what it said.** After the last miss the hold line adds one read per registered source (`chain.describe_deployment_group_sources`): its error, or the groups it reports. That reading is diagnostic only and never decides a close.

### Added (bid probe)

- **The bid probe covers porto.** It gets cpu, persistent-beta3, ip-lease (its ip-operator runs since 2026-12-08) and nodeport. 20 pairs a run, up from 16: the probe step's timeout goes from 56 to 65 minutes and the job backstop from 74 to 83, per `tests/test_bid_probe_budget.py`. The manual run's cluster choice adds porto_h6i and porto.
- **oni_h6i is an owned provider, and the bid probe covers it,** so all six of our providers are probed from the Console. It gets cpu, persistent-beta3 and nodeport (no gpu: it sells GPUs 4 or 8 per pod, as porto_h6i; no ip-lease: no ip-operator). 23 pairs a run: the probe step's timeout goes to 75 minutes and the job backstop to 93. `OWNED_PROVIDERS` gains it (on-chain hostUri `provider.h6i.eu-sw-2.digitalfrontier.so`), which every probed provider must be in. That also makes it eligible where a deploy names no provider (the auction is restricted to owned providers), and it raises the provider smoke's derived budgets: the smoke step goes from 60 to 72 minutes (6 owned creates at the 660s child budget plus 1m each) and its job backstop from 100 to 110. The smoke still deploys only to the providers in `AKASH_PROVIDERS` / `AKASH_PROVIDERS_BACKUP`. The volume-proof workflow, whose aliases follow `OWNED_PROVIDERS` in order, gains `p6`; it still refuses a provider that is not in `AKASH_PROVIDERS`.
- **Each pin admits one provider on chain.** The oni-site pins add `hardware-disk` (nvme on onidc and porto, ssd on porto_h6i), which the audit authority signs on every oni-site provider. Before, onidc's pin also admitted oni_h6i and porto_h6i's admitted porto, so each probe order drew the other cluster's bid. A new test checks every pin against each provider's signed attributes (`ON_CHAIN_PIN_ATTRIBUTES`, which records all six providers, probed or not), because the pin-against-pin tests could not see a provider that was not probed.

### Changed — BREAKING (provider policy)

- **Deploy is owned-only (just-akash-nke).** Before anything is created, a deploy refuses any `--provider` / `AKASH_PROVIDERS` / `--backup-provider` address that is not one of our own providers (`just_akash/owned_providers.OWNED_PROVIDERS`). With no allowlist the auction is restricted to those providers, so any other bid is FOREIGN and rejected; it used to accept any bid. The CI runner registry's `ci_only` third parties are refused like any other, including by `.github/workflows/runner-pool.yml`, the provider smoke and the runner probe, so the runner pool is owned-only. `--allow-third-party-providers` is accepted on the command line but always refused, before any Console client exists, until just-akash-at3 counts and submits the same canonical SDL text: four reads in a row found an SDL that PyYAML and the Console's js-yaml read differently, so a GPU workload could have passed a GPU count of 0 (GA D-20261222-233 stop rule, D-20261222-244). The post-swap Flynn refusal (#477) now keys on whether an allowlist was NAMED. `--select emptiest` probes only eligible providers, in the first fetch and in the fallback window. `provider-canary.yml` deploys only the providers in `AKASH_PROVIDERS`, which are all ours. A policy refusal (the flag, or a named provider that is not ours) now emits the typed `CONFIG_ERROR` diagnostic, so `runner-pool.yml` stops at once with that cause instead of retrying and reporting `PROVIDER_CAPACITY`. **Rollout is per caller, at its repin.** Callers pin `runner-pool.yml` (and the just-akash CLI) to a commit, so merging this changes nothing for them until each one repins; each caller's repin is its own PR, owned by that caller's PA. One ci_only candidate refuses a whole runner-pool deploy, even when our own providers are also candidates, because all candidates go in one deploy; the refusal names the first refused candidate (`CONFIG_ERROR`, `context.provider`) and fails the pool at once, without the three retries. Steps of the repin: (1) check every candidate the caller passes (the `providers` input, any `owned-providers`, and any address a workflow passes to `just-akash deploy`): `uv run python -c 'import sys; from just_akash.owned_providers import is_owned_provider as o; bad = [a for a in sys.argv[1:] if not o(a)]; print(bad or "all ours"); sys.exit(bool(bad))' ADDRESS...` lists each address that would be refused; set `owned-providers` (which filters the candidates first) or drop those entries; (2) move the `uses:` SHA and the `just-akash-ref` input together: the refusal lives in the CLI that `just-akash-ref` selects, so moving only `uses:` gives a green canary on the old CLI that proves nothing; (3) run one canary pool on the new pins before moving the other workflows. Callers that still pass ci_only or third-party candidates are refused after a repin until those are replaced; each owner has its list.
- **The e2e harness keeps only owned backups (GA D-20261223-126).** A non-owned `AKASH_PROVIDERS_BACKUP` entry is dropped with a loud line (an empty backup tier is allowed, and the run refuses before deploy when no owned primary is left).
- **The owned-only refusal no longer lists the refused addresses.** The message and the `CONFIG_ERROR` diagnostic give the count, the position of the first refused provider in the input list, and a shortened form (first 10 and last 4 characters) instead of the full addresses.

### Added (sealed secrets)

- `update()` and `AkashConsoleAPI.update_deployment` accept sealed secrets, like create. `update()` takes `sealed_secrets`, the compact JWE for the SDL's `ac-secret://NAME` references (or a function that is given the exact SDL text submitted and returns it), and `sealed_names`, the names it covers. It reads the SDL file once and refuses, before submitting: on the prepared text that is sent, a reference that `sealed_names` does not list; an `env_vars` entry whose value is not a whole `ac-secret://NAME` reference and whose variable is set to a reference in the SDL as read, or is itself one of the sealed names (a value that is a reference is allowed, and the name it names is checked by the coverage rule); and a seal that is not a compact JWE or is bound to another SDL text. `AkashConsoleAPI.create_deployment` has the same optional `sealed_secrets`. Calls without sealed secrets are unchanged.

### Added (diagnose)

- **`just-akash diagnose` reads a stored capture folder offline and prints the diagnosis page (`docs/capture-v1.md`).** It validates the folder first (`just_akash/capture_schema.py`, `validate()`), then names the failed step, the reason code (tried in the contract's fixed order, first match wins), the cause, the cost (when the create recorded one) and the links, as Markdown or `--json`. A signal that is there counts from an `ok` or `cut` file; a signal that must not be there counts only from an `ok` or `empty` file, so a missing or cut file proves nothing; the `UNKNOWN` page names the missing signal -- the file, its state and reason, and what was looked for. Every page names its evidence files, and the command makes no request.
- Before reading the capture in a job, the command checks that the environment and event agree on private or internal repository visibility and that the event marks the repository private. Outside a job, the command runs without this check.

### Fixed (create after an upstream timeout)

- **A create that ends in an upstream timeout is read back before anything else is sent (#266).** `deploy` waits `retry_after` (at least 120s, at most 180s), then reads every chain endpoint and the Console listing. One deployment proven to be this run's is adopted, with no second create. The create is sent once more, and that answer is final, only when nothing listed could be ours, at least two chain endpoints have a block newer than the end of the read-back wait (less a small block-time grace), and the Console lists the same deployments as they do. A source whose latest block time cannot be read never counts, so the decision fails closed without one. Anything else fails as before, including every such timeout with nothing to adopt when `AKASH_REST_URL` pins a single endpoint. `retryable: true` alone still never causes a second create, and other errors are unchanged.
- A lease request leaves out `manifest` when it is not known (an adopted deployment); the Console uses the definition it recorded.
- The e2e and smoke callers let a paid create run for 660s (was 300s and 420s), so they do not kill it during the read-back.
- The provider-smoke step and its job backstop, and the provider-canary job timeout, now cover every create in their loops running to the full paid-create budget, so a timed-out create's wait, read-back and single re-send finish inside the step or job instead of being killed mid-create.

### Fixed (canary lease intent)

- **In-place renewal of the canaries' bound lease intents, OFF BY DEFAULT (just-akash-v1x).** An intent is a finite max_hours measured from the lease's CREATION, so a canary that simply keeps running ages out of it on schedule and the ledger reports it as exceeding its intent. With the repository variable CANARY_INTENT_RENEW set to 'true', the `lease_intent renew` step raises each live canary's intent IN PLACE (the ledger's `POST /api/v1/lease-intents/{id}/renew`: measured from creation, going up, stopping at the per-lease cap) instead of closing and recreating it, and only when it is due: never recorded, already exceeded, or down to a 72 h margin -- otherwise one log line and no ledger call. The old close-plus-create path is gone, so a failure can never leave a live canary without an intent. A lease at or past the cap is not renewable and is reported as needing replacement instead -- and so is a renewal made to the cap once the measured age is inside the margin, with the raise still recorded; the ask is clipped at the cap, so a lease aged past the old stop line is still declared up to it (the backfill refusal, which declares hours nobody asked for, is unchanged). The step makes no ledger call unless the variable is 'true' (it then reports one outcome per canary from a closed list, and the run stays green only when every outcome is a pass -- a renewal made, a proven bind, or the ledger's 409 'must extend' answer naming the intent as a whole value; a missing secret, a wrong-shape targets file, any other 409, a lost intent id, or a canary due for replacement fails the step and the run, reported first). If the prior state cannot be fetched, the renew step fails closed -- no ledger call, nothing renewed, the step and the run are red -- and the publish step preserves the recorded intent ids from the telemetry branch, including for a canary the run could not observe (an empty dseq) and when the run wrote no targets at all. The bound intent id is durable canary state next to its dseq in the canary targets, recorded at deploy only on a proven bind and carried between runs, because the ledger has no read-by-dseq: a lease without a recorded id is stopped for with a clear per-dseq line, never guessed at (no close, no create), and a missing targets.json fails the step visibly. A canary needing replacement, or one with a lost id, reaches a workflow warning and the step summary.

### Security (inject)

- `deploy`, `update` and `inject`: on runs that pass `--env` or `--env-file`, error, log and traceback text that could carry input is withheld (the HTTP status, our code and the DSEQ are still shown). YAML errors give line and column only. `inject`'s errors name the position or the option, and it no longer prints the output of its remote directory command. Receipts store only transaction ids of exactly 64 hex characters.
- A direct Console call with a private payload now raises a `WithheldError` with fixed text when the response is malformed or truncated, instead of the `http.client` error; the owner lookup still retries a truncated one as an outage. An HTTP error whose body cannot be read still gives its status, and any other error such a call raises has fixed text too (just-akash-pgo6).
- Runs that pass `--env` or `--env-file` therefore show less detail in error text.
- `update` and `inject` withhold Console error text in the wallet lookup, on every run (the HTTP status, our code and the DSEQ are still shown).
- In `update` and `inject`, the warning about an empty Console listing shows only a verified account address (just-akash-kesk).
- Without `--dseq`, a command that looks up its deployment in the Console listing refuses a listing with an invalid or missing DSEQ, before using or printing it.
- The interactive deployment picker shows Console fields as plain text: control and ANSI sequences are removed, long values are cut, and an invalid DSEQ is refused. In `update` and `inject` it shows only a verified provider address and port; the ssh host is withheld.
- **`inject` no longer puts the secret in the provider-proxy-logged URL (#67).** It ran `echo <base64> | base64 -d > path`, so the trivially reversible payload rode `cmd2=` in every logged URL. Now the command only names the path and byte count, and the bytes travel in 104 stdin frames. Stdin is sent only after the command prints a per-call ready marker: stdin sent before the provider has attached the exec stream was silently dropped, which is why the earlier stdin attempt (#39) wrote empty files. The target is made private before any secret byte exists (`umask 077` for a new file; `: >` then `chmod 600` for a pre-existing one, whose mode `>` would keep), and success requires the command's own completion marker after a byte-count check, never an exit code alone (the #85 shim reads a null one as 0), so a lost or short stdin raises instead of leaving an empty file. Empty content needs no stdin (`head -c 0` is not portable) but the same markers. The stdin connection logs only warnings, because websockets logs every outgoing frame at DEBUG (`AKASH_DEBUG=1`). From the first payload byte on, every failure is final: nothing reconnects and resends the secret, even when a proxy error reads like an auth expiry, and the wait for completion has one total deadline. So does the wait for the ready marker, before any byte is sent; an empty write skips that gate and reads its completion directly, so both markers in one frame, or its result ahead of its stdout, still count as the good write they are. The local fake provider now refuses an inject write that is not made private and size-checked.
- **BREAKING — ssh transport: refuse secret injection and piped or redirected stdin; host key cannot be verified (just-akash-xit).** The lease carries no trusted ssh host key. `inject --transport ssh` and `SSHTransport.inject` now always refuse, and the default `inject` no longer falls back to ssh. While lease-shell is unavailable, `inject` does not work: a refused secret is better than a leaked one. Check `just-akash status` and retry. `exec` over ssh, fallback included, refuses a redirected file or a pipe with data in it before ssh starts, and warns once about an open but empty pipe. `exec` never sends input; `connect` sends what you type in a terminal, to a host whose key can't be verified, after one warning. `connect` over ssh without a terminal on stdin (a pipe, a file, `/dev/null`, a closed stdin) now refuses before ssh starts. The `exec` command text also goes to that unverified host, and its output can't be trusted. `inject --key` is accepted but ignored. This removes the private-before-write ssh inject of just-akash-lll (#565). The secrets E2E now injects over lease-shell and fails if the file mode is not 600; the provider smoke's `ssh` check runs `exec` only, and its `connect` check runs through a pseudo-terminal.
- **Withheld exceptions keep no remote text in unprinted fields (just-akash-ze8l).** While error text is withheld, the exception's own attributes are emptied too, and a direct Console call with a private payload no longer keeps the original error as hidden context. The HTTP status, the retry metadata and our own codes are kept. A malformed HTTP status line is now reported as a `WithheldError` instead of `http.client.BadStatusLine`.
- **`LeaseShellTransport.inject` withholds remote text for every caller (just-akash-j8qm).** Only the `inject` command did. A Python caller no longer gets the directory command's output or remote error text; the HTTP status, the path, the exit code and our own messages are still shown. A websocket close during `inject` now raises a `RuntimeError` with fixed text instead of websockets' own exception.

### Security (e2e provider check)

- **The e2e bidder check fails closed unless the lease is on one of our providers (just-akash-5d5).** `assert_provider_in_tiers` took its allowlist only from env (a secret), passed when both tiers were empty, and accepted any backup-tier address. It now fails on an empty allowlist and on any provider not in the new in-repo `just_akash/owned_providers.OWNED_PROVIDERS`: our five providers, each with its on-chain hostUri under our domain as public evidence.

### Security (provider-controlled targets)

- **A provider's redirect no longer bypasses the public-address guard (just-akash-n6p).** `provider_capacity._get_json` checked the provider-advertised URL, but urllib then followed any http/https 30x unchecked, so a provider could redirect the status fetch into our CGNAT mesh, private, loopback or link-local space. Every redirect target now passes `_require_safe_url` before it is opened.
- **The provider smoke's ingress fetch is guarded the same way (just-akash-817).** `smoke_providers._fetch` fetched the provider-assigned ingress host from the CI runner with only a shape check, following any redirect. The host must now resolve public and every redirect is re-checked, through the same guard and redirect check, with its own opener that keeps verifying TLS certificates (the capacity opener deliberately does not). Our own providers' ingress names (h4i, h6i, hetzner_hel) resolve to public addresses only (public DNS, 2026-12-22), so no exception is needed. Any provider URL whose authority carries userinfo (`user@`) or percent-encoding is now refused too, since urllib would connect to a target the guard did not check (it percent-decodes the host: `%31%30%30.99.2.139` is dialled as 100.99.2.139).
- **`ip_smoke.is_curlable` refuses RFC 6598 CGNAT (100.64.0.0/10) (#255).** #553 taught the provider-URL guard to refuse CGNAT, where the df-net NetBird mesh lives (Tron is 100.99.100.246), but the IP-lease smoke's guard on the same trust boundary kept its own copy of the predicate and still let a provider's lease-status address in that range be curled from a CI runner. Both now use one predicate, `provider_capacity.is_public_address`, which unwraps an IPv4-mapped address first: `::ffff:100.99.2.139` passed every stdlib predicate and the plain-v4 CGNAT test, in both guards, including after #553. The public neighbours 100.63.255.255, 100.128.0.0 and `::ffff:8.8.8.8` stay allowed.

### Security (create recovery)

- **Behaviour change: an `already exists` create reply is unresolved, and the prefix-based stale recovery is opt-in (#545).** `deploy` used to answer `already exists` by closing older lease-less deployments chosen by the `just-akash-` group prefix and sending a second create. A prefix is not exact authority, and a second create after an ambiguous outcome can double-spend escrow. Now: in receipt mode (`--receipt-path`) the receipt moves to `state: "create_unresolved"` (`unresolved_reason: "already_exists"`, no DSEQ) and `deploy` exits 1 with `Receipt-bound create already exists; reconcile the recorded operation before retrying`. Outside receipt mode it exits 1 with a fixed message. Neither sends a close or a second create. `--recover-stale-on-conflict` (both entry points; `recover_stale_on_conflict=True` from Python) restores the old recovery, and is refused with `--receipt-path`. Receipt readers that only reconcile `submitting` receipts leave a `create_unresolved` one held. `deploy` prints a fixed `CREATE OUTCOME UNRESOLVED` line before the receipt write, and the lifecycle callers pass their deploy output to `reconcile_receipt`, which holds on it: if the write fails and the receipt still reads `submitting`, no census reconciliation, close or retry follows. The opt-in is human-only: refused under `CI`, `GITHUB_ACTIONS` or an agent variable, without a terminal, and on a shared wallet (more than one key in `AKASH_API_KEYS`/`AKASH_API_KEY`, the configuration wallet selection reads, or `--quiet-wallet`/`AKASH_QUIET_WALLET`). When the create outcome is unavailable (the E2E was interrupted, or the deploy was killed on timeout, and its output lost), `reconcile_receipt` leaves a `submitting` receipt pending and closes nothing; `output` is now a required argument. Census reconciliation also needs the deploy CLI's final `DEPLOY OUTCOME COMPLETE operation=<id> exit=<code>` line for this operation, so a child killed by a signal (with empty output, or reported by a wrapper as a plain nonzero exit) leaves its receipt pending.

### Security (bulk close)

- **Behaviour change: an actual bulk close needs the caller's Console project (just-akash-73o follow-up).** `destroy-all --yes` / `close-all --yes` / `close_all_deployments(execute=True)` refuse to run without `--project-id` (or `JUST_AKASH_CONSOLE_PROJECT_ID`), and refuse any dseq whose listed `projectId` is another project or missing, even when allowlisted or own-run. No flag overrides it. A key not bound to a project reaches every project of its team; Flynn's prod dseqs now live in `flynn-production`, and this keeps a bulk close out of it in code. A dry run without a project still prints the plan. `just destroy-all` takes `project_id=`.

### Fixed

- One lease-down identifier: the provider smoke now records `Code.LEASE_DOWN` (`LEASE_DOWN`) instead of its own `LEASE-DOWN` literal. `analyze_telemetry` and the Prometheus exporter count accrued `LEASE-DOWN` records and new ones as one outcome, and the exported label stays `outcome="lease-down"`, so existing alert rules keep matching (#394, just-akash-wxi).
- `runner-pool.yml`'s `failure_reason` output description now lists every `Code` member; 18 that the workflow could already return were not declared. Text only: nothing the workflow runs or emits changes (#392, just-akash-n95).
- CI: a change that touches only `README.md`, `CHANGELOG.md` or Markdown under `docs/` no longer runs the two paid E2E jobs (`e2e-shell`, `e2e-secrets`), on the pull request or after the merge. Each of those runs created paid Akash deployments, so one documentation fix cost four. A new `changes` job without secrets (`.github/scripts/docs_only.py`) sets `docs_only=true` only when it can prove it: renames count as a delete plus an add, and any doubt (unknown event, missing or all-zero commit, git failure, empty diff) leaves it empty, so the paid jobs run as before. Lint, typecheck and unit tests are unchanged and always report (GA D-20261220-210/-211).
- Removed `_backup_fallback_grace_s` and its `JUST_AKASH_BACKUP_FALLBACK_S` setting. Nothing has called them since bid selection became one bounded collection window, so the setting changed nothing. MODULE_REFERENCE.md and README.md no longer describe a 3-phase bid state machine (just-akash-412).
- Provider smoke no longer hides a create whose outcome it can't know. A receipt that can't be read or reconciled (#376), a `create_unresolved` receipt, or a `submitting` receipt without this operation's `DEPLOY OUTCOME COMPLETE` line or with the conflict marker (just-akash-xoo) is now `receipt-unknown`, which fails the provider, instead of a no-credit, no-auth or no-bid skip. The line names the receipt file and operation id. A `submitting` receipt is classified from the output (no-credit, no-auth, no-bid) only once it is settled: the deploy printed this operation's completion line with no conflict marker, and the chain census was read and shows nothing of this owner active since the run started, or the one corroborated match was closed and verified closed. An unreadable census, an uncorroborated candidate, several matches or a failed close keep the receipt and fail the provider. A smoke run that runs out of credit exits 0 only when no provider tested earlier failed. A pending receipt is kept even when its one match is closed, on the first try or on the final cleanup's retry. Once the create was submitted, only the create's own refusal status (402, or 401/403) gives a no-credit or no-auth skip: not a 401 from the orphan lookup after an upstream timeout, not one quoted inside a 500, and never anything after a create that returned a DSEQ (a failed lease and its cleanup errors are deploy-failed). A final close that isn't verified fails the provider, whatever it scored, and keeps the receipt. Each provider is tested once, in first-seen order, even when it is repeated with `--provider` or listed as both preferred and backup under `--all`. After the create was sent, a credit or credential skip needs deploy's own `DEPLOY CREATE REFUSED operation=<id> status=<n>` line, which it prints only when the Console refused the create (an API error that is not an upstream timeout), and a census that found nothing of ours active. Error text never makes that skip, so a 401 or 402 quoted in upstream prose, a connection error, a malformed DSEQ, or a deployment that reached the chain and was closed are deploy-failed (Sentinel al0mso, kbimvw, cbht79).
- Chartered placement stamping now refuses an SDL whose rewrite would leave a deployment reference pointing at no placement group (for example an explicit `? <service>` key), as run stamping already did. docs/PROTOCOL.md names where the provider address and `hostUri` come from, and its Python example now defines the reply decoder and awaits the frame handler (CodeRabbit on #555).
- `test_no_provenance_read_for_a_canary`'s aged case has a fixed id (`aged-41d`). Its value comes from the clock, so the id changed every run, and a test-by-test comparison of two runs (the maintainer factory's verify) saw one test vanish and another appear (just-akash-53c).
- The v1.17.0 entry's rejected-retry bullet no longer states retry arithmetic. The released text had it backwards (the pass-rate went to ~p³), and the corrected form needed an unstated independence assumption; the bullet now gives only the reason the retry was rejected. The exec-reliability doc test also counts comprehensions as loops, so a `_run` repeated by a list, set, dict or generator comprehension in `_check_exec` fails it (just-akash-dyl, CodeRabbit on #556).
- Dependabot no longer proposes bumps of the self-referenced `runner-teardown.yml` pin in `runner-pool.yml` (kept at `f69f612d` on purpose by the #483 rollback repin). Each such PR (#501, #531) failed Unit tests on the pin guard. A test checks the ignore entry (just-akash-iuc).
- `list_deployments` waits 2 s, then 12 s, between inconsistent passes instead of a flat 2 s, and still raises after 3 (#281). Bid probe's reaper failed 3 of 4 runs on 2026-11-19 on a single page reporting `total = rows + 1` (13/14, 8/9, 19/20) for ~6 s right after its own create/close cycle. Each retry now logs `pass k/3: rows=R total=T`, and a listing that settles after a retry logs `consistent on pass k/3 … rows=R total=T`. A later run therefore shows whether the Console count settled or stays genuinely off by one.
- `stamp_run` now moves a flow-style `deployment` reference (`<key>: {profile: …, count: …}`) together with the placement key it renames. Only whole-line (block-style) keys were rewritten, so a flow-style reference was left un-scoped — the stamped SDL named a placement group that no longer existed, which Akash rejected at deploy (#349).
- Placement keys are renamed only where they are placement keys: `profiles.placement.<KEY>` and `deployment.<service>.<KEY>`, whatever the value (block, flow mapping, anchor). A service written as one flow mapping (`web: {<key>: {...}}`) has its reference renamed too. A key elsewhere that shares the name (`params:`) is left alone, and `key:{...}` with no space is read as the scalar it is. After the rename, an SDL whose `deployment` names a placement group that doesn't exist is refused before create (just-akash-mj9).
- `docs/DEVELOPING.md`'s Setup note named only `websockets`, `pexpect` and `pyyaml` as the runtime dependencies; the direct runtime dependencies are those three plus `akash-lease-core`, which `pyproject.toml` declares (just-akash-a5w).
- `docs/ARCHITECTURE.md` and `docs/MODULE_REFERENCE.md` no longer say that a malformed result frame and a clean close "both raise": the temporary issue-#85 shim still returns 0 for a result payload that is a JSON object with a null `exit_code` or no `exit_code` key (it logs a warning and can emit the `EXEC_EXIT_CODE_UNKNOWN` diagnostic, and the `analyze-telemetry --shim-survey` survey counts the probe records); every other malformed 102, and a clean close before any result, still raise.

### Security

- Six workflow_dispatch workflows (close-orphans, cleanup-stale, bid-probe, lease-intent-backfill, provider-canary, provider-smoke: seven jobs, with provider-smoke's `report`) loaded `./.github/actions/sops-env`, which holds the shared Console wallet key, with no ref check. Any repo writer could dispatch a branch whose code closes or spends on that wallet. Each of those jobs now runs auto-topup-audit.yml's "Refuse to run from a non-default ref" step before checkout. The step compares the full `github.ref` with `refs/heads/<default_branch>`, so a tag named `main` fails. A schedule event passes on `github.event_name`, because GitHub runs it only from the default branch and its payload has no `default_branch`. `check_repo_invariants.py` gains `check_dispatch_ref_guard`: every dispatchable job that loads sops-env must run that guard FIRST, before its first checkout and sops-env step, with no step ahead of the guard, no `if:`, `continue-on-error` or early pass on the guard, and no `always()`/`failure()` step between the guard and sops-env (openmix-17uy round 4: bid-probe's "Record run start" moved after the guard, and the checker now names a job whose guard is not its first step; round 5: a guard whose binding uses a GitHub reserved variable name — whose `env:` assignment is ignored at runtime — no longer counts, and the schedule early-pass test requires each of the five schedule-triggered jobs by name instead of counting which guards happen to bind the event; round 6: the reserved name is rejected on either side of the comparison — a guard whose `DEFAULT` binding is a reserved name is unguarded too — so the regression covers a reserved name bound to `github.event.repository.default_branch`, not only to `github.ref`). No environment counts as protected until one with required reviewers exists (openmix-17uy). The guard binds only revisions that carry it: a branch that rewrites its own workflow file can drop it. The real boundary still needs an owner-configured protected environment.
- **Behaviour change: `destroy-all` / `close-all` / `AkashConsoleAPI.close_all_deployments()` are never unscoped (just-akash-73o).** On 2026-11-19 an unscoped bulk close on the shared console-2 account closed 14 deployments, including four Flynn prod leases. A bulk close now closes only dseqs whose group name carries `--run-tag` (this run's id) and/or an explicit `--allow-dseq` list. Flynn prod placements (`flynn-*`, `fleet-*`, `dcloud`, `akash`) and `JUST_AKASH_PROTECTED_DSEQS` are refused even when allowlisted, as is an allowlisted dseq whose group names cannot be read. Without a scope it closes nothing (exit 2); without `--yes` it is a dry run that prints the CLOSE/SKIP/REFUSE plan. The interactive "Destroy all? (y/N)" prompt is gone. `--override-protected` is human-only: refused under `CI`, `GITHUB_ACTIONS`, an agent environment, or without a TTY. Tags are dropped only for dseqs actually closed. `just destroy-all` takes `run_tag=`, `allow_dseq=` and `yes=yes`. Fleet rule: no agent or agent-launched job runs a bulk close against a shared account; see [Scoped bulk close](README.md#scoped-bulk-close).

- The owner-corroboration source-registry digest (`OWNER_CORROBORATION_REGISTRY_SHA256`) is a literal (`ce772637…`), not computed at import from `OWNER_CORROBORATION_SOURCES_V2`. A digest derived from the registry it guards matched any edit to that registry, so the runtime digest check could never refuse. A changed voter now makes every destructive identity read refuse until the literal digest is replaced (bumping the registry version with it is a maintainer rule the code does not check); a test pins each voter's `source_id`, URL and chain id (just-akash-uwr).
- Gitleaks: `.gitleaksignore` allowlists one verified false positive by fingerprint. A generated SHA-256 digest manifest (`python-source.cjs` on the unmerged `codex/keydb-qualification-unused-recover-428cc-20261025` branch) matched `generic-api-key`, and because the scan covers every branch it failed Secret Scan on every PR.
- Secret Scan's Gitleaks job scans only what each event adds: a pull request its base..head, a merge group its base..head, a push to main its before..sha. Previously `gitleaks detect` without `--log-opts` ran `git log --all` on every PR, so one abandoned branch turned every PR red (openmix-g442m). Merge commits are scanned with `--diff-merges=remerge`, so a secret written into a conflict resolution is now caught. On PRs and merge groups, `.gitleaks.toml` and `.gitleaksignore` come from the base, and the range fails if it adds a gitleaks or TruffleHog inline escape, changes `.gitleaks.toml` or `.gitleaksignore` together with other files, or adds a `.secrets.baseline` entry not audited as `"is_secret": false` (the baseline itself still lands with its code, which detect-secrets needs; its comparison now ignores the audit fields). A daily all-branch scan (every branch, tag and closed-PR head) files ONE `secret-scan-all-branches` issue instead of reddening PRs, and fails closed on a failed scan, a missing or unparseable report, or a scan job whose checkout held fewer branches or tags than the API listed. The daily run has its own concurrency group, so a push to main no longer cancels it. Plant tests P1-P8 run against the pinned gitleaks in the new `Secret Scan plant tests` job.
- Runner pool, provider probe and native reader move to `df-akash-runner@sha256:e71bf4be…`, rebuilt for the eMudhra/emSign intermediate-CA compromise (CVE-2026-111943; df-cicd-rpi.1). Pool and probe move together, so providers stay qualified against the image the pool runs. The native reader moves with them, because the public BB template requires the pool image to carry its digest. The separate BB ce1 profile is unchanged.
- Runner pool, provider probe and native reader move to `df-akash-runner@sha256:644223f5…` (actions/runner 2.339.0). A caller that pulls through a private mirror needs this digest in that mirror before it repins. The `bb-ce1` profile images (public and private mirror) move to the same digest, so a caller of that profile also needs it in the `df-akash-runner` mirror.

### Added

- `just_akash_smoke_latest_latency_timestamp{provider,feature}`: the Unix time of the smoke run whose PASS produced `just_akash_smoke_latest_latency_ms` for that pair (#507). The latency gauge holds the last good value across failing and never-reached runs, and the only freshness was the one run-wide `just_akash_smoke_last_run_timestamp`, so a leg that aborted part-way left its unreached features serving an earlier run's timings while the run read fresh. Consumers can now exclude a carried-forward timing by its own age. Same labels and series set as `latest_latency_ms`; existing families unchanged.

- `credentials-sops` for `runner-pool.yml` (df-grafana-2tr; teardown got it in #472): with it
  set and `CREDENTIALS_AGE_KEY` passed, the pool reads `AKASH_API_KEY`, `AKASH_API_KEYS` and
  `GH_RUNNER_PAT` from the caller's `secrets/akash-runner.sops.env` in one step with the
  checksum-pinned SOPS (JSON output, so a newline-separated `AKASH_API_KEYS` keeps its real
  newlines; each wallet key is masked on its own), exporting only those three names, so a
  caller under a SOPS-only secrets
  rule passes only its age key. A directly passed secret still wins. The pool forwards the input
  and key to its rollback teardown (already pinned to #472's merge commit by #474). Default
  false: existing callers are unchanged.
- Lease charters for placements Flynn counts as ours (`flynn-*`, `fleet-*`, exactly
  `dcloud`/`akash`; openmix-pvr6.1). `deploy --charter FILE.json` (or
  `JUST_AKASH_CHARTER_JSON`) POSTs the charter to Flynn before the credit probe and refuses
  the deploy if Flynn does not accept it, stamps `.<charter_id>` into `flynn-`/`fleet-`
  placement names (≤ 62 chars, prefix kept, a cut key ends in a short hash so two long keys
  never merge into one group, a key carrying an older charter id is re-stamped; `dcloud`/
  `akash` are exact names in Flynn and stay unstamped), creates the order at the 0.5 minimum
  and tops it up after the lease to `max_hours × bid uact/block × 600 × 1.15` (capped at
  `max_act`; a bid not in uact is refused before every lease attempt), switches auto top-up
  off, or ON when `prod_pinned` (read back either way), and binds the charter to the final
  dseq. A failed top-up closes the lease; a failed bind keeps it and emits
  `CHARTER_BIND_FAILED`. Without
  a charter, `JUST_AKASH_CHARTER=warn` (default) emits `CHARTER_MISSING` and proceeds;
  `enforce` refuses before any create. `dfci-*`/`just-akash-*` deploys are unchanged.
  Needs `FLYNN_API_URL` + `FLYNN_INTERNAL_API_KEY`, and the wallet label from the charter's
  `wallet_label` or `JUST_AKASH_WALLET_LABELS`; with several keys the label must be confirmed
  for the wallet the pool selected (by the map), or the deploy refuses before the POST.
  `prod_pinned` must be a JSON boolean. `CHARTER_DEPOSIT_FAILED` carries `closed` and says
  "close FAILED; close it manually" when the close itself failed; runner-pool recovers its
  dseq for teardown. `update` re-stamps the charter id (`--charter-id`, else read back from
  the deployment's group names) so the PUT names the same placement group as the chain.
  `python -m just_akash.deploy` takes `--charter` / `JUST_AKASH_CHARTER_JSON` too.
  The gate also reads placement keys with YAML, so a 4-space, commented or quoted
  `placement:` block of ours is gated too, and refused (`SDL_ERROR`) when a charter would
  have to stamp it. A charter from `JUST_AKASH_CHARTER_JSON` is ignored for a placement
  that is not ours; a stamping refusal is an error message, not a traceback.
- `lease-intent-backfill.yml` (Flynn openmix-h2l7): the dispatch-only caller of
  `lease_intent backfill`, for canaries that were already running when intents landed
  (provider-canary.yml registers one only at deploy). Inputs reach the shell through env and
  `dseqs` is validated as digits before splitting; enforce mode, so a refusal fails the run.
- `python -m just_akash.lease_intent` (Flynn openmix-h2l7): persistent provider canaries record
  WHY they exist in Flynn's lease intent ledger (Keycloak client `just-akash-lease-intent`,
  Akash-Console #1147). `provider-canary.yml` registers a CAPACITY intent before each canary
  deploy, binds it to the dseq, and abandons it when the provider does not bid; `close_orphans`
  closes the intent after a verified close. `backfill` registers leases that already run with
  limits computed from their chain age (age + horizon), never a bare horizon. Inert and silent
  until `JUST_AKASH_LEASE_INTENT_CLIENT_SECRET` exists; warn mode never blocks a canary.
- Read-only `verify-finalized-closed` adapter for the pinned core execution-closure
  envelope: complete creation identity, successful exact close transaction inclusion,
  common finalized state height and complete agreeing deployment/group/lease populations.
  Registered observations refuse redirects and missing height echoes. Financial
  settlement remains separate; runner migration and durable broker wiring remain gated.
- `job-needs` for `runner-pool.yml` (just-akash-wyjz, GA D-20261224-224): an optional JSON map
  from job id to what that job needs from its runner, such as
  `{"build": "memory:4Gi,disk:20Gi,exec-tmp"}`. The pool job checks it before any lease. A
  malformed map, an unknown need, a need the pool can't give, or more memory or disk than the
  pool's own `memory` and `storage` fails the pool job with no deployment and the new
  `failure_reason` `JOB_NEEDS_REFUSED`; the error line names each job and the fix. An empty map
  refuses nothing, and the run says that nothing was declared and nothing was checked, so
  existing callers are unchanged. A pass means that the pool's settings allow the declared
  needs; nothing is tested on a runner. The check is the new standard-library file
  `just_akash.runner_needs`, split out of `runner_namespace_admission`. The workflow scan's
  refusal no longer offers declaring the need as a remedy, because that is refused as well.
- `just_akash.runner_namespace_admission`: refuse a pool job that needs what the runner pool
  cannot give (#398, GA D-20261223-171 and D-20261223-287). Three checks, of which
  `runner-pool.yml` runs only the first, on its `job-needs` input (see that entry):
  - `check_declared`, before any lease: the needs in `RUNNER_POOL_DECLARES_NEEDS`. The pool
    cannot give `container-build`, `container-run`, `compose`, `user-namespace`,
    `mount-namespace`, `kvm`, `fuse` or `docker-socket`, so those refuse, as does an unknown
    name. `memory:8Gi`, `disk:20Gi` (an amount in Gi or Mi, or in G or M with the same
    meaning) and `exec-tmp` admit, for the probe to verify.
  - `probe --require a,b`, in the lease: tests each need directly and exits 3 naming every
    missing one; a check that could not be made is missing. Memory is bounded by the cgroup
    limit, and is 0 when no limit file is visible. Disk is bounded by `--lease-storage` (or
    `RUNNER_POOL_LEASE_STORAGE`), and is missing without it.
  - the workflow scan (`--workflow-path`, with the text in `ADMISSION_WORKFLOW_TEXT` or
    `--workflow-text-file`): only refuses early. `docker`, `podman`, `buildah`,
    `docker-compose`, `podman-compose` or `unshare` refuses when it is the literal first word
    of a line in a run step, whatever its arguments (just-akash-0pul). So
    `docker build -t "$IMAGE" .` refuses. A tool behind an operator, a condition, a
    `VAR=value` word, a launcher (`sudo`, `env`, `timeout`) or a function of the same name, or
    named by a variable, is not refused. An operator directly after the word (`docker; ls`,
    `docker>log`), a line continuation, a comment at the end of an earlier line and CRLF line
    endings do not hide a tool. A step is read only up to its first line that is not literal
    to its end; a line that opens a here-document is such a line. Known limit: a backslash in
    the tool word (`\docker`, `d\ocker`) is not decoded, and the command goes to the probe.

  The scan never says that a job is clean. When it does not refuse, it exits 0 with one line:
  nothing was proven, the in-lease probe decides, and the lines of the file where reading a run
  text stopped, if it did (the first 10, then a count; where YAML joins the lines of a text,
  the line where that text starts). An unusable workflow path, no readable
  text, YAML that is invalid, has a merge key or can't be loaded (such as an impossible date) and
  a text without a `jobs` mapping are bad input: exit 2 with a short reason. It does not read `uses:`,
  `container:`, `services:`, scripts, or steps under a shell other than `bash` or `sh`. The probe verifies only the needs passed to it, so it cannot prove
  that the declaration is complete; with no need in `--require` it ends as "nothing checked", exit 5,
  never as a pass. Exit codes: 0 nothing proven (scan) or
  every required need present (probe), 2 bad input, 3 refused, 5 nothing checked (probe). The
  file is parsed as data by a `yaml.SafeLoader` subclass that refuses merge keys; text over
  1,000,000 characters, brackets nested over 100 deep, and anything past 10,000 steps or
  2,000,000 characters of run text are not read.

### Fixed

- `runner-pool.yml` declares `GH_RUNNER_PAT` optional (df-grafana-2tr). #481's `credentials-sops`
  supplies it from the caller's SOPS file, but the secret was still `required: true`, so a
  SOPS-only caller (which may not reference it) could only call the pool by omitting a required
  secret: a startup failure with zero jobs. The PAT preflight already refuses an empty token from
  either source (`RUNNER_PAT_MISSING`) before any lease; a test now executes that refusal.
- The pool's rollback teardown pin and its native-reader `just-akash-ref` literal move from
  `4318e32d` to `f69f612d` (#482's merge commit; `runner-teardown.yml` is byte-identical), so a
  native-reader rollback loads the JSON-decrypting `sops-env` action and a newline-separated
  `AKASH_API_KEYS` reaches the teardown as separate keys (df-grafana-3nk).

- `.github/actions/sops-env` decrypts to JSON instead of dotenv (df-grafana-3nk). sops' dotenv
  output escapes a newline as a literal `\n`, so a newline-separated `AKASH_API_KEYS` reached
  `runner-teardown.yml`'s `credentials-sops` (and any other reader) as one broken key. Every
  line of a value is now masked on its own (a single `::add-mask::` printed a multi-line
  value's second line), wallet keys are masked one by one, the heredoc delimiter is random (a
  value line equal to the old fixed `__SOPS_EOF__` could inject variables), and a jq failure
  fails the step. Its sops is now always the checksum-pinned 3.13.1 (`620a9d7e…`, as in
  `runner-pool.yml`), never whatever `sops` is already on PATH. Teardown callers get it
  through `just-akash-ref`; the pool's native-reader literal moves in a follow-up repin.

- `cleanup_stale` judged the three live persistent canaries `STALE-owned`, and the
  scheduled sweep has failed every run since 2026-09-09. `--reap-owned`'s age rule (#241)
  reaches any owned service older than 48h, and a canary is owned and meant to live for
  weeks, against `sdl/canary.yaml`'s "matches no stale rule". The only thing stopping a
  close was the identity policy holding their legacy group names. That hold made each dry
  run exit 2 while reporting `stale (closable): 0`. A canary stamped with a closable CI
  identity would not have been held, and `--execute` would have closed it. Service set
  exactly `{canary}` is now `LEAVE-canary`, ahead of every age and ownership test, with no
  provenance read. Orphaned canaries stay a human close decision (#386).
- The bid probe's chain cross-check could not confirm a no-bid, so every no-bid since
  2026-08-30 was `no-bid-unverified` (a skip) and the autobidder's `bidprobe-nobid` page
  could not fire. Two causes, each enough on its own: the owner filter was read from the
  Console create response, which has no owner (`{dseq, manifest, signTx}`), so the query
  went out by dseq alone and timed out; and the request used urllib's default
  `Python-urllib` User-Agent, which Cloudflare in front of both default LCDs answers with
  HTTP 403. The probe now resolves the owner once per run from `account_address()`, and
  `_chain_bids_exist` sends its own User-Agent.

### Docs

- `exec-reliability-investigation.md` (just-akash-9uz): rows 5-6 of the remediation table and the guardrail paragraph no longer describe a retry in the smoke `exec` check — `_check_exec` runs the exec once (the retry-on-empty proposal was rejected in v1.17.0). The retry-exhaustion wording is replaced with what the code has: the transport drain recovers only in-flight frames, not stdout dropped upstream; the smoke run's evidence is the `FRAME-TRACE` line (`recovered=N`), not the `flaky-pass` marker; row 5's 45 s is the exec check's subprocess timeout; row 6's quarantine is the configured `SMOKE_QUARANTINE_PROVIDERS` list, with no failure-count gate in code.

### Diagnostics (e2e lease-shell)

- **A spent lease-shell exec budget is a provider-latency outcome, not an exec defect (#391).** In `test_shell_e2e`, a lease-shell exec/inject call that hits its 30s timeout now fails with the typed `ProviderLatencyTimeout` — command label and budget, never command output or env values — reported as its own named outcome instead of `Unexpected error: ... timed out after 30 seconds`; a real exec failure (non-zero exit, bad output, transport error) still reports as an exec failure. No retry, no budget change, and the CLI's own `exec` timeout mapping is a separate decision (noted in the #391 handback).

## [1.50.0] — 2026-10-20

### Changed

- Prepare SDK 1.50.0 with owner corroboration registry 4: replace Crouton
  Digital with Allnodes' PublicNode route and retain the exact Polkachu entry.
  Preserve the observation algorithms, proof mode, source provenance, core 0.18.0
  pin and existing budgets. Public archive capability and candidate observations
  do not establish consumer activation: regenerate and authenticate the required
  execution history, catalog and owner creation bundles before adoption. Preserve
  registry 3 and registry 2 artifacts as dated evidence; do not relabel them as
  registry 4. See [registry migration](docs/owner-corroboration-registry.md).
  This preparation does not declare a released or fully qualified consumer.

## [1.49.0] — 2026-10-18

### Changed

- Prepare SDK 1.49.0 with owner corroboration registry 3: Crouton Digital and
  Polkachu replace the registry 2 sources. Keep the two independent voters,
  complete signed creation and transaction-index proofs, common finalized height,
  exact height echoes and existing freshness limits. Retain core 0.18.0 and the
  existing proof API; the `OWNER_CORROBORATION_SOURCES_V2` Python name now exposes
  the explicitly versioned registry 3. Registry 2 history is not relabeled:
  consumers must regenerate and authenticate history for the new registry before
  enabling it. See [registry migration](docs/owner-corroboration-registry.md).
  This preparation does not establish release or production qualification.

### Fixed

- Send the SDK's existing `just-akash-balance/1.0` User-Agent from the native
  execution observer, matching its chain reader. An October 18 paired request
  to Polkachu returned HTTP 403 with urllib's default User-Agent and HTTP 200
  with the existing SDK identifier. Proof predicates and transport bounds remain
  unchanged; full candidate observation qualification is still required.

## [1.48.0] — 2026-10-08

### Added

- Pin the actual immutable core v0.18.0 wheel with the additive fee-only
  `transaction_fee` DATA purpose. It retains the confirmed original create,
  deployment, creator leaf and lifetime maximum; unknown and failed fees remain
  charged. A typed proposal never grants signing or broadcast authority.
- Check the new DATA purpose in the isolated installed release wheel and refuse
  core 0.17 or a missing purpose. Actual registered fee attribution, durable
  financial CAS, independent ACK and effect-boundary enforcement remain required.
  Existing SDK runtime, request authorization and closure behavior are unchanged.

## [1.47.0] — 2026-10-08

### Added

- Pin the actual immutable core v0.17.0 wheel containing additive financial data
  proposals and strict canonical recovery. Native liability vectors, retained
  one-use effect identities and unknown charges are data contracts; they do not
  authenticate a quote, grant signing or sending authority, or release exposure.
- Verify those financial data and codec capabilities in the isolated installed
  release wheel, alongside the existing execution-closure API. Existing runtime
  and deposit request authorization, wire bytes and closure semantics are unchanged.

## [1.46.0] — 2026-10-07

### Added

- Explicit `create_runtime_body` and `AuthorizedConsoleCreate.submit_runtime_limit`
  for the exact Console `{sdl, runtimeLimitHours}` payload. The deposit variant
  remains compatible and separate. Both variants share the durable authority
  binding, one-use lock and final-byte guard at the actual socket opener.
- Reject mixed or cross-wired payload authority, invalid runtime hints and
  tampered request bytes. Uncertain outcomes retain their operation and cannot
  replay. Runtime hints and deposit fields do not establish financial exposure;
  the trusted broker still supplies qualified policy and exposure evidence.

## [1.45.0] — 2026-10-07

### Fixed

- Separate the immutable inclusion height of historical blocks and transactions
  from their fresh finalized REST state context. Both registered sources retain
  strict transport height echoes and independently reconcile complete raw blocks,
  decoded transactions, exact inclusion heights and all indexed execution results.
  This permits proof when historical state is pruned but immutable data remains.
- Historical state probes locate a candidate close height only. A single available
  registered probe cannot establish closure: both registered sources must prove
  the actual successful signed exact-resource close transaction, matching complete
  block populations and execution results, followed by fresh complete terminal
  deployment, group and lease observations. Missing or inconsistent history remains
  unknown; positive closed snapshots still suppress replay without financial release.
- Include failed sibling transactions in complete cross-source result agreement.
  A successful hash lookup that contradicts its indexed execution result is refused.

## [1.44.0] — 2026-10-07

### Added

- Generic typed `just_akash.execution_observation.observe_execution` read-only API
  for independently corroborated execution closure and separate escrow observations.
  Complete signed creation identity fixes the deployment/group population. Exact
  successful close transactions are recovered from bounded historical state probes
  and complete matching blocks before constructing the released core closure type.
  Missing close history retains a dated closed snapshot without inventing a height;
  unknown or overdrawn escrow never becomes financial settlement.
- Guarded tag release automation: publish only a main ancestor with successful CI,
  Secret Scan and Security runs on the exact source commit. Tag, project version and
  wheel filename must agree; closed pinned build dependencies produce wheel/sdist
  artifacts and an immutable SHA-256 consumer pin.

## [1.43.1] — 2026-08-22

### Fixed

- Preserve `runner_host` as the provider auction's preferred tier and send
  unproven-but-eligible runner providers through the backup tier. Sorting a
  single preferred list did not enforce preference: a cheaper unproven bidder
  could still beat a proven runner host during the shared 60-second auction.

### Changed

- Adopt `akash-lease-core` v0.7.0's two-window contract: collect all preferred
  bids for up to 60 seconds and select the cheapest preferred; if none bids,
  continue only until the first eligible fallback arrives, bounded by
  `--bid-wait-retry` (120 seconds total by default).
- Structured runner provider specs now separate operator preference from
  measured `runner_host` capability. `runner_deny` entries are removed before
  either tier reaches the deploy command, and preferred/denied overlap is a
  configuration error.

## [1.43.0] — 2026-08-22

### Changed

- **Every normal deployment now gives bidders one equal-opportunity window before choosing a provider.** The former three-phase path could accept a preferred provider during a first-wins grace phase, so an early Sofia or Helsinki bid could pre-empt a cheaper Lisbon bid that arrived within the intended grace period. `deploy` now collects for one bounded window (`--bid-wait`, default and maximum 60 seconds), then delegates the decision to `akash-lease-core` v0.6.0: cheapest open preferred bid when one exists, otherwise cheapest open eligible fallback. `--bid-wait-retry` remains accepted for command-line compatibility but no longer creates a second selection phase.
- **Provider-auction semantics are no longer owned by this repository.** `just-akash` now pins the immutable `akash-lease-core` v0.6.0 release wheel and acts as its Console/clock/workflow adapter. The same core contract can therefore govern DigitalFrontier-infra's Console and wallet paths without copying the winner-selection algorithm.
- **Multi-key Console wallet selection is native instead of workflow-local shell.** Set `AKASH_API_KEYS` (newline, comma, or semicolon separated) with the existing `AKASH_API_KEY` as an optional fallback. Before a create, `just-akash` resolves distinct accounts and uses the shared `akash-lease-core` v0.6.0 ranking to choose the richest account that can fund the requested deposit. Multiple keys for one account count once. DSEQ operations can positively locate the owning account, so cleanup does not re-run a changing balance decision and accidentally close with the wrong key.

## [1.42.0] — 2026-07-28

### Added
- **`capacity-probe` — "will N×GPU actually place right now?" answered by a real bid, not the provider `/status` inventory.** The provider inventory is unreliable for this question: it collapses **rented / available / provisioning** into one number, and a node mid-image-pull / mid-GPU-reset drops out of `allocatable` entirely (reads as *non-existent*), so `allocatable.gpu=0` cannot be distinguished from "dead". The chain's order/bid market is the ground truth. `capacity-probe --gpu-model v100 --gpu-count 2` creates a **throwaway order** requesting that GPU shape, polls for open bids, reports which providers bid (and at what price), then **closes the order without ever creating a lease** — no container runs, and the order's minimal deposit is escrowed only for the poll window. `--provider` filters the reported bidders; `--json` for scripting. Codifies the manual "deploy an alpine+GPU and see if it bids" probe that kept being rewritten as throwaway scripts — with the order-cleanup enforced in a `finally` (the escrow-leak the ad-hoc version kept producing) and pinned by tests. New `just_akash/capacity.py`.

## [1.41.0] — 2026-07-28

### Added
- **`lease-status` — reconcile the lease states a provider's `/status` inventory can't separate (#107).** A provider's aggregate `/status` collapses **rented / available / provisioning** into one number, and a node mid-image-pull or mid-GPU-reset drops out of `allocatable` entirely, reading as *non-existent* — so a busy or provisioning node is indistinguishable from a dead one. `lease-status` answers the tenant-side question authoritatively from the Console API (which proxies chain state): per deployment it prints the chain `deployment_state`, each lease's `state` + `provider`, and the **escrow balance remaining** (from `escrow_account.state.funds`), with a `closeable` flag set when the deployment/lease is terminal, the escrow is closed, or the balance has drained to zero. `--closeable-only` narrows to exactly the set worth `destroy`-ing to stop escrow bleed (the authoritative "which leases should I close?" answer, read from chain rather than guessed from a provider's ambiguous inventory); `--all` includes closed deployments; `--json` for scripting. Sourced via `list_deployments` (one API round-trip) rather than raw akash-module LCD queries, which public LCD nodes return **501** for. Verified live against an 18-deployment account (2 flagged closeable).

## [1.40.0] — 2026-07-22

### Added
- **`just_akash_smoke_latest_latency_ms{provider,feature}` — per-run timing for SPC/drift charting.** The cumulative p50/p95/p99 summary smooths every new run into all of history, so a feature quietly getting slower is invisible until it breaches a static ceiling. This gauge carries the most recent PASSING run's latency per (provider, feature) — one point per smoke run — so Prometheus retention becomes an individuals (XmR) series a statistical-process-control panel can put control limits around. PASS-only with last-known-good semantics: a failure's time-to-failure never pollutes the timing series (failures alert via the latest-outcome series). Downstream: the DePIN-LiveAutobidder provider dashboard's "Feature Timing Drift — SPC" row charts this with 30d ±3σ bands and a fleet-wide drift z-table.

## [1.39.0] — 2026-07-22

### Added
- **CI now enforces the two repo invariants that kept silently regressing.** New `.github/scripts/check_repo_invariants.py`, wired into the Secret Scan workflow as a fast dependency-free gate. (1) **SOPS is the only secret channel** — the v1.35.0 migration left `SOPS_AGE_KEY` as the sole GitHub secret, but two later PRs re-added a direct `secrets.AKASH_API_KEY` (once in the Prometheus work, once in `cleanup-stale`, fixed by #92), each caught by hand *after* merge. A direct reference is ordinary-looking YAML and it works, so the migration erodes one workflow at a time with nothing to surface it; the guard now fails the build, naming the file, line, and the `sops-env` action to use instead. It matches only inside `${{ }}` expressions, so the detect-secrets baseline *filename* (`.secrets.baseline`, which appears in these workflows) can't trigger a false alarm, and it allows `GITHUB_TOKEN`, which is auto-provisioned per job and could never live in SOPS. (2) **The changelog stays coherent** — versions must be unique, strictly descending, and match `pyproject.toml`; a merge had already left main with two `## [1.37.0]` sections, the stray one sitting below 1.36.1. Every check is pinned by a test built from the regression that actually happened, plus one that asserts this repo satisfies the rules it enforces.

## [1.38.0] — 2026-07-22

### Added
- **The smoke matrix now shows how long each feature took, not just whether it passed.** Pass/fail is the lagging binary; latency is the leading signal — a feature that still passes but has doubled in latency is exactly the regression worth catching, and until now seeing it meant cross-referencing the accrued telemetry report in a different job. The per-run matrix renders the timing beside each outcome (`PASS 1.6s`, `PASS 267ms`, `PASS 30.8s`), read back from the same telemetry records the analyzer consumes so the two can never disagree about how long something took. A **failing** feature keeps its timing ("failed after 30s" and "failed instantly" are different problems and the timing is the tell); a skipped one (`NO-BID`, `-`) renders blank rather than `0ms`, which would read as instantaneous. Columns size to their widest cell so the table stays aligned as timings vary between `354ms` and `30.8s`, and the provider column now uses the same 14-character truncation as the accrued report, so a provider reads identically in both tables (the full address is still printed in the per-provider header above).
- **`just_akash_smoke_latest_outcome_info{provider,feature,outcome}` — the state view alert rules should gate on.** The cumulative outcome counter answers "how often has this failed" but not "is it failing NOW": at one smoke run per day, a downstream `increase(...[26h]) > 0` alert keeps paging for a full day after a single transient flake the very next run already passed (measured today: onidc `update` FAIL 17:03 → PASS 17:16, warning pinned firing all evening). The exporter now also emits an info-style series carrying each (provider, feature)'s LATEST outcome; when the outcome flips, the old outcome's series disappears from the exposition, so a NoData=OK rule matching only failing outcomes auto-resolves on the next passing run. Rendered against live accrued data: 33 series, onidc `update` correctly reads `pass`.

## [1.37.0] — 2026-07-21

### Added
- **The issue-#85 compatibility shim is now measurable — its removal condition was previously impossible to evaluate.** The null/missing-`exit_code` shim shipped with a documented exit criterion ("zero occurrences across all active providers over 30 consecutive days") and a code comment describing it as "telemetry-gated"… but no telemetry hook was ever built. The shim only wrote a human `_logger.warning`, and a prose log line cannot be counted per provider over time, so the 30-day clock could never start and the "temporary" shim had no path to removal. Three changes close the loop. (1) The shim now also emits a structured `EXEC_EXIT_CODE_UNKNOWN` diagnostic (`context.shape` distinguishing `a null exit_code` from `no exit_code key`) through the same `akash-diag` rail Sentry/CI already consume. (2) The provider smoke parses that event from **every** exec's stderr — not just the `exec` check, since under-counting would let the clean streak run out on partial evidence — and records the shapes on the run's `exec` telemetry row as `exit_code_shapes`; the field is **absent** when the shim never fired, so absence is the clean signal and can't be confused with a pre-instrumentation row. (3) `analyze-telemetry --shim-survey` (plus `just smoke-shim-survey`, and a non-gating step in the daily smoke's report job) reports occurrences per provider, the clean-day streak, and a verdict: KEEP THE SHIM / NOT YET / REMOVABLE.

  The survey refuses to count records below `SHIM_SURVEY_MIN_VERSION`: they predate the instrumentation, so their silence means "not measured", not "clean" — counting them would start the 30-day clock in the past and retire the shim on evidence that was never collected. Verified against the live accrued telemetry (2,486 real records): the survey correctly admits **none** of them as evidence and reports "the survey starts once a smoke run on v1.37.0+ lands."

## [1.36.1] — 2026-07-21

### Fixed
- **The bounded re-deploy round can now actually recover from a provider-specific lease failure — it was guaranteed to re-pick the provider that had just failed (issue #84).** 1.33.0 taught the lease step to recover from a `404 no lease for deployment` by closing the un-leaseable order and re-creating it, but the re-selection had no provider diversification whatsoever: `failed_providers` was cleared immediately before the round, and `_poll_fresh_bid` took no `exclude` argument at all — it simply returned `min(pool, key=price)` over the unfiltered tier pool. So whenever the provider that just failed was also the cheapest bidder, the fresh order deterministically re-selected it and the single re-deploy round was spent reproducing the identical failure (observed in E2E run 29765070530, which re-picked the same provider and failed twice with the same 404). The fresh order now **de-prioritises** the provider(s) that just failed: preference order is fresh-preferred → fresh-backup → failed-preferred → failed-backup, so a provider that has not just failed always wins, tier order intact — a working BACKUP now beats a failed PREFERRED.

  Deliberately **soft, not a ban**: with n=2 we cannot prove the provider is at fault (versus Console-side order GC/propagation), and the allowlisted market is thin, so if the de-prioritised provider is the only bidder on the fresh order it is still leased — after the same courtesy window BACKUP already gets (`JUST_AKASH_REDEPLOY_BACKUP_COURTESY_S`, 20s), giving another provider a real chance to bid first. And deliberately **scoped to the 404 path**: a `stale` failure belongs to the ORDER's ~5-min bid clock, which every bid shares, so it carries no provider-specific signal — on a new order that provider is as good as any, and skipping it would shrink a thin market for nothing. The operator log names who is being skipped and that it is not a ban. The "not a ban" guarantee holds even under misconfiguration: if `JUST_AKASH_REDEPLOY_BACKUP_COURTESY_S` is set at or above `JUST_AKASH_REDEPLOY_WAIT_S` the courtesy window can never open before the poll gives up, so a de-prioritised bid seen during the wait is leased on the way out rather than silently turned into a hard ban.

## [1.36.0] — 2026-07-21

### Added
- **`cleanup_stale` — an on-demand escrow reaper for leaked test deployments.** Every active deployment holds its deposit in escrow against the deploy-credit grant; leaked test deployments starve the account until deploys 402 (measured today: ~$191 of a $246 grant locked, free credit under the $5 deposit floor — e2e red for hours). The daily smoke's sweep only reaps `{probe}`-service deployments, so e2e leftovers (service `backtest`) accumulate with no reaper. `uv run python -m just_akash.cleanup_stale` prints a per-deployment verdict table (dseq age from the ms-epoch dseq, service set, verdict) plus granted/locked/FREE credit; `--execute` closes ONLY the unambiguous test residue: `{probe}` older than 1h, `{backtest}` older than 48h. Real/unknown services (`node`, `runner`, `train`, …), empty service sets, and unknown ages are always left alone — same fail-safe posture as the smoke sweep. Ships with a `workflow_dispatch` workflow (`cleanup-stale.yml`, dry-run by default, serialized with the smoke via the shared concurrency group) so the reaper runs where the API key already lives.

## [1.35.0] — 2026-07-21

### Added
- **The Grafana last mile — the rendered metrics now ship to a fetchable URL, with the benchmark grades and the credit gauge on board.** 1.34.0 rendered the smoke telemetry into Prometheus format but the `.prom` died as a per-run CI artifact: nothing could scrape it, the hardware-benchmark stream wasn't rendered at all, and the deploy-credit gauge never ran in CI (the report job rightly holds no API key). Three changes close all three gaps. (1) `export-metrics --benchmark smoke-benchmark.jsonl` renders `just_akash_bench_*{provider}` gauges — delivered CPU rate, stability CV + the UNSTABLE verdict, throttle/steal/PSI + the UNDER-DELIVERING verdict, memory bandwidth — from each provider's **latest complete** grade, derived through the SAME `benchmark.resource_fidelity`/`stability` logic as the CLI report so dashboard and report can never disagree; absent inputs stay absent, never zero. (2) `export-metrics --credit-json FILE` reads a `balance --check --json` snapshot, so the credentialed smoke job snapshots the credit once and the unprivileged render step emits `just_akash_deploy_credit_usd` without ever holding the key (`--with-credit` still does the live query). (3) The accrue job now re-renders **`smoke-metrics.prom` onto the `telemetry` branch every run** — data and metrics land in the same commit, and any Prometheus can ingest the fleet's smoke health by fetching one stable raw URL (the DePIN-LiveAutobidder `price_server` splices it into its `/metrics`; Grafana dashboards + alert rules live in that repo). Rendered against the live accrued data: 234 samples, including onidc's CV 15.7% UNSTABLE flag and the under-delivering verdicts — and hetzner's conspicuous *absence* of grades (its probes aren't reaching the benchmark stage), which is exactly the kind of signal this exists to surface.

## [1.34.0] — 2026-07-19

### Added
- **Smoke telemetry is now Grafana-trackable — a Prometheus exporter turns the accrued JSONL into first-class metrics.** Until now the daily smoke's outcomes lived only as CI-log text and a `telemetry` git branch of JSONL: the natural errors we most want to watch (wallet out of funds → `no-credit`, no provider bid → `no-bid`, the lease died on-chain → `lease-down`, a full/offline provider → `no-room`) were invisible to any dashboard. New `just_akash/prometheus_exporter.py` (`just-akash export-metrics <jsonl> [--output f.prom] [--with-credit]`, plus a `just export-metrics` recipe) renders the SAME JSONL into Prometheus **textfile-collector** format — pure stdlib, no server, no new deps — exposing `just_akash_smoke_outcome_total{provider,feature,outcome}` (a counter, so each outcome is a trendable series for `rate()`/`increase()`), `just_akash_smoke_latency_ms{provider,feature,quantile}` (p50/p95/p99 over PASS samples, reusing `analyze_telemetry`'s percentile logic), and `just_akash_smoke_last_run_timestamp` (staleness alerting). The daily smoke's `report` job now renders and uploads a `.prom` artifact (non-gating, `if: always()`) so a scrape/pushgateway job can pick it up.
- **Deploy-credit burn-down gauge + a proactive low-credit alarm.** `export-metrics --with-credit` emits `just_akash_deploy_credit_usd{account}` (from `chain.deploy_credit(account_address())`, USD-pegged uact), so Grafana can trend and forecast when the wallet runs dry. And `balance --check --min-usd N` prints a machine-readable verdict (`CREDIT-CHECK status=OK|LOW …`, or JSON with `--json`) and exits non-zero when the remaining deploy credit is below the threshold — so a scheduled job flags a low wallet **before** deploys start returning HTTP 402.

## [1.33.0] — 2026-07-18

### Fixed
- **The `inject` check counted a known transport race as a provider failure — it reddened a scheduled run.** `inject` writes a file then reads it back with a lease-shell exec, and that readback can hit the cold-stdout race (rc=0 with EMPTY stdout: the exit-code frame arrives before the stdout frame) even though the write succeeded — so a healthy inject reads back as FAIL. Because inject does *two* round-trips and only the first was guarded, it sat at 93–97% fleet-wide while exec ran higher; today's 07:30 scheduled smoke went red with `inject: FAIL` on both bidding providers for exactly this reason. The readback now retries **only** the race signature (rc=0 + empty stdout), up to `SMOKE_INJECT_READBACK_ATTEMPTS` (default 3) with a short backoff; a nonzero rc or non-empty-but-wrong content still fails on the first read, so a genuine inject regression is never masked. This is the retry-on-empty-stdout remedy the quorum approved for the same race, applied where it was missing. Live: 25/25 inject PASS hammering one hgulk6 lease, then the lease settled clean with no escrow held.

## [1.32.0] — 2026-07-18

### Added
- **Benchmark grades are now persisted — the quality signal finally accrues.** Steps 1–2 measured hardware honesty and stability, but the numbers evaporated at the end of each run: nothing recorded them, so there was no history to score a provider against. The daily smoke now piggybacks a hardware benchmark on each healthy probe — it runs on the SAME lease *after* the feature matrix is fully recorded (so its load can never mask a feature result — the #61 concern) and *before* destroy (so it costs no extra lease or escrow). Each grade is one JSON line written to `SMOKE_BENCHMARK_FILE` and accrued to the `telemetry` branch as `smoke-benchmark.jsonl`, alongside the existing latency stream. Strictly non-gating: the benchmark only runs when the sink is set and when deploy+ready both PASS, and any failure is swallowed — a provider's smoke pass/fail is never touched by its grade. Live: a z9nr probe wrote a complete row (cpu_eps≈1229, mem 4.3 GB/s, 5 stability samples at ~4% CV, throttle/steal counters) and the lease settled clean with no escrow held. Step 3a of the provider quality/health build; the fleet-relative + own-baseline scoring analyzer (3b) reads this accrued file.

## [1.31.0] — 2026-07-18

### Added
- **Stability under sustained load — is the CPU *consistently* good, or fast-once?** A single spot benchmark can't tell a provider that peaks high then degrades (thermal, a neighbour ramping up) from a steady one. The probe now runs the cpu benchmark `_STABILITY_SAMPLES` more times (each short), and `stability()` reports mean/min/max and the coefficient of variation, flagging **UNSTABLE** when the swing exceeds the floor — high variance is also the fingerprint of a noisy neighbour on an oversubscribed host. Live: a z9nr lease read `stability steady (cv=1.9% over 5 runs)` while still `UNDER-DELIVERING` on throttle — the two signals are orthogonal and both correct. Step 2 of the provider quality/health build.

## [1.30.0] — 2026-07-18

### Fixed
- **The `benchmark` command produced no metrics on any provider — its script was never shell-interpreted.** It sent BENCH_SH down `exec()`, which uses the provider's *argv* path: the script ran, but `$()`, pipes, `;` and newlines came back literal rather than interpreted, so it emitted no `BENCH-` lines. (Shipped in #61 with unit tests only; verified now against a live provider that it returned zero metrics.) Added `LeaseShellTransport.exec_shell_script()`, which runs a script via `sh -c`, and pointed the benchmark at it. Live: the benchmark now returns real hardware (AMD EPYC 7502P, 8.4 GB/s RAM, ~1.3ms RTT, etc.).

### Added
- **Resource-honesty verdict: is the provider delivering the CPU it sold?** A provider can pass every feature check (responsive) and still hand you a fraction of a vCPU (not good) — invisible to pass/fail. The probe now snapshots the cgroup CPU-throttle counters and host steal AROUND its single-threaded cpu benchmark; `resource_fidelity()` derives `throttled_during`, `steal_pct`, and under-load CPU pressure, and the report flags **UNDER-DELIVERING** with the reason. Live proof: a fleet provider that passes 10/10 features throttled the single-threaded benchmark on every run — responsive, but capping CPU below spec. This is Step 1 of a provider quality/health assessment build.

## [1.29.0] — 2026-07-18

### Fixed
- **`inject` over lease-shell was silently writing EMPTY files — reverted the broken stdin-frame write.** #39/#28 (v1.27.0) switched the lease-shell inject from `echo <b64> | base64 -d > path` to `head -c <n>` over a `104` stdin data frame, to keep the secret out of the provider-proxy-logged URL. But that mechanism (`_exec_with_stdin_command`) does **not** actually deliver stdin to the container: measured live against **all three** providers, `head -c <n>` read **zero bytes** and wrote a **0-byte file** while `inject` reported "Injected N secret(s)" and exited 0 — silent data loss, strictly worse than the log leak it was fixing. (The #39 E2E passed falsely; the daily provider-smoke `inject` check caught it — `inject: FAIL` on all three healthy leases.) Reverted to the working `echo <b64> | base64 -d` write. Verified live: the file now lands with the correct 48 bytes and the smoke's `_inject_and_read` passes.

### Security (regression re-opened)
- Reverting the above re-introduces #39's original concern: the base64-obscured (trivially reversible) secret rides the shell command in the provider-proxy-logged URL. This is tracked for a proper re-fix once the stdin-frame path is made to actually deliver data and is validated against a live provider. A working inject that logs a reversible secret is a lesser evil than one that silently drops it.

## [1.28.0] — 2026-07-17

### Changed
- **`_get_proxy_ws_url` now rejects a plaintext `provider_proxy_url`.** `connect()` is always given a TLS context, so an `http://`/`ws://` proxy endpoint could never work — it failed opaquely deep in the websockets client. It now raises a clear `RuntimeError` naming the bad scheme, so the secret-bearing exec/inject paths can never fall back to an unencrypted socket. A `wss://` override is still accepted (it's TLS). (Hardening prompted by review on the docs PR below.)

### Docs
- Corrected the `lease_shell.py` module docstring: the default proxy is `https://console.akash.network/provider-proxy-mainnet` (converted to `wss://` at connect time), not the stale `wss://provider-proxy.akash.network/`; and the connection is a Console-hosted proxy with full TLS, not a direct-provider connection. (Issue #38 item 1.)
- Added a "SUPERSEDED — trust the shipped code" banner to the phase-07/08 design docs, which still described the abandoned direct-provider + `ssl.CERT_NONE` + `?cmd=` design. (Issue #38 item 2.)

## [1.27.0] — 2026-07-17

### Fixed (security)
- **Injected secrets no longer leak into provider-proxy logs.** `inject()` built `echo <base64> | base64 -d > path` and ran it via the shell path, which places the command in the URL's `cmd2=` — and provider-proxy logs that URL, so the base64-obscured (trivially reversible) secret landed in those logs. The write now streams the payload over a `104` stdin data frame via `_exec_with_stdin_command("head -c <n> > <path>", content_bytes)`, so the content is never part of the URL/argv (only its byte count, which is not secret). `head -c <n>` — not `cat` — because `cat` reads until stdin EOF, and provider-proxy does not translate the empty trailing stdin frame into a stdin close, so `cat > path` hangs forever; `head -c <n>` reads exactly `n` bytes and exits. `mkdir -p` and `chmod 600` are unchanged (neither carries the secret).

## [1.26.0] — 2026-07-17

### Added
- **`benchmark` command — grade what a provider ACTUALLY delivered** (vCPU throughput, RAM bandwidth, disk I/O, WAN RTT, contention), separate from the pass/fail smoke. Bounded well under the lease's cgroup (256M / 1 thread) so it never OOM-kills its own container, and never runs in the every-run smoke. Every metric degrades to *absent* rather than erroring, so a minimal image still yields the cheap signals.

### Fixed (from review — Copilot + CodeRabbit, PR #61)
- **WAN RTT reported the max, not the average.** The summary line is `min/avg/max[/mdev]`, and a positional `cut -f5` landed on max (busybox) or mdev (iputils) — skewing the grade. Now greps the numeric triple and takes field 2 (avg), robust across ping builds.
- **`disk_read` measured the page cache, not the disk.** `conv=fdatasync` flushes the write but leaves the pages resident, so the immediate read was served from RAM. Now uses `iflag=direct`; where the fs can't do O_DIRECT it honestly reports `na` instead of a cache-inflated number.
- **Remote probe output could overwrite trusted JSON metadata.** `--json` spread `**results` (from remote `BENCH-` lines) last, so a `BENCH-provider=` / `BENCH-dseq=` line could shadow the deployment-derived values. Trusted fields are now applied last.
- **`na` leaked into results as if it were a measurement.** The parser kept the `na` sentinel, contradicting the module's own contract that an unavailable metric is *absent*. Now dropped like an empty value.
- Disk artifacts use PID-unique paths plus an `EXIT`/`INT`/`TERM` trap, so a killed probe leaves no 256M file behind.

## [1.25.0] — 2026-07-17

### Changed
- **Latency-only SLO gate — the accrued telemetry view gates on p95 latency, never on reliability.** Closes out the 2026-07-14..17 accumulation burst. `aggregate()` now gives `LEASE-DOWN` its own counter, OUT of the pass/fail denominator, so the reported rate answers the actionable question ("when the lease was up, did the feature work?") instead of being deflated by provider infra the project already decided is non-gating (fleet-wide since v1.22.0). `--check` gates on **latency only**; reliability is printed as informational by design — this accrued view has no `fail_mode`/`in_pod_marker`/`eventual` context, so it structurally cannot tell a tooling regression on a healthy lease (which the per-run smoke gate already catches with full context) from demoted provider infra.
- New analyzer flags: `--min-version` (drop pre-fix rows a shipped fix made impossible) and `--quarantine` (measured and printed, never gating).
- **A `--check` with no ceilings now says so loudly.** An empty `--max-p95` gates on nothing — a valid calibration state, but indistinguishable from a live gate silently disabled by an empty `SMOKE_LATENCY_SLO_P95` env var. Since this whole telemetry effort exists because a gate that quietly stopped gating went unnoticed, it now prints `CHECK OK (GATE DISABLED — no ceilings set)` and warns on stderr rather than a bare green `CHECK OK`. (Caught in review by Copilot.)
- Workflow: the report step's ceilings + version floor + quarantine secret are wired and `continue-on-error` is removed — the gate is live.

## [1.24.0] — 2026-07-17

### Fixed
- **The leak audit trusted `just list`, which lies.** Measured: `just list` reported dseq `1784291290915` as **active** while that deployment's own record read `state=closed`, `escrow.state=closed`, `funds=0`. The collection endpoint (`GET /v1/deployments`) serves stale state; the per-deployment endpoint (`GET /v1/deployments/{dseq}`) is authoritative. `robust_destroy`'s post-destroy audit trusted the list, so a **perfectly clean destroy** printed `STILL listed after destroy — manual cleanup required` — and it fired in a real 3-provider validation run: a flake, in the suite whose whole job is to not flake. The false FAIL is the *benign* direction; the same staleness can report a deployment **GONE while its escrow is still open**, a silent leak — which is the exact thing the audit exists to catch. The audit now reads the deployment's own record and **fails closed**: only a positive "settled" reading clears it, because silence is what a leak looks like. It retries first — without that, one transient API blip would report a leak that isn't one, trading a silent-leak bug for a flaky-red one.
- A per-deployment read must name its dseq, so the audit can no longer be the static literal that made it injection-safe by construction. The **guarantee** is preserved by shell-quoting (`_run` uses `shell=True`, so an unquoted dseq is a live injection vector); the test now pins the guarantee rather than the obsolete mechanism, asserting it with a real injection payload. Substring collisions (dseq `123` vs an unrelated active `12345`) become impossible by construction rather than guarded against — we ask for *our* record instead of scanning a shared list.
- `test_audit_detects_lingering_deployment` passed **for the wrong reason**: its fixture was unparsable text, exercising the "could not confirm" path rather than the "still active" path it claimed to test.

Known gap, deliberately not widened here: `test_lifecycle.py` step 7 (`"just list — final audit"`) has the same weakness. Contrary to the report that prompted this, **no fails-closed `get_deployment` check existed anywhere** — that file has 7 steps, not 8, and never mentions escrow. New tests verified to fail against the pre-fix code (4/6).

## [1.23.0] — 2026-07-17

### Fixed
- **The smoke test was reporting healthy providers as `LEASE-DOWN`. It was our bug, not provider infra.** `_deploy` scraped the DSEQ out of deploy's output and returned `"ok"` **without ever checking the exit code**. But deploy prints the DSEQ at *create* time, long before bidding: on a no-bid it then closes the deployment itself and exits 1. The smoke took the scraped DSEQ as success, polled a deployment deploy had already closed, read `state=closed`, and blamed the provider for a lease that never existed. The `terminal state 'closed' after 6s` was just the first poll interval — the deployment had been closed ~150s earlier. The DSEQ match also short-circuited the `no-bid`/`no-credit` branches below it, making them **dead code**: telemetry shows `deploy` **PASS 116/116** and **not one `NO-BID` row** in the dataset's entire history. Measured: a real deploy pinned to a non-bidding provider exits **1**, prints `DSEQ=…`, logs `NO BID FROM 1 allowlisted provider(s)`, and closes the deployment — and `_deploy` returned `note='ok'` for it.
- **A live lease could be orphaned, draining escrow.** On the stale-bid path (issue #19) deploy closes the original order, mints a new one, leases *that*, and exits **0** — printing both dseqs. `re.search` returns the **first**, so the smoke tested the **closed** original (every feature reading `LEASE-DOWN`) while the **live** lease ran on unattended and cleanup destroyed the wrong dseq. Now uses `re.findall(...)[-1]`. Only one dseq can ever be live: the re-deploy aborts if the original's close fails, "to avoid double escrow". The exit-code gate does **not** fix this (it exits 0) and last-DSEQ does not fix the no-bid misreport — both are load-bearing.
- `dseq_ref` is now recorded whenever a DSEQ is seen **at all**, including on failure: deploy's own close is best-effort and can fail, so cleanup must still reach it. A redundant destroy is a no-op; a missed one drains real escrow.

Validated live across all 3 providers: hgulk6 (genuinely not bidding) now reports an honest `NO-BID` skip instead of a fake `LEASE-DOWN`, while aaul and z9nr both pass 10/10. Regression tests use transcripts of the real measured runs and were verified to fail against the pre-fix code.

## [1.22.0] — 2026-07-16

### Changed
- **`LEASE-DOWN` is now non-gating fleet-wide — because it's *always* provider infra, never a just-akash bug.** New evidence overturned the earlier "LEASE-DOWN gates" call: after quarantining hgulk6, a run went red because **aaul** (previously 100%) lease-downed — telemetry shows LEASE-DOWN on *both* providers, so a lease dying after the bid is accepted is a **fleet-wide** provider-fulfillment phenomenon, not one bad provider. Since just-akash deployed correctly and the *provider's* lease died on-chain, gating on it just flakes CI on any provider hiccup. So a `LEASE-DOWN` no longer fails the run for **any** provider (it stays fully visible — matrix, a `[NON-GATING]` verdict line, and telemetry — nothing masked). A **tooling regression** (a feature broken on a *healthy* lease) still gates everywhere.
  - **Safety valve (`_mass_lease_down`):** if ≥2 providers got a lease and **every** one of them LEASE-DOWNed in the *same* run, that's deterministic across the fleet — the tell-tale of a just-akash manifest/deploy bug (a malformed SDL every provider accepts then fails) rather than coincident hiccups — so it **re-gates** (exit 1, `mass_lease_down: true` in telemetry, a distinct verdict line). The ≥2 floor stops a single-provider run from degenerating back to "gate on any LEASE-DOWN". This is exactly the scenario that made CI flaky — an isolated aaul/hgulk6 lease death — now green, while a real manifest bug (all providers fail deterministically) still goes red.
  - `SMOKE_QUARANTINE_PROVIDERS` is **kept** — universal LEASE-DOWN-non-gating doesn't subsume it: the quarantine tier still owns the *update-ingress-stall* demotion, whose `in_pod_marker`/`eventual` evidence is less unambiguous than a terminal on-chain state and rightly stays opt-in. (Design: full 3-model quorum, unanimous — opencode-1 caught the ≥2-provider guard + the deterministic-manifest-bug path.)
- Tests: 1019 passing (+6) — a single/partial-fleet LEASE-DOWN is non-gating (even unquarantined), a fleet-wide simultaneous LEASE-DOWN gates, the ≥2 floor, and NO-BID providers don't count toward "all".

---

## [1.21.0] — 2026-07-16

### Added
- **Quarantine tier — a genuinely-unreliable provider can be monitored without its infra flakiness reddening CI.** The accrued data pins all remaining flakiness to one provider (hgulk6: ~8–33% lease-down + occasional update-cutover stalls — genuine hgulk6 *infrastructure* failures, unfixable from just-akash; aaul/z9nr are 100%). The smoke test conflated two purposes: catching just-akash **tooling** regressions (a feature breaking on a healthy lease — its original job) and provider **reliability** monitoring. `SMOKE_QUARANTINE_PROVIDERS` (comma-separated) now separates them: a quarantined provider is still deployed, tested, shown in the matrix, and recorded in telemetry (`quarantined: true`) — but its **provider-reliability** failures (`LEASE-DOWN`, or an update stall the diagnostics *prove* is an ingress-routing failure: new pod healthy, marker never routes) **do not gate the run**, while a **tooling regression** on it (any feature FAIL on a healthy lease, an update whose command failed, or a stale-update where `in_pod_marker=old`) **still gates**. So the CI gate stops flaking on hgulk6's genuine infra failures **without masking** — a real just-akash bug is deterministic across providers and still caught, and hgulk6's reliability stays fully visible in the matrix + SLO telemetry. (Design: full 3-model quorum, 2 unanimous rounds — a code-verified reading of the update diagnostics corrected the demote predicate so a stale-update stays gating.)
- Reliability-vs-tooling classifier `_is_reliability_failure` + the gate helper `_gating_providers`; records are now always collected in-memory (only *written* when a telemetry file is set) so the gate can read the diag.
- Tests: 1013 passing (+15) — the classifier taxonomy (LEASE-DOWN / command-fail / stale-update / ingress-stall / slow / plain-feature), and the gate demoting a quarantined provider's reliability failures while still gating its tooling regressions and every non-quarantined failure.

---

## [1.20.0] — 2026-07-15

### Fixed
- **`_deployment_dead` now recognizes the terminal `failed` state — fixing a 240s readiness waste + a mis-classified hgulk6 cascade.** A hgulk6 whole-deployment cascade (all 10 features FAIL) was root-caused: the deployment's on-chain state went to **`failed`** (the Console API maps `state ∈ {closed, failed}` → `status: down`), but the dead-state set was `{closed, insufficient_funds}` — **missing `failed`** — so readiness never fast-failed and burned the full 240s cap before cascading. Adding `failed` (a terminal on-chain state, zero false-failure risk — it is derived from on-chain state, not a flappable provider-health field, so no persistence polling is needed) makes it fail fast. No leak occurred — the `robust_destroy` audit safety-net confirmed closure.

### Added
- **Distinct `LEASE-DOWN` outcome** — a provider that *accepted the bid* and then let the lease die on-chain is a genuine reliability failure, but categorically different from a broken feature. When readiness fails on a terminal deployment state, cells now read `LEASE-DOWN` instead of 10 generic `FAIL`s (`_wait_ready` flags `diag["fail_kind"]` so the caller labels it without a second query). It **fails the run** — `_FAILING_OUTCOMES = ("FAIL", "LEASE-DOWN")` — because unlike the *pre-commitment* NO-BID / NO-ROOM / NO-CREDIT skips, the provider made and broke a fulfillment commitment; hiding hgulk6's ~8% lease-failure rate as a skip would defeat the smoke test. The verdict line tags it `[LEASE-DOWN: provider accepted the bid then the lease died]`. (Design reached by a full 3-model quorum, 2 rounds, unanimous — a verified reading of `api.py`'s status mapping flipped the one dissent.)
- Tests: 997 passing (+8) — `_deployment_dead` recognizes failed/closed, `_wait_ready` flags lease-down, `smoke_provider` marks cells `LEASE-DOWN` distinctly (vs a plain readiness FAIL), it is a failing (not skip) outcome, and its diag reaches telemetry.

---

## [1.19.0] — 2026-07-15

### Added
- **Slow-vs-stuck diagnostics extended to `_wait_ready` and `_check_ingress`** — completing the readiness/ingress/update instrumentation the quorum called for (v1.18.0 did update). The one whole-deployment cascade in the accrued data (deploy OK but the lease never became ready → all 10 features failed at once) returned a bare `False`, so we couldn't tell whether the container was SLOW (would serve with a bigger cap → widen it) or STUCK (a dead lease / unschedulable pod / a container that never serves → a genuine defect). Now, on a readiness or initial-ingress timeout, the check records into the run log **and** telemetry (`diag`), without ever flipping the FAIL: `service_at_timeout` (lease ready/total), `dead_at_timeout` (terminal lease state), `exec_at_timeout` (a one-shot lease-shell exec — and an rc=0-but-empty-stdout is treated as **not** working, so the cold-stdout race can't fake a live container), `last_at_timeout` (ingress last error), and the bounded post-cap observation (`eventual`/`eventual_after_s`/`fail_cap_s`). Every probe is exception-isolated so one failing probe can't abort the classification. The next hgulk6 cascade will say exactly whether the container was slow or never came up.
- Tests: 985 passing (+12) — availability/exec probes (incl. empty-stdout → not-working), the ready recorder classifies slow / exec-up-but-availability-unreported / all-probes-raising, `_wait_ready` + `_check_ingress` invoke their recorders on timeout, and the ingress recorder captures service + last-error.

---

## [1.18.0] — 2026-07-15

### Added
- **Slow-vs-stuck diagnostics on an update-cutover timeout — so an `update` FAIL self-explains instead of being a bare `False`.** Telemetry showed hgulk6's `update` at ~87% while it passes normally in ~24s (max 32s), so its failures aren't near-cap timeouts — they're hard stalls where a fresh, healthy pod comes up but the updated marker never routes to the ingress within the 180s cap. The check now classifies WHY without ever flipping the verdict (a genuine provider defect must stay visible — the same principle as the v1.17.0 exec fix). On an update timeout it records, into the run log **and** telemetry (`diag` field): `body_at_timeout` (what the ingress served: new/old/none/unreachable), `service_at_timeout` (lease service ready/total), **`in_pod_marker`** (best-effort exec of `printenv SMOKE_MARKER` — the one signal that splits *ingress routing lag* [pod has the new env] from *stale update* [pod still on the old env]), and a bounded **post-cap observation window** (`SMOKE_POST_CAP_OBSERVE_S`, default 90s, paid only on an already-failing run) yielding `eventual` (arrived/never) + `eventual_after_s` + `fail_cap_s`. Read it as: `eventual=arrived` → SLOW (widen the cap); `eventual=never` + `in_pod_marker=new` → ingress routing STUCK; `+ in_pod_marker=old` → the update never reached the pod. This makes cap-widening data-driven instead of blind — the next hgulk6 stall will say exactly which it is. (Design reached by a full 3-model quorum, 2 unanimous rounds.)
- Tests: 968 passing (+18) — body/in-pod/observe classifiers, the timeout recorder populates `diag` without changing the FAIL, a command-failure sets `fail_mode`, and telemetry carries `diag` only on a real failure.

---

## [1.17.0] — 2026-07-15

### Fixed
- **Exec cold-stdout race (issue #12) — fixed at the root, in the transport layer.** The provider-proxy does not guarantee the result (exit-code) frame is the last one on the wire: a stdout frame can still be in flight when the result arrives. `_pump_frames` returned the instant the exit code landed, so that trailing stdout was **dropped** — a successful exec came back `rc=0` with **empty stdout** ~5% of the time on some providers (aaul, hgulk6 in the accrued telemetry; z9nr clean). This hit **every** `exec()`/`inject()` caller, not just the smoke test's `_check_exec`. The fix keeps draining after the exit code is in hand for a short bounded window, returning early the instant the socket closes (the normal terminator), so a well-behaved command is never delayed and the trailing frame is never lost.
  - New `TransportConfig.result_grace_s` (default **0.25s**) bounds the **total** post-result drain (a monotonic deadline, not just per-recv silence, so a proxy that keeps dribbling frames can't stretch it) — chosen because the drain returns on close, so a longer window would only delay diagnosis in the pathological no-close case for zero normal-case benefit. Tunable if telemetry ever shows later frames.
  - **`flaky-pass` marker:** when the race actually fires and is caught, a one-line note goes to **stderr** (`[lease-shell] flaky-pass: drained N byte(s) … issue #12 cold-stdout race caught`) — it crosses the subprocess boundary the smoke test runs exec across, so the underlying race rate stays observable even though the symptom is gone.
  - Rejected the alternative of retrying inside `_check_exec`: a retry would make the *test* pass more often while real users keep hitting the raw ~5% rate — masking, not fixing. (Design reached by full multi-model quorum consensus — transport-layer drain over a smoke-test retry.)
- Tests: 950 passing (+7) — trailing stdout after the result frame is emitted, the flaky-pass marker reports recovered bytes, normal ordering emits no false marker, a silent grace window after the result returns cleanly, silence *before* the result still raises the hang diagnosis, the drain switches to `result_grace_s`, and a dribbling proxy is cut off by the total grace budget.

---

## [1.16.0] — 2026-07-15

### Added
- **Auto-capture diagnostics on failure** — when a provider fails (lease never becomes ready, a feature FAILs, sshd never comes up, or no ingress URI), the run now automatically dumps the provider's lease status + **kube events** + container logs (readable since v1.11.1), so an *intermittent* problem self-documents in the run log instead of needing a live catch. The kube events are the payoff — they say WHY a pod didn't come up (`FailedScheduling`, `Insufficient cpu/memory`, `ImagePullBackOff`, `OOMKilled`, …). Captured at most once per provider (a readiness failure cascades to every feature, so one dump suffices) and best-effort (never raises, bounded by each stream's `--duration`). This turns the every-3h accumulation into a **self-diagnosing** monitor: the next occurrence of hgulk6's intermittent "lease never ready" arrives with its root-cause events attached. Validated live — a bad-image probe surfaced `Failed to pull image … not found → ErrImagePull → ImagePullBackOff`.
- Tests: 79 smoke tests (+4) — the capture dumps status/events/logs, never raises on a stream error, fires on a readiness failure, and captures at most once across multiple feature fails.

---

## [1.15.0] — 2026-07-15

### Added
- **Preflight guards so low credit or a full provider can't score a FALSE failure.** Two checks before/around the deploy:
  - **Room (proactive):** before deploying, the provider's published capacity (`get_provider().stats` — available cpu/memory/storage + `isOnline`) is checked against the probe's needs. A provider that's offline or too full is skipped as **NO-ROOM** — no wasted deploy + bid-wait, and not a failure. Fails **open**: if capacity can't be read, it proceeds and lets the bid decide, so a stats hiccup never skips a healthy provider.
  - **Credit (authoritative):** a deploy that returns HTTP **402** (insufficient Console credit — *nothing* is created on-chain, so it's free to probe) is surfaced as **NO-CREDIT**, and since that's account-wide the run stops and exits **clean (0)** as `SMOKE TEST SKIPPED`, rather than churning 402s and scoring every provider FAIL. (The Console API exposes no balance endpoint and the 402 is USD-credit-denominated, so the deploy response is the correct signal — not an on-chain AKT query.)
  - `NO-ROOM` / `NO-CREDIT` join `NO-BID` as "couldn't test" statuses (yellow, never counted as FAIL).
- Tests: 935 passing (+12) — capacity sufficiency, offline, fail-open on missing stats / registry miss / API error; 402→NO-CREDIT; NO-ROOM skips without deploying; skips never counted as failures. Room check validated live against all three providers.

---

## [1.14.0] — 2026-07-14

### Added
- **Latency SLO gate — "fail providers that are too slow", not just broken.** `analyze_telemetry` gains `--max-p95 "ready=45000,ingress=15000"`: with `--check`, a provider whose p95 for a feature exceeds the ceiling (over enough accrued runs) fails — distinct from a functional failure. It keys off the **p95 percentile over the accrued dataset** — a provider is "too slow" when it's *consistently* slow, not on one unlucky run — so noise can't trip it (NO-BID/`-` rows carry no latency and never enter the percentile). The reliability check is renamed `RELIABILITY breach`, and the two gates combine under one `--check`.
- **CI tracks *and* gates the metrics.** A new `report` job aggregates the accrued telemetry every run and prints the per-(provider, feature) percentile table in the workflow log, then runs the SLO gate. Kept **informational** (`continue-on-error`) during the accumulation window; once ~2-3 days of data has stabilized, set `SMOKE_LATENCY_SLO_P95` from the observed p99 + margin and drop `continue-on-error` to actually fail a too-slow provider.
- Tests: 923 passing (+12) — threshold parsing (incl. malformed input), latency-breach detection with the min-sample gate, and the combined `--check` (reliability + latency) exit codes. Demonstrated live: a provider with `ready` p95 40s fails a 30s ceiling while a 7s provider passes.

---

## [1.13.0] — 2026-07-14

### Added
- **Durable telemetry accrual + analysis** — the smoke telemetry (v1.12.0) now *accumulates* into a queryable dataset instead of scattering into per-run artifacts. A new isolated CI `accrue` job (`contents: write`, `needs: smoke`, `if: always()`) appends each run's JSONL to a dedicated long-lived **`telemetry` branch** — `main` is branch-protected so CI can't push to it, and keeping the data off `main` also keeps its history clean. So percentiles can be computed over weeks of runs, not a single day.
- **`analyze_telemetry`** (`uv run python -m just_akash.analyze_telemetry`, or `just smoke-telemetry-report`) aggregates the accrued data into per-(provider, feature) **success rate + p50/p95/p99 latency**, using the right tools for heavy-tailed latency (percentiles, and outlier-robust median ± k·MAD) rather than a Gaussian `avg+3σ`. It flags any feature whose p99 is creeping toward the configured cap, and — with `--check --min-samples N` — can gate on a success-rate SLO once enough data exists (the min-samples gate stops a small-sample blip from tripping). Example: ingress samples of 0.4s and 129s report p99≈128s and flag `p99>70%-of-cap`.
- Tests: 911 passing (+17) — percentile interpolation, robust median/MAD, aggregation (latency only from PASS samples), SLO min-sample gating, report flags, and JSONL parsing.

---

## [1.12.0] — 2026-07-14

### Added
- **Latency telemetry for the smoke test** — `--telemetry-file PATH` (or `SMOKE_TELEMETRY_FILE`) appends one JSON line per (provider, feature): `{ts, version, provider, feature, outcome, latency_ms, dseq}`, plus a `ready` row (time-to-serving). Pass/fail is the lagging binary; **latency is the leading signal**. The daily workflow now emits this and uploads it as a 90-day artifact — kept even when the run fails, since a red run's latencies are exactly what you want to inspect. This is the foundation for setting timeouts from observed **p99** and detecting regressions with robust stats (median ± k·MAD / success-rate SLO), rather than a fixed cliff or a Gaussian `avg+3σ` that does not fit heavy-tailed latency. One real run already shows why: `ingress` measured **0.4s on one provider and 129s on another** — a ~300× spread that only percentiles/robust limits handle correctly. Best-effort: a telemetry write failure never fails the run.
- Tests: 894 passing (+4) — record shape (incl. unreached-feature `None` latency), JSONL append + parent-dir creation, best-effort on an unwritable path, and end-to-end record emission from `smoke_provider`.

---

## [1.11.1] — 2026-07-14

### Fixed
- **`logs` and `events` now show provider output that was being silently discarded.** Providers that stream each frame as a JSON `ServiceLogMessage` / Kubernetes-event object (plain text — not the base64 that `exec` uses) had every line dropped as "undecodable (non-base64)", so `just-akash logs`/`events` printed nothing useful against them. Worse, the smoke test's `logs`/`events` checks still PASSED (they only verified the stream exited cleanly), masking the blind stream. The logs/events path now falls back to surfacing the raw text for the existing log/event formatter to render — real kube events (`Scheduled`/`Pulled`/`Created`/`Started`/`ScalingReplicaSet`) and `[service] message` log lines. Scoped strictly to logs/events: **`exec` still rejects a non-base64 frame** (its stdout is genuinely base64 binary, and surfacing a corrupt frame as text would corrupt output). The smoke `logs`/`events` checks now also require readable output, so a blind stream can no longer read as PASS. Validated live against a provider that streams JSON frames.
- Tests: 890 passing (+6) — the text fallback, base64-still-wins, `exec` still discarding non-base64, end-to-end stream surfacing of the exact JSON shapes captured from a live provider, and the stricter smoke content check.

---

## [1.11.0] — 2026-07-14

### Fixed
- **Smoke test no longer false-FAILs on provider readiness lag** (the "flaky provider" mystery). Investigating intermittent per-provider failures showed the cause was *our own impatience against fixed timeouts*, not broken providers: the failing provider hopped between runs and every failure was a readiness/timing check. Root causes, all fixed:
  - **Gate on real availability, not lease `status: ready`.** The lease flips to `ready` the moment a manifest is accepted — long before the container serves — so downstream checks ran against a not-yet-serving service. `_wait_ready` now gates on the service's reported availability (`ready_replicas`/`available` ≥ 1), with a working lease-shell exec as a fallback for providers that don't populate it, and **fails fast** on a terminal deployment state (closed / out of escrow) instead of burning the whole cap.
  - **Generous, env-tunable caps** replace short fixed poll counts: `SMOKE_READY_CAP_S` (default 240s) and `SMOKE_INGRESS_CAP_S` (default 180s). These are *ceilings* — a healthy provider still returns in seconds. Proven live: a provider whose ingress route took **129s** to propagate — 9s past the old 120s cap — now PASSES instead of failing ingress and cascading to update.
  - **The probe brings up its HTTP server before the openssh install**, so ingress readiness is decoupled from (and no longer inflated by) the slower `apk add openssh`.
  - Every readiness/ingress/update check now logs how long it actually took (`service available after Ns`, `ingress reachable after Ns`) — the first step toward latency telemetry and data-driven (percentile) timeouts.
- Tests: 884 passing (+16) — availability parsing (incl. malformed responses), terminal-state fail-fast, the exec fallback, cap exhaustion, and the ingress cap; also fixed a test-only busy-spin the new time-based loops introduced.

---

## [1.10.0] — 2026-07-13

### Added
- **In-job leak safety net for the daily smoke workflow** — the CI job could still leak an Akash deployment on a hard-kill: its `timeout-minutes` was on the **job**, so a job timeout cancelled everything and no cleanup could run, leaving a live probe until the next day's startup sweep (~24h escrow drain). Now the timeout is on the **smoke step**, and an `if: always()` **"Reap any leaked probe"** step runs after it — even on failure or cancellation — so a probe left behind (step timeout, crash, or a kill after create-on-chain but before the dseq was recorded) is destroyed **in the same run, within seconds** instead of ~24h. Only a runner-infra death (rare) still falls through to the daily startup sweep.
- **`--min-age SECONDS` on `smoke-providers`** (default 3600) — lets the end-of-job cleanup pass `--min-age 0` to reap *this* run's own fresh probe, which the 1h age floor (there to spare a concurrent run's live probe) would otherwise skip. Safe because the workflow's `concurrency` serializes runs, so no other run is ever in flight. Non-negative/finite-validated; still reaps only service-`probe` deployments, never real workloads (validated live against an account holding `train` + `runner`).
- Tests: 45 sweep tests (+1) covering the `--min-age 0` fresh-probe path (and confirming a fresh `runner` is still never reaped).

---

## [1.9.1] — 2026-07-13

### Fixed
- **`_ingress_uri` no longer crashes on a malformed lease `status`** — like the sweep's `_deployment_service_names` hardened in 1.9.0, the ingress-URI resolver read `(lease.get("status") or {}).get("services")`, which raises `AttributeError` when a provider returns a non-dict `status` (a bare string/list from a partial or malformed response). The status hop is now `isinstance`-guarded and treats anything unexpected as "no ingress yet". Impact was bounded (the smoke test's `run_check` wrapper caught it as an ingress FAIL rather than aborting the run), but it is now a clean skip. Regression test covers string/list/`services`-not-a-dict shapes.

---

## [1.9.0] — 2026-07-13

### Added
- **Self-healing orphan-probe sweep for the smoke test** — every `smoke-providers` run now sweeps first and reaps any probe that a *hard-killed* earlier run leaked (a CI job hitting `timeout-minutes` → SIGKILL, or a runner crash, can die after creating a probe lease but before its `finally`/signal-handler cleanup runs; nothing else reaps it, so it drains escrow for days until the chain closes it). Identification is surgical and fail-safe: a deployment is reaped **only** when its sole lease service is named `probe` (the name real workloads like `runner`/`train` never use) **and** it is older than an age floor derived from its ms-epoch dseq — so a probe a *concurrent* run is still holding, and every real workload, is left untouched. Runs at the start of each daily job (making it self-healing), or standalone via `--sweep-only` (`--dry-run` to report without destroying). Validated live: the sweep correctly flags zero orphans against an account holding `train` + `runner` workloads.
- Tests: full suite at 868 passing (up from 848) — 20 new tests pinning the sweep's service-name identification (including malformed provider responses), dseq-based age gate, and fail-safe classification (young probe spared, unknown-age spared, real workloads never reaped, dry-run destroys nothing and says so, an un-destroyable orphan is surfaced not hidden, a genuine inspection failure marks the sweep incomplete while a precise 404 match counts as already-gone, best-effort on API failure).

---

## [1.8.0] — 2026-07-12

### Added
- **Provider capability smoke test** — `just smoke-providers` (`python -m just_akash.smoke_providers`, PR #29). Deploys a throwaway probe to each configured provider and exercises every provider-facing feature — deploy, status, exec, inject, logs, events, SSH transport (exec/inject over `--transport ssh`), interactive `connect` (over SSH), HTTP ingress reachability, and in-place `update` — then destroys it and prints a provider × feature pass/fail matrix, exiting non-zero if any provider fails any feature. Catches a provider that bids and runs containers fine but has a broken shell/logs/exec/ingress path (the class of outage a normal rental never exercises). Defaults to the preferred tier (`AKASH_PROVIDERS`); `--all` adds the backup tier; `--provider` targets specific ones. Cleanup is guaranteed on Ctrl-C via the shared `robust_destroy` + signal handler.
- **`--service` for `exec` / `connect`** (PR #25): target a specific container on a multi-service deployment instead of silently exec-ing into whichever service the lease reports first (a warning is now logged when inference picks arbitrarily). Also stops conflating "lease not ready yet" with "ambiguous service" in the error path.
- **`--duration` for `logs` / `events`** (PR #24): a bounded, non-hanging snapshot — stream for N seconds then return cleanly, so a provider that keeps a non-follow logs/events connection open no longer blocks until the 300s recv timeout. Non-finite values (`nan`/`inf`) are rejected so the bound can't be silently disabled.

### Fixed
- **Interactive `connect` over lease-shell now works** (PRs #30, #31) — three client-side bugs kept the interactive shell from functioning, all fixed and verified end-to-end against a live provider:
  1. the shell request carried **no command**, which the provider rejects outright — it now execs an interactive `/bin/sh -i`;
  2. the `tty`/`stdin` query params were sent as `"true"/"false"`, but the provider only honors `"1"/"0"`, so a PTY was never allocated (`tty` reported "not a tty") and stdin was never opened — now sent as `"1"/"0"`;
  3. every frame sent **after** the connect message (stdin keystrokes, resize, Ctrl-C) used a bare `{type,data,isBase64}` envelope that the proxy rejects with "url/providerAddress Required", so keystrokes never reached the shell — they now carry the full connect envelope (url + providerAddress + auth). The unused `exec-with-stdin` helpers were made consistent with the same fix.
- **Lease-shell `exec` / `logs` no longer hang on a provider-side error** (PR #27): the Console provider-proxy reports failures as `type: "websocket"` frames carrying an `error` key (not `type: "error"`), which were being swallowed — so a command the provider rejected blocked for the full 300s recv timeout instead of failing. Error frames are now surfaced with the provider's message (Zod-style field detail included), a strict base64 decode stops an undecodable frame from being dispatched as output, and the recv is bounded with a clear diagnosis. Configurable via `TransportConfig.recv_timeout`.
- **`create_jwt` requested an access level the Console API rejects** (PR #28): the no-provider JWT fallback sent `access: "full"` with a `scope`, which the API answers with a 400 on every call — so it could never mint a token. It now sends `access: "scoped"` per AEP-64. (Found while diagnosing the hang above.)
- **`exec` shredded quoted commands** (PR #26): the remote command was split on spaces, so any `sh -c "…"` wrapper (i.e. anything running more than one thing) was broken apart and failed with an unterminated-quoted-string error. It is now parsed with `shlex`.
- **e2e cleanup no longer misreports a successful `destroy` as a failure** (PR #27): the check looked for the word "closed" in `just destroy` output, but the CLI prints "destroyed" — so every successful destroy was scored a failure and two redundant destroy calls fired against an already-closed deployment. The matcher is now pinned to the CLI's actual output by a test that drives the real command.
- Tests: full suite at 848 passing (up from 779).

---

## [1.7.0] — 2026-06-22

### Added
- **Full lifecycle Console-API coverage** — five new commands close the gaps between deploy and teardown:
  - `update` — update a running deployment in place via `PUT /v1/deployments/{dseq}`. Reuses the same SDL preparation as `deploy` (validation, `--image`, `--env`, SSH-key injection) but keeps the DSEQ and existing lease; no re-bid. CLI: `just-akash update --dseq <d> --sdl <f>`; recipe: `just update SDL [dseq] [image]`.
  - `logs` — stream container logs from the provider via the Console provider-proxy (`--follow`, `--tail`, `--service`). CLI: `just-akash logs`; recipe: `just logs [dseq] [follow]`.
  - `events` — stream Kubernetes events for a lease to debug startup failures (image pull, OOM, scheduling). CLI: `just-akash events`; recipe: `just events [dseq]`.
  - `add-funds` — add USD to a deployment's escrow via `POST /v1/deposit-deployment` (minimum 0.5, confirmation prompt). CLI: `just-akash add-funds --deposit <usd>`; recipe: `just add-funds AMOUNT [dseq]`.
  - `auto-topup` — show or toggle automatic escrow top-up via `/v2/deployment-settings` (GET/POST/PATCH upsert). CLI: `just-akash auto-topup [--on|--off]`; recipe: `just auto-topup [dseq] [on|off]`.
- API client: `update_deployment`, `deposit_deployment`, `get_deployment_settings`, `create_deployment_settings`, `update_deployment_settings`, `set_auto_top_up` (upsert).
- Transport: `LeaseShellTransport.stream_logs` / `stream_events` reuse the provider-proxy plumbing; tolerant log/event message formatting (JSON `ServiceLogMessage` or raw text).
- Tests: 69 new unit tests across `test_api_extensions.py`, `test_lease_stream.py`, `test_cli_extensions.py`, `test_update_flow.py`.
- **Adversarial hardening** (`/nf:harden`, 6 iterations to convergence): fixed 9 edge-case bugs in the new lifecycle code (loose 404 detection, dropped/`0` log+event messages, blank-line streaming, image-override hijacking a comment, non-bool auto-topup display, `{"data": null}` wrapper leak breaking first-time auto-topup, non-finite `add-funds` deposit) — see `harden iteration` commits.
- **Security tooling**: ruff bandit rules (`S`), a Semgrep SAST scan (`just semgrep`), and a pip-audit dependency CVE check (`just audit`), all wired into CI (`.github/workflows/security.yml`, weekly schedule for CVEs). See `SECURITY.md`.
- `deploy --gpu` now prefers a sibling `<name>-gpu<ext>` SDL variant when it exists (e.g. `app.yaml` → `app-gpu.yaml`), falling back to the named file with a warning otherwise (PR #22).
- Tests: full suite at 779 passing (up from 668), including the new lifecycle, transport-robustness, and re-deploy coverage below.

### Changed
- `create_jwt` / `create_jwt_with_provider` accept a `scope` parameter (defaults to `["shell"]`) so the same JWT path serves `shell`, `logs`, and `events`.
- SDL preparation (read → validate → image/SSH/env overrides) extracted into `deploy._prepare_sdl_content`, shared by `deploy()` and `update()`.

### Fixed
- **Order re-creation when the whole bid pool is stale** (PR #20): if every open bid expires before a lease can be created and there is no other open bid to retry, the stale order is now closed and a fresh deployment is created **once**, then re-selected (preferred bids instantly, backup bids after a short courtesy window — `JUST_AKASH_REDEPLOY_*` env config) instead of failing the deploy outright. The close-then-recreate is guarded against double escrow: a failed close is retried 3×, and if it still fails the deploy aborts with the manual-cleanup command rather than risk a second funded order.
- **Transient JWT-flap on lease creation** (PR #17, fixes #18): a Console `400 "JWT has invalid claims"` is transient, so lease creation now retries the **same** bid (distinct from the stale-bid "no longer open" retry, which advances to the next bid) before failing.
- **Log/event stream resilience** (PR #22): `logs --follow` reconnects with a fresh JWT on auth-expiry mid-stream (mirroring the interactive shell) and fails loudly after exhausting reconnect attempts instead of stopping silently; the provider-proxy recv-loop tolerates non-object JSON and malformed base64 frames instead of crashing.
- **`--env` validation** (PR #22): `deploy` / `update` reject malformed `--env` entries (missing `=`, or an empty key like `=value`) up front instead of emitting a broken SDL.
- **`inject` permission hardening fails closed** (PR #22): the SSH fallback now errors if `chmod 600` on the secret file fails, rather than reporting success with weaker-than-intended permissions.

### Security
- `inject` SSH-fallback path now `shlex.quote`s the user-supplied `--remote-path` before it reaches the remote shell, matching the lease-shell transport (prevents remote-shell metacharacter interpretation).
- `inject` SSH fallback also quotes the `$(dirname …)` command substitution so a remote path containing spaces cannot split into multiple `mkdir` arguments (PR #22).
- `SECURITY.md` documents the lease-shell `inject` base64-argv exposure window — the encoded secret is briefly visible in the **provider host's** process table while `base64 -d` runs; use trusted/audited providers for sensitive secrets (PR #22).
- Corrected `deploy --deposit` help and log line: deposits are denominated in **USD**, not AKT (verified against the Console API source).

---

## [1.6.1] — 2026-06-10

### Fixed
- **Stale-bid selection** (issue #14, PR #15): the 3-phase bid selection never checked bid *state*, so phase-3 backup fallback — which by construction fires after the phase-1+2 grace (~10 min), past the ~5-min bid TTL — always selected an expired bid and died on `POST /v1/leases` HTTP 400 "The selected bid is no longer open". Selection predicates now skip non-open bids (and log how many were skipped); bids with no `state` field are still treated as open for older API shapes.
- **Phase-2 grace cap**: while open BACKUP bids are available, the preferred-grace wait is cut at `JUST_AKASH_BACKUP_FALLBACK_S` (default 240s) so the fallback can lease backup bids *before they expire*. Full grace preserved when there is nothing to fall back to.
- **Lease stale-bid retry**: a 400 "no longer open" on lease creation triggers a bid re-fetch and retry with the next cheapest open bid (tier order preserved, failed providers excluded, max 3 attempts) before cleanup-and-raise. Non-stale lease errors keep the original fail-fast behavior.
- Tests: 14 new (`tests/test_stale_bid_selection.py`); full suite at 668 passing.

---

## [1.6.0] — 2026-05-10

### Added
- **Tiered provider selection** (issue #11): new `AKASH_PROVIDERS_BACKUP` env var and `--provider` / `--backup-provider` CLI flags. Three-phase bid-selection state machine — preferred-only patience → preferred-grace (first-wins) → backup fallback. Cheapest preferred wins when healthy; bounded `T1+T2` patience for slow preferred; cheapest backup wins when preferred fully unresponsive. Each bid tagged `[PREFERRED]` / `[BACKUP]` / `[FOREIGN]` in logs; selection log line names which phase chose the winner.
- `.env.example` ships with 3 vetted preferred providers + 10 backup providers — `cp .env.example .env` gets tiered selection out of the box.
- Tier-aware provider assertion in all three e2e tests: verifies the selected provider is in `AKASH_PROVIDERS ∪ AKASH_PROVIDERS_BACKUP`.
- `just_akash/_e2e.py` shared cleanup module: `robust_destroy()` with retry + audit, SIGINT/SIGTERM-safe `install_signal_cleanup()`, tier resolution, provider classification.
- Tests: 109 new (39 deploy state-machine + 70 cleanup helpers + e2e wiring); full suite at 653 tests, `just_akash/deploy.py` and `just_akash/_e2e.py` both at 100% line coverage.

### Changed
- **BME migration**: bid-price denom defaults from `uakt` (legacy) to `uact`. Bid responses pass through whatever denom they carry; only display fallbacks for malformed bids changed.
- SDL pricing ceiling raised from 1000 → 10000 uact (more provider headroom; cheapest-wins still applies).
- README: env-var table documents `AKASH_PROVIDERS_BACKUP`; new "Tiered providers" section with state-machine table.
- All three e2e tests now wrap post-deploy work in `try/finally` (was missing in `test_lifecycle.py` and `test_secrets_e2e.py`); `robust_destroy` retries up to 3× and audits via `just list`.

### Fixed
- **Cleanup leak: substring DSEQ collision** in audit — `dseq="123"` falsely flagged a different deployment `"12345"` as lingering. Fixed via word-boundary regex (`_dseq_in_list_output`).
- **Cleanup leak: `retries < 0` silently skipped destroy** but returned True from audit — caller saw "success", deployment lived on. Fixed via `retries = max(retries, 0)`.
- **Cleanup leak: double `install_signal_cleanup` orphaned the first dseq_ref** — second call replaced the SIGINT handler, first deployment leaked on signal. Fixed via module-level `_REGISTERED_DSEQ_REFS` registry; signal handler iterates all registered refs; `signal.signal()` invoked exactly once.
- **Cleanup leak: signal-handler reentrancy** — impatient double-Ctrl-C re-iterated the registry, multiplying destroy calls per ref. Fixed via `_HANDLER_RUNNING` guard with try/finally.
- `_log_bid_table()` now safely handles non-dict bid entries when tier-tagging.

### Acknowledgements
Hardened against 4 real cleanup-leak bugs surfaced by the adversarial /nf:harden loop.

## [1.2.0] — 2026-04-12

### Added
- `--json` flag on `list`, `status`, `close`, `close-all` commands for explicit JSON output (also auto-enables when stdout is not a TTY)
- `format_deployments_json()` for machine-readable deployment listing
- `_confirm()` helper to DRY confirmation prompts across `cli.py` and `api.py`
- `pyright` type checking in dev dependencies, CI workflow, and `just typecheck` recipe
- 20 new tests: interactive picker (arrow keys, q/ctrl-c, tags+SSH), `_confirm`, `format_deployments_json`, `get_provider` response shapes
- `just typecheck` Justfile recipe

### Changed
- Confirmation prompts now use shared `_confirm()` instead of duplicated `input()` logic
- `use_json` detection unified: `args.json or not sys.stdout.isatty()`
- Fixed 15 pyright type errors (assertions on `_extract_dseq()` `str|None` returns)

### Fixed
- All pre-existing lint issues in test files (unused imports, unsorted imports)

## [1.1.0] — 2026-04-12

### Changed
- Restructured from `scripts/` flat files to a proper `just_akash/` Python package
- All CLI invocations now use `uv run just-akash` instead of `python3 scripts/...`
- Justfile recipes updated to use the new package entry point

### Added
- `-y` / `--yes` flag on `close` and `close-all` commands to skip confirmation prompts (non-interactive mode)
- Lint recipes: `just lint`, `just fmt`, `just check`
- Secret scanning recipe: `just secrets`
- Pre-commit config (gitleaks + ruff)
- GitHub Actions CI (gitleaks, trufflehog, detect-secrets, ruff, pytest)
- Community files: LICENSE, CONTRIBUTING.md, CODE_OF_CONDUCT.md, SECURITY.md, issue/PR templates

### Fixed
- Provider registry lookup (`get_provider`) crashed silently when `/v1/providers` returned a bare list instead of a wrapped dict — now handles both response shapes correctly

## [1.0.0] — 2026-04-11

### Added
- Deploy SSH-enabled instances on Akash Network via Console API
- Two-phase bid polling: configurable `--bid-wait` (default 60s) and `--bid-wait-retry` (default 120s)
- Cheapest bid selection with allowlist filtering
- Provider diagnostics when allowed providers don't bid (on-chain status, uptime, capacity)
- SSH connectivity with auto-detected key path
- Interactive deployment picker (arrow keys) for multi-deployment environments
- Deployment tagging (DSEQ → human-readable name)
- `just` recipes for all lifecycle operations (up, connect, down, down-all, tag, ls, status, test)
- `just-akash` CLI with subcommands: `deploy`, `api`, `test`
- Timestamped log files in `.logs/just/` with start/end metadata and exit codes
- Full lifecycle integration test (up → verify → SSH → down → cleanup)
- gitleaks secret scanning with CI workflow
- TruffleHog secret scanning with CI workflow
- detect-secrets baseline scanning with CI workflow
- MIT License (Jonathan Borduas)
- Contributing guide, Code of Conduct, Security policy
- GitHub issue templates (bug report, feature request) and PR template
