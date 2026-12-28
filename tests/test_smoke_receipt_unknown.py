"""#376: provider smoke must not hide a failed receipt read or reconciliation.

Every deployment call is faked: _run, receipt_identity and reconcile_receipt are
patched, or (in the xoo section) the chain census, corroboration and destroy are, so
nothing here can create, fund or close a deployment.
"""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from just_akash import _confidential, _e2e
from just_akash import smoke_providers as sp

OWNER = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"
# A made-up operation ID for the fake receipt, not a credential.
OPERATION = "provider-smoke-fedcba9876543210"  # pragma: allowlist secret
CREDIT = "API Error (402): Insufficient balance"


@pytest.fixture
def receipt(tmp_path: Path) -> Path:
    """A receipt file exists: deploy got as far as preparing one."""
    path = tmp_path / "provider-smoke-0123456789abcdef.json"
    path.write_text("{}")
    return path


def _completed(stdout: str = "", returncode: int = 1) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["x"], returncode=returncode, stdout=stdout, stderr="")


def _deploy(path: Path, stdout: str = CREDIT, **patches) -> tuple[str | None, str]:
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(sp, "receipt_environment", return_value=(path, OPERATION, {}))
        )
        stack.enter_context(patch.object(sp, "_run", return_value=_completed(stdout)))
        stack.enter_context(
            patch.object(sp, "_chain_bids_exist", side_effect=AssertionError("no chain read"))
        )
        stack.enter_context(
            patch.object(sp, "verified_cleanup", side_effect=AssertionError("no cleanup"))
        )
        for name, spec in patches.items():
            stack.enter_context(patch.object(sp, name, **spec))
        return sp._deploy("sdl", "akash1prov", {"dseq": None})


def _interrupted(path: Path, **patches) -> None:
    with ExitStack() as stack:
        stack.enter_context(
            patch.object(sp, "receipt_environment", return_value=(path, OPERATION, {}))
        )
        stack.enter_context(patch.object(sp, "_run", side_effect=KeyboardInterrupt))
        for name, spec in patches.items():
            stack.enter_context(patch.object(sp, name, **spec))
        stack.enter_context(pytest.raises(KeyboardInterrupt))
        sp._deploy("sdl", "akash1prov", {"dseq": None})


def _submitting():
    data = {"expected_owner": OWNER, "group_population": [], "state": "submitting"}
    return data, None


def test_an_unreadable_receipt_is_unknown_not_a_credit_skip(receipt, capsys):
    unreadable = RuntimeError("deployment receipt is not valid JSON")
    dseq, note = _deploy(receipt, receipt_identity={"side_effect": unreadable})
    assert (dseq, note) == (None, sp.RECEIPT_UNKNOWN)
    out = capsys.readouterr().out
    assert "receipt-unknown" in out and "RuntimeError: deployment receipt is not valid JSON" in out
    assert str(receipt) in out and OPERATION in out


def test_a_failed_reconciliation_is_unknown(receipt, capsys):
    dseq, note = _deploy(
        receipt,
        receipt_identity={"return_value": _submitting()},
        reconcile_receipt={"side_effect": OSError("chain read failed")},
    )
    assert (dseq, note) == (None, sp.RECEIPT_UNKNOWN)
    assert "OSError: chain read failed" in capsys.readouterr().out


def test_a_missing_file_inside_reconciliation_is_unknown_too(receipt):
    """Reviewer's case: a FileNotFoundError from reconcile or cleanup (a missing binary
    during destroy) is not "no receipt"."""
    _, note = _deploy(
        receipt,
        receipt_identity={"return_value": _submitting()},
        reconcile_receipt={"side_effect": FileNotFoundError("akash binary")},
    )
    assert note == sp.RECEIPT_UNKNOWN


def test_no_receipt_means_nothing_was_submitted(tmp_path, capsys):
    """deploy writes the receipt before it sends the create, so a missing file keeps
    the output-based classification."""
    _, note = _deploy(
        tmp_path / "never-written.json",
        receipt_identity={"side_effect": AssertionError("no receipt to read")},
    )
    assert note == "no-credit"
    assert "receipt-unknown" not in capsys.readouterr().out


def test_confidential_mode_withholds_the_error_text(receipt, capsys):
    token = _confidential._ACTIVE.set(True)
    try:
        _, note = _deploy(
            receipt,
            receipt_identity={"return_value": _submitting()},
            reconcile_receipt={"side_effect": RuntimeError("upstream echoed sk-SECRETVALUE")},
        )
    finally:
        _confidential._ACTIVE.reset(token)
    assert note == sp.RECEIPT_UNKNOWN
    out = capsys.readouterr().out
    assert "receipt-unknown" in out and "SECRETVALUE" not in out


