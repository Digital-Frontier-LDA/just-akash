"""`just-akash diagnose`: the end page for a stored capture (docs/capture-v1.md).

It reads a capture folder offline — no request — validates it first, and writes the
verdict, failed step, cause, reason code, cost (when the create recorded one) and links,
as Markdown (`page_markdown`) and JSON (`page_json`).

The rules are the contract's (docs/capture-v1.md, "Reason codes"):

- the codes are tried in a fixed order, and the first match wins;
- a signal that is there counts from an ok or cut file; a signal that must not be there
  counts only from an ok or empty file — a missing or cut file proves nothing;
- with no match the page is ``UNKNOWN`` and names the missing signal: the file, its
  state and reason, and what was looked for;
- every page names its evidence files.

The offline job guard checks repository visibility before reading the capture.
Standard library only.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

from .capture_schema import SIGNAL_FILES, LogLine, jsonl_lines, scan_log_line, validate
from .session_guard import repo_visibility_guard

OK = "OK"
UNKNOWN = "UNKNOWN"
_OVER_BUDGET_WINDOW_S = 180  # the last heartbeat may be at most 3 minutes before captured_at

_PULL_REASONS = ("ErrImagePull", "ImagePullBackOff")
# Allow a few intervening words, as in "Failed to pull and unpack image".
_IMAGE_PULL = re.compile(
    r"\bpull(?:ing|ed)?(?:[\s_-]+[^\W_]+){0,3}?[\s_-]+images?\b|imagepull", re.IGNORECASE
)
# A restart description opens the note ("Back-off restarting failed container ..."); the
# same words later in the note, such as in an image name, are not one.
_RESTART = re.compile(
    r"^\W*(?:back-?off\s+)?restart(?:ing|ed)?\s+(?:failed\s+)?container\b", re.IGNORECASE
)
_OOM_KILL = re.compile(r"OOMKill(?:ed|ing)")
# A plain substring, as before, with two exclusions found in review: "out of memory" must
# not end a longer word ("Layout of memory"), and a count of errors is not an error.
_OUT_OF_MEMORY = re.compile(
    r"(?:(?<![^\W\d_])out of memory|outofmemory|CUDA_ERROR_OUT_OF_MEMORY)"
    r"(?!\w*\s+errors?(?:\s+count)?\s*[:=]\s*\d)",
    re.IGNORECASE,
)
_UTC = "%Y-%m-%dT%H:%M:%SZ"


class ReasonCode:
    """The reason codes of the end page (docs/capture-v1.md), in the fixed order
    the reader tries them.

    They belong to the reader: the shared ``_diagnostics.Code`` is the deploy-time
    vocabulary, bound to the workflow case-guards, so the diagnose codes do not join
    it. ``NO_BIDS_RECEIVED`` shares its name with the deploy-time code, because the
    two name the same fault from the same signal.
    """

    NO_BIDS_RECEIVED = "NO_BIDS_RECEIVED"
    NO_ROOM = "NO_ROOM"
    IMAGE_PULL_FAILED = "IMAGE_PULL_FAILED"
    MEMORY_FULL = "MEMORY_FULL"
    START_SCRIPT_FAILED = "START_SCRIPT_FAILED"
    WEIGHTS_INVALID = "WEIGHTS_INVALID"
    ENGINE_START_FAILED = "ENGINE_START_FAILED"
    PHASE_OVER_BUDGET = "PHASE_OVER_BUDGET"

    @classmethod
    def codes(cls) -> tuple[str, ...]:
        """The reason codes in the fixed order the reader tries them (the
        contract's table, docs/capture-v1.md). The matcher for each code sits at
        that code's position in this tuple, so reordering one is a behaviour
        change, not a cosmetic one."""
        return (
            cls.NO_BIDS_RECEIVED,
            cls.NO_ROOM,
            cls.IMAGE_PULL_FAILED,
            cls.MEMORY_FULL,
            cls.START_SCRIPT_FAILED,
            cls.WEIGHTS_INVALID,
            cls.ENGINE_START_FAILED,
            cls.PHASE_OVER_BUDGET,
        )


_LOOKED_FOR: dict[str, str] = {
    ReasonCode.NO_BIDS_RECEIVED: "result no_bid with no bid from our providers",
    ReasonCode.NO_ROOM: "a FailedScheduling event with no later Scheduled",
    ReasonCode.IMAGE_PULL_FAILED: "an image-pull failure event with no later Pulled",
    ReasonCode.MEMORY_FULL: "an out-of-memory event, exit_reason or engine line",
    ReasonCode.START_SCRIPT_FAILED: "a container exit before any phase line",
    ReasonCode.WEIGHTS_INVALID: "a failed weights end line",
    ReasonCode.ENGINE_START_FAILED: "a failed engine_start end line after an ok weights end",
    ReasonCode.PHASE_OVER_BUDGET: "a phase over its budget with recent heartbeats",
}


class _Match(NamedTuple):
    code: str
    step: str
    cause: str
    evidence: tuple[str, ...]
    from_wording: bool = False


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, _UTC).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


class _Capture:
    """A validated capture folder: the manifest, the state of each file, its texts."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.manifest: dict[str, Any] = json.loads(
            (folder / "capture.json").read_bytes().decode("utf-8")
        )
        self.files: dict[str, dict[str, Any]] = self.manifest["files"]
        self.texts: dict[str, str] = {}
        self.logs: dict[str, list[LogLine]] = {"logs.txt": [], "artifacts/engine.log": []}
        self.withheld: set[str] = set()
        for name, entry in self.files.items():
            if entry["state"] in ("ok", "cut"):
                # The same decode as validation: bytes to text, with no
                # universal-newline translation, so a raw CR byte stays where
                # the validator saw it.
                text = (folder / name).read_bytes().decode("utf-8")
                if name not in self.logs:
                    self.texts[name] = text
                    continue
                for _, line in jsonl_lines(text):
                    record = scan_log_line(line)
                    if record is None:
                        self.withheld.add(name)
                    else:
                        self.logs[name].append(record)

    def state(self, name: str) -> str:
        return self.files[name]["state"]

    def usable(self, name: str, negative: bool = False) -> bool:
        """May this file carry a signal: presence from ok/cut, absence from ok/empty."""
        if negative:
            return self.state(name) in ("ok", "empty") and name not in self.withheld
        return self.state(name) in ("ok", "cut")

    def note(self, name: str) -> str:
        entry = self.files[name]
        reason = f" ({entry['reason']})" if "reason" in entry else ""
        withheld = " with withheld lines" if name in self.withheld else ""
        return f"{name} is {entry['state']}{reason}{withheld}"

    def json(self, name: str) -> Any | None:
        if name not in self.texts:
            return None
        try:
            return json.loads(self.texts[name])
        except ValueError:
            return None

    def jsonl(self, name: str) -> list[dict[str, Any]]:
        """The objects of a .jsonl file, on the shared LF-only parser.

        The folder is validated before the reader runs, and validation rejects
        a line that is not a valid object: a line that fails to parse is never
        silently skipped, and a line break is only the line feed (a U+2028 in
        a note stays in its line).
        """
        values: list[dict[str, Any]] = []
        for _number, line in jsonl_lines(self.texts.get(name, "")):
            values.append(json.loads(line))
        return values

    def events(self) -> list[dict[str, Any]]:
        return self.jsonl("events.jsonl")

    def phase_lines(self) -> list[tuple[dict[str, Any], str]]:
        """The phase lines, each with the file it came from.

        The workload prints each phase line to the container log as well, so either of
        the two files may hold them; for the lines one file of the two is enough.
        Only retained log records that pass the PhaseLine checks count here.
        """
        artifact = "artifacts/phases.jsonl"
        out = [(value, artifact) for value in self.jsonl(artifact)]
        out.extend((line.phase, "logs.txt") for line in self.logs["logs.txt"] if line.phase)
        return out


