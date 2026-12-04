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
    for name in ("AKASH_API_KEYS", "AKASH_PROVIDERS", "AKASH_PROVIDERS_BACKUP"):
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


def test_with_opt_in_the_legacy_recovery_still_runs(env, monkeypatch):
    # A human at a terminal on a wallet of their own: the only place the opt-in runs.
    monkeypatch.setattr(dp, "_stale_recovery_refusal", lambda **_k: None, raising=False)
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


# ── ROOT3 review of #546: the CALLER must hold, even when the receipt write fails ──


def _caller_sdl(tmp_path: Path) -> str:
    """A run-stamped placement, so the caller's generic recovery has a run to match."""
    path = tmp_path / "caller-sdl.yaml"
    path.write_text(SDL.replace("receipt-primary", f"{dp.PLACEMENT_PREFIX}probe"))
    return str(path)


def test_smoke_caller_holds_when_the_unresolved_receipt_write_fails(env, tmp_path, monkeypatch):
    """One POST, zero DELETEs, no retry -- with ONE deployment the recovery would match.

    The receipt write fails, so the receipt still reads "submitting". Before the fix the
    provider-smoke caller then ran its generic owner/time/group-census recovery and
    destroyed the matching deployment, although the create had reported a conflict.
    """
    import contextlib
    import io
    import subprocess

    from just_akash import paid_create
    from just_akash import smoke_providers as sp

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))

    def disk_full(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(dp, "mark_create_unresolved", disk_full)

    def fake_run(command, env=None, timeout=None):
        value = dict(zip(command, command[1:], strict=False))
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                dp.deploy(
                    value["--sdl"],
                    bid_wait=60,
                    bid_wait_retry=180,
                    receipt_path=value["--receipt-path"],
                    receipt_operation_id=value["--receipt-operation-id"],
                )
            except RuntimeError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                code = 1
            # As the CLI does: the deploy ran to its end and says so.
            report = getattr(dp, "report_outcome_complete", None)
            if report is not None:
                report(value["--receipt-operation-id"], code)
        return subprocess.CompletedProcess(command, code, out.getvalue(), err.getvalue())

    monkeypatch.setattr(sp, "_run", fake_run)
    fresh = str(int(time.time() * 1000) + 60_000)
    listing = Mock(return_value=[{"id": {"owner": OWNER, "dseq": fresh}}])
    monkeypatch.setattr(paid_create.chain, "list_active_deployments", listing)
    monkeypatch.setattr(
        paid_create.chain,
        "corroborated_deployment_group_population",
        Mock(side_effect=lambda _owner, _dseq, population: population),
    )
    destroy = Mock(return_value=True)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)

    dseq_ref: dict = {}
    dseq, _note = sp._deploy(_caller_sdl(tmp_path), "akash1prov", dseq_ref)

    assert dseq is None
    assert _counts(env.client) == (1, 0), "exactly one POST and zero closes"
    assert destroy.call_count == 0, "zero DELETEs: the conflict is held, not reconciled"
    receipt_path = dseq_ref["receipt_path"]
    assert decode_receipt(receipt_path.read_bytes())["state"] == "submitting"  # held


def test_reconcile_holds_when_the_deploy_output_reports_a_conflict(tmp_path, monkeypatch):
    from just_akash import paid_create
    from just_akash.deployment_receipt import CREATE_CONFLICT_MARKER

    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    os.chmod(parent, 0o700)
    path = parent / "receipt.json"
    stamped = SDL.replace("receipt-primary", f"{dp.PLACEMENT_PREFIX}probe.{RUN_ID}")
    prepared = prepare_receipt(str(path), operation_id="op-545", owner=OWNER, sdl_content=stamped)
    mark_submitting(*prepared)
    listing = Mock(return_value=[{"id": {"dseq": str(int(time.time() * 1000) + 60_000)}}])
    monkeypatch.setattr(paid_create.chain, "list_active_deployments", listing)
    destroy = Mock(return_value=True)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)

    ref: dict = {}
    output = f"...\n[ts] {CREATE_CONFLICT_MARKER}\nError: ...\n"
    assert paid_create.reconcile_receipt(path, "op-545", 0.0, ref, output=output) is None
    listing.assert_not_called()
    destroy.assert_not_called()
    assert path.exists()


def test_every_normal_path_reconcile_passes_the_deploy_output():
    """A caller that has the deploy output must let reconcile see the conflict marker.

    Calls inside an `except` handler (an interrupted deploy) have no output to pass;
    they must say so with `output=None`, which holds (checked separately below).
    """
    import ast

    root = Path(dp.__file__).parent
    names = {"reconcile_receipt", "reconcile_paid_receipt", "_reconcile_receipt"}
    missing = []
    for module in ("smoke_providers", "test_lifecycle", "test_shell_e2e", "test_secrets_e2e"):
        tree = ast.parse((root / f"{module}.py").read_text())
        handlers = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)]
        in_handler = {id(c) for h in handlers for c in ast.walk(h)}
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or id(node) in in_handler:
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name in names and not any(k.arg == "output" for k in node.keywords):
                missing.append(f"{module}:{node.lineno}")
    assert missing == []