def test_the_unknown_result_fails_the_provider():
    skips = ("no-bid", "no-credit", "no-auth", "bid-index-lag", "no-bid-unverified")
    assert sp.RECEIPT_UNKNOWN not in skips
    with (
        patch.object(sp, "_provider_room", return_value=(True, "ok")),
        patch.object(sp, "_deploy", return_value=(None, sp.RECEIPT_UNKNOWN)),
        patch.object(sp, "install_signal_cleanup"),
        patch.object(sp, "robust_destroy"),
    ):
        res = sp.smoke_provider("p", "/sdl", "/key")
    assert res["deploy"] == "FAIL"
    assert "FAIL" in sp._FAILING_OUTCOMES


def test_an_interrupted_deploy_reports_a_failed_cleanup_and_still_raises(receipt, capsys):
    _interrupted(
        receipt,
        receipt_identity={"return_value": _submitting()},
        reconcile_receipt={"side_effect": RuntimeError("census unavailable")},
    )
    out = capsys.readouterr().out
    assert "interrupted deploy: RuntimeError: census unavailable" in out and OPERATION in out


def test_exception_during_guard_entry_restores_signal_handling(monkeypatch):
    monkeypatch.setattr(_e2e, "_HANDLER_RUNNING", False)
    monkeypatch.setattr(_e2e, "_REGISTERED_DSEQ_REFS", [])
    guard = _e2e.guard_repeated_signals

    def interrupt_after_assignment(frame, event, arg):
        if frame.f_code is not guard.__wrapped__.__code__:
            return None
        if event == "line" and _e2e._HANDLER_RUNNING:
            raise RuntimeError("guard entry interrupted")
        return interrupt_after_assignment

    previous = sys.gettrace()
    try:
        sys.settrace(interrupt_after_assignment)
        with pytest.raises(RuntimeError, match="guard entry"), guard(KeyboardInterrupt()):
            pytest.fail("the interruption must precede entry")
    finally:
        sys.settrace(previous)
    with pytest.raises(SystemExit) as stopped:
        _e2e._signal_handler(signal.SIGINT, None)
    assert stopped.value.code == 130


def test_second_signal_during_failed_reconciliation_keeps_receipt(receipt, capsys, monkeypatch):
    monkeypatch.setattr(_e2e, "_REGISTERED_DSEQ_REFS", [])

    def fail_reconciliation(*args, **kwargs):
        _e2e._signal_handler(signal.SIGTERM, None)
        raise RuntimeError("reconciliation failed")

    _interrupted(
        receipt,
        receipt_identity={"return_value": _submitting()},
        reconcile_receipt={"side_effect": fail_reconciliation},
    )
    assert receipt.exists()
    assert "interrupted deploy: RuntimeError: reconciliation failed" in capsys.readouterr().out
    with pytest.raises(SystemExit) as stopped:
        _e2e._signal_handler(signal.SIGINT, None)
    assert stopped.value.code == 130


def test_an_interrupted_cleanup_missing_a_file_is_reported(receipt, capsys):
    known = ({"expected_owner": OWNER, "group_population": [], "state": "x"}, "123")
    _interrupted(
        receipt,
        receipt_identity={"return_value": known},
        verified_cleanup={"side_effect": FileNotFoundError("destroy helper")},
    )
    assert "interrupted deploy: FileNotFoundError" in capsys.readouterr().out


def test_an_interrupt_before_any_receipt_is_quiet(tmp_path, capsys):
    _interrupted(
        tmp_path / "never-written.json",
        receipt_identity={"side_effect": AssertionError("no receipt to read")},
    )
    assert "receipt-unknown" not in capsys.readouterr().out


# just-akash-xoo and its Sentinel review (cb045095): a receipt that settle_receipt did not
# positively settle is receipt-unknown, whatever the output says. These run the REAL
# reconciler (paid_create.settle_receipt) against real receipt files; only the chain census,
# the corroboration read and the destroy are fakes.

STAMPED_SDL = """version: "2.0"
services:
  app:
    image: example.invalid/app@sha256:deadbeef
profiles:
  placement:
    just-akash-probe.abc123def456:
      pricing:
        app:
          denom: uact
          amount: 10000
deployment:
  app:
    just-akash-probe.abc123def456:
      profile: app
"""
NO_BID_LINE = "NO BID FROM 1 allowlisted provider(s)"
AUTH = "API Error (401): Invalid API key"


