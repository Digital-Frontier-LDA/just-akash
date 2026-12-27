"""The capture folder, version 1: its files, and the check that a folder follows the rules.

A capture is what is kept of one trial deployment after its lease is closed. The contract is
docs/capture-v1.md; this module is its checkable half. Standard library only.

``validate(folder)`` returns a list of problems, and an empty list means the folder may be
stored. It fails closed: a file nobody listed, a state that does not match the file, or a value
that still looks like a key, an address, a host or an IP is a problem. A problem names the file
and the rule, never the value.

``findings(text)`` is the scan on its own, so a writer can run it before it stores a file.
"""

import ipaddress
import json
import math
import os
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import (
    Annotated,
    Any,
    Literal,
    NamedTuple,
    TypedDict,
    get_args,
    get_origin,
    get_type_hints,
    is_typeddict,
)

from just_akash._diagnostics import Code

VERSION = 1
MANIFEST = "capture.json"

_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
Utc = Annotated[str, _UTC]
Snake = Annotated[str, re.compile(r"[a-z][a-z0-9_]{0,63}")]
UpperSnake = Annotated[str, re.compile(r"[A-Z][A-Z0-9_]{0,63}")]
Label = Annotated[str, re.compile(r"[a-z0-9][a-z0-9-]{0,62}")]
Digits = Annotated[str, re.compile(r"[0-9]{1,20}")]
LocalPath = Annotated[str, re.compile(r"/(?!/)\S*")]


# ── capture.json ────────────────────────────────────────────────────────────
class _FileEntry(TypedDict):
    state: Literal["ok", "empty", "failed", "cut", "withheld"]


class FileEntry(_FileEntry, total=False):
    reason: Snake  # required unless the state is ok


class Closed(TypedDict):
    at: Utc
    by: Literal["create", "trial", "close", "expiry", "unknown"]
    reason: Snake


class Redaction(TypedDict):
    self_test: Literal["passed", "failed"]
    rules: str


class _Capture(TypedDict):
    version: Literal[1]
    name: Label
    outcome: Literal["ok", "failed", "running", "unknown"]
    opened_at: Utc
    captured_at: Utc
    redaction: Redaction
    files: dict[str, FileEntry]


class Capture(_Capture, total=False):
    dseq: Digits
    closed: Closed  # absent while the lease is open


# ── create.json, bids.json, diag.jsonl ──────────────────────────────────────
class Cost(TypedDict):
    amount: float
    unit: str


class _Create(TypedDict):
    result: Literal["leased", "no_bid", "failed", "unknown"]
    started_at: Utc
    finished_at: Utc


class Create(_Create, total=False):
    reason_code: UpperSnake
    cost: Cost


class Bid(TypedDict):
    provider: Label
    owned: bool


class NonBidder(TypedDict):
    provider: Label
    reason: Literal[
        "PROVIDER_OFFLINE",
        "PROVIDER_INVALID_VERSION",
        "PROVIDER_NO_CAPACITY",
        "PROVIDER_NO_BID",
        "PROVIDER_STATUS_QUERY_FAILED",
        "PROVIDER_UNKNOWN",
    ]


class Bids(TypedDict):
    requested_at: Utc
    window_s: float
    bids: list[Bid]
    non_bidders: list[NonBidder]


class _DiagLine(TypedDict):
    type: Literal["akash-diag"]
    level: Literal["warning", "error"]
    code: UpperSnake
    message: str


class DiagLine(_DiagLine, total=False):
    dseq: Digits
    context: dict[str, Any]


# ── status.json, events.jsonl ───────────────────────────────────────────────
class _Service(TypedDict):
    name: Label
    available: int
    total: int


class Service(_Service, total=False):
    exit_code: int
    exit_reason: str


class Status(TypedDict):
    read_at: Utc
    lease_state: Literal["active", "closed", "unknown"]
    services: list[Service]


class _EventLine(TypedDict):
    at: Utc
    reason: str
    note: str


class EventLine(_EventLine, total=False):
    type: str
    object: str
    service: Label


# ── artifacts/ ──────────────────────────────────────────────────────────────
class _PhaseLine(TypedDict):
    at: Utc
    kind: Literal["start", "heartbeat", "end"]
    phase: Snake
    budget_s: float
    elapsed_s: float


class PhaseLine(_PhaseLine, total=False):
    result: Literal["ok", "failed"]  # required on an end line
    cause: Snake  # required when the result is failed


class _Number(TypedDict):
    name: Snake
    value: float
    unit: str


