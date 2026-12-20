"""#376: provider smoke must not hide a failed receipt read or reconciliation.

Every deployment call is faked: _run, receipt_identity and reconcile_receipt are
patched, so nothing here can create, fund or close a deployment.
"""

from __future__ import annotations

import subprocess
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import pytest

from just_akash import _confidential
from just_akash import smoke_providers as sp

OWNER = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"
OPERATION = "provider-smoke-fedcba9876543210"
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
