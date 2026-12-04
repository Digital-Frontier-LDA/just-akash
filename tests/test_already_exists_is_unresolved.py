"""An "already exists" create reply is an unresolved outcome, not a cue to sweep (#545).

The legacy recovery closed older lease-less deployments chosen by group PREFIX and sent a
second create. On a shared wallet the prefix match can close another project's deployment,
and a second create after an ambiguous outcome can double-spend escrow. Each test below
offers the recovery a deployment it WOULD close (aged, lease-less, carrying this repo's
prefix), so a zero close count is a real refusal and not an empty candidate list.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from just_akash import deploy as dp
from just_akash._confidential import (
    CREATE_ALREADY_EXISTS_UNRESOLVED,
    RECEIPT_CREATE_ALREADY_EXISTS,
)
from just_akash.deployment_receipt import (
    decode_receipt,
    mark_create_unresolved,
    mark_submitting,
    prepare_receipt,
)

OWNER = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"
RUN_ID = "abc123def456"
SDL = """version: "2.0"
services:
  app:
    image: example.invalid/app@sha256:deadbeef
profiles:
  compute:
    app:
      resources:
        cpu:
          units: 1
        memory:
          size: 1Gi
        storage:
          - size: 1Gi
  placement:
    receipt-primary:
      pricing:
        app:
          denom: uact
          amount: 10000
deployment:
  app:
    receipt-primary:
      profile: app
      count: 1