@pytest.fixture
def interrupted_proof(tmp_path, monkeypatch):
    from just_akash import paid_create
    from just_akash.deployment_receipt import (
        mark_create_response_received,
        mark_submitting,
        prepare_receipt,
    )

    dseq = str(time.time_ns())
    result = tmp_path / "result.json"
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setattr(_e2e, "_REGISTERED_DSEQ_REFS", [])
    monkeypatch.setattr(_e2e, "_SIGNAL_HANDLERS_INSTALLED", True)
    monkeypatch.setattr(sp, "_vp_close_on_chain", lambda _: "closed")
    monkeypatch.setattr(sp, "_wait_ready", lambda *a, **kw: False)
    destroy = Mock(return_value=True)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)
    monkeypatch.setattr(_e2e, "robust_destroy", destroy)

    def create(command, **kwargs):
        args = dict(zip(command, command[1:], strict=False))
        prepared = prepare_receipt(
            args["--receipt-path"],
            operation_id=args["--receipt-operation-id"],
            owner=OWNER,
            sdl_content=STAMPED_SDL,
        )
        submitting = mark_submitting(*prepared)
        mark_create_response_received(*submitting, dseq=dseq, deployment_response={})
        return _completed(returncode=0)

    child = Mock(side_effect=create)
    monkeypatch.setattr(sp, "_run", child)

    def run():
        child.reset_mock()
        destroy.reset_mock()
        with pytest.raises(SystemExit) as stopped:
            sp.volume_proof("target", {"baseline": "sdl"}, "", str(result))
        assert stopped.value.code == 130
        assert not _e2e._HANDLER_RUNNING
        child.assert_called_once()
        destroy.assert_called_once()
        assert destroy.call_args.args == (dseq,)
        assert destroy.call_args.kwargs["owner"] == OWNER
        assert destroy.call_args.kwargs["groups"]
        assert json.loads(result.read_text())["verdict"] == "FAILED"

    return run, child


def test_interrupt_during_receipt_read_closes_created_deployment(interrupted_proof, monkeypatch):
    from just_akash import paid_create

    run, _ = interrupted_proof
    decode = paid_create.decode_receipt

    def interrupt_once(payload):
        monkeypatch.setattr(paid_create, "decode_receipt", decode)
        _e2e._signal_handler(signal.SIGTERM, None)

    monkeypatch.setattr(paid_create, "decode_receipt", interrupt_once)
    run()


@pytest.mark.parametrize(
    "step", ["guard_repeated_signals", "receipt_identity", "verified_cleanup"]
)
def test_second_signal_during_recovery_closes_deployment(interrupted_proof, monkeypatch, step):
    run, child = interrupted_proof
    create = child.side_effect
    recover = getattr(sp, step)
    completed = False

    def interrupt_after_create(*args, **kwargs):
        create(*args, **kwargs)
        _e2e._signal_handler(signal.SIGINT, None)

    def interrupt_during_recovery(*args, **kwargs):
        # At guard_repeated_signals the first handler has already unwound,
        # but the recovery context manager has not even been constructed.
        nonlocal completed
        # A retry in the caller's finally must not count as finishing recovery.
        monkeypatch.setattr(sp, step, recover)
        _e2e._signal_handler(signal.SIGTERM, None)
        result = recover(*args, **kwargs)
        completed = True
        return result

    child.side_effect = interrupt_after_create
    monkeypatch.setattr(sp, step, interrupt_during_recovery)
    run()
    assert completed


def test_pending_alarm_during_interrupt_recovery_closes_deployment(interrupted_proof, monkeypatch):
    run, child = interrupted_proof
    create = child.side_effect
    identity = sp.receipt_identity
    recovered = False

    def interrupt_after_create(*args, **kwargs):
        create(*args, **kwargs)
        assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
        _e2e._signal_handler(signal.SIGINT, None)

    def read_receipt(*args, **kwargs):
        nonlocal recovered
        # Deliver the proof deadline at the read only if it is still armed.
        if signal.getitimer(signal.ITIMER_REAL)[0] > 0:
            handler = signal.getsignal(signal.SIGALRM)
            assert callable(handler)
            handler(signal.SIGALRM, None)
        receipt = identity(*args, **kwargs)
        recovered = True
        return receipt

    child.side_effect = interrupt_after_create
    monkeypatch.setattr(sp, "receipt_identity", read_receipt)
    run()
    assert recovered


def test_interrupt_at_each_step_before_registration_closes_created_deployment(interrupted_proof):
    # Record the executed steps without pinning line numbers. Replay each interruption
    # separately, including the last line before cleanup can see the DSEQ.
    run, child = interrupted_proof

    def trace_steps(steps, target=None):
        def trace(frame, event, arg):
            if frame.f_code is not sp._deploy.__code__:
                return None
            if event == "line" and child.called and not frame.f_locals["dseq_ref"]["dseq"]:
                steps.append(frame.f_lineno)
                if len(steps) == target:
                    _e2e._signal_handler(signal.SIGINT, None)
            return trace

        return trace

    previous = sys.gettrace()
    try:
        steps = []
        sys.settrace(trace_steps(steps))
        ref = {"dseq": None}
        assert sp._deploy("sdl", "target", ref)[1] == "ok"
        assert sp.verified_cleanup(ref)
        assert steps
        for target in range(1, len(steps) + 1):
            replay = []
            sys.settrace(trace_steps(replay, target))
            run()
            assert replay == steps[:target]
    finally:
        sys.settrace(previous)


def _refused(operation_id: str, error: str) -> str:
    """deploy's own refusal line for this create (Sentinel cbht79): only an AkashAPIError
    that is not an upstream timeout prints it, bound to the receipt's operation ID."""
    from just_akash.deployment_receipt import create_refused_line

    return create_refused_line(operation_id, int(error.split("(")[1][:3]))