# ── the codes, in the contract's fixed order ────────────────────────────────


def _match_no_bids(cap: _Capture) -> _Match | None:
    create = cap.json("create.json")
    if not isinstance(create, dict) or create.get("result") != "no_bid":
        return None
    if not cap.usable("bids.json", negative=True):
        return None  # "no owned bid" is an absence
    bids = cap.json("bids.json") or {}
    if any(b.get("owned") is True for b in bids.get("bids", [])):
        return None
    non = "; ".join(
        f"{b.get('provider', '?')}: {b.get('reason', '?')}" for b in bids.get("non_bidders", [])
    )
    cause = "no bid from our providers"
    if non:
        cause += f" ({non})"
    return _Match(ReasonCode.NO_BIDS_RECEIVED, "create", cause, ("create.json", "bids.json"))


def _match_no_room(cap: _Capture) -> _Match | None:
    if cap.state("events.jsonl") != "ok":
        return None  # "no later Scheduled" is an absence: a cut file proves nothing
    events = cap.events()
    last_scheduled = max(
        (i for i, e in enumerate(events) if e.get("reason") == "Scheduled"),
        default=-1,
    )
    fails = [
        e
        for i, e in enumerate(events)
        if e.get("reason") == "FailedScheduling" and i > last_scheduled
    ]
    if not fails:
        return None
    note = str(fails[-1].get("note", ""))
    cause = f"not schedulable ({note})" if note else "not schedulable"
    return _Match(ReasonCode.NO_ROOM, "schedule", cause, ("events.jsonl",))