class Number(_Number, total=False):
    phase: Snake


class Numbers(TypedDict):
    numbers: list[Number]


# ── live/*.json, links.json ─────────────────────────────────────────────────
class _LiveSection(TypedDict):
    state: Literal["ok", "unknown"]


class LiveSection(_LiveSection, total=False):
    text: str  # required, and not blank, when the state is ok


class LiveSections(TypedDict):
    gpu: LiveSection
    processes: LiveSection
    memory: LiveSection
    disk: LiveSection
    model_folders: LiveSection
    trial_log: LiveSection
    engine_log: LiveSection
    health: LiveSection


class LiveLook(TypedDict):
    read_at: Utc
    trigger: Literal["interval", "over_budget", "before_close"]
    lease_state_after: Literal["active", "closed", "unknown"]
    sections: LiveSections


class Link(TypedDict):
    kind: Literal["dashboard", "logs"]
    title: str
    path: LocalPath


class Links(TypedDict):
    links: list[Link]


_SHAPES: dict[str, Any] = {
    "create.json": Create,
    "bids.json": Bids,
    "diag.jsonl": DiagLine,
    "status.json": Status,
    "events.jsonl": EventLine,
    "logs.txt": None,
    "artifacts/phases.jsonl": PhaseLine,
    "artifacts/engine.log": None,
    "artifacts/numbers.json": Numbers,
    "links.json": Links,
}
FILES = tuple(_SHAPES)
"""Every file that capture.json must list, whatever its state. Live looks come on top."""

_LIVE = re.compile(r"live/[0-9]{3}\.json")

UNKNOWN = "UNKNOWN"
SIGNAL_FILES: dict[str, tuple[str, ...]] = {
    Code.NO_BIDS_RECEIVED: ("create.json", "bids.json"),
    "NO_ROOM": ("events.jsonl",),
    "IMAGE_PULL_FAILED": ("events.jsonl",),
    "MEMORY_FULL": ("events.jsonl", "status.json", "artifacts/engine.log"),
    "START_SCRIPT_FAILED": ("events.jsonl", "status.json", "logs.txt"),
    "WEIGHTS_INVALID": ("artifacts/phases.jsonl",),
    "ENGINE_START_FAILED": ("artifacts/phases.jsonl", "artifacts/engine.log"),
    "PHASE_OVER_BUDGET": ("artifacts/phases.jsonl",),
}
"""Reason code -> the files its signal is read from, in the order a reader tries the codes."""


# ── the scan ────────────────────────────────────────────────────────────────
# A match may start after a JSON escape: in `\nsk-...` the letter n is not part of the word.
_START = r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))"
_PREFIXED_KEY = re.compile(
    _START
    + r"(?:sk|pk|rk|gh[opsur]|github_pat|hf|glpat|xox[abeprs]|nvapi)"
    + r"[-_]([A-Za-z0-9_-]{16,})"
)
_NOT_CHECKSUM = r"(?!(?<=sha256:)[0-9A-Fa-f]{64}(?![A-Za-z0-9+]))"
_LOCAL = r"(?!\[redacted:|localhost\b|127\.0\.0\.1\b|0\.0\.0\.0\b|\[::1?\])"
_TLD = "com|net|org|io|dev|ai|app|cloud|co|eu|pt|xyz|internal|network|lan|cluster\\.local"
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY")),
    ("key", re.compile(r"AKIA[0-9A-Z]{16}|AGE-SECRET-KEY-1[0-9A-Z]{10,}")),
    ("key", re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    ("key", re.compile(r"(?i)bearer\s+[A-Za-z0-9+/_.=-]{16,}")),
    (
        "key",
        re.compile(
            r"(?i)(?:api[_-]?key|token|secret|credential)[\"']?\s*[:=][\s\"'\[(]*"
            r"[A-Za-z0-9+/_.=-]{12,}"
        ),
    ),
    (
        "key",
        re.compile(r"(?i)passw(?:or)?d[\"']?\s*[:=][\s\"'\[(]*(?!redacted:)[^\s\"',\[\]()]{6,}"),
    ),
    # A long run of mixed letters and digits, or of hex that is not marked as a checksum.
    (
        "key",
        re.compile(
            r"(?<![A-Za-z0-9+])"
            + _NOT_CHECKSUM
            + r"(?=[A-Za-z+]*[0-9])(?=[a-z0-9+]*[A-Z])(?=[A-Z0-9+]*[a-z])"
            r"[A-Za-z0-9+]{32,}"
        ),
    ),
    ("key", re.compile(r"(?<![A-Za-z0-9])" + _NOT_CHECKSUM + r"[0-9A-Fa-f]{48,}")),
    ("address", re.compile(r"akash(?:valoper|pub)?1[0-9a-z]{20,}")),
    ("host", re.compile(r"(?<![A-Za-z0-9+.-])[A-Za-z0-9+.-]+://" + _LOCAL + r"[^\s/\"']+")),
    (
        "host",
        re.compile(
            r"(?i)(?<![A-Za-z0-9_.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:"
            + _TLD
            + r")(?![A-Za-z0-9_-]|\.[A-Za-z0-9])"
        ),
    ),
)
_IP_LIKE = re.compile(
    r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?!\.?[0-9])"
    r"|(?:(?<![A-Za-z0-9_:])|(?<=\\[nrt]))(?=[0-9A-Fa-f]*:)[0-9A-Fa-f:]{2,}(?![A-Za-z0-9_])"
)