@pytest.mark.parametrize("variable", ["CI", "GITHUB_ACTIONS", "CLAUDECODE", "CODEX_SANDBOX"])
def test_the_opt_in_is_refused_in_ci_and_agent_flows(env, monkeypatch, variable):
    monkeypatch.setenv(variable, "true")
    with pytest.raises(RuntimeError, match="recover_stale_on_conflict"):
        dp.deploy(env.sdl, bid_wait=2, bid_wait_retry=2, recover_stale_on_conflict=True)
    assert _counts(env.client) == (0, 0)


def test_the_opt_in_is_refused_without_a_terminal(env, monkeypatch):
    from just_akash import bulk_close

    for name in bulk_close.NON_HUMAN_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "stdin", io_closed := __import__("io").StringIO())
    assert not io_closed.isatty()
    with pytest.raises(RuntimeError, match="recover_stale_on_conflict"):
        dp.deploy(env.sdl, bid_wait=2, bid_wait_retry=2, recover_stale_on_conflict=True)
    assert _counts(env.client) == (0, 0)


@pytest.mark.parametrize("shared", ["pool", "quiet", "quiet-env"])
def test_the_opt_in_is_refused_on_a_shared_wallet(env, monkeypatch, shared):
    from just_akash import bulk_close

    for name in bulk_close.NON_HUMAN_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    kwargs: dict = {}
    monkeypatch.delenv("AKASH_QUIET_WALLET", raising=False)
    monkeypatch.delenv("AKASH_API_KEYS", raising=False)
    if shared == "pool":
        # The variable wallet selection reads (wallet_pool.configured_api_keys).
        monkeypatch.setenv("AKASH_API_KEYS", "key-a,key-b")
    elif shared == "quiet-env":
        monkeypatch.setenv("AKASH_QUIET_WALLET", "1")
    else:
        kwargs["quiet_wallet"] = True
    with pytest.raises(RuntimeError, match="recover_stale_on_conflict"):
        dp.deploy(env.sdl, bid_wait=2, bid_wait_retry=2, recover_stale_on_conflict=True, **kwargs)
    assert _counts(env.client) == (0, 0)


def test_no_ci_flow_passes_the_opt_in():
    root = Path(dp.__file__).parent.parent
    paths = [root / "Justfile", *root.glob(".github/**/*.y*ml"), *root.glob("scripts/**/*")]
    # cli.py and deploy.py define the flag; _confidential.py names it in a fixed message.
    defining = {"cli.py", "deploy.py", "_confidential.py"}
    paths += [p for p in (root / "just_akash").glob("*.py") if p.name not in defining]
    offenders = [
        str(p.relative_to(root))
        for p in paths
        if p.is_file()
        and any(
            flag in p.read_text(errors="ignore")
            for flag in ("recover-stale-on-conflict", "recover_stale_on_conflict")
        )
    ]
    assert offenders == []


def test_every_interrupted_reconcile_declares_the_outcome_unavailable():
    import ast

    root = Path(dp.__file__).parent
    names = {"reconcile_receipt", "_reconcile_receipt"}
    wrong = []
    for module in ("smoke_providers", "test_lifecycle", "test_shell_e2e", "test_secrets_e2e"):
        tree = ast.parse((root / f"{module}.py").read_text())
        for handler in (n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler)):
            for node in ast.walk(handler):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
                if name not in names:
                    continue
                output = [k.value for k in node.keywords if k.arg == "output"]
                if not (
                    output and isinstance(output[0], ast.Constant) and output[0].value is None
                ):
                    wrong.append(f"{module}:{node.lineno}")
    assert wrong == []


def test_reconcile_holds_when_the_outcome_is_unavailable(tmp_path, monkeypatch):
    """No output (interrupted, killed on timeout) is no outcome: leave the receipt pending."""
    from just_akash import paid_create

    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    os.chmod(parent, 0o700)
    path = parent / "receipt.json"
    stamped = SDL.replace("receipt-primary", f"{dp.PLACEMENT_PREFIX}probe.{RUN_ID}")
    prepared = prepare_receipt(str(path), operation_id="op-545", owner=OWNER, sdl_content=stamped)
    mark_submitting(*prepared)
    listing = Mock(return_value=[{"id": {"dseq": str(int(time.time() * 1000) + 60_000)}}])
    monkeypatch.setattr(paid_create.chain, "list_active_deployments", listing)
    destroy = Mock(return_value=True)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)

    assert paid_create.reconcile_receipt(path, "op-545", 0.0, {}, output=None) is None
    listing.assert_not_called()
    destroy.assert_not_called()
    assert decode_receipt(path.read_bytes())["state"] == "submitting"