def _match_image_pull(cap: _Capture) -> _Match | None:
    if cap.state("events.jsonl") != "ok":
        return None
    events = cap.events()
    last_pulled = -1
    failure = None
    for i, event in enumerate(events):
        reason = event.get("reason")
        if reason == "Pulled":
            last_pulled = i
            failure = None  # A recovery ends the earlier failure; a later one counts anew.
            continue
        if reason not in _PULL_REASONS:
            reason = str(event.get("note", "")).removeprefix("Error: ")
        if reason in _PULL_REASONS:
            failure = (i, reason)
    if failure is not None:
        index, reason = failure
        if index < last_pulled:
            return None
        cause = f"pull image failed ({reason})"
        return _Match(ReasonCode.IMAGE_PULL_FAILED, "image", cause, ("events.jsonl",))

    for event in events[last_pulled + 1 :]:
        if event.get("reason") not in ("Failed", "BackOff"):
            continue
        note = str(event.get("note", ""))
        if not _RESTART.search(note) and _IMAGE_PULL.search(note):
            return _Match(
                ReasonCode.IMAGE_PULL_FAILED,
                "image",
                f"pull image failed ({note})",
                ("events.jsonl",),
                from_wording=True,
            )
    return None


def _match_memory_full(cap: _Capture) -> _Match | None:
    code = ReasonCode.MEMORY_FULL
    status = cap.json("status.json")
    if isinstance(status, dict):
        for svc in status.get("services", []):
            if not isinstance(svc, dict):
                continue
            kill = _OOM_KILL.search(str(svc.get("exit_reason", "")))
            if kill:
                detail = f"service {svc.get('name', '?')} exit_reason {kill.group()}"
                return _Match(code, "container", f"out of memory ({detail})", ("status.json",))
    events = cap.events()
    for event in events:
        reason = event.get("reason")
        if reason in ("OOMKilled", "OOMKilling"):
            return _Match(code, "container", f"out of memory ({reason})", ("events.jsonl",))
    for event in events:
        note = str(event.get("note", ""))
        if _OOM_KILL.search(note) or _OUT_OF_MEMORY.search(note):
            return _Match(
                code,
                "container",
                f"out of memory ({note})",
                ("events.jsonl",),
                from_wording=True,
            )
    engine = "artifacts/engine.log"
    # Retained JSON log lines still contain escaped newlines.
    if any(_OUT_OF_MEMORY.search(line.text.replace("\\n", " ")) for line in cap.logs[engine]):
        return _Match(
            code, "engine", "out of memory in the engine log", (engine,), from_wording=True
        )
    return None


def _match_start_script(cap: _Capture) -> _Match | None:
    evidence: list[str] = []
    exit_detail = None
    # The pair is a presence: it counts from an ok or cut file.
    if cap.usable("events.jsonl"):
        events = cap.events()
        started = [i for i, e in enumerate(events) if e.get("reason") == "Started"]
        if started and any(
            e.get("reason") == "BackOff" and i > started[0] for i, e in enumerate(events)
        ):
            exit_detail = "BackOff after Started"
            evidence.append("events.jsonl")
    status = cap.json("status.json")
    if isinstance(status, dict):
        for svc in status.get("services", []):
            code = svc.get("exit_code") if isinstance(svc, dict) else None
            if type(code) is int and code > 0:
                exit_detail = f"container exit_code {code}"
                evidence.append("status.json")
                break
    if exit_detail is None:
        return None
    if cap.phase_lines():
        return None  # it reached a phase: the start script did its part
    # "no phase line" is an absence: one of the two files must prove it.
    if not (
        cap.usable("artifacts/phases.jsonl", negative=True)
        or cap.usable("logs.txt", negative=True)
    ):
        return None
    cause = f"the container exited before the first phase line ({exit_detail})"
    logs = cap.logs["logs.txt"]
    if logs:
        evidence.append("logs.txt")
        cause += f"; first log line: {logs[0].text.strip()}"
    return _Match(ReasonCode.START_SCRIPT_FAILED, "start", cause, tuple(evidence))


