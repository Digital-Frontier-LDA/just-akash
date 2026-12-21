"""Pin the exec-reliability doc's retry and flaky-pass rows (just-akash-q9i).

docs/exec-reliability-investigation.md's remediation table once marked retry-on-empty in
the smoke `exec` check as shipped (v1.17.0+). v1.17.0 rejected that retry in favour of the
transport drain (CHANGELOG.md, 1.17.0), and the `flaky-pass` marker belongs to the drain.
Rows 2 and 4 are pinned word for word, so a reworded claim fails here, and so does a
deliberate edit until this file is updated with it. Of the code, only what row 2 states
about `_check_exec` is checked: one exec, outside any loop, with frame tracing on (row 4),
and that the waits it names as examples exist. Their exact behaviour is not this test's.
Only the direct shape of _check_exec is checked: one _run call site outside any loop,
and "JUST_AKASH_TRACE_FRAMES": "1" in some dict literal inside _check_exec (not
necessarily the env passed to _run). Indirection (a helper called from a retry loop) or
an env override is not covered.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).parents[1]
_DOC = _REPO_ROOT / "docs" / "exec-reliability-investigation.md"
_SMOKE = _REPO_ROOT / "just_akash" / "smoke_providers.py"

ROW_2 = (
    "| 2 | **Retry-on-empty** (2–3 attempts, short backoff) in `_check_exec` | A retry "
    "can let a transient (A) pass on a later attempt, while a persistent (B) fails every "
    "attempt. But if the attempts are independent and each fails with the same "
    "probability p, three attempts all fail with probability p³ and at least one passes "
    "with 1 − p³: the retry would push the observed failure rate down to ~p³ and mask "
    "the race for the test while real users keep hitting the raw rate. Rejected in "
    "v1.17.0 in favour of the transport-layer drain (row 3); `_check_exec` runs exec "
    "once. Other bounded waits in the smoke suite can repeat an exec, for example the "
    "readiness waits (`_wait_ready`, `_wait_exec_ready`, `_wait_ssh_ready`) and the "
    "inject readback's retry (v1.33.0). This row makes no claim about their exact "
    "conditions | **rejected in v1.17.0** |"
)

ROW_4 = (
    "| 4 | **`flaky-pass` telemetry marker** for drain-recovered execs | Fires only when "
    "the transport drain catches the race — a stdout frame still in flight arrives after "
    "the result frame, and its bytes are reported as recovered; a genuine upstream drop "
    "the drain cannot measure (no frame ever delivered; §6(A)) yields `recovered=0` and "
    "no marker, and the exec still fails the marker-echo check instead of being "
    "absorbed. In the smoke test, `_check_exec` runs exec with "
    "`JUST_AKASH_TRACE_FRAMES=1`, so the evidence is the `FRAME-TRACE` line's "
    "`recovered=N` (the trace subsumes the marker); `flaky-pass` is the marker only with "
    "tracing off | **shipped** (v1.17.0) |"
)


def _row(number: int) -> str:
    text = _DOC.read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines() if ln.startswith(f"| {number} |")]
    assert len(rows) == 1, f"{_DOC.name} has {len(rows)} rows numbered {number}"
    return rows[0]


def _functions() -> dict[str, ast.FunctionDef]:
    tree = ast.parse(_SMOKE.read_text(encoding="utf-8"))
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def test_row_2_says_the_check_exec_retry_was_rejected() -> None:
    assert _row(2) == ROW_2


def test_row_4_ties_the_marker_to_the_drain() -> None:
    assert _row(4) == ROW_4


# Comprehensions repeat a call as surely as a for loop (CodeRabbit on #556).
_LOOPS: tuple[type[ast.AST], ...] = (
    ast.For,
    ast.While,
    ast.AsyncFor,
    ast.ListComp,
    ast.SetComp,
    ast.GeneratorExp,
    ast.DictComp,
)


def _run_calls_and_loops(func: ast.AST) -> tuple[list[ast.Call], list[ast.AST]]:
    runs = [
        node
        for node in ast.walk(func)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_run"
    ]
    loops = [node for node in ast.walk(func) if isinstance(node, _LOOPS)]
    return runs, loops


def _inside_a_loop(call: ast.Call, loops: list[ast.AST]) -> bool:
    return any(call in list(ast.walk(loop)) for loop in loops)


def test_check_exec_runs_exec_once_outside_any_loop() -> None:
    runs, loops = _run_calls_and_loops(_functions()["_check_exec"])
    assert len(runs) == 1
    assert not _inside_a_loop(runs[0], loops)


@pytest.mark.parametrize(
    "body",
    [
        "r = [_run() for _ in range(3)][-1]",
        "r = {_run() for _ in range(3)}",
        "r = list(_run() for _ in range(3))",
        "r = {i: _run() for i in range(3)}",
        "for _ in range(3):\n        r = _run()",
    ],
)
def test_a_run_repeated_by_any_loop_form_is_seen(body: str) -> None:
    """CodeRabbit on #556: a comprehension repeats the call as surely as a for loop."""
    func = ast.parse(f"def _check_exec():\n    {body}\n").body[0]
    runs, loops = _run_calls_and_loops(func)
    assert len(runs) == 1
    assert _inside_a_loop(runs[0], loops), body


def test_check_exec_runs_with_frame_tracing() -> None:
    func = _functions()["_check_exec"]
    pairs = [
        (key.value, value.value)
        for node in ast.walk(func)
        if isinstance(node, ast.Dict)
        for key, value in zip(node.keys, node.values, strict=True)
        if isinstance(key, ast.Constant) and isinstance(value, ast.Constant)
    ]
    assert ("JUST_AKASH_TRACE_FRAMES", "1") in pairs


def test_the_waits_row_2_names_exist() -> None:
    names = {"_wait_ready", "_wait_exec_ready", "_wait_ssh_ready", "_inject_and_read"}
    assert names <= set(_functions())