def _is_ip(text: str) -> bool:
    for candidate in (text, text.rstrip(":")):
        try:
            ip = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        return not (ip.is_loopback or ip.is_unspecified)
    return False


def findings(text: str) -> set[str]:
    """The kinds of unredacted value in ``text``: key, address, host, ip."""
    found = {kind for kind, pattern in _PATTERNS if pattern.search(text)}
    # Consume the whole run before checking for a digit so nested prefixes never rescan it.
    if any(re.search(r"[0-9]", match[1]) for match in _PREFIXED_KEY.finditer(text)):
        found.add("key")
    if any(_is_ip(match.group()) for match in _IP_LIKE.finditer(text)):
        found.add("ip")
    return found


# ── the check ───────────────────────────────────────────────────────────────
def _real_time(value: str) -> bool:
    try:
        datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return False
    return True


def _check(value: Any, shape: Any, where: str, problems: list[str]) -> None:
    """Compare a parsed JSON value with one of the types above; unknown fields are allowed."""
    origin, args = get_origin(shape), get_args(shape)
    if is_typeddict(shape):
        if not isinstance(value, dict):
            problems.append(f"{where}: must be an object")
            return
        missing = sorted(shape.__required_keys__ - set(value))
        problems += [f"{where}.{key}: missing" for key in missing]
        for key, inner in get_type_hints(shape, include_extras=True).items():
            if key in value:
                _check(value[key], inner, f"{where}.{key}", problems)
    elif origin is Annotated:
        ok = isinstance(value, str) and args[1].fullmatch(value) is not None
        if not ok or (args[1] is _UTC and not _real_time(value)):
            problems.append(f"{where}: wrong format")
    elif origin is Literal:
        if not any(type(value) is type(allowed) and value == allowed for allowed in args):
            problems.append(f"{where}: must be {' or '.join(str(allowed) for allowed in args)}")
    elif origin is list:
        if not isinstance(value, list):
            problems.append(f"{where}: must be a list")
            return
        for index, item in enumerate(value):
            _check(item, args[0], f"{where}[{index}]", problems)
    elif origin is dict:
        if not isinstance(value, dict):
            problems.append(f"{where}: must be an object")
    elif shape is float:
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if not number or (isinstance(value, float) and not math.isfinite(value)):
            problems.append(f"{where}: must be a number")
    elif shape is int:
        if type(value) is not int or value < 0:
            problems.append(f"{where}: must be a whole number, 0 or more")
    elif not isinstance(value, shape):
        problems.append(f"{where}: must be {shape.__name__}")


def _refuse_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


class _RepeatedName(Exception):
    """A JSON object names a member twice: parsing would keep only the last value."""


def _every_pair(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names):
        raise _RepeatedName
    return dict(pairs)


def _parse(text: str, where: str, problems: list[str]) -> Any:
    """The JSON value, or None after noting the problem."""
    try:
        value = json.loads(text, parse_constant=_refuse_constant, object_pairs_hook=_every_pair)
    except _RepeatedName:
        problems.append(f"{where}: a JSON member name is repeated")
        return None
    except (ValueError, RecursionError):
        problems.append(f"{where}: not valid JSON")
        return None
    if any(re.search(r"[\ud800-\udfff]", string) for string in _strings(value)):
        problems.append(f"{where}: invalid Unicode in JSON string")
        return None
    if value is None:
        problems.append(f"{where}: must be an object")
    return value


def _strings(value: Any) -> Iterator[str]:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack += [*item.keys(), *item.values()]
        elif isinstance(item, list):
            stack += item


