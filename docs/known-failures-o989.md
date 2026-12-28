# The 22 "known" failures at main (bead just-akash-o989, GA D-20261225-568)

Every full heavy run since 24 Dec shows 22 failures: 9 in `tests/test_release_wheel_contract.py`,
11 in `tests/test_verify_closed_cli.py`, 2 in `tests/test_runner_pool_workflow.py`.
All 22 trace to ONE machine condition: the shared heavy venv
(`venv-just-akash-3.13-929754781fb7`) holds the project's *dependencies* (including the
pinned `akash-lease-core` 0.18.0 wheel) but **not the `just-akash` distribution itself** —
no dist-info, no `.pth`, no installed package. In-process tests still import `just_akash`
because pytest puts the checkout on `sys.path`; anything that needs the project from
outside that path — a subprocess driver, or `importlib.metadata` — dies.

Fixed in the tests (never in the server environment):

- `tests/test_verify_closed_cli.py`: every CLI subprocess now runs with
  `PYTHONPATH=<checkout root>` (`_cli_subprocess_env()`), so the driver's
  `from just_akash import cli` resolves to the code under test regardless of how (or
  whether) the interpreter's environment installed the project.
- `tests/test_release_wheel_contract.py`: an autouse fixture falls back to the version
  declared in the checkout's `pyproject.toml` when the `just-akash` dist-info is absent;
  where `just-akash` IS installed the real metadata is used and the fallback never
  triggers. The contract still verifies the *installed* core and adapter for real.

No production code was changed. Driver files and the cert dir (`/tmp/_ja_test_certs`) stay
where they are: the failures were import-only, and a fresh TMPDIR was considered and not
needed (the heavy checkout is per-run under `/home/heavy/.cache/df-heavy/remote/...`, and
every temp file is cleaned up in `finally`).

## test_verify_closed_cli.py (11)

Common cause: the subprocess driver (`from just_akash import cli`) got
`ModuleNotFoundError: No module named 'just_akash'` in the shared venv.

| # | Test | Symptom on heavy | Fix |
|---|------|------------------|-----|
| 1 | `test_cli_subprocess_two_agreeing_terminal_returns_closed_true_and_exit_zero` | driver died on import → rc 1, empty stdout | `env=_cli_subprocess_env()` in `_run_cli` (PYTHONPATH → checkout root) |
| 2 | `test_cli_subprocess_endpoint_disagreement_exits_nonzero_with_closed_false` | `JSONDecodeError` — driver died, stdout empty | same |
| 3 | `test_cli_subprocess_active_first_then_closed_closes_via_retry` | "endpoint 127.0.0.1 was consulted 0 times" — CLI died before any fetch | same |
| 4 | `test_cli_subprocess_active_on_both_exits_nonzero` | `JSONDecodeError` — driver died, stdout empty | same |
| 5 | `test_cli_subprocess_one_endpoint_unreachable_exits_nonzero` | `JSONDecodeError` — driver died, stdout empty | same |
| 6 | `test_cli_subprocess_hostname_dedup_collapses_same_host_different_port` | `JSONDecodeError` — driver died, stdout empty | same |
| 7 | `test_cli_subprocess_http_endpoint_is_refused_by_scheme_gate` | `JSONDecodeError` — driver died, stdout empty | same |
| 8 | `test_cli_subprocess_resolves_owner_via_wallet_pool_when_omitted` | driver died on import → rc 1 | `env=` added to the inline `subprocess.run` |
| 9 | `test_cli_subprocess_resolve_owner_emits_documented_shape` | driver died on import → rc 1 | `env=` added to the inline `subprocess.run` |
| 10 | `test_cli_subprocess_resolve_owner_exits_nonzero_when_wallet_pool_returns_none` | rc was non-zero (import crash) but stderr held the `ModuleNotFoundError` traceback, not the expected "no wallet" error | `env=` added to the inline `subprocess.run` |
| 11 | `test_recorded_closed_leases_do_not_hide_open_deployment_escrow` | `JSONDecodeError` — driver died, stdout empty | same as #1 (uses `_run_cli`) |

## test_runner_pool_workflow.py (2)

| # | Test | Cause | Fix |
|---|------|-------|-----|
| 12 | `test_the_verification_settles_before_it_calls_a_lease_open` | Re-runs `test_cli_subprocess_active_first_then_closed_closes_via_retry` from `test_verify_closed_cli` (file line ~3485) → same driver `ModuleNotFoundError` → "endpoint 127.0.0.1 was consulted 0 times" | Inherits fix #3; no change to this file |
| 13 | `test_no_guard_is_satisfied_by_prose` | Runs an *inner* pytest of this whole file and requires it GREEN. The inner run failed at test #12 (same driver `ModuleNotFoundError`), so the outer test misreported "asserting on prose rather than on code" | Inner run goes green via fix #3; no change to this test. (`test_the_guards_are_not_vacuous` was unaffected: it only requires the inner run to be RAN and RED, which the extra import failure still satisfied.) |

## test_release_wheel_contract.py (9)

Common cause (from the heavy run output, verbatim):
`importlib.metadata.PackageNotFoundError: No package metadata was found for just-akash`.
The verify script's first check is `metadata.version("just-akash")`; with no dist-info in
the venv the lookup raises before any contract is checked. Every test that calls
`verify()` fails this way — either computing the `expected_sdk_version` argument or
inside `verify()` itself.

| # | Test | Cause | Fix |
|---|------|-------|-----|
| 14 | `test_actual_installed_dependency_financial_data_contract` | `metadata.version("just-akash")` in the call argument raises `PackageNotFoundError` | autouse fixture `_sdk_version_falls_back_to_the_checkout`: on `PackageNotFoundError` for `just-akash`, return the version from the checkout's `pyproject.toml`; the installed **core** (0.18.0 wheel, present) and adapter are still checked for real |
| 15 | `test_wrong_sdk_release_metadata_is_refused` | same lookup, inside `verify()`'s first check | same fixture (fallback `1.50.0` ≠ `0.0.0-inert-fixture`, so the SDK-mismatch refusal still fires) |
| 16 | `test_wrong_core_release_metadata_is_refused[0.17.0]` | same lookup (expected-value argument) | same fixture; composes with the test's own `metadata.version` monkeypatch (it wraps the fallback) |
| 17 | `test_wrong_core_release_metadata_is_refused[0.18.1]` | same | same |
| 18 | `test_wrong_core_release_metadata_is_refused[0.18.0-inert-fixture]` | same | same |
| 19 | `test_changed_loaded_core_version_is_refused` | same lookup (expected-value argument) | same fixture |
| 20 | `test_missing_execution_adapter_is_refused` | same lookup (expected-value argument) | same fixture |
| 21 | `test_missing_transaction_fee_data_purpose_is_refused` | same lookup (expected-value argument) | same fixture |
| 22 | `test_noncanonical_decoder_cannot_pass_release_check` | same lookup (expected-value argument) | same fixture |

The 10th test in the file, `test_workflow_checks_the_real_installed_wheel_from_outside_checkout`,
was never failing: it only asserts text in `.github/workflows/release.yml`.

## Residual dependency (stated, per the brief)

After the fixes, the 9 release-wheel tests depend on the venv holding the *pinned*
`akash-lease-core` 0.18.0 wheel (it imports at collection time — proven by the 10th test
passing — and it is the sha256-pinned dependency from `pyproject.toml`/`uv.lock`). That is
a dependency, not the project's own installation, so it is satisfied by the venv as built.
Nothing here depends on the project being installed into the server venv anymore.