def _done(operation_id: str) -> str:
    from just_akash.deployment_receipt import outcome_complete_line

    return outcome_complete_line(operation_id, 1)


def _census(monkeypatch, mode: str, closes: list[bool] | None = None) -> Mock:
    """The chain as settle_receipt sees it. Returns the destroy fake.

    In the "match+..." / "...+match" modes the match is the row at `fresh`; the other
    row is a recent candidate whose groups read [] ("unknown") or whose ID is malformed.
    `closes` gives the destroy results in order (a failed close, then a retry).
    """
    from just_akash import paid_create

    fresh = int(time.time() * 1000) + 60_000
    match = {"id": {"owner": OWNER, "dseq": str(fresh)}}
    unknown = {"id": {"dseq": str(fresh + 1)}}
    malformed = {"id": {"dseq": "not-a-dseq"}}
    rows = {
        "unavailable": None,
        "empty": [],
        "one": [match],
        "two": [{"id": {"dseq": str(fresh)}}, {"id": {"dseq": str(fresh + 1)}}],
        "match+unknown": [match, unknown],
        "unknown+match": [unknown, match],
        "match+malformed": [match, malformed],
        "malformed+match": [malformed, match],
    }["one" if mode in ("cleaned", "failed-cleanup", "uncorroborated") else mode]
    monkeypatch.setattr(paid_create.chain, "list_active_deployments", Mock(return_value=rows))

    def corroborate(_owner, dseq, population):
        if mode == "uncorroborated":
            return []
        if mode in ("match+unknown", "unknown+match") and dseq != str(fresh):
            return []
        return population

    monkeypatch.setattr(
        paid_create.chain,
        "corroborated_deployment_group_population",
        Mock(side_effect=corroborate),
    )
    destroy = Mock(side_effect=closes) if closes else Mock(return_value=mode != "failed-cleanup")
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)
    return destroy


def _real_deploy(tmp_path, monkeypatch, *, state: str, stdout, census: str = "empty", closes=None):
    """Run smoke's _deploy with a fake child that leaves a real receipt in `state`."""
    from just_akash.deployment_receipt import (
        mark_create_unresolved,
        mark_submitting,
        prepare_receipt,
    )

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    destroy = _census(monkeypatch, census, closes)

    def child(command, env=None, timeout=None):
        value = dict(zip(command, command[1:], strict=False))
        path, op = value["--receipt-path"], value["--receipt-operation-id"]
        prepared = prepare_receipt(path, operation_id=op, owner=OWNER, sdl_content=STAMPED_SDL)
        if state != "prepared":
            submitting = mark_submitting(*prepared)
            if state == "create_unresolved":
                mark_create_unresolved(*submitting, reason="already_exists")
        return subprocess.CompletedProcess(command, 1, stdout(op), "")

    monkeypatch.setattr(sp, "_run", child)
    monkeypatch.setattr(sp, "_record_no_bid_evidence", lambda *a, **k: None)
    monkeypatch.setattr(sp, "_chain_bids_exist", Mock(side_effect=AssertionError("no chain read")))
    dseq_ref: dict = {}
    dseq, note = sp._deploy("sdl", "akash1prov", dseq_ref)
    return dseq, note, destroy, dseq_ref


def test_a_conflict_is_unknown_even_beside_a_credit_or_auth_line(tmp_path, monkeypatch, capsys):
    """Finding 1: the conflict marker prints before the receipt write can fail, so a
    submitting receipt with the marker, a completion line and a 402/401 diagnostic is
    still unknown. The census is never read."""
    from just_akash.deployment_receipt import CREATE_CONFLICT_MARKER

    for index, extra in enumerate((CREDIT, AUTH)):
        sub = tmp_path / str(index)
        sub.mkdir()
        _, note, destroy, ref = _real_deploy(
            sub,
            monkeypatch,
            state="submitting",
            stdout=lambda op, x=extra: f"{CREATE_CONFLICT_MARKER}\n{x}\n{_done(op)}",
            census="one",
        )
        assert note == sp.RECEIPT_UNKNOWN, extra
        destroy.assert_not_called()
        assert ref["receipt_path"].exists()
    assert "reads submitting and is not settled" in capsys.readouterr().out


def test_create_unresolved_is_unknown_beside_a_credit_line(tmp_path, monkeypatch):
    _, note, destroy, ref = _real_deploy(
        tmp_path,
        monkeypatch,
        state="create_unresolved",
        stdout=lambda op: f"{CREDIT}\n{_done(op)}",
        census="empty",
    )
    assert note == sp.RECEIPT_UNKNOWN
    destroy.assert_not_called()


