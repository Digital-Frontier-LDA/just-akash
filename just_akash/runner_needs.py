"""What a pool job needs from its runner, as declared, checked before any lease (#398).

runner-pool.yml runs this file before anything is deployed. Its `job-needs` input is a JSON
map from a job id to what that job needs from the runner itself:

    {"build": "memory:4Gi,disk:20Gi,exec-tmp", "lint": "memory:2Gi"}

Refused, one line per problem: a map that can't be read, an unknown or malformed need, a need
the pool can't give, and more memory or disk than each runner of the pool has. An empty map
refuses nothing, and the run says that nothing was declared and nothing was checked.

This reads the declaration only. It tests nothing on a runner, and it can't know whether the
declaration is complete. A job that is not in the map is unknown to it.

Standard library only: it runs with the hosted runner's own python3, with nothing installed.

Exit codes: 0 nothing refused, 3 refused.
"""

from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

REFUSAL_EXIT = 3
#: The map, and the pool's own size per runner as the SDL is rendered with it.
JOB_NEEDS_ENV = "JOB_NEEDS"
POOL_MEMORY_ENV = "POOL_MEMORY"
POOL_STORAGE_ENV = "POOL_STORAGE"
MAX_JOB_NEEDS_CHARS = 20_000
JOB_NEEDS_EXAMPLE = '{"build": "memory:4Gi,disk:20Gi,exec-tmp"}'
NOTHING_DECLARED = "job-needs: nothing was declared and nothing was checked"
_JOB_ID_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
#: Printed values escape these: C0/DEL (a raw newline could open a `::`
#: workflow-command line), the C1 block, U+2028/U+2029, lone surrogates.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\x80-\x9f\u2028\u2029\ud800-\udfff]")

#: The fixed need names. The namespace and device needs are what the
#: pool cannot give; memory, disk and exec-tmp admit before the lease —
#: the job's SDL profile decides, and the in-lease probe verifies.
KNOWN_NEEDS: tuple[str, ...] = (
    "container-build",
    "container-run",
    "compose",
    "user-namespace",
    "mount-namespace",
    "kvm",
    "fuse",
    "docker-socket",
    "memory",
    "disk",
    "exec-tmp",
)
POOL_CAN_GIVE: frozenset[str] = frozenset({"memory", "disk", "exec-tmp"})
#: The needs that carry a byte amount: a non-zero integer plus Gi or Mi
#: ('memory:8Gi', 'disk:20Gi').
AMOUNTED_NEEDS: frozenset[str] = frozenset({"memory", "disk"})
_AMOUNT_RE = re.compile(r"([1-9][0-9]*)([GM]i?)\Z")
#: In a need, G and M are read as Gi and Mi.
_AMOUNT_MULTIPLIERS = {"Gi": 1024**3, "G": 1024**3, "Mi": 1024**2, "M": 1024**2}
#: In the pool's own size they are powers of 1000, as in the SDL it goes into.
_SDL_MULTIPLIERS = {"Gi": 1024**3, "G": 1000**3, "Mi": 1024**2, "M": 1000**2}


@dataclass(frozen=True)
class Decision:
    """The outcome of checking one declared need list."""

    admitted: bool
    reason: str = ""


class JobNeedsError(ValueError):
    """The job-needs map can't be read as a declaration."""


def _escape_log_text(value: str) -> str:
    """Escape control chars so a printed value cannot open a `::` command line."""
    return _CONTROL_CHAR_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", value)


def _amount_bytes(raw: str, multipliers: Mapping[str, int]) -> int | None:
    match = _AMOUNT_RE.fullmatch(raw.strip())
    if match is None or len(match.group(1)) > 12:
        return None
    return int(match.group(1)) * multipliers[match.group(2)]


def parse_amount(raw: str) -> int | None:
    """The byte count a need amount names: a non-zero integer plus Gi or Mi
    ('8Gi', '256Mi'), where G and M mean the same. None for anything else —
    '0Gi' included, which asks for nothing and gets nothing, and amounts over
    twelve digits, which no lease size can be (an int() past the digit limit
    would crash)."""
    return _amount_bytes(raw, _AMOUNT_MULTIPLIERS)


def _split_declared(part: str) -> tuple[str, str | None]:
    """'memory:8Gi' -> ('memory', '8Gi'); a bare name -> (name, None)."""
    if ":" in part:
        name, amount = part.split(":", 1)
        return name.strip(), amount.strip()
    return part.strip(), None


def _declared_problem(part: str) -> str | None:
    """None when one declared need string is well formed, else the problem
    (an unknown name or a malformed amount — a typo must not read as a
    declaration)."""
    name, amount = _split_declared(part)
    if name not in KNOWN_NEEDS:
        return f"unknown need '{_escape_log_text(part)}'; known: {', '.join(KNOWN_NEEDS)}"
    if name in AMOUNTED_NEEDS:
        if amount is None or parse_amount(amount) is None:
            return (
                f"malformed need '{_escape_log_text(part)}': {name} takes a non-zero "
                "integer amount in Gi or Mi (for example 'memory:8Gi' or 'disk:20Gi')"
            )
    elif amount is not None:
        return f"malformed need '{_escape_log_text(part)}': {name} takes no amount"
    return None