@pytest.mark.parametrize("caller", ["shell", "secrets"])
def test_interrupt_after_the_marker_before_the_durable_write_holds(
    env, tmp_path, monkeypatch, caller
):
    """ROOT3 item 90: the E2E is interrupted after deploy printed the conflict marker and
    before `create_unresolved` is durable. The receipt reads "submitting" and the output
    is lost with the interrupted child. One matching deployment exists. Expect one POST,
    zero closes, zero DELETEs, and the receipt left pending."""
    from just_akash import paid_create
    from just_akash import test_secrets_e2e as secrets_e2e
    from just_akash import test_shell_e2e as shell_e2e

    module = shell_e2e if caller == "shell" else secrets_e2e
    for name in ("AKASH_PROVIDERS", "SSH_PUBKEY"):
        monkeypatch.setenv(name, "configured")
    monkeypatch.setenv("SSH_KEY_PATH", str(tmp_path / "id_test"))
    monkeypatch.setattr(module, "resolve_tiers", lambda: ([], [], []))
    monkeypatch.setattr(module, "install_signal_cleanup", lambda _ref: None)
    receipt_dir = tmp_path / "caller-private"
    receipt_dir.mkdir(mode=0o700)
    os.chmod(receipt_dir, 0o700)
    receipt_path = receipt_dir / "receipt.json"
    receipt_env = {
        "JUST_AKASH_RECEIPT_PATH": str(receipt_path),
        "JUST_AKASH_RECEIPT_OPERATION_ID": "e2e-op-545",
    }
    triple = (receipt_path, "e2e-op-545", receipt_env)
    if caller == "shell":
        monkeypatch.setattr(module, "receipt_environment", lambda _label: triple)
    else:
        monkeypatch.setattr(module, "_receipt_environment", lambda: triple)

    def interrupted(*_a, **_k):
        raise KeyboardInterrupt  # after the marker, before the durable write

    monkeypatch.setattr(dp, "mark_create_unresolved", interrupted)
    sdl = _caller_sdl(tmp_path)

    def paid_child(*_a, **_k):
        with monkeypatch.context() as child:
            child.delenv("AKASH_PROVIDERS", raising=False)
            dp.deploy(
                sdl,
                receipt_path=receipt_env["JUST_AKASH_RECEIPT_PATH"],
                receipt_operation_id=receipt_env["JUST_AKASH_RECEIPT_OPERATION_ID"],
            )
        raise AssertionError("the interrupted child cannot return")

    monkeypatch.setattr(
        module, "run_process_group" if caller == "shell" else "_run_just_up", paid_child
    )
    fresh = str(int(time.time() * 1000) + 60_000)
    monkeypatch.setattr(
        paid_create.chain,
        "list_active_deployments",
        Mock(return_value=[{"id": {"owner": OWNER, "dseq": fresh}}]),
    )
    monkeypatch.setattr(
        paid_create.chain,
        "corroborated_deployment_group_population",
        Mock(side_effect=lambda _owner, _dseq, population: population),
    )
    destroy = Mock(return_value=True)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)
    monkeypatch.setattr(module, "robust_destroy", destroy, raising=False)

    with pytest.raises(KeyboardInterrupt):
        module.main()

    assert _counts(env.client) == (1, 0), "exactly one POST and zero closes"
    assert destroy.call_count == 0, "zero DELETEs: an unavailable outcome stays pending"
    assert decode_receipt(receipt_path.read_bytes())["state"] == "submitting"


# ── ROOT3 item 96: hold unless the deploy positively reported a completed outcome ──


def _submitting_receipt(path: str, operation_id: str) -> None:
    stamped = SDL.replace("receipt-primary", f"{dp.PLACEMENT_PREFIX}probe.{RUN_ID}")
    mark_submitting(
        *prepare_receipt(path, operation_id=operation_id, owner=OWNER, sdl_content=stamped)
    )


def _matching_census(monkeypatch) -> Mock:
    from just_akash import paid_create

    fresh = str(int(time.time() * 1000) + 60_000)
    monkeypatch.setattr(
        paid_create.chain,
        "list_active_deployments",
        Mock(return_value=[{"id": {"owner": OWNER, "dseq": fresh}}]),
    )
    monkeypatch.setattr(
        paid_create.chain,
        "corroborated_deployment_group_population",
        Mock(side_effect=lambda _owner, _dseq, population: population),
    )
    destroy = Mock(return_value=True)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)
    return destroy