def test_a_timed_out_create_then_a_401_from_the_orphan_lookup_is_unknown(tmp_path, monkeypatch):
    """Finding 1: no completion line, only a 401 printed later by the orphan lookup.
    That 401 is not evidence about this create."""
    _, note, destroy, _ = _real_deploy(
        tmp_path, monkeypatch, state="submitting", stdout=lambda op: AUTH, census="empty"
    )
    assert note == sp.RECEIPT_UNKNOWN
    destroy.assert_not_called()


@pytest.mark.parametrize("census", ["unavailable", "two", "failed-cleanup", "uncorroborated"])
def test_completion_with_an_unsettled_census_is_unknown(tmp_path, monkeypatch, census):
    """Finding 2: the completion line also follows a handled failure. An unreadable
    census, two matches, a failed close or an uncorroborated candidate leave the receipt
    pending, so the no-bid line must not become a skip."""
    _, note, _, ref = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: f"{NO_BID_LINE}\n{_done(op)}",
        census=census,
    )
    assert note == sp.RECEIPT_UNKNOWN
    assert ref["receipt_path"].exists(), "an unsettled receipt is kept"


def test_a_failed_close_keeps_the_dseq_for_the_providers_cleanup(tmp_path, monkeypatch):
    _, note, destroy, ref = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: f"{NO_BID_LINE}\n{_done(op)}",
        census="failed-cleanup",
    )
    assert note == sp.RECEIPT_UNKNOWN
    destroy.assert_called_once()
    assert ref["dseq"], "the unclosed match stays on the carrier for the finally"


@pytest.mark.parametrize(("census", "closes"), [("empty", 0), ("cleaned", 1)])
def test_a_settled_census_keeps_the_output_classification(tmp_path, monkeypatch, census, closes):
    """Finding 2 controls: nothing active since the run started, or the one match closed
    and verified closed. Then the no-bid note stands."""
    _, note, destroy, ref = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: f"{NO_BID_LINE}\n{_done(op)}",
        census=census,
    )
    assert note == "no-bid"
    assert destroy.call_count == closes
    if closes:
        assert not ref["receipt_path"].exists(), "a verified close deletes the receipt"


@pytest.mark.parametrize(
    ("census", "closes"),
    [
        (census, closes)
        for census in ("match+unknown", "unknown+match", "match+malformed", "malformed+match")
        for closes in ([True], [False, True])
    ],
)
def test_one_match_beside_an_unknown_candidate_keeps_the_receipt(
    tmp_path, monkeypatch, census, closes
):
    """Second review, finding 1: one candidate matches and another cannot be placed. The
    match is closed, but the receipt is pending and must survive that close, and also a
    failed first close followed by the provider's final cleanup retrying it."""
    _, note, destroy, ref = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: f"{NO_BID_LINE}\n{_done(op)}",
        census=census,
        closes=closes,
    )
    assert note == sp.RECEIPT_UNKNOWN
    assert ref["receipt_path"].exists(), "held before the first close"
    if ref.get("dseq"):
        # What smoke_provider's finally does with a carrier that still names a DSEQ.
        assert sp.verified_cleanup(ref) is True
    assert destroy.call_count == len(closes)
    assert not ref.get("dseq")
    assert ref["receipt_path"].exists(), "a verified retry must not delete a pending receipt"


# Second review, finding 4: once the create was submitted, a credit or credential skip
# needs a refusal of THAT create.
UPSTREAM = "Create deployment FAILED — UPSTREAM TIMEOUT, not this change: API Error (524)"
LOOKUP_401 = f"Could not check for an orphaned deployment: {AUTH}"


def test_a_handled_timeout_then_a_lookup_401_is_deploy_failed(tmp_path, monkeypatch):
    """deploy handled the upstream timeout and printed its completion line; the census is
    readable and empty, so the receipt settles. The 401 came from the orphan lookup, not
    the create, so it is not NO-AUTH."""
    _, note, destroy, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"{UPSTREAM}\n{LOOKUP_401}\n"
            f"Error: Failed to create deployment: API Error (524)\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed"
    destroy.assert_not_called()


@pytest.mark.parametrize(("refused", "expected"), [(CREDIT, "no-credit"), (AUTH, "no-auth")])
def test_a_refusal_of_this_create_with_a_settled_census_keeps_its_skip(
    tmp_path, monkeypatch, refused, expected
):
    """Controls: the create itself was refused, the deploy finished, and the census shows
    nothing of ours active."""
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"Create deployment FAILED: {refused}\n"
            f"{_refused(op, refused)}\n"
            f"Error: Failed to create deployment: {refused}\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == expected


def test_a_receipt_never_marked_submitting_keeps_the_credit_skip(tmp_path, monkeypatch):
    _, note, destroy, _ = _real_deploy(
        tmp_path, monkeypatch, state="prepared", stdout=lambda op: CREDIT, census="unavailable"
    )
    assert note == "no-credit"
    destroy.assert_not_called()


# Finding 3: a later credit skip must not mask an earlier failure.


