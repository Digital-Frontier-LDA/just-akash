"""The capture folder, version 1 (docs/capture-v1.md): every example passes, broken ones fail.

The fixtures are synthetic. Key-shaped strings are built at run time, so none is in the repo.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from time import perf_counter
from typing import Any

import pytest

from just_akash.capture_schema import FILES, SIGNAL_FILES, findings, jsonl_lines, validate

FIXTURES = Path(__file__).parent / "fixtures" / "capture"
EXPECTED: dict[str, str | None] = json.loads((FIXTURES / "expected.json").read_text())

# The text in each faulty example that names its fault.
SIGNALS = {
    "no_offer": ("create.json", '"result": "no_bid"'),
    "image_missing": ("events.jsonl", "Failed to pull image"),
    "no_room": ("events.jsonl", "FailedScheduling"),
    "wrong_start_script": ("events.jsonl", "BackOff"),
    "wrong_weights": ("artifacts/phases.jsonl", "checksum_mismatch"),
    "engine_not_started": ("artifacts/phases.jsonl", "process_exited"),
    "memory_full": ("artifacts/engine.log", "out of memory"),
    "too_slow": ("artifacts/phases.jsonl", '"budget_s":600,"elapsed_s":660'),
}

KEY = "sk-" + "A1b2C3d4" * 3
ADDRESS = "akash1" + "q" * 38
IPV4 = ".".join(("203", "0", "113", "7"))


@pytest.fixture
def capture(tmp_path: Path) -> Path:
    return Path(shutil.copytree(FIXTURES / "healthy", tmp_path / "capture"))


def _edit(path: Path, **changes: Any) -> None:
    path.write_text(json.dumps({**json.loads(path.read_text()), **changes}))


def _set_state(capture: Path, name: str, **entry: str) -> None:
    manifest = capture / "capture.json"
    files = json.loads(manifest.read_text())["files"]
    _edit(manifest, files={**files, name: entry})


def test_there_is_one_example_per_reason_code_and_one_healthy() -> None:
    assert {p.name for p in FIXTURES.iterdir() if p.is_dir()} == set(EXPECTED)
    assert EXPECTED["healthy"] is None
    codes = [code for code in EXPECTED.values() if code is not None]
    assert sorted(codes) == sorted(SIGNAL_FILES)
    assert len(codes) == 8


@pytest.mark.parametrize("name", sorted(EXPECTED))
def test_example_is_valid(name: str) -> None:
    assert validate(FIXTURES / name) == []


@pytest.mark.parametrize("name", sorted(SIGNALS))
def test_example_holds_the_signal_of_its_fault(name: str) -> None:
    file, text = SIGNALS[name]
    assert text in (FIXTURES / name / file).read_text()
    code = EXPECTED[name]
    assert code is not None
    assert file in SIGNAL_FILES[code]


def test_jsonl_lines_split_on_line_feeds_only() -> None:
    # The line feed is the only line break: a U+2028 inside a string is content
    # and stays in its line; blank lines are skipped; a line that is not valid
    # JSON is returned as well, so it is named, never skipped.
    assert jsonl_lines('{"a": "x\u2028y"}\n') == [(1, '{"a": "x\u2028y"}')]
    assert jsonl_lines('\n{"b": 1}\n\n') == [(2, '{"b": 1}')]
    assert jsonl_lines("not json\n") == [(1, "not json")]


def test_a_missing_folder_is_refused(tmp_path: Path) -> None:
    assert validate(tmp_path / "absent") == ["capture: not a folder"]


def test_a_missing_manifest_is_refused(capture: Path) -> None:
    (capture / "capture.json").unlink()
    assert validate(capture) == ["capture.json: missing"]


@pytest.mark.parametrize("version", [0, 2, "1", True, None])
def test_a_wrong_version_is_refused(capture: Path, version: Any) -> None:
    _edit(capture / "capture.json", version=version)
    assert validate(capture) == ["capture.json.version: must be 1"]


@pytest.mark.parametrize("text", ["", "[]", "{", '{"version": NaN}'])
def test_an_unreadable_manifest_is_refused(capture: Path, text: str) -> None:
    (capture / "capture.json").write_text(text)
    assert validate(capture)


@pytest.mark.parametrize("name", ["logs.txt", "artifacts/engine.log"])
@pytest.mark.parametrize(
    ("kind", "value"),
    [
        ("key", KEY),
        ("key", "api_key=" + "abcdef012345"),
        ("key", "Bearer " + "abcdef01" * 3),
        ("key", "ab12" * 16),
        ("address", ADDRESS),
        ("host", "https://console.example.com/x"),
        ("host", "node-1.example.net"),
        ("ip", IPV4),
        ("ip", "2001:db8::1"),
    ],
)
def test_an_unredacted_value_is_refused_and_not_repeated(
    capture: Path, name: str, kind: str, value: str
) -> None:
    (capture / name).write_text(f"first line\nvalue {value} end\n")
    problems = validate(capture)
    assert f"{name}: line 2: unredacted {kind}" in problems
    assert value not in "\n".join(problems)


def test_repeated_key_prefixes_scan_quickly() -> None:
    text = ("sk-" * 16_667)[:50_000]
    start = perf_counter()
    assert findings(text) == set()
    assert perf_counter() - start < 0.5
    assert findings(text + "1") == {"key"}
    assert findings(text + " " + KEY) == {"key"}


def test_a_key_behind_a_json_escape_is_refused(capture: Path) -> None:
    hidden = "\\u0073" + KEY[1:]
    numbers = f'{{"numbers": [{{"name": "x", "value": 1, "unit": "{hidden}"}}]}}'
    (capture / "artifacts/numbers.json").write_text(numbers)
    assert validate(capture) == ["artifacts/numbers.json: unredacted key"]


@pytest.mark.parametrize(
    "text",
    [
        "sha256:" + "Zx9Q" * 10,
        "sha256:" + "Ab12" * 16 + "Zx9Q",
        "sha256:" + "Ab12" * 15,
    ],
)
def test_the_checksum_prefix_does_not_hide_a_key(text: str) -> None:
    # Only a complete 64-hex checksum after sha256: is exempt.
    assert findings(text) == {"key"}


@pytest.mark.parametrize("block", ["ab12", "AB12"])
@pytest.mark.parametrize("length", [60, 64, 68])
def test_only_a_complete_sha256_checksum_is_exempt(block: str, length: int) -> None:
    text = "sha256:" + block * (length // 4)
    assert findings(text) == (set() if length == 64 else {"key"})


def test_a_lone_surrogate_in_a_link_title_is_refused(capture: Path) -> None:
    link = {"kind": "dashboard", "title": "\ud800", "path": "/dashboard"}
    _edit(capture / "links.json", links=[link])
    assert validate(capture) == ["links.json: invalid Unicode in JSON string"]


def test_a_repeated_field_cannot_hide_a_value_from_the_scan(capture: Path) -> None:
    # Parsing keeps only the last of two same-named members: the first must not
    # escape the decoded scan, and the problem must not repeat the value.
    hidden = "\\u0073" + KEY[1:]
    numbers = f'{{"numbers": [], "extra": "{hidden}", "extra": "safe"}}'
    (capture / "artifacts/numbers.json").write_text(numbers)
    problems = validate(capture)
    assert problems
    assert all(KEY[1:] not in p for p in problems)


@pytest.mark.parametrize(
    "text",
    [
        "api_key=[redacted:key] from https://[redacted:host]/v1",
        "listening on http://127.0.0.1:8000 and http://localhost:8000/health",
        "at 12:34:56 bound to 0.0.0.0:8000 and [::1]:8000",
        "weights sha256:" + "ab12" * 16,
        "weights sha256:" + "Ab12" * 16,
        "max_new_tokens=4096 pad_token='<|endoftext|>' api_key=None password=None",
        "hf_hub_enable_hf_transfer std::vector threading.local engine.log",
    ],
)
def test_ordinary_text_is_not_a_finding(text: str) -> None:
    assert findings(text) == set()


def test_every_file_must_be_listed(capture: Path) -> None:
    for name in FILES:
        files = json.loads((FIXTURES / "healthy" / "capture.json").read_text())["files"]
        del files[name]
        _edit(capture / "capture.json", files=files)
        assert f"capture.json.files: {name} is not listed" in validate(capture)


def test_an_unlisted_file_is_refused(capture: Path) -> None:
    (capture / "extra.txt").write_text("hello\n")
    assert validate(capture) == ["extra.txt: in the folder but not listed"]


def test_a_link_is_refused(capture: Path) -> None:
    (capture / "logs.txt").unlink()
    (capture / "logs.txt").symlink_to(capture / "capture.json")
    assert "logs.txt: must be a plain file" in validate(capture)


def _expected_state_problems(state: str, disk: str) -> list[str]:
    if state == "ok":
        return [] if disk == "full" else ["logs.txt: is ok but the file has no content"]
    if state == "empty":
        return [] if disk in ("absent", "zero") else ["logs.txt: is empty but the file has bytes"]
    if state in ("failed", "withheld"):
        return [] if disk == "absent" else [f"logs.txt: is {state} but the file is in the folder"]
    return [] if disk == "full" else ["logs.txt: is cut but the file has no content"]


@pytest.mark.parametrize("state", ["ok", "empty", "failed", "cut", "withheld"])
@pytest.mark.parametrize("disk", ["absent", "zero", "blank", "full"])
def test_the_state_table_tracks_the_file(capture: Path, state: str, disk: str) -> None:
    # Existence, byte length and meaningful content are tracked apart: a
    # 0-byte file is not absent, a whitespace-only file is not empty, and the
    # table says what each state allows on disk.
    entry = {"state": state, "reason": "no_events"} if state != "ok" else {"state": state}
    _set_state(capture, "logs.txt", **entry)
    path = capture / "logs.txt"
    if disk == "absent":
        path.unlink(missing_ok=True)
    elif disk == "zero":
        path.write_bytes(b"")
    elif disk == "blank":
        path.write_text("   \n\t\n")
    assert validate(capture) == _expected_state_problems(state, disk)


@pytest.mark.parametrize("state", ["empty", "failed", "cut", "withheld"])
def test_a_state_that_is_not_ok_needs_a_reason(capture: Path, state: str) -> None:
    _set_state(capture, "logs.txt", state=state)
    assert f"logs.txt: is {state} without a reason" in validate(capture)


def test_ok_takes_no_reason(capture: Path) -> None:
    _set_state(capture, "logs.txt", state="ok", reason="no_events")
    assert validate(capture) == ["logs.txt: is ok with a reason"]


@pytest.mark.parametrize("text", [None, "", " \n"])
def test_ok_needs_content(capture: Path, text: str | None) -> None:
    (capture / "logs.txt").unlink()
    if text is not None:
        (capture / "logs.txt").write_text(text)
    assert validate(capture) == ["logs.txt: is ok but the file has no content"]


def test_a_withheld_file_that_is_gone_is_valid(capture: Path) -> None:
    (capture / "logs.txt").unlink()
    _set_state(capture, "logs.txt", state="withheld", reason="redaction_hit")
    assert validate(capture) == []


def test_only_line_files_can_be_cut(capture: Path) -> None:
    _set_state(capture, "logs.txt", state="cut", reason="size_limit")
    assert validate(capture) == []
    _set_state(capture, "status.json", state="cut", reason="size_limit")
    assert validate(capture) == ["status.json: a .json file cannot be cut"]


def test_no_content_is_kept_when_the_redaction_self_test_failed(capture: Path) -> None:
    _edit(capture / "capture.json", redaction={"self_test": "failed", "rules": "v1"})
    problems = validate(capture)
    assert "logs.txt: is ok but the redaction self-test did not pass" in problems


def test_a_failed_self_test_keeps_a_cut_file_from_passing(capture: Path) -> None:
    # The self-test gate applies to ok and cut alike: with a failed self-test
    # and no other kept file, the cut file with content is the problem.
    _edit(capture / "capture.json", redaction={"self_test": "failed", "rules": "v1"})
    files = json.loads((capture / "capture.json").read_text())["files"]
    for name in files:
        if name != "logs.txt":
            _set_state(capture, name, state="withheld", reason="redaction_hit")
            (capture / name).unlink(missing_ok=True)
    _set_state(capture, "logs.txt", state="cut", reason="size_limit")
    assert validate(capture) == ["logs.txt: is cut but the redaction self-test did not pass"]


def test_phase_lines_say_how_they_ended(capture: Path) -> None:
    line = {
        "at": "2026-01-01T00:00:00Z",
        "kind": "end",
        "phase": "weights",
        "budget_s": 1,
        "elapsed_s": 1,
    }
    path = capture / "artifacts/phases.jsonl"
    path.write_text(json.dumps(line) + "\n")
    assert validate(capture) == ["artifacts/phases.jsonl:1.result: missing"]
    path.write_text(json.dumps({**line, "result": "failed"}) + "\n")
    assert validate(capture) == ["artifacts/phases.jsonl:1.cause: missing"]


def test_a_live_section_is_ok_only_with_text(capture: Path) -> None:
    path = capture / "live/001.json"
    sections = json.loads(path.read_text())["sections"]
    _edit(path, sections={**sections, "gpu": {"state": "ok", "text": " "}})
    assert validate(capture) == ["live/001.json.sections.gpu: ok without text"]


@pytest.mark.parametrize("at", ["2026-02-30T00:00:00Z", "2026-01-01T00:00:00+00:00", 5])
def test_times_are_real_utc_times(capture: Path, at: Any) -> None:
    _edit(capture / "status.json", read_at=at)
    assert validate(capture) == ["status.json.read_at: wrong format"]


def test_unknown_fields_are_allowed(capture: Path) -> None:
    _edit(capture / "status.json", later_addition=1)
    assert validate(capture) == []