def _match_weights(cap: _Capture) -> _Match | None:
    for line, origin in cap.phase_lines():
        if (
            line.get("phase") == "weights"
            and line.get("kind") == "end"
            and line.get("result") == "failed"
            and line.get("cause") in ("size_mismatch", "checksum_mismatch")
        ):
            return _Match(
                ReasonCode.WEIGHTS_INVALID,
                "weights",
                f"phase weights ended failed ({line['cause']})",
                (origin,),
            )
    return None


def _match_engine_start(cap: _Capture) -> _Match | None:
    lines = cap.phase_lines()
    weights_ok = any(
        line.get("phase") == "weights" and line.get("kind") == "end" and line.get("result") == "ok"
        for line, _ in lines
    )
    if not weights_ok:
        return None
    failure = next(
        (
            (line, origin)
            for line, origin in lines
            if line.get("phase") == "engine_start"
            and line.get("kind") == "end"
            and line.get("result") == "failed"
        ),
        None,
    )
    if failure is None:
        return None
    # "no memory signal" is an absence: every memory source must be able to prove it.
    if not (
        cap.usable("events.jsonl", negative=True)
        and cap.usable("status.json", negative=True)
        and cap.usable("artifacts/engine.log", negative=True)
    ):
        return None
    if _match_memory_full(cap) is not None:
        return None
    line, origin = failure
    cause = f"phase engine_start ended failed ({line.get('cause', 'unknown')})"
    evidence = [origin]
    engine = cap.logs["artifacts/engine.log"]
    if engine:
        evidence.append("artifacts/engine.log")
        cause += f"; engine log: {engine[-1].text.strip()}"
    return _Match(ReasonCode.ENGINE_START_FAILED, "engine_start", cause, tuple(evidence))


def _match_over_budget(cap: _Capture) -> _Match | None:
    captured = _ts(cap.manifest.get("captured_at"))
    if captured is None:
        return None
    lines = cap.phase_lines()
    if not lines:
        return None
    by_phase: dict[str, list[tuple[dict[str, Any], str]]] = {}
    for line, origin in lines:
        by_phase.setdefault(str(line.get("phase", "")), []).append((line, origin))
    for phase, entries in by_phase.items():
        if any(line.get("kind") == "end" for line, _ in entries):
            continue  # it ended: how it ended is named by another code
        # "no end line" is an absence: one of the two files must prove it.
        if not (
            cap.usable("artifacts/phases.jsonl", negative=True)
            or cap.usable("logs.txt", negative=True)
        ):
            continue
        heartbeats = [
            (line, origin) for line, origin in entries if line.get("kind") == "heartbeat"
        ]
        if not heartbeats:
            continue
        floor = datetime.min.replace(tzinfo=timezone.utc)
        last_line, origin = max(heartbeats, key=lambda item: _ts(item[0].get("at")) or floor)
        budget = last_line.get("budget_s")
        elapsed = last_line.get("elapsed_s")
        if not isinstance(budget, (int, float)) or not isinstance(elapsed, (int, float)):
            continue
        if elapsed <= budget:
            continue
        last_at = _ts(last_line.get("at"))
        # Only an age from 0 to the window counts: a stale heartbeat, or one
        # after the capture (a negative age), proves nothing.
        age = (captured - last_at).total_seconds() if last_at is not None else None
        if age is None or not 0 <= age <= _OVER_BUDGET_WINDOW_S:
            continue
        return _Match(
            ReasonCode.PHASE_OVER_BUDGET,
            phase,
            f"phase {phase} has no end line: elapsed {elapsed:g}s over budget "
            f"{budget:g}s, last heartbeat {last_line.get('at')}",
            (origin,),
        )
    return None


_MATCHERS = (
    _match_no_bids,
    _match_no_room,
    _match_image_pull,
    _match_memory_full,
    _match_start_script,
    _match_weights,
    _match_engine_start,
    _match_over_budget,
)


# ── the page ────────────────────────────────────────────────────────────────


def _file_item(cap: _Capture, name: str) -> dict[str, str]:
    entry = cap.files[name]
    item: dict[str, str] = {"file": name, "state": entry["state"]}
    if "reason" in entry:
        item["reason"] = entry["reason"]
    return item