# -9: the child itself was SIGKILLed. 137: a wrapper (just, a shell) reports that signal
# as an ordinary nonzero exit. Neither raises in the parent, and neither leaves output.
@pytest.mark.parametrize("returncode", [-9, 137])
def test_smoke_killed_child_with_empty_output_holds(tmp_path, monkeypatch, returncode):
    import subprocess

    from just_akash import smoke_providers as sp

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    destroy = _matching_census(monkeypatch)

    def killed(command, env=None, timeout=None):
        value = dict(zip(command, command[1:], strict=False))
        _submitting_receipt(value["--receipt-path"], value["--receipt-operation-id"])
        return subprocess.CompletedProcess(command, returncode, "", "")

    monkeypatch.setattr(sp, "_run", killed)
    dseq_ref: dict = {}
    dseq, _note = sp._deploy(_caller_sdl(tmp_path), "akash1prov", dseq_ref)

    assert dseq is None
    assert destroy.call_count == 0, "zero DELETEs: a killed child reported no outcome"
    assert decode_receipt(dseq_ref["receipt_path"].read_bytes())["state"] == "submitting"


@pytest.mark.parametrize("caller", ["shell", "secrets", "lifecycle"])
@pytest.mark.parametrize("returncode", [-9, 137])
def test_e2e_killed_child_with_empty_output_holds(tmp_path, monkeypatch, caller, returncode):
    import subprocess

    from just_akash import test_lifecycle as lifecycle_e2e
    from just_akash import test_secrets_e2e as secrets_e2e
    from just_akash import test_shell_e2e as shell_e2e

    module = {"shell": shell_e2e, "secrets": secrets_e2e, "lifecycle": lifecycle_e2e}[caller]
    for name in ("AKASH_API_KEY", "AKASH_PROVIDERS", "SSH_PUBKEY"):
        monkeypatch.setenv(name, "configured")
    monkeypatch.setenv("SSH_KEY_PATH", str(tmp_path / "id_test"))
    monkeypatch.setattr(module, "resolve_tiers", lambda: ([], [], []))
    monkeypatch.setattr(module, "install_signal_cleanup", lambda _ref: None)
    if hasattr(module, "_summary"):
        monkeypatch.setattr(module, "_summary", lambda _failures: None)
    receipt_dir = tmp_path / "caller-private"
    receipt_dir.mkdir(mode=0o700)
    os.chmod(receipt_dir, 0o700)
    receipt_path = receipt_dir / "receipt.json"
    operation_id = "e2e-op-545"
    receipt_env = {
        "JUST_AKASH_RECEIPT_PATH": str(receipt_path),
        "JUST_AKASH_RECEIPT_OPERATION_ID": operation_id,
    }
    triple = (receipt_path, operation_id, receipt_env)
    if caller == "secrets":
        monkeypatch.setattr(module, "_receipt_environment", lambda: triple)
    else:
        monkeypatch.setattr(module, "receipt_environment", lambda _label: triple)
    if caller == "lifecycle":
        monkeypatch.setattr(module.os.path, "exists", lambda _path: True)
        monkeypatch.setattr(
            module, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, "", "")
        )
    destroy = _matching_census(monkeypatch)

    def killed(*_a, **_k):
        _submitting_receipt(str(receipt_path), operation_id)
        return subprocess.CompletedProcess(["just", "up"], returncode, "", ""), False

    monkeypatch.setattr(
        module, "_run_just_up" if caller == "secrets" else "run_process_group", killed
    )
    with pytest.raises(SystemExit):
        module.main()

    assert destroy.call_count == 0, "zero DELETEs: a killed child reported no outcome"
    assert decode_receipt(receipt_path.read_bytes())["state"] == "submitting"


def test_a_completed_outcome_without_a_conflict_still_reconciles(tmp_path, monkeypatch):
    """The census path stays for a create that ran to its end with an ambiguous result
    (e.g. a proxy timeout that committed): one exact match is closed. The completion line
    must name THIS operation."""
    from just_akash import paid_create

    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    os.chmod(parent, 0o700)
    path = parent / "receipt.json"
    _submitting_receipt(str(path), "op-545")
    destroy = _matching_census(monkeypatch)
    complete = paid_create.outcome_complete_line

    other = f"Error: proxy timeout\n{complete('another-op', 1)}\n"
    assert paid_create.reconcile_receipt(path, "op-545", 0.0, {}, output=other) is None
    assert destroy.call_count == 0, "a completion line for another operation is no outcome"

    mine = f"Error: proxy timeout\n{complete('op-545', 1)}\n"
    assert paid_create.reconcile_receipt(path, "op-545", 0.0, {}, output=mine) is None
    assert destroy.call_count == 1