def _scan(name: str, text: str, parsed: list[Any], problems: list[str]) -> None:
    seen: set[str] = set()
    for number, line in enumerate(text.splitlines(), 1):
        for kind in sorted(findings(line)):
            seen.add(kind)
            problems.append(f"{name}: line {number}: unredacted {kind}")
    # Again on the decoded strings: a JSON escape can hide a value from the raw text.
    hidden = {kind for string in _strings(parsed) for kind in findings(string)}
    problems += [f"{name}: unredacted {kind}" for kind in sorted(hidden - seen)]


def _read(path: Path, name: str, problems: list[str]) -> str | None:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        problems.append(f"{name}: cannot be read as UTF-8 text")
        return None


def _check_extra(value: Any, shape: Any, where: str, problems: list[str]) -> None:
    """The rules one field sets for another, on a value whose fields are already right."""
    if shape is PhaseLine and value["kind"] == "end":
        if "result" not in value:
            problems.append(f"{where}.result: missing")
        elif value["result"] == "failed" and "cause" not in value:
            problems.append(f"{where}.cause: missing")
    elif shape is LiveLook:
        for name in sorted(LiveSections.__required_keys__):
            section = value["sections"][name]
            if section["state"] == "ok" and not section.get("text", "").strip():
                problems.append(f"{where}.sections.{name}: ok without text")


class LogLine(NamedTuple):
    text: str
    phase: dict[str, Any] | None = None


def scan_log_line(line: str) -> LogLine | None:
    """Withhold a whole line on a decoded finding, including in non-phase JSON.

    Ordinary text may be quoted. Only a complete PhaseLine can also prove a phase.
    A line whose JSON repeats a member name is withheld too: the earlier value would
    otherwise never be scanned.
    """
    try:
        value = json.loads(line, parse_constant=_refuse_constant, object_pairs_hook=_every_pair)
    except _RepeatedName:
        return None
    except ValueError:
        return LogLine(line)
    except RecursionError:
        return None
    if any(findings(string) for string in _strings(value)):
        return None
    if not isinstance(value, dict) or "kind" not in value or "phase" not in value:
        return LogLine(line)
    problems: list[str] = []
    _check(value, PhaseLine, "record", problems)
    if not problems:
        _check_extra(value, PhaseLine, "record", problems)
    return LogLine(line, value if not problems else None)


def jsonl_lines(text: str) -> list[tuple[int, str]]:
    """The numbered, non-blank lines of a .jsonl file, split on LF only.

    The line feed is the only line break: a U+2028 or U+2029 inside a string is
    content, and it stays in its line. A line that is not valid JSON is
    returned as well: the validator names it, and the reader only ever sees a
    folder that validated, so a failing line is never silently skipped.
    """
    return [(number, line) for number, line in enumerate(text.split("\n"), 1) if line.strip()]


def _check_content(name: str, text: str, problems: list[str]) -> None:
    shape = LiveLook if _LIVE.fullmatch(name) else _SHAPES[name]
    parsed: list[Any] = []
    if shape is not None:
        parts = [(name, text)]
        if name.endswith(".jsonl"):
            parts = [(f"{name}:{number}", line) for number, line in jsonl_lines(text)]
        for where, part in parts:
            value = _parse(part, where, problems)
            if value is None:
                continue
            parsed.append(value)
            wrong: list[str] = []
            _check(value, shape, where, wrong)
            if not wrong:
                _check_extra(value, shape, where, wrong)
            problems += wrong
    _scan(name, text, parsed, problems)


def _check_state(
    name: str,
    entry: FileEntry,
    on_disk: bool,
    size: int,
    has_content: bool,
    self_test: str,
    problems: list[str],
) -> None:
    # Existence, byte length and meaningful content are separate facts: a
    # 0-byte file is not absent, a whitespace-only file is not empty, and a
    # whitespace-only file never proves an absence.
    state = entry["state"]
    if state != "ok" and "reason" not in entry:
        problems.append(f"{name}: is {state} without a reason")
    if state == "ok":
        if "reason" in entry:
            problems.append(f"{name}: is ok with a reason")
        if not (on_disk and has_content):
            problems.append(f"{name}: is ok but the file has no content")
        elif self_test != "passed":
            problems.append(f"{name}: is ok but the redaction self-test did not pass")
    elif state == "cut":
        if name.endswith(".json"):
            problems.append(f"{name}: a .json file cannot be cut")
        if not (on_disk and has_content):
            problems.append(f"{name}: is cut but the file has no content")
        elif self_test != "passed":
            problems.append(f"{name}: is cut but the redaction self-test did not pass")
    elif on_disk and (state in ("failed", "withheld") or size > 0):
        if state in ("failed", "withheld"):
            problems.append(f"{name}: is {state} but the file is in the folder")
        else:
            problems.append(f"{name}: is empty but the file has bytes")


