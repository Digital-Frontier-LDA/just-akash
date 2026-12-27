"""`just-akash diagnose`: the end page for a stored capture (docs/capture-v1.md).

Reads a capture folder offline — no request — validates it first, and writes the verdict,
failed step, cause, reason code, cost (when present) and links. Each planted fault is named
by its reason code, tried in the contract's fixed order; a signal that must not be there is
read only from an ok or empty file, so a missing or cut file proves nothing, and the UNKNOWN
page names the missing signal. Every page names its evidence files.

Jobs require matching private or internal repository visibility in the environment and event.
The fixtures are synthetic.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

from just_akash import capture_diagnose as cd
from just_akash.capture_diagnose import ReasonCode, diagnose, page_json, page_markdown
from just_akash.capture_schema import SIGNAL_FILES, validate
from just_akash.session_guard import REFUSAL

FIXTURES = Path(__file__).parent / "fixtures" / "capture"
EXPECTED: dict[str, str | None] = json.loads((FIXTURES / "expected.json").read_text())
FAULTS = sorted(name for name, code in EXPECTED.items() if code is not None)


@pytest.fixture(autouse=True)
def _at_a_keyboard(monkeypatch):
    # The suite runs on a test machine, not in a job: the visibility guard sees a
    # keyboard. The refusal tests set the job variables themselves.
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("JUST_AKASH_REPO_VISIBILITY", raising=False)
    monkeypatch.delenv("GITHUB_EVENT_PATH", raising=False)


def _copy(name: str, tmp_path: Path) -> Path:
    return Path(shutil.copytree(FIXTURES / name, tmp_path / name))


def _set_state(capture: Path, name: str, **entry: str) -> None:
    manifest = capture / "capture.json"
    data = json.loads(manifest.read_text())
    data["files"][name] = entry
    manifest.write_text(json.dumps(data))


def _run_cli(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["just-akash", *args])
    from just_akash.cli import main

    try:
        main()
    except SystemExit as e:
        return int(e.code or 0)
    return 0


# ── the eight planted faults and the healthy one ────────────────────────────


@pytest.mark.parametrize("name", FAULTS)
def test_every_planted_fault_gives_its_reason_code(name: str) -> None:
    page = diagnose(FIXTURES / name)
    assert page.get("refused") is not True
    assert page["valid"] is True
    assert page["reason_code"] == EXPECTED[name]
    assert page["verdict"] == "failed"
    assert page["failed_step"]
    assert page["cause"]
    assert page["evidence"]


def test_the_healthy_capture_gives_ok() -> None:
    page = diagnose(FIXTURES / "healthy")
    assert page["valid"] is True
    assert page["verdict"] == "ok"
    assert page["reason_code"] == "OK"
    assert page["failed_step"] is None
    assert page["evidence"]


# ── the reader findings ─────────────────────────────────────────────────────


_MATCHER_FOR_CODE = {
    ReasonCode.NO_BIDS_RECEIVED: cd._match_no_bids,
    ReasonCode.NO_ROOM: cd._match_no_room,
    ReasonCode.IMAGE_PULL_FAILED: cd._match_image_pull,
    ReasonCode.MEMORY_FULL: cd._match_memory_full,
    ReasonCode.START_SCRIPT_FAILED: cd._match_start_script,
    ReasonCode.WEIGHTS_INVALID: cd._match_weights,
    ReasonCode.ENGINE_START_FAILED: cd._match_engine_start,
    ReasonCode.PHASE_OVER_BUDGET: cd._match_over_budget,
}


def test_the_matchers_run_in_the_contract_order() -> None:
    # The contract's order, pinned here as literals and not read from the module
    # under test: a swap of two codes or two matchers turns red.
    contract = (
        "NO_BIDS_RECEIVED",
        "NO_ROOM",
        "IMAGE_PULL_FAILED",
        "MEMORY_FULL",
        "START_SCRIPT_FAILED",
        "WEIGHTS_INVALID",
        "ENGINE_START_FAILED",
        "PHASE_OVER_BUDGET",
    )
    assert ReasonCode.codes() == contract
    assert list(cd._MATCHERS) == [_MATCHER_FOR_CODE[code] for code in contract]
    assert tuple(SIGNAL_FILES) == contract


def test_the_earlier_code_wins_when_two_signals_are_present(tmp_path: Path) -> None:
    # A folder that carries two competing signals: the image-pull fault plus an
    # unresolved FailedScheduling event. diagnose() must give the earlier code
    # in the contract's order, NO_ROOM over IMAGE_PULL_FAILED: a swap of the two
    # matchers in the traversal turns red.
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    events.write_text(
        events.read_text()
        + '{"at":"2026-01-01T00:05:00Z","type":"Warning","reason":"FailedScheduling",'
        + '"note":"0/2 nodes are available: 2 Insufficient memory","object":"Pod",'
        + '"service":"app"}\n'
    )
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["reason_code"] == "NO_ROOM"


def test_the_image_pull_signal_catches_the_kubernetes_wordings() -> None:
    # The event note comes from Kubernetes; the signal must match its wordings,
    # including "Back-off pulling image", which a narrower regex misses.
    for note in (
        "Failed to pull image example:missing: not found",
        "Back-off pulling image example:missing",
        "Error: ImagePullBackOff",
    ):
        assert cd._IMAGE_PULL.search(note), note


def test_a_pull_recovery_line_with_a_line_separator_cancels_the_fault(tmp_path: Path) -> None:
    # A .jsonl line breaks on the line feed only: a U+2028 inside a string is
    # content, so the later Pulled is one line and cancels the earlier pull
    # fault.
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    events.write_text(
        events.read_text(encoding="utf-8")
        + '{"at":"2026-01-01T00:04:00Z","type":"Normal","reason":"Pulled",'
        + '"note":"Image is present\u2028ready","object":"Pod","service":"app"}\n',
        encoding="utf-8",
    )
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["valid"] is True
    assert page["reason_code"] == "UNKNOWN"


def test_a_raw_cr_byte_after_a_comma_keeps_the_pulled_record_whole(tmp_path: Path) -> None:
    # A CR byte outside a JSON string is whitespace, not a line break: both
    # stages decode bytes without newline translation, so the later Pulled
    # record stays whole and cancels the earlier pull fault.
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    events.write_bytes(
        events.read_bytes()
        + b'{"at":"2026-01-01T00:04:00Z","type":"Normal","reason":"Pulled",\r'
        + b'"note":"Image is present","object":"Pod","service":"app"}\n'
    )
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["valid"] is True
    assert page["reason_code"] == "UNKNOWN"


def test_a_raw_cr_byte_keeps_the_boot_start_record_whole(tmp_path: Path) -> None:
    # The workload prints each phase line to the container log: a raw CR byte
    # after a comma is whitespace, so the boot start record in logs.txt stays
    # whole and proves the script reached a phase.
    capture = _copy("wrong_start_script", tmp_path)
    (capture / "logs.txt").write_bytes(
        b'{"at":"2026-01-01T00:02:00Z","kind":"start",\r'
        b'"phase":"boot","budget_s":60,"elapsed_s":0}\n'
    )
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["valid"] is True
    assert page["reason_code"] == "UNKNOWN"


# ── log records as phase evidence ───────────────────────────────────────────


def test_unrelated_log_json_never_counts_as_phase_evidence(tmp_path: Path) -> None:
    # A log line that looks like a record but has no legal phase kind and no
    # timing fields is plain text: beside the exit pair it does not suppress
    # the start-script fault.
    capture = _copy("wrong_start_script", tmp_path)
    logs = capture / "logs.txt"
    logs.write_text(logs.read_text() + '{"kind":"info","phase":"setup"}\n')
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["valid"] is True
    assert page["reason_code"] == "START_SCRIPT_FAILED"


def test_a_weights_end_without_timing_fields_is_not_evidence(tmp_path: Path) -> None:
    # A record that wants to be a failed weights end but lacks the required
    # timing fields is plain text: it never names the fault.
    capture = _copy("wrong_weights", tmp_path)
    (capture / "artifacts/phases.jsonl").unlink()
    _set_state(capture, "artifacts/phases.jsonl", state="failed", reason="timeout")
    (capture / "logs.txt").write_text(
        '{"at":"2026-01-01T00:05:00Z","kind":"end","phase":"weights",'
        '"result":"failed","cause":"checksum_mismatch"}\n'
    )
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["valid"] is True
    assert page["reason_code"] != "WEIGHTS_INVALID"


def test_a_valid_log_only_phase_record_still_counts(tmp_path: Path) -> None:
    # The workload prints each phase line to the container log: when the
    # artifact is failed, a complete record in the log alone still counts.
    capture = _copy("engine_not_started", tmp_path)
    (capture / "artifacts/phases.jsonl").unlink()
    _set_state(capture, "artifacts/phases.jsonl", state="failed", reason="timeout")
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["valid"] is True
    assert page["reason_code"] == "ENGINE_START_FAILED"


def test_a_log_only_failed_end_requires_a_cause(tmp_path: Path) -> None:
    capture = _copy("engine_not_started", tmp_path)
    (capture / "artifacts/phases.jsonl").unlink()
    _set_state(capture, "artifacts/phases.jsonl", state="failed", reason="timeout")
    logs = capture / "logs.txt"
    logs.write_text(logs.read_text().replace(',"cause":"process_exited"', ""))
    page = diagnose(capture)
    assert page["valid"] is True
    assert page["reason_code"] == "UNKNOWN"


_HIDDEN = "\\u0073k-" + "A1b2C3d4" * 3
_WITHHELD_PHASE = (
    '{"at":"2026-01-01T00:15:00Z","kind":"end","phase":"weights","budget_s":600,'
    '"elapsed_s":720,"result":"ok","note":"' + _HIDDEN + '"}\n'
)


def _assert_no_excerpt(page: dict) -> None:
    assert page["valid"] is True
    for text in (page["cause"], page_markdown(page), json.loads(page_json(page))["cause"]):
        assert _HIDDEN not in text
        assert ("sk-" + "A1b2C3d4" * 3) not in text


def test_a_withheld_phase_cannot_prove_the_script_never_started(tmp_path: Path) -> None:
    # Started then BackOff, a failed phase artifact and only one withheld log line.
    capture = _copy("wrong_start_script", tmp_path)
    (capture / "logs.txt").write_text(_WITHHELD_PHASE)
    page = diagnose(capture)
    _assert_no_excerpt(page)
    assert page["reason_code"] == "UNKNOWN"


def test_a_withheld_first_line_is_never_quoted_on_the_start_page(tmp_path: Path) -> None:
    capture = _copy("wrong_start_script", tmp_path)
    _set_state(capture, "artifacts/phases.jsonl", state="empty", reason="not_written")
    (capture / "logs.txt").write_text(_WITHHELD_PHASE)
    page = diagnose(capture)
    _assert_no_excerpt(page)
    assert page["reason_code"] == "START_SCRIPT_FAILED"
    assert "first log line" not in page["cause"]


def test_a_withheld_end_cannot_prove_a_phase_is_still_running(tmp_path: Path) -> None:
    capture = _copy("too_slow", tmp_path)
    (capture / "artifacts/phases.jsonl").unlink()
    _set_state(capture, "artifacts/phases.jsonl", state="failed", reason="timeout")
    logs = capture / "logs.txt"
    logs.write_text(logs.read_text() + _WITHHELD_PHASE)
    page = diagnose(capture)
    _assert_no_excerpt(page)
    assert page["reason_code"] == "UNKNOWN"


_DUPLICATED = '{"note":"' + _HIDDEN + '","note":"plain"}\n'


def test_a_repeated_field_cannot_hide_a_value_on_the_start_page(tmp_path: Path) -> None:
    # A repeated name keeps only its last value once parsed; the earlier one must
    # still withhold the whole line, so it can neither be quoted nor prove absence.
    capture = _copy("wrong_start_script", tmp_path)
    (capture / "logs.txt").write_text(_DUPLICATED)
    page = diagnose(capture)
    _assert_no_excerpt(page)
    assert page["reason_code"] == "UNKNOWN"


def test_a_repeated_field_cannot_hide_a_value_in_the_engine_log(tmp_path: Path) -> None:
    capture = _copy("engine_not_started", tmp_path)
    engine = capture / "artifacts/engine.log"
    engine.write_text(engine.read_text() + _DUPLICATED)
    page = diagnose(capture)
    _assert_no_excerpt(page)
    assert page["reason_code"] == "UNKNOWN"


def test_a_withheld_engine_line_cannot_be_quoted_or_rule_out_memory_failure(
    tmp_path: Path,
) -> None:
    capture = _copy("engine_not_started", tmp_path)
    engine = capture / "artifacts/engine.log"
    engine.write_text(engine.read_text() + '{"note":"' + _HIDDEN + '"}\n')
    page = diagnose(capture)
    _assert_no_excerpt(page)
    assert page["reason_code"] == "UNKNOWN"


def test_a_log_only_record_with_a_hidden_value_is_withheld(tmp_path: Path) -> None:
    # A JSON escape can hide a value from the raw scan: a record that passes
    # the shape but carries a hidden value in a decoded string is withheld
    # from evidence, and the value never reaches the page.
    capture = _copy("engine_not_started", tmp_path)
    (capture / "artifacts/phases.jsonl").unlink()
    _set_state(capture, "artifacts/phases.jsonl", state="failed", reason="timeout")
    logs = capture / "logs.txt"
    text = logs.read_text()
    old = '"result":"failed","cause":"process_exited"'
    assert old in text
    logs.write_text(text.replace(old, old + ',"note":"' + _HIDDEN + '"'))
    assert validate(capture) == []
    page = diagnose(capture)
    _assert_no_excerpt(page)
    assert page["reason_code"] != "ENGINE_START_FAILED"


def test_the_image_pull_cause_says_pull_image_failed() -> None:
    # The cause names the fault the way the contract does: "pull image failed",
    # matching Kubernetes' "Failed to pull image", not "image missing".
    page = diagnose(FIXTURES / "image_missing")
    assert page["reason_code"] == "IMAGE_PULL_FAILED"
    assert "pull image failed" in page["cause"]


def test_the_unknown_page_names_what_was_looked_for(tmp_path: Path) -> None:
    # With no match, the page names the missing signal: the file, its state and
    # reason, and what was looked for.
    capture = _copy("image_missing", tmp_path)
    (capture / "events.jsonl").unlink()
    _set_state(capture, "events.jsonl", state="failed", reason="timeout")
    page = diagnose(capture)
    assert page["reason_code"] == "UNKNOWN"
    assert "events.jsonl" in page["cause"]
    assert "looked for" in page["cause"]


# ── the exit pair, from an ok or cut events file ────────────────────────────


def test_the_start_script_fault_comes_from_the_event_pair() -> None:
    # The fixture's status.json carries no exit code: the complete Started and
    # BackOff pair in events.jsonl is what names the fault.
    page = diagnose(FIXTURES / "wrong_start_script")
    assert page["reason_code"] == "START_SCRIPT_FAILED"
    assert "BackOff after Started" in page["cause"]
    assert "exit_code" not in page["cause"]


def test_a_cut_events_file_still_carries_the_exit_pair(tmp_path: Path) -> None:
    # A signal that is there counts from an ok or cut file: the complete pair
    # in a cut events.jsonl still names the fault.
    capture = _copy("wrong_start_script", tmp_path)
    _set_state(capture, "events.jsonl", state="cut", reason="size_limit")
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["reason_code"] == "START_SCRIPT_FAILED"
    assert "BackOff after Started" in page["cause"]
    assert any(
        item["file"] == "events.jsonl" and item["state"] == "cut" for item in page["evidence"]
    )


def test_the_exit_pair_alone_does_not_name_the_fault(tmp_path: Path) -> None:
    # The absence is checked separately: with both phase sources failed, the
    # pair cannot prove that no phase line came, so the fault is not named.
    capture = _copy("wrong_start_script", tmp_path)
    (capture / "logs.txt").unlink()
    _set_state(capture, "events.jsonl", state="cut", reason="size_limit")
    _set_state(capture, "logs.txt", state="failed", reason="timeout")
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["reason_code"] == "UNKNOWN"
    assert "BackOff after Started" not in page["cause"]


def test_a_status_only_exit_code_still_names_the_fault(tmp_path: Path) -> None:
    # With no event pair, an exit code above 0 in status.json alone still
    # names the fault.
    capture = _copy("wrong_start_script", tmp_path)
    (capture / "events.jsonl").unlink()
    _set_state(capture, "events.jsonl", state="failed", reason="timeout")
    status = capture / "status.json"
    data = json.loads(status.read_text())
    data["services"][0]["exit_code"] = 3
    status.write_text(json.dumps(data))
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["reason_code"] == "START_SCRIPT_FAILED"
    assert "exit_code 3" in page["cause"]


def test_a_backoff_without_started_does_not_name_the_fault(tmp_path: Path) -> None:
    # The pair needs both sides: a BackOff with no earlier Started, and no
    # exit code, is not the start-script fault.
    capture = _copy("wrong_start_script", tmp_path)
    (capture / "events.jsonl").write_text(
        '{"at":"2026-01-01T00:01:00Z","type":"Normal","reason":"Scheduled",'
        '"note":"Assigned to a node","object":"Pod","service":"app"}\n'
        '{"at":"2026-01-01T00:02:00Z","type":"Warning","reason":"BackOff",'
        '"note":"Back-off restarting failed container app","object":"Pod","service":"app"}\n'
    )
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["reason_code"] == "UNKNOWN"


# ── the heartbeat age ───────────────────────────────────────────────────────


def _set_captured_at(capture: Path, at: str) -> None:
    manifest = capture / "capture.json"
    data = json.loads(manifest.read_text())
    data["captured_at"] = at
    manifest.write_text(json.dumps(data))


@pytest.mark.parametrize(
    ("captured_at", "code"),
    [
        ("2026-01-01T00:14:00Z", "PHASE_OVER_BUDGET"),
        ("2026-01-01T00:17:00Z", "PHASE_OVER_BUDGET"),
        ("2026-01-01T00:17:01Z", "UNKNOWN"),
        ("2026-01-01T00:13:59Z", "UNKNOWN"),
    ],
    ids=["0s", "180s", "181s", "heartbeat_after_capture"],
)
def test_the_heartbeat_age_is_between_zero_and_180_seconds(
    tmp_path: Path, captured_at: str, code: str
) -> None:
    # The last heartbeat of too_slow is at 00:14:00. Only an age from 0 to 180
    # seconds counts, both ends included: 181 s is too old, and a heartbeat
    # after the capture (a negative age) proves nothing.
    capture = _copy("too_slow", tmp_path)
    _set_captured_at(capture, captured_at)
    assert validate(capture) == []
    assert diagnose(capture)["reason_code"] == code


# ── missing and cut files prove nothing ─────────────────────────────────────


def test_a_missing_file_gives_unknown_naming_it(tmp_path: Path) -> None:
    capture = _copy("image_missing", tmp_path)
    (capture / "events.jsonl").unlink()
    _set_state(capture, "events.jsonl", state="failed", reason="timeout")
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["reason_code"] == "UNKNOWN"
    assert "events.jsonl" in page["cause"]
    assert "failed" in page["cause"]
    assert any(
        item["file"] == "events.jsonl" and item["state"] == "failed" for item in page["evidence"]
    )


def test_a_cut_file_never_proves_absence(tmp_path: Path) -> None:
    # The image-pull failure is visible in the cut file, but "no later Pulled" cannot
    # be proved from it, so the fault is not named; the cut is named instead.
    capture = _copy("image_missing", tmp_path)
    _set_state(capture, "events.jsonl", state="cut", reason="size_limit")
    assert validate(capture) == []
    page = diagnose(capture)
    assert page["reason_code"] == "UNKNOWN"
    assert "events.jsonl" in page["cause"]
    assert "cut" in page["cause"]


def test_unknown_with_every_file_ok_says_so(tmp_path: Path) -> None:
    capture = _copy("healthy", tmp_path)
    manifest = json.loads((capture / "capture.json").read_text())
    manifest["outcome"] = "failed"
    (capture / "capture.json").write_text(json.dumps(manifest))
    page = diagnose(capture)
    assert page["reason_code"] == "UNKNOWN"
    assert "every file that holds a signal is ok or empty" in page["cause"]


def test_a_whitespace_only_file_marked_empty_is_not_valid(tmp_path: Path) -> None:
    # Existence, byte length and meaningful content are tracked apart: a
    # whitespace-only file is not empty, and it never proves an absence.
    capture = _copy("image_missing", tmp_path)
    (capture / "logs.txt").write_text("   \n")
    page = diagnose(capture)
    assert page["valid"] is False
    assert any("is empty but the file has bytes" in problem for problem in page["problems"])


def test_a_failed_self_test_with_a_cut_file_gives_an_invalid_page(tmp_path: Path) -> None:
    # The self-test gate applies to ok and cut alike: a cut file with content
    # under a failed self-test makes the folder invalid, so diagnose never
    # gives an OK page for it.
    capture = _copy("healthy", tmp_path)
    manifest = capture / "capture.json"
    data = json.loads(manifest.read_text())
    data["redaction"] = {"self_test": "failed", "rules": "v1"}
    for name in data["files"]:
        if name != "logs.txt":
            data["files"][name] = {"state": "withheld", "reason": "redaction_hit"}
            (capture / name).unlink(missing_ok=True)
    data["files"]["logs.txt"] = {"state": "cut", "reason": "size_limit"}
    manifest.write_text(json.dumps(data))
    page = diagnose(capture)
    assert page["valid"] is False
    assert page["verdict"] == "invalid"
    assert page["reason_code"] != "OK"
    assert any("self-test" in problem for problem in page["problems"])


# ── the page's fields ───────────────────────────────────────────────────────


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_every_page_names_its_evidence_files(name: str) -> None:
    page = diagnose(FIXTURES / name)
    listed = json.loads((FIXTURES / name / "capture.json").read_text())["files"]
    assert page["evidence"], f"{name}: the page names no evidence"
    for item in page["evidence"]:
        assert item["file"] in listed
        assert item["state"] == listed[item["file"]]["state"]
        if "reason" in item:
            assert item["reason"] == listed[item["file"]].get("reason")


def test_the_links_come_from_links_json() -> None:
    page = diagnose(FIXTURES / "no_room")
    assert page["links"] == [
        {"kind": "dashboard", "title": "Example dashboard", "path": "/d/example?var=trial"},
    ]


def test_the_cost_field_is_present_only_when_create_has_a_cost(tmp_path: Path) -> None:
    capture = _copy("no_offer", tmp_path)
    assert "cost" not in diagnose(capture)
    create = capture / "create.json"
    data = json.loads(create.read_text())
    data["cost"] = {"amount": 0.5, "unit": "uakt"}
    create.write_text(json.dumps(data))
    assert diagnose(capture)["cost"] == {"amount": 0.5, "unit": "uakt"}


def test_an_invalid_folder_gives_an_invalid_page(tmp_path: Path) -> None:
    capture = _copy("healthy", tmp_path)
    (capture / "capture.json").unlink()
    page = diagnose(capture)
    assert page["valid"] is False
    assert page["verdict"] == "invalid"
    assert page["reason_code"] == "UNKNOWN"
    assert page["problems"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read directories with mode 000")
def test_an_unreadable_directory_invalidates_the_capture(tmp_path: Path) -> None:
    capture = _copy("healthy", tmp_path)
    extra = capture / "extra"
    extra.mkdir()
    (extra / "unlisted.txt").write_text("hello\n")
    extra.chmod(0)
    try:
        page = diagnose(capture)
        assert page["verdict"] == "invalid"
        assert page["problems"]
    finally:
        extra.chmod(0o700)


def test_a_directory_that_cannot_be_classified_invalidates_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _copy("healthy", tmp_path)
    extra = capture / "extra"
    extra.mkdir()
    (extra / "unlisted.txt").write_text("hello\n")
    real_scandir = os.scandir
    failed: list[bool] = []

    class _Entry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry

        def __getattr__(self, name: str) -> object:
            return getattr(self._entry, name)

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            if self._entry.name == "extra" and not failed:
                failed.append(True)
                raise OSError("the lookup failed once")
            return self._entry.is_dir(follow_symlinks=follow_symlinks)

    class _Scan:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __enter__(self) -> _Scan:
            return self

        def __exit__(self, *exc: object) -> None:
            self._inner.__exit__(*exc)  # type: ignore[attr-defined]

        def __iter__(self) -> _Scan:
            return self

        def __next__(self) -> _Entry:
            return _Entry(next(self._inner))  # type: ignore[call-overload]

    monkeypatch.setattr(os, "scandir", lambda path=".": _Scan(real_scandir(path)))
    page = diagnose(capture)
    assert failed
    assert page["verdict"] == "invalid"
    assert page["problems"]


def test_a_file_that_becomes_a_directory_during_the_walk_invalidates_the_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _copy("healthy", tmp_path)
    extra = capture / "extra"
    extra.write_text("hello\n")
    real_scandir = os.scandir
    swapped: list[bool] = []

    class _Entry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry

        def __getattr__(self, name: str) -> object:
            return getattr(self._entry, name)

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            answer = self._entry.is_dir(follow_symlinks=follow_symlinks)
            if self._entry.name == "extra" and not swapped:
                swapped.append(True)
                holding = capture / "holding"
                extra.rename(holding)
                extra.mkdir()
                holding.rename(extra / "unlisted.txt")
            return answer

    class _Scan:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __enter__(self) -> _Scan:
            return self

        def __exit__(self, *exc: object) -> None:
            self._inner.__exit__(*exc)  # type: ignore[attr-defined]

        def __iter__(self) -> _Scan:
            return self

        def __next__(self) -> _Entry:
            return _Entry(next(self._inner))  # type: ignore[call-overload]

    monkeypatch.setattr(os, "scandir", lambda path=".": _Scan(real_scandir(path)))
    page = diagnose(capture)
    assert swapped
    assert page["verdict"] == "invalid"
    assert page["problems"]


def test_a_directory_swapped_for_a_link_never_shows_names_from_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture = _copy("healthy", tmp_path / "in")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "name-from-outside.txt").write_text("x\n")
    extra = capture / "extra"
    extra.mkdir()
    real_scandir = os.scandir
    swapped: list[bool] = []
    restored: list[bool] = []

    class _Entry:
        def __init__(self, entry: os.DirEntry[str]) -> None:
            self._entry = entry

        def __getattr__(self, name: str) -> object:
            return getattr(self._entry, name)

        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            answer = self._entry.is_dir(follow_symlinks=follow_symlinks)
            if self._entry.name == "extra" and not swapped:
                swapped.append(True)
                extra.rmdir()
                extra.symlink_to(outside, target_is_directory=True)
            elif self._entry.name == "name-from-outside.txt" and not restored:
                # The walk looked through the link: put a real directory back, so that only
                # what the walk listed could carry the outside name into a problem.
                restored.append(True)
                extra.unlink()
                extra.mkdir()
            return answer

    class _Scan:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def __enter__(self) -> _Scan:
            return self

        def __exit__(self, *exc: object) -> None:
            self._inner.__exit__(*exc)  # type: ignore[attr-defined]

        def __iter__(self) -> _Scan:
            return self

        def __next__(self) -> _Entry:
            return _Entry(next(self._inner))  # type: ignore[call-overload]

    monkeypatch.setattr(os, "scandir", lambda path=".": _Scan(real_scandir(path)))
    page = diagnose(capture)
    assert swapped
    assert page["verdict"] == "invalid"
    assert "name-from-outside" not in json.dumps(page)
    assert not any("name-from-outside" in problem for problem in validate(capture))


# ── the two renderings ──────────────────────────────────────────────────────


@pytest.mark.parametrize("name", ["node-1.example.net", "sample-run"])
def test_invalid_pages_hide_the_folder_name(tmp_path: Path, name: str) -> None:
    capture = tmp_path / name
    capture.mkdir()
    page = diagnose(capture)
    assert page["verdict"] == "invalid"
    assert page_markdown(page).startswith("# Diagnosis: (capture folder)\n")
    assert json.loads(page_json(page))["capture"] == "(capture folder)"
    assert name not in page_markdown(page)
    assert name not in page_json(page)


def test_the_page_renders_as_markdown_and_json() -> None:
    page = diagnose(FIXTURES / "no_room")
    md = page_markdown(page)
    assert "# Diagnosis" in md
    assert "NO_ROOM" in md
    assert "## Evidence" in md
    assert json.loads(page_json(page)) == page


# ── the command ─────────────────────────────────────────────────────────────


def test_the_cli_writes_the_markdown_page(tmp_path: Path, monkeypatch, capsys) -> None:
    capture = _copy("no_room", tmp_path)
    assert _run_cli(monkeypatch, ["diagnose", str(capture)]) == 0
    out = capsys.readouterr().out
    assert "NO_ROOM" in out
    assert "## Evidence" in out


def test_the_cli_writes_the_json_page(tmp_path: Path, monkeypatch, capsys) -> None:
    capture = _copy("no_room", tmp_path)
    assert _run_cli(monkeypatch, ["diagnose", str(capture), "--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["reason_code"] == "NO_ROOM"


def test_the_cli_exits_1_when_the_folder_fails_validation(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    capture = _copy("healthy", tmp_path)
    (capture / "capture.json").unlink()
    assert _run_cli(monkeypatch, ["diagnose", str(capture)]) == 1
    assert capsys.readouterr().out  # the invalid page is still written


# ── repository visibility in jobs ───────────────────────────────────────────


def _job_env(monkeypatch, tmp_path: Path, payload: object, visibility="private") -> Path:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if visibility is not None:
        monkeypatch.setenv("JUST_AKASH_REPO_VISIBILITY", visibility)
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload))
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(path))
    return path


@pytest.fixture
def unopened_capture(tmp_path: Path, monkeypatch) -> Path:
    capture = _copy("healthy", tmp_path)

    def watch(original):
        def checked(*args, **kwargs):
            path = args[0] if args else kwargs.get("file", kwargs.get("path"))
            if path is not None and not isinstance(path, int):
                candidate = Path(os.fsdecode(path)).absolute()
                assert not candidate.is_relative_to(capture), f"opened {candidate}"
            return original(*args, **kwargs)

        return checked

    # Cover open(), pathlib reads, direct file descriptors and directory traversal.
    for module, name in (
        (builtins, "open"),
        (io, "open"),
        (os, "open"),
        (os, "scandir"),
        (os, "listdir"),
    ):
        monkeypatch.setattr(module, name, watch(getattr(module, name)))
    return capture


@pytest.mark.parametrize("marker", ["", " ", "false", "true"])
def test_a_job_is_when_the_marker_is_present(unopened_capture, monkeypatch, marker) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", marker)
    assert diagnose(unopened_capture) == {"refused": True, "message": REFUSAL}


@pytest.mark.parametrize("visibility", ["private", "internal"])
def test_matching_nonpublic_visibility_runs(tmp_path: Path, monkeypatch, visibility) -> None:
    repo = {"visibility": visibility, "private": True}
    _job_env(monkeypatch, tmp_path, {"repository": repo}, visibility)
    assert diagnose(FIXTURES / "healthy")["reason_code"] == "OK"


@pytest.mark.parametrize(
    ("visibility", "event_visibility"),
    [
        (None, "private"),
        ("", "private"),
        ("public", "private"),
        ("PRIVATE", "private"),
        ("Private", "private"),
        (" private", "private"),
        ("private ", "private"),
        ("privates", "private"),
        ("INTERNAL", "internal"),
        ("internal ", "internal"),
        ("internal", "private"),
        ("private", "internal"),
        ("public", "public"),
        ("PRIVATE", "PRIVATE"),
    ],
)
def test_job_visibility_must_be_exact_and_match_the_event(
    unopened_capture, tmp_path: Path, monkeypatch, visibility, event_visibility
) -> None:
    repo = {"visibility": event_visibility, "private": True}
    _job_env(monkeypatch, tmp_path, {"repository": repo}, visibility)
    assert diagnose(unopened_capture) == {"refused": True, "message": REFUSAL}


@pytest.mark.parametrize(
    ("visibility", "repo"),
    [
        ("private", {"visibility": "public", "private": True}),
        ("private", {"visibility": "private", "private": False}),
        ("internal", {"visibility": "internal", "private": False}),
        ("private", {"visibility": "private"}),
        ("private", {"private": True}),
        ("private", {"visibility": None, "private": True}),
        ("private", {"visibility": [], "private": True}),
        ("private", {"visibility": "private", "private": None}),
        ("private", {"visibility": "private", "private": 1}),
        ("private", {"visibility": "private", "private": "true"}),
        ("private", {}),
        ("private", None),
        ("private", []),
    ],
)
def test_job_requires_both_repository_fields(
    unopened_capture, tmp_path: Path, monkeypatch, visibility, repo
) -> None:
    _job_env(monkeypatch, tmp_path, {"repository": repo}, visibility)
    assert diagnose(unopened_capture) == {"refused": True, "message": REFUSAL}


@pytest.mark.parametrize("payload", [None, [], {}, {"other": 1}])
def test_job_requires_an_event_object_with_repository(
    unopened_capture, tmp_path: Path, monkeypatch, payload
) -> None:
    _job_env(monkeypatch, tmp_path, payload)
    assert diagnose(unopened_capture) == {"refused": True, "message": REFUSAL}


@pytest.mark.parametrize("event", [None, "", "absent.json"])
def test_a_missing_or_unreadable_payload_refuses(
    unopened_capture, tmp_path: Path, monkeypatch, event
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("JUST_AKASH_REPO_VISIBILITY", "private")
    if event is not None:
        monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / event))
    assert diagnose(unopened_capture) == {"refused": True, "message": REFUSAL}


@pytest.mark.parametrize(
    "contents",
    [
        b"{bad",
        b"\xff",
        b"[" * 10000,
        b'{"repository":{"visibility":"private","private":true},"other":NaN}',
        b'{"repository":{"visibility":"public","visibility":"private","private":true}}',
        b'{"repository":{"visibility":"private","private":false,"private":true}}',
    ],
    ids=["syntax", "encoding", "depth", "constant", "duplicate_visibility", "duplicate_flag"],
)
def test_job_refuses_malformed_events(
    unopened_capture, tmp_path: Path, monkeypatch, contents: bytes
) -> None:
    path = _job_env(monkeypatch, tmp_path, {})
    path.write_bytes(contents)
    assert diagnose(unopened_capture) == {"refused": True, "message": REFUSAL}


def test_the_event_path_cannot_open_the_capture(unopened_capture, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("JUST_AKASH_REPO_VISIBILITY", "private")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(unopened_capture / "capture.json"))
    assert diagnose(unopened_capture) == {"refused": True, "message": REFUSAL}


def test_the_cli_refusal_comes_before_any_read_of_the_capture(
    unopened_capture, tmp_path: Path, monkeypatch, capsys
) -> None:
    repo = {"visibility": "public", "private": True}
    _job_env(monkeypatch, tmp_path, {"repository": repo})
    assert _run_cli(monkeypatch, ["diagnose", str(unopened_capture)]) == 1
    assert REFUSAL in capsys.readouterr().err


def test_a_person_at_the_keyboard_runs(monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    page = diagnose(FIXTURES / "healthy")
    assert page.get("refused") is not True
    assert page["valid"] is True


def test_the_cli_refuses_in_a_job_of_a_public_repository(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    capture = _copy("healthy", tmp_path)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert _run_cli(monkeypatch, ["diagnose", str(capture)]) == 1
    result = capsys.readouterr()
    assert result.out == ""
    assert REFUSAL in result.err
    # The fixed message names no lease or session.
    assert "trial-example" not in result.out + result.err


def test_the_refusal_message_names_no_session() -> None:
    assert "trial-example" not in REFUSAL
    assert "events.jsonl" not in REFUSAL


@pytest.mark.parametrize(
    "line",
    [
        "Layout of memory pools",
        "cudaMemoryPool: about memory layout",
        "INFO: CUDA out of memory errors: 0",
    ],
)
def test_a_log_line_that_only_mentions_memory_is_not_memory_full(
    tmp_path: Path, line: str
) -> None:
    capture = _copy("engine_not_started", tmp_path)
    log = capture / "artifacts" / "engine.log"
    log.write_text(f"{line}\n" + log.read_text())
    assert diagnose(capture)["reason_code"] == "ENGINE_START_FAILED"


def test_the_out_of_memory_fixture_stays_memory_full() -> None:
    assert diagnose(FIXTURES / "memory_full")["reason_code"] == "MEMORY_FULL"


def _assert_wording(page: dict, source: str) -> None:
    assert page["evidence"] == [{"file": source, "state": "ok", "basis": "from the wording"}]
    assert f"| {source} | ok (from the wording) |" in page_markdown(page)


@pytest.mark.parametrize(
    "line",
    [
        r'{"message":"CUDA error:\nOut of memory"}',
        "CUDA_ERROR_OUT_OF_MEMORY",
        "torch.OutOfMemoryError",
        "CUDA out of memory.",
    ],
)
def test_engine_memory_errors_are_wording(tmp_path: Path, line: str) -> None:
    capture = _copy("memory_full", tmp_path)
    (capture / "artifacts/engine.log").write_text(line + "\n")
    page = diagnose(capture)
    assert page["reason_code"] == "MEMORY_FULL"
    _assert_wording(page, "artifacts/engine.log")


def test_memory_exit_reason_takes_priority_over_wording(tmp_path: Path) -> None:
    capture = _copy("engine_not_started", tmp_path)
    status = capture / "status.json"
    data = json.loads(status.read_text())
    data["services"][0]["exit_reason"] = "Terminated (OOMKilled)"
    status.write_text(json.dumps(data))
    page = diagnose(capture)
    assert page["reason_code"] == "MEMORY_FULL"
    assert page["evidence"] == [{"file": "status.json", "state": "ok"}]

    engine = capture / "artifacts/engine.log"
    original = engine.read_text()
    engine.write_text("CUDA out of memory.\n")
    assert diagnose(capture) == page
    engine.write_text(original)

    events = capture / "events.jsonl"
    events.write_text(
        events.read_text()
        + '{"at":"2026-01-01T00:03:00Z","reason":"Failed","note":"Container OOMKilled"}\n'
    )
    assert diagnose(capture) == page
    data["services"][0].pop("exit_reason")
    status.write_text(json.dumps(data))
    wording = diagnose(capture)
    assert wording["reason_code"] == "MEMORY_FULL"
    _assert_wording(wording, "events.jsonl")


@pytest.mark.parametrize(
    ("reason", "note"),
    [
        ("ErrImagePull", "Unavailable"),
        ("ImagePullBackOff", "Retry pending"),
        ("Failed", "ErrImagePull"),
        ("Failed", "ImagePullBackOff"),
        ("Failed", "Error: ImagePullBackOff"),
    ],
)
def test_pull_reason_takes_priority_over_wording(tmp_path: Path, reason: str, note: str) -> None:
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    failure = {"at": "2026-01-01T00:02:00Z", "reason": reason, "note": note}
    events.write_text(json.dumps(failure) + "\n")
    page = diagnose(capture)
    assert page["reason_code"] == "IMAGE_PULL_FAILED"
    assert page["evidence"] == [{"file": "events.jsonl", "state": "ok"}]

    if reason != "Failed":
        failure["note"] = "Image already present"
    wording = {**failure, "reason": "Failed", "note": "Failed to pull image"}
    events.write_text(json.dumps(wording) + "\n" + json.dumps(failure) + "\n")
    assert diagnose(capture) == page


def test_restart_note_with_pull_in_the_pod_name_is_not_a_pull_failure(tmp_path: Path) -> None:
    capture = _copy("wrong_start_script", tmp_path)
    events = capture / "events.jsonl"
    lines = events.read_text().splitlines()
    restart = json.loads(lines[-1])
    restart["note"] = "Back-off restarting failed container app in pod pull-image-cache"
    lines[-1] = json.dumps(restart)
    events.write_text("\n".join(lines) + "\n")
    assert diagnose(capture)["reason_code"] == "START_SCRIPT_FAILED"


@pytest.mark.parametrize(
    ("reason", "note"),
    [
        ("Failed", "Failed to pull and unpack image example:missing"),
        ("Failed", "failed to pull image example:missing: not found"),
        ("Failed", "Failed to pull_image example:missing: not found"),
        ("Failed", "Failed pulling_image example:missing"),
        ("Failed", "Failed to pull images: registry unavailable"),
        ("BackOff", "Back-off pulling image example:missing"),
    ],
)
def test_a_pull_failure_in_other_words_is_image_pull_failed(
    tmp_path: Path, reason: str, note: str
) -> None:
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    lines = events.read_text().splitlines()[:2]
    lines.append(
        json.dumps(
            {
                "at": "2026-01-01T00:02:00Z",
                "type": "Warning",
                "reason": reason,
                "note": note,
                "object": "Pod",
                "service": "app",
            }
        )
    )
    events.write_text("\n".join(lines) + "\n")
    page = diagnose(capture)
    assert page["reason_code"] == "IMAGE_PULL_FAILED"
    _assert_wording(page, "events.jsonl")


def _event(at: str, reason: str, note: str) -> str:
    return json.dumps(
        {
            "at": at,
            "type": "Warning",
            "reason": reason,
            "note": note,
            "object": "Pod",
            "service": "app",
        }
    )


def test_a_failure_after_a_recovered_pull_is_still_a_pull_failure(tmp_path: Path) -> None:
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    lines = events.read_text().splitlines()[:2]
    lines += [
        _event("2026-01-01T00:02:00Z", "Failed", "Error: ImagePullBackOff"),
        _event("2026-01-01T00:02:30Z", "Pulled", "Successfully pulled image example:first"),
        _event(
            "2026-01-01T00:03:00Z", "Failed", "Failed to pull image example:missing: not found"
        ),
    ]
    events.write_text("\n".join(lines) + "\n")
    page = diagnose(capture)
    assert page["reason_code"] == "IMAGE_PULL_FAILED"
    _assert_wording(page, "events.jsonl")


def test_a_structured_failure_after_a_recovered_pull_still_wins(tmp_path: Path) -> None:
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    lines = events.read_text().splitlines()[:2]
    lines += [
        _event("2026-01-01T00:02:00Z", "Failed", "Error: ImagePullBackOff"),
        _event("2026-01-01T00:02:30Z", "Pulled", "Successfully pulled image example:first"),
        _event(
            "2026-01-01T00:03:00Z", "Failed", "Failed to pull image example:missing: not found"
        ),
        _event("2026-01-01T00:03:30Z", "ErrImagePull", "Unavailable"),
    ]
    events.write_text("\n".join(lines) + "\n")
    page = diagnose(capture)
    assert page["reason_code"] == "IMAGE_PULL_FAILED"
    assert "(ErrImagePull)" in json.dumps(page)


# Every memory line the matcher before this change recognised, except the two it was
# shown to misread ("Layout of memory", a count of zero errors), is still recognised.
@pytest.mark.parametrize(
    "line",
    [
        "torch.OutOfMemoryError: CUDA out of memory.",
        "Unhandled exception. System.OutOfMemoryException: Insufficient memory.",
        "java.lang.OutOfMemoryError: Java heap space",
        "RuntimeError: out of memory",
        "fatal: Out Of Memory while allocating",
        "kernel: Out of memory: Killed process 42 (engine)",
        "OutOfMemory",
        "allocator reported outofmemory",
    ],
)
def test_nothing_the_earlier_matcher_found_is_missed(tmp_path: Path, line: str) -> None:
    capture = _copy("memory_full", tmp_path)
    (capture / "artifacts/engine.log").write_text(line + "\n")
    page = diagnose(capture)
    assert page["reason_code"] == "MEMORY_FULL"
    _assert_wording(page, "artifacts/engine.log")


def test_an_error_count_in_an_event_note_is_not_memory_full(tmp_path: Path) -> None:
    capture = _copy("engine_not_started", tmp_path)
    events = capture / "events.jsonl"
    note = _event("2026-01-01T00:19:00Z", "Normal", "out of memory error count: 0")
    events.write_text(events.read_text() + note + "\n")
    assert diagnose(capture)["reason_code"] == "ENGINE_START_FAILED"


def test_an_error_count_in_the_engine_log_is_not_memory_full(tmp_path: Path) -> None:
    capture = _copy("engine_not_started", tmp_path)
    log = capture / "artifacts" / "engine.log"
    log.write_text("out of memory error count: 0\n" + log.read_text())
    assert diagnose(capture)["reason_code"] == "ENGINE_START_FAILED"


def test_an_image_name_with_restart_in_it_is_still_a_pull_failure(tmp_path: Path) -> None:
    capture = _copy("image_missing", tmp_path)
    events = capture / "events.jsonl"
    lines = events.read_text().splitlines()[:2]
    lines.append(
        _event("2026-01-01T00:02:00Z", "Failed", "Failed to pull image restart-container:x: no")
    )
    events.write_text("\n".join(lines) + "\n")
    assert diagnose(capture)["reason_code"] == "IMAGE_PULL_FAILED"