def _prepare_main(tmp_path, monkeypatch, args: list[str]) -> None:
    keys = tmp_path / "keys"
    keys.mkdir()
    monkeypatch.setattr(sys, "argv", ["smoke", "--no-sweep", *args])
    monkeypatch.setenv("AKASH_API_KEY", "not-a-real-key")
    monkeypatch.delenv("SMOKE_TELEMETRY_FILE", raising=False)
    monkeypatch.delenv("SMOKE_BENCHMARK_FILE", raising=False)
    monkeypatch.setattr(sp, "_generate_keypair", lambda: str(keys / "id_ed25519"))
    monkeypatch.setattr(sp, "_quarantined_providers", lambda: set())
    monkeypatch.setattr(sp, "sweep_orphan_probes", Mock(side_effect=AssertionError("no sweep")))


def _run_main(tmp_path, monkeypatch, rows_by_provider: dict) -> int:
    providers = list(rows_by_provider)
    _prepare_main(tmp_path, monkeypatch, [a for p in providers for a in ("--provider", p)])

    def row(deploy: str) -> dict:
        out = dict.fromkeys(sp.FEATURES, "-")
        out["deploy"] = deploy
        return out

    tested: list[str] = []

    def smoke_provider(provider, *_a, **_k):
        tested.append(provider)
        return row(rows_by_provider[provider])

    monkeypatch.setattr(sp, "smoke_provider", smoke_provider)
    rc = sp.main()
    assert tested == providers[: len(tested)]
    return rc


def test_an_earlier_unknown_failure_is_not_masked_by_a_later_credit_skip(tmp_path, monkeypatch):
    assert _run_main(tmp_path, monkeypatch, {"akash1a": "FAIL", "akash1b": "NO-CREDIT"}) == 1


def test_credit_exhaustion_alone_still_exits_clean(tmp_path, monkeypatch):
    assert _run_main(tmp_path, monkeypatch, {"akash1b": "NO-CREDIT", "akash1c": "PASS"}) == 0


def _run_main_in_order(tmp_path, monkeypatch, args: list[str], outcomes: list[str]):
    """main() with each smoke_provider call scored by the next outcome in `outcomes`."""
    _prepare_main(tmp_path, monkeypatch, args)
    tested: list[str] = []

    def smoke_provider(provider, *_a, **_k):
        tested.append(provider)
        out = dict.fromkeys(sp.FEATURES, "-")
        out["deploy"] = outcomes[len(tested) - 1]
        return out

    monkeypatch.setattr(sp, "smoke_provider", smoke_provider)
    return sp.main(), tested


def test_a_repeated_provider_runs_once_so_its_failure_stands(tmp_path, monkeypatch):
    """Second review, finding 3: a second run of A scoring NO-CREDIT replaced A's
    receipt-unknown FAIL in the rows and exited 0."""
    args = ["--provider", "akash1a", "--provider", "akash1a"]
    rc, tested = _run_main_in_order(tmp_path, monkeypatch, args, ["FAIL", "NO-CREDIT"])
    assert tested == ["akash1a"]
    assert rc == 1


def test_a_backup_that_repeats_a_preferred_provider_runs_once(tmp_path, monkeypatch):
    # The env tiers are owned-filtered (GA D-20261223-126); these stand-in names play
    # owned providers here, so the repeat survives the filter and the dedupe is tested.
    from just_akash import _e2e

    monkeypatch.setattr(_e2e, "is_owned_provider", lambda p: p in {"akash1a", "akash1b"})
    monkeypatch.setenv("AKASH_PROVIDERS", "akash1a,akash1b")
    monkeypatch.setenv("AKASH_PROVIDERS_BACKUP", "akash1a")
    rc, tested = _run_main_in_order(
        tmp_path, monkeypatch, ["--all"], ["FAIL", "PASS", "NO-CREDIT"]
    )
    assert tested == ["akash1a", "akash1b"]
    assert rc == 1


@pytest.mark.parametrize(("closed", "rc"), [(False, 1), (True, 0)])
def test_an_unverified_final_close_fails_the_provider_and_keeps_the_receipt(
    tmp_path, monkeypatch, capsys, closed, rc
):
    """Second review, finding 2: a response receipt (a DSEQ on the carrier), then no bids.
    The final cleanup's close is not verified: that is a gating FAIL, recorded in the
    telemetry, and the receipt stays. Control: a verified close keeps the NO-BID skip."""
    from just_akash import paid_create

    receipt = tmp_path / "receipt" / "create.json"
    receipt.parent.mkdir()
    receipt.write_text("{}")

    def fake_deploy(_sdl, _provider, dseq_ref):
        dseq_ref.update(
            dseq="1784300000000", owner=OWNER, groups=[{"name": "g"}], receipt_path=receipt
        )
        return None, "no-bid"

    destroy = Mock(return_value=closed)
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)
    monkeypatch.setattr(sp, "_deploy", fake_deploy)
    monkeypatch.setattr(sp, "_provider_room", lambda _p: (True, "ok"))
    monkeypatch.setattr(sp, "install_signal_cleanup", lambda _ref: None)
    seen: list[dict] = []

    def provider_records(_provider, _dseq, results, *_a, **_k):
        seen.append(dict(results))
        return []

    monkeypatch.setattr(sp, "_provider_records", provider_records)
    _prepare_main(tmp_path, monkeypatch, ["--provider", "akash1a"])
    assert sp.main() == rc
    destroy.assert_called_once()
    assert seen[0]["deploy"] == ("NO-BID" if closed else "FAIL")
    assert receipt.exists() is not closed
    assert ("not verified" in capsys.readouterr().out) is not closed