def validate(folder: str | Path) -> list[str]:
    """Every problem found in a capture folder; an empty list means it follows version 1.

    Scope: this checks a folder that nobody writes to while the command runs. The walk opens
    every directory through its parent's handle and never follows a link, but the files are
    then read again by path, here and in diagnose; a folder changed during the run can be read
    differently from what was checked. Reading every file once through its directory handle is
    tracked as follow-up work.
    """
    root = Path(folder)
    if root.is_symlink() or not root.is_dir():
        return ["capture: not a folder"]
    problems: list[str] = []
    paths: dict[str, Path] = {}

    no_follow = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def walk(fd: int, directory: Path) -> Iterator[tuple[Path, bool]]:
        # By hand, not os.walk: os.walk files an entry it cannot classify as a plain file and
        # never looks inside it, so its files would be missing without any problem recorded.
        # Each directory is opened through its parent's handle and never through a link, so a
        # name swapped for a link while the walk runs cannot lead it outside the capture.
        # Each path comes with whether the walk went inside it: a directory it did not enter
        # (it was a file, a link, or unreadable when the walk looked) is a problem.
        found: list[tuple[str, bool]] = []
        try:
            with os.scandir(fd) as entries:
                for child in entries:
                    try:
                        inside = child.is_dir(follow_symlinks=False)
                    except OSError:
                        problems.append("capture: cannot read a directory")
                        inside = False
                    found.append((child.name, inside))
        except OSError:
            problems.append("capture: cannot read a directory")
            return
        for name, inside in found:
            path = directory / name
            if not inside:
                yield path, False
                continue
            try:
                child_fd = os.open(name, no_follow, dir_fd=fd)
            except OSError:
                problems.append("capture: cannot read a directory")
                yield path, False
                continue
            try:
                yield path, True
                yield from walk(child_fd, path)
            finally:
                os.close(child_fd)

    try:
        root_fd = os.open(root, no_follow)
    except OSError:
        return ["capture: not a folder"]
    try:
        listing = sorted(walk(root_fd, root))
    finally:
        os.close(root_fd)
    for path, entered in listing:
        name = path.relative_to(root).as_posix()
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            shown = "(a name that is withheld)" if findings(name) else name
            problems.append(f"{shown}: must be a plain file")
        elif path.is_dir() and not entered:
            problems.append("capture: cannot read a directory")
        elif path.is_file():
            paths[name] = path

    if MANIFEST not in paths:
        return [*problems, f"{MANIFEST}: missing"]
    text = _read(paths.pop(MANIFEST), MANIFEST, problems)
    manifest = None if text is None else _parse(text, MANIFEST, problems)
    if text is None or manifest is None:
        return problems
    if isinstance(manifest, dict):
        # First, and alone: the other rules are only known for this version.
        _check(manifest.get("version"), Literal[1], f"{MANIFEST}.version", problems)
        if problems:
            return problems
    _check(manifest, Capture, MANIFEST, problems)
    if problems:
        return problems
    _scan(MANIFEST, text, [manifest], problems)

    entries: dict[str, Any] = manifest["files"]
    for name in FILES:
        if name not in entries:
            problems.append(f"{MANIFEST}.files: {name} is not listed")
    for name in paths:
        if name not in entries:
            shown = "(a name that is withheld)" if findings(name) else name
            problems.append(f"{shown}: in the folder but not listed")
    for name, entry in entries.items():
        if name not in _SHAPES and not _LIVE.fullmatch(name):
            problems.append(f"{MANIFEST}.files: a file name that version 1 does not have")
            continue
        wrong: list[str] = []
        _check(entry, FileEntry, f"{MANIFEST}.files.{name}", wrong)
        if wrong:
            problems += wrong
            continue
        on_disk = name in paths
        content = _read(paths[name], name, problems) if on_disk else ""
        if content is None:
            continue
        size = len(content.encode("utf-8")) if on_disk else 0
        has_content = bool(content.strip())
        _check_state(
            name, entry, on_disk, size, has_content, manifest["redaction"]["self_test"], problems
        )
        if has_content:
            _check_content(name, content, problems)
    return problems