"""


def _bid(provider: str, amount: int) -> dict:
    return {
        "id": {"provider": provider},
        "price": {"amount": amount, "denom": "uakt"},
        "state": "open",
    }


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A deploy whose create answers "already exists", next to one sweepable leftover."""
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    for name in ("AKASH_API_KEY_POOL", "AKASH_PROVIDERS", "AKASH_PROVIDERS_BACKUP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(dp, "_RUN_ID", RUN_ID)
    monkeypatch.setattr(dp, "_check_wallet_credit", lambda *_a, **_k: None)
    orphan_report = Mock()
    monkeypatch.setattr(dp, "_report_suspected_orphans", orphan_report)

    now = time.time()
    counter = [0.0]

    def _advance() -> float:
        counter[0] += 1
        return now + counter[0]

    monkeypatch.setattr(dp, "time", SimpleNamespace(time=_advance, sleep=lambda *_a: None))

    client = Mock()
    monkeypatch.setattr(dp, "AkashConsoleAPI", Mock(return_value=client))
    client.account_address.return_value = OWNER
    client.create_deployment.side_effect = [
        RuntimeError("Deployment already exists"),
        {"dseq": "999", "manifest": "abc"},
    ]
    client.get_deployment.return_value = {"leases": []}
    client.close_deployment.return_value = {}
    client.get_bids.return_value = [_bid("akash1prov", 50)]
    client.create_lease.return_value = {"data": {"lease": "created"}}

    leftover = str(int((now - dp.STALE_RETRY_MIN_AGE_SECONDS - 3600) * 1000))
    rows = [{"deployment": {"id": {"owner": OWNER, "dseq": leftover}}}]
    monkeypatch.setattr(dp.chain, "list_active_deployments", Mock(return_value=rows))
    monkeypatch.setattr(
        dp.chain, "deployment_group_names", Mock(return_value=[f"{dp.PLACEMENT_PREFIX}-other"])
    )

    sdl_path = tmp_path / "sdl.yaml"
    sdl_path.write_text(SDL)
    receipt_dir = tmp_path / "private"
    receipt_dir.mkdir(mode=0o700)
    os.chmod(receipt_dir, 0o700)
    return SimpleNamespace(
        client=client,
        sdl=str(sdl_path),
        receipt=receipt_dir / "receipt.json",
        leftover=leftover,
        orphan_report=orphan_report,
    )


def _counts(client: Mock) -> tuple[int, int]:
    return client.create_deployment.call_count, client.close_deployment.call_count


# ── receipt mode ────────────────────────────────────────────────────────────


def test_receipt_mode_already_exists_is_one_post_zero_closes_and_recorded(env):
    with pytest.raises(RuntimeError) as caught:
        dp.deploy(env.sdl, receipt_path=str(env.receipt), receipt_operation_id="op-545")

    assert str(caught.value) == RECEIPT_CREATE_ALREADY_EXISTS
    assert _counts(env.client) == (1, 0), "exactly one POST and zero closes"
    env.client.create_lease.assert_not_called()
    env.orphan_report.assert_not_called()
    durable = decode_receipt(env.receipt.read_bytes())
    assert durable["state"] == "create_unresolved"
    assert durable["unresolved_reason"] == "already_exists"
    assert durable["operation_id"] == "op-545"
    assert "dseq" not in durable


def test_receipt_mode_already_exists_exits_nonzero_with_the_fixed_message(
    env, monkeypatch, capsys
):
    from just_akash import cli

    argv = ["just-akash", "deploy", "--sdl", env.sdl, "--receipt-path", str(env.receipt)]
    argv += ["--receipt-operation-id", "op-545"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exited:
        cli.main()

    assert exited.value.code == 1
    assert f"Error: {RECEIPT_CREATE_ALREADY_EXISTS}" in capsys.readouterr().err
    assert _counts(env.client) == (1, 0)
    assert decode_receipt(env.receipt.read_bytes())["state"] == "create_unresolved"


def test_receipt_write_failure_says_so_and_still_sends_nothing(env, monkeypatch):
    emitted: list[str] = []
    monkeypatch.setattr(dp, "emit", lambda _code, _level, message, **_k: emitted.append(message))

    def fail(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(dp, "mark_create_unresolved", fail)
    with pytest.raises(RuntimeError, match="NON-RETRYABLE CREATE OUTCOME AMBIGUOUS"):
        dp.deploy(env.sdl, receipt_path=str(env.receipt), receipt_operation_id="op-545")

    assert _counts(env.client) == (1, 0)
    assert decode_receipt(env.receipt.read_bytes())["state"] == "submitting"
    assert not any("recorded in the receipt" in message for message in emitted)
    assert any("could not record it" in message for message in emitted)


def test_receipt_mode_refuses_the_opt_in_before_any_post(env):
    with pytest.raises(RuntimeError, match="recover_stale_on_conflict"):
        dp.deploy(
            env.sdl,
            receipt_path=str(env.receipt),
            receipt_operation_id="op-545",
            recover_stale_on_conflict=True,
        )
    assert _counts(env.client) == (0, 0)
    assert not env.receipt.exists()


# ── outside receipt mode ────────────────────────────────────────────────────


def test_without_opt_in_already_exists_is_one_post_zero_closes(env):
    with pytest.raises(RuntimeError) as caught:
        dp.deploy(env.sdl, bid_wait=2, bid_wait_retry=2)

    assert str(caught.value) == CREATE_ALREADY_EXISTS_UNRESOLVED
    assert _counts(env.client) == (1, 0), "exactly one POST and zero closes"
    dp.chain.list_active_deployments.assert_not_called()
    env.orphan_report.assert_not_called()


def test_the_opt_in_is_off_by_default():
    import inspect

    default = inspect.signature(dp.deploy).parameters["recover_stale_on_conflict"].default
    assert default is False


def test_with_opt_in_the_legacy_recovery_still_runs(env):
    result = dp.deploy(env.sdl, bid_wait=2, bid_wait_retry=2, recover_stale_on_conflict=True)

    assert result["dseq"] == "999"
    assert env.client.create_deployment.call_count == 2
    assert [c.args[0] for c in env.client.close_deployment.call_args_list] == [env.leftover]


@pytest.mark.parametrize("module", ["cli", "deploy"])
def test_both_entry_points_accept_the_opt_in_flag(module, tmp_path, monkeypatch):
    seen: dict = {}

    def fake_deploy(**kwargs):
        seen.update(kwargs)
        return {}

    monkeypatch.setattr(dp, "deploy", fake_deploy)
    monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    sdl = tmp_path / "sdl.yaml"
    sdl.write_text(SDL)
    if module == "cli":
        from just_akash import cli

        entry = cli.main
        argv = ["just-akash", "deploy", "--sdl", str(sdl), "--recover-stale-on-conflict"]
    else:
        entry = dp.deploy_main
        argv = ["deploy", "--sdl", str(sdl), "--recover-stale-on-conflict"]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as exited:
        entry()
    assert exited.value.code == 0
    assert seen["recover_stale_on_conflict"] is True


# ── the receipt state itself ────────────────────────────────────────────────


def test_unresolved_receipt_round_trips_and_carries_no_identity(tmp_path: Path):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    os.chmod(parent, 0o700)
    path = parent / "receipt.json"
    submitting = mark_submitting(
        *prepare_receipt(str(path), operation_id="op-545", owner=OWNER, sdl_content=SDL)
    )
    mark_create_unresolved(*submitting, reason="already_exists")

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    decoded = decode_receipt(path.read_bytes())
    assert decoded["state"] == "create_unresolved"
    assert "dseq" not in decoded and "authority" not in decoded

    document = json.loads(path.read_bytes())
    document["unresolved_reason"] = "something_else"
    with pytest.raises(RuntimeError, match="unknown reason"):
        decode_receipt(json.dumps(document).encode())
    document["unresolved_reason"] = "already_exists"
    document["dseq"] = "42"
    with pytest.raises(RuntimeError, match="do not match"):
        decode_receipt(json.dumps(document).encode())


def test_unresolved_receipt_refuses_an_unknown_reason(tmp_path: Path):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    os.chmod(parent, 0o700)
    path = parent / "receipt.json"
    submitting = mark_submitting(
        *prepare_receipt(str(path), operation_id="op-545", owner=OWNER, sdl_content=SDL)
    )
    with pytest.raises(RuntimeError, match="unknown unresolved-create reason"):
        mark_create_unresolved(*submitting, reason="timeout")  # type: ignore[arg-type]
    assert decode_receipt(path.read_bytes())["state"] == "submitting"