def diagnose(folder: str | Path) -> dict[str, Any]:
    """The end page for one stored capture. Offline: it makes no request."""
    refusal = repo_visibility_guard(folder)
    if refusal is not None:
        return {"refused": True, "message": refusal}
    root = Path(folder)
    problems = validate(root)
    if problems:
        return {
            "capture": "(capture folder)",
            "valid": False,
            "verdict": "invalid",
            "reason_code": UNKNOWN,
            "failed_step": None,
            "cause": "the capture folder failed validation; none of its files proves anything",
            "problems": list(problems),
            "evidence": [],
            "links": [],
        }
    cap = _Capture(root)
    page: dict[str, Any] = {
        "capture": cap.manifest.get("name", root.name),
        "valid": True,
        "verdict": cap.manifest.get("outcome", "unknown"),
    }
    if "dseq" in cap.manifest:
        page["dseq"] = cap.manifest["dseq"]
    create = cap.json("create.json")
    if isinstance(create, dict) and isinstance(create.get("cost"), dict):
        cost = create["cost"]
        page["cost"] = {"amount": cost.get("amount"), "unit": cost.get("unit")}
    links = cap.json("links.json")
    page["links"] = list(links.get("links", [])) if isinstance(links, dict) else []
    if page["verdict"] == "ok":
        closed = cap.manifest.get("closed")
        cause = "outcome ok"
        if isinstance(closed, dict):
            cause += f"; closed by {closed.get('by', '?')} ({closed.get('reason', '?')})"
        page.update(
            reason_code=OK,
            failed_step=None,
            cause=cause,
            evidence=[_file_item(cap, name) for name in cap.files],
        )
        return page
    for matcher in _MATCHERS:
        match = matcher(cap)
        if match is not None:
            evidence = [_file_item(cap, name) for name in match.evidence]
            if match.from_wording:
                evidence[0]["basis"] = "from the wording"
            page.update(
                reason_code=match.code,
                failed_step=match.step,
                cause=match.cause,
                evidence=evidence,
            )
            return page
    # UNKNOWN names the missing signal: the file, its state and reason, and what
    # was looked for. A log with withheld lines cannot prove an absence.
    parts: list[str] = []
    bad: list[str] = []
    for code in SIGNAL_FILES:
        unprovable = [n for n in SIGNAL_FILES[code] if not cap.usable(n, negative=True)]
        if not unprovable:
            continue
        bad.extend(n for n in unprovable if n not in bad)
        parts.append(
            f"{code}: "
            + "; ".join(cap.note(n) for n in unprovable)
            + f"; looked for {_LOOKED_FOR[code]}"
        )
    if parts:
        page.update(
            reason_code=UNKNOWN,
            failed_step=None,
            cause="no code matched: " + "; ".join(parts),
            evidence=[_file_item(cap, n) for n in bad],
        )
    else:
        page.update(
            reason_code=UNKNOWN,
            failed_step=None,
            cause="every file that holds a signal is ok or empty, and no code matched",
            evidence=[_file_item(cap, name) for name in cap.files],
        )
    return page


def page_markdown(page: dict[str, Any]) -> str:
    lines = [f"# Diagnosis: {page['capture']}", ""]
    lines.append(f"- **Verdict:** {page['verdict']}")
    if "dseq" in page:
        lines.append(f"- **DSEQ:** {page['dseq']}")
    lines.append(f"- **Failed step:** {page.get('failed_step') or 'none'}")
    lines.append(f"- **Reason code:** {page['reason_code']}")
    lines.append(f"- **Cause:** {page['cause']}")
    if "cost" in page:
        lines.append(f"- **Cost:** {page['cost']['amount']} {page['cost']['unit']}")
    if not page["valid"]:
        lines += ["", "## Problems"]
        lines += [f"- {problem}" for problem in page.get("problems", [])]
    if page.get("links"):
        lines += ["", "## Links"]
        lines += [f"- {link['kind']}: {link['title']} — {link['path']}" for link in page["links"]]
    lines += ["", "## Evidence"]
    lines.append("| File | State |")
    lines.append("|---|---|")
    lines += [
        f"| {item['file']} | {item['state']}"
        + (f" ({item['reason']})" if "reason" in item else "")
        + (f" ({item['basis']})" if "basis" in item else "")
        + " |"
        for item in page["evidence"]
    ]
    return "\n".join(lines) + "\n"


def page_json(page: dict[str, Any]) -> str:
    return json.dumps(page, indent=2) + "\n"