def check_declared(names: Iterable[str]) -> Decision:
    """BEFORE any lease: pure, no network. Empty admits; an unknown name
    or a malformed amount refuses; a need the pool cannot give refuses with
    the remedy. memory (with a byte amount), disk and exec-tmp admit here:
    the job's SDL profile decides, and the in-lease probe verifies."""
    for part in names:
        problem = _declared_problem(part)
        if problem is not None:
            return Decision(False, problem)
        name, _ = _split_declared(part)
        if name not in POOL_CAN_GIVE:
            return Decision(
                False,
                f"the runner pool can't give '{name}' (no CAP_SYS_ADMIN, no device access), and "
                "declaring the need does not change that; run this job on ubuntu-latest. Declare "
                "only what the runner itself must give, not what the job brings along",
            )
    return Decision(True)


def _no_job_twice(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """json keeps the last of two equal keys, which would drop a declaration unseen."""
    seen: dict[str, object] = {}
    for key, value in pairs:
        if key in seen:
            raise JobNeedsError(f"'{_escape_log_text(key)}' is in it twice")
        seen[key] = value
    return seen


def parse_job_needs(raw: str) -> dict[str, tuple[str, ...]]:
    """The needs per job id; empty when nothing was declared. Raises JobNeedsError for a
    text that is no such map. The needs themselves are not judged here."""
    if not raw.strip():
        return {}
    if len(raw) > MAX_JOB_NEEDS_CHARS:
        raise JobNeedsError(f"it is over {MAX_JOB_NEEDS_CHARS} characters")
    try:
        # As float, a number of any length is read, and then refused as not a string.
        doc = json.loads(raw, object_pairs_hook=_no_job_twice, parse_int=float)
    except json.JSONDecodeError as exc:
        where = f"line {exc.lineno} column {exc.colno}"
        raise JobNeedsError(f"it is not valid JSON ({where})") from None
    except RecursionError:
        raise JobNeedsError("it is not valid JSON (nested too deep)") from None
    if not isinstance(doc, dict):
        raise JobNeedsError("it is not a JSON object")
    jobs: dict[str, tuple[str, ...]] = {}
    for job, needs in doc.items():
        if not _JOB_ID_RE.fullmatch(job):
            raise JobNeedsError(f"'{_escape_log_text(job)}' is not a job id")
        if not isinstance(needs, str):
            raise JobNeedsError(f"the needs of job '{job}' are not a string")
        jobs[job] = tuple(part.strip() for part in needs.split(",") if part.strip())
        if not jobs[job]:
            raise JobNeedsError(f"job '{job}' has no needs")
    return jobs


def job_problem(job: str, needs: Iterable[str], memory: str, storage: str) -> str | None:
    """The first reason this pool can't run the job as declared, or None. `memory` and
    `storage` are the pool's own inputs: what each of its runners gets."""
    for part in needs:
        decision = check_declared([part])
        if not decision.admitted:
            return f"job '{job}': {decision.reason}"
        name, amount = _split_declared(part)
        if name not in AMOUNTED_NEEDS or amount is None:
            continue
        given, size = ("memory", memory) if name == "memory" else ("storage", storage)
        wanted, have = parse_amount(amount), _amount_bytes(size, _SDL_MULTIPLIERS)
        need, size = _escape_log_text(part), _escape_log_text(size)
        if wanted is None or have is None:
            return (
                f"job '{job}' needs {need}, but the pool's '{given}' input is '{size}', which "
                "can't be compared with it; write that input as a whole number of Gi or Mi"
            )
        if wanted > have:
            return (
                f"job '{job}' needs {need}, but each runner of this pool has {size} (the "
                f"'{given}' input); raise that input or lower the need"
            )
    return None


def _refuse(problems: Iterable[str]) -> int:
    for problem in problems:
        # The runner decodes %XX in a command's text, so a % is escaped too.
        text = problem.replace("%", "%25")
        print(f"::error title=job-needs::REFUSED before any lease: {text}", file=sys.stderr)
    return REFUSAL_EXIT


def main() -> int:
    try:
        jobs = parse_job_needs(os.environ.get(JOB_NEEDS_ENV, ""))
    except JobNeedsError as exc:
        return _refuse(
            [
                f"the job-needs map can't be used: {exc}. Write a JSON object from job id to "
                f"needs, for example {JOB_NEEDS_EXAMPLE}"
            ]
        )
    if not jobs:
        print(NOTHING_DECLARED)
        return 0
    memory = os.environ.get(POOL_MEMORY_ENV, "")
    storage = os.environ.get(POOL_STORAGE_ENV, "")
    found = (job_problem(job, needs, memory, storage) for job, needs in jobs.items())
    problems = [problem for problem in found if problem is not None]
    if problems:
        return _refuse(problems)
    print(
        f"job-needs: this pool's settings allow the needs declared for {', '.join(jobs)}; "
        "nothing was tested on a runner, and a job that is not in the map is unknown to this check"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
