"""Gemini's offline repros against #546 at a2bf2e0eb (zero network), kept as regressions.

Both failed at a2bf2e0eb: a two-key AKASH_API_KEYS pool passed the opt-in guard, and a
provider-smoke timeout after the conflict marker reached the census close.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from just_akash import bulk_close, paid_create, wallet_pool
from just_akash import deploy as dp
from just_akash import smoke_providers as sp
from just_akash.deployment_receipt import (
    CREATE_CONFLICT_MARKER,
    mark_submitting,
    prepare_receipt,
)

OWNER_A = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"
OWNER_B = "akash1" + "b" * 38
RUN_ID = "abc123def456"

SDL = """\
version: "2.0"
services:
  app:
    image: alpine:3.20
    expose:
      - port: 80
        as: 80
        to:
          - global: true
profiles:
  compute:
    app:
      resources:
        cpu:
          units: 0.5
        memory:
          size: 512Mi
        storage:
          size: 512Mi
  placement:
    just-akash-probe:
      pricing:
        app:
          denom: uakt
          amount: 1000
deployment:
  app:
    just-akash-probe:
      profile: app
      count: 1
"""


def test_shared_wallet_pool_via_AKASH_API_KEYS_bypasses_stale_recovery_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """wallet_pool.configured_api_keys() reads AKASH_API_KEYS, while _stale_recovery_refusal
    only checks the non-existent AKASH_API_KEY_POOL env var.

    On a shared 2-key pool (AKASH_API_KEYS="key-a,key-b") at an interactive TTY without
    --quiet-wallet, recover_stale_on_conflict=True SHOULD be refused before any spend,
    but instead runs prefix close + second create on the shared pool wallet.
    """
    for name in (
        *bulk_close.NON_HUMAN_ENV,
        "AKASH_API_KEY_POOL",
        "AKASH_QUIET_WALLET",
        "AKASH_PROVIDERS_BACKUP",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AKASH_API_KEYS", "key-pool-1,key-pool-2")
    monkeypatch.delenv("AKASH_API_KEY", raising=False)
    monkeypatch.setenv("AKASH_PROVIDERS", "akash1prov")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))

    assert len(wallet_pool.configured_api_keys()) == 2
    # Expectation per #546 ("refused on a shared wallet"): refusal must be non-None!
    assert dp._stale_recovery_refusal(quiet_wallet=None) is not None, (
        "BYPASS: AKASH_API_KEYS configures a 2-key wallet pool, yet "
        "_stale_recovery_refusal returned None because it checks AKASH_API_KEY_POOL "
        "instead of AKASH_API_KEYS / configured_api_keys()!"
    )


def test_smoke_providers_timeout_after_conflict_marker_still_runs_census_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_e2e._run raises subprocess.TimeoutExpired(output=stdout, stderr=stderr) on timeout.
    smoke_providers._deploy catches BaseException and calls reconcile_receipt WITHOUT output=,
    dropping CREATE_CONFLICT_MARKER from exc.stdout/exc.stderr when mark_create_unresolved failed.
    """
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(mode=0o700)
    os.chmod(runner_temp, 0o700)
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))

    sdl_file = tmp_path / "probe.yaml"
    sdl_file.write_text(SDL)

    def timed_out_run(command, env=None, timeout=None):
        val = dict(zip(command, command[1:], strict=False))
        rpath = val["--receipt-path"]
        op_id = val["--receipt-operation-id"]
        stamped = SDL.replace("just-akash-probe", f"just-akash-probe.{RUN_ID}")
        prep = prepare_receipt(rpath, operation_id=op_id, owner=OWNER_A, sdl_content=stamped)
        mark_submitting(*prep)
        # Child flushed CREATE_CONFLICT_MARKER, failed receipt write, and hung/timed out:
        raise subprocess.TimeoutExpired(
            command,
            timeout or 420,
            output=f"[2026-12-04T00:00:00Z] {CREATE_CONFLICT_MARKER}\n",
            stderr="",
        )

    monkeypatch.setattr(sp, "_run", timed_out_run)
    fresh = str(int(time.time() * 1000) + 60_000)
    monkeypatch.setattr(
        paid_create.chain,
        "list_active_deployments",
        Mock(return_value=[{"id": {"owner": OWNER_A, "dseq": fresh}}]),
    )
    monkeypatch.setattr(
        paid_create.chain,
        "corroborated_deployment_group_population",
        Mock(side_effect=lambda _o, _d, pop: pop),
    )
    destroy = Mock(return_value=True)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)

    dseq_ref: dict = {}
    with pytest.raises(subprocess.TimeoutExpired):
        sp._deploy(str(sdl_file), "akash1prov", dseq_ref)

    assert destroy.call_count == 0, (
        "BYPASS: smoke_providers._deploy dropped TimeoutExpired.output/stderr in except "
        "BaseException, so reconcile_receipt missed CREATE_CONFLICT_MARKER and destroyed "
        "the census-matched deployment!"
    )