# Third review (12e9e606): a create that returned a DSEQ was not refused. A failed lease and
# a cleanup 401/402 after it must reach deploy-failed, through the real _deploy and main().
LEASE_FAIL = (
    "Lease creation FAILED: API Error (500): upstream said (401) Unauthorized\n"
    "Cleanup of deployment 1784300000001 also failed: {cleanup}\n"
    "Error: Failed to create lease: API Error (500): upstream said (401) Unauthorized"
)


@pytest.mark.parametrize("cleanup", [AUTH, CREDIT])
def test_a_failed_lease_after_a_response_dseq_fails_and_the_run_goes_on(
    tmp_path, monkeypatch, cleanup
):
    from just_akash import paid_create
    from just_akash.deployment_receipt import (
        mark_create_response_received,
        mark_submitting,
        prepare_receipt,
    )

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    destroy = Mock(return_value=True)  # the final close verifies
    monkeypatch.setattr(paid_create, "robust_destroy", destroy)
    providers: list[str] = []
    receipts: list[Path] = []

    def child(command, env=None, timeout=None):
        value = dict(zip(command, command[1:], strict=False))
        path, op = value["--receipt-path"], value["--receipt-operation-id"]
        providers.append(value["--provider"])
        receipts.append(Path(path))
        prepared = prepare_receipt(path, operation_id=op, owner=OWNER, sdl_content=STAMPED_SDL)
        dseq = "1784300000001"
        mark_create_response_received(
            *mark_submitting(*prepared), dseq=dseq, deployment_response={"dseq": dseq}
        )
        out = f"DSEQ: {dseq}\n{LEASE_FAIL.format(cleanup=cleanup)}\n{_done(op)}"
        return subprocess.CompletedProcess(command, 1, out, "")

    monkeypatch.setattr(sp, "_run", child)
    monkeypatch.setattr(sp, "_record_no_bid_evidence", lambda *a, **k: None)
    monkeypatch.setattr(sp, "_chain_bids_exist", Mock(side_effect=AssertionError("no chain read")))
    monkeypatch.setattr(sp, "_provider_room", lambda _p: (True, "ok"))
    monkeypatch.setattr(sp, "install_signal_cleanup", lambda _ref: None)
    seen: list[dict] = []

    def provider_records(_provider, _dseq, results, *_a, **_k):
        seen.append(dict(results))
        return []

    monkeypatch.setattr(sp, "_provider_records", provider_records)
    _prepare_main(tmp_path, monkeypatch, ["--provider", "akash1a", "--provider", "akash1b"])
    assert sp.main() == 1
    assert providers == ["akash1a", "akash1b"], "a cleanup 402 must not stop the run"
    assert [row["deploy"] for row in seen] == ["FAIL", "FAIL"]
    assert destroy.call_count == 2, "the final close still runs"
    assert not any(path.exists() for path in receipts), "a verified close deletes the receipt"


def test_a_401_quoted_inside_a_500_create_error_is_not_no_auth(tmp_path, monkeypatch):
    """The create's own status is 500; the 401 is only text in its message."""
    quoted = "API Error (500): upstream said (401) Unauthorized"
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"Create deployment FAILED: {quoted}\n"
            f"Error: Failed to create deployment: {quoted}\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed"


def test_a_create_error_prefix_quoted_inside_a_500_is_not_no_auth(tmp_path, monkeypatch):
    """Sentinel al0mso: the quoted text can carry a whole create-error PREFIX. Only the
    status at the start of the outer diagnostic line is the create's own."""
    inner = 'upstream said "Failed to create deployment: API Error (401): Unauthorized"'
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"[2026-12-21T16:00:00Z] Create deployment FAILED: API Error (500): {inner}\n"
            f"Error: Failed to create deployment: API Error (500): {inner}\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed"


def test_a_create_error_prefix_quoted_inside_a_500_is_not_no_credit(tmp_path, monkeypatch):
    inner = 'upstream said "Create deployment FAILED: API Error (402): PaymentRequired"'
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"[2026-12-21T16:00:00Z] Create deployment FAILED: API Error (500): {inner}\n"
            f"Error: Failed to create deployment: API Error (500): {inner}\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed"


OTHER_5XX = "API Error (503): x"


@pytest.mark.parametrize(("status", "inner"), [("401", AUTH), ("402", CREDIT)])
def test_a_create_error_on_its_own_line_inside_a_500_is_not_a_skip(
    tmp_path, monkeypatch, status, inner
):
    """Sentinel kbimvw: the smoke deploy's AkashConsoleAPI passes the upstream message
    verbatim, so it can carry a newline and put a whole create-error prefix at a line
    start. Two different create statuses mean the outcome is unknown: deploy-failed."""
    upstream = f"upstream said:\nFailed to create deployment: {inner}"
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"[2026-12-21T16:00:00Z] Create deployment FAILED: API Error (500): {upstream}\n"
            f"Error: Failed to create deployment: API Error (500): {upstream}\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed", status


def test_create_statuses_that_disagree_never_make_a_skip(tmp_path, monkeypatch):
    """Whatever their order, a 401 and a 402 together (or either beside any other status)
    are not one refusal of this create."""
    for index, lines in enumerate(
        (
            ("Create deployment FAILED: " + AUTH, "Error: Failed to create deployment: " + CREDIT),
            ("Create deployment FAILED: " + CREDIT, "Create deployment FAILED: " + OTHER_5XX),
        )
    ):
        sub = tmp_path / str(index)
        sub.mkdir()
        _, note, _, _ = _real_deploy(
            sub,
            monkeypatch,
            state="submitting",
            stdout=lambda op, lines=lines: "\n".join(lines) + f"\n{_done(op)}",
            census="empty",
        )
        assert note == "deploy-failed", lines


# Sentinel cbht79: the skip is never read from error text after the create was sent.
# These four shapes all carried a lone 401/402 in text deploy did not write.
ECHO_401 = "\nFailed to create deployment: API Error (401): Invalid API key"
ECHO_402 = "\nFailed to create deployment: API Error (402): Insufficient balance"


@pytest.mark.parametrize("echo", [ECHO_401, ECHO_402])
def test_a_create_that_failed_without_an_api_error_is_never_a_skip(tmp_path, monkeypatch, echo):
    """A: a URLError create raises a plain RuntimeError (no status), and the orphan
    report logs upstream bodies verbatim; one carries a create-error line."""
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            "Create deployment FAILED: Connection error\n"
            f"  suspected orphan lookup: upstream said 500: {echo}\n"
            f"Error: Failed to create deployment: Connection error\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed"


@pytest.mark.parametrize("echo", [ECHO_401, ECHO_402])
def test_a_malformed_dseq_echo_is_never_a_skip(tmp_path, monkeypatch, echo):
    """B: a 200 with a malformed dseq: deploy's AMBIGUOUS error interpolates it."""
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"Error: create response AMBIGUOUS: dseq={echo!r} is not a deployment ID{echo}\n"
            f"{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed"


@pytest.mark.parametrize("refused", [AUTH, CREDIT])
def test_a_refusal_after_a_deployment_reached_the_chain_is_never_a_skip(
    tmp_path, monkeypatch, refused
):
    """C: SETTLE_CLEANED means one of ours was on chain and was closed: the create was
    not refused, whatever a 401/402 line or even a refusal line says."""
    _, note, _, ref = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"Create deployment FAILED: {refused}\n{_refused(op, refused)}\n"
            f"Error: Failed to create deployment: {refused}\n{_done(op)}"
        ),
        census="cleaned",
    )
    from just_akash.paid_create import SETTLE_CLEANED

    assert ref.get(sp.RECEIPT_OUTCOME_KEY) == SETTLE_CLEANED
    assert note == "deploy-failed"


@pytest.mark.parametrize("refused", [AUTH, CREDIT])
def test_create_error_text_alone_no_longer_makes_a_skip(tmp_path, monkeypatch, refused):
    """The removed parse path: the create's error lines, however consistent, without
    deploy's own refusal line for this operation are deploy-failed."""
    _, note, _, _ = _real_deploy(
        tmp_path,
        monkeypatch,
        state="submitting",
        stdout=lambda op: (
            f"Create deployment FAILED: {refused}\n"
            f"Error: Failed to create deployment: {refused}\n{_done(op)}"
        ),
        census="empty",
    )
    assert note == "deploy-failed"


def test_a_refusal_line_for_another_operation_or_inside_text_is_not_ours(tmp_path, monkeypatch):
    from just_akash.deployment_receipt import create_refused_line

    for index, shape in enumerate(
        (
            lambda op: create_refused_line("op-someone-else", 401),
            lambda op: "upstream said: " + create_refused_line(op, 401),
            lambda op: create_refused_line(op, 401) + "\n" + create_refused_line(op, 402),
        )
    ):
        sub = tmp_path / str(index)
        sub.mkdir()
        _, note, _, _ = _real_deploy(
            sub,
            monkeypatch,
            state="submitting",
            stdout=lambda op, shape=shape: f"{shape(op)}\n{_done(op)}",
            census="empty",
        )
        assert note == "deploy-failed", index
