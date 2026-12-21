"""Pin exec-reliability doc rows 5-6 and the guardrail: no exec-check retry claims.

just-akash-9uz: rows 5-6 and the guardrail paragraph of
docs/exec-reliability-investigation.md once said "instead of exhausting retries",
"never recovers on retry", "all retries exhausted" and "first-attempt outcome" —
all assuming `_check_exec` re-runs an empty-stdout exec. It does not: v1.17.0
rejected the smoke-test retry in favour of the transport drain (CHANGELOG.md,
1.17.0), and `_check_exec` makes one `_run` call. Rows 2 and 4 are pinned by
tests/test_exec_reliability_doc_retry_claim.py and are not re-checked here.

Each of the three paragraphs is pinned word for word, and a separate test requires
the block to contain no retry or multi-attempt wording at all, so a reworded claim
(including one that the check makes three attempts) fails even when the sentence
around it changes. The factual claims the new text makes about the code are checked
against just_akash/smoke_providers.py: the 45 s in row 5 is the exec check's
subprocess timeout, and the quarantine in row 6 is a configured list (_quarantined_providers
reads SMOKE_QUARANTINE_PROVIDERS) with no failure-count gate in code.
"""

from __future__ import annotations

import ast
from pathlib import Path

_REPO_ROOT = Path(__file__).parents[1]
_DOC = _REPO_ROOT / "docs" / "exec-reliability-investigation.md"
_SMOKE = _REPO_ROOT / "just_akash" / "smoke_providers.py"

ROW_5 = (
    "| 5 | **Fast-fail lease-state precheck** — read `lease.state`/`_service_availability` "
    "and, when the lease is not active, fail fast with a distinct \"lease not active\" "
    "diagnostic instead of running the exec check, which against a closed lease returns "
    "the synthetic `rc==0` | Classifies (B) immediately, so a closed lease never spends "
    "the exec check's 45 s subprocess timeout, and (B) surfaces distinctly in telemetry | "
    "**proposed** (quorum) |"
)

ROW_6 = (
    "| 6 | **Quarantine** persistently-broken providers from the reliability SLO — "
    "**manual**: list the provider in the `SMOKE_QUARANTINE_PROVIDERS` env var "
    "(`_quarantined_providers` reads that list); no two-run failure threshold exists in "
    "code | Keeps a broken provider monitored without reddening CI on a single transient "
    "hiccup; quarantine is a human decision, never tripped automatically by a run | "
    "**partial** (`_quarantined_providers` exists) |"
)

GUARDRAIL = (
    "**Guardrail:** the transport drain is a *recovery* mechanism, not a root-cause fix "
    "for (A): it recovers only stdout frames still in flight that arrive after the result "
    "frame, and cannot recover stdout dropped upstream (no frame ever delivered) — the "
    "lease-shell frame trace records that as `shape=[result]`, `recovered=0`, and the "
    "exec still fails the marker-echo check. The SSH exec path is a separate "
    "implementation with no such drain. In the smoke run `_check_exec` runs exec once "
    "with `JUST_AKASH_TRACE_FRAMES=1`, so the per-exec evidence is the `FRAME-TRACE` "
    "line's `recovered=N`, which subsumes the `flaky-pass` marker. The raw per-exec "
    "outcome and that trace must stay visible so a genuine provider regression is never "
    "silently absorbed."
)


def _row(number: int) -> str:
    text = _DOC.read_text(encoding="utf-8")
    rows = [ln for ln in text.splitlines() if ln.startswith(f"| {number} |")]
    assert len(rows) == 1, f"{_DOC.name} has {len(rows)} rows numbered {number}"
    return rows[0]


def _guardrail() -> str:
    lines = _DOC.read_text(encoding="utf-8").splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.startswith("**Guardrail:**"))
    block = []
    for ln in lines[start:]:
        if not ln.strip():
            break
        block.append(ln)
    return " ".join(" ".join(block).split())


def _functions() -> dict[str, ast.FunctionDef]:
    tree = ast.parse(_SMOKE.read_text(encoding="utf-8"))
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def test_row_5_is_pinned() -> None:
    assert _row(5) == ROW_5


def test_row_6_is_pinned() -> None:
    assert _row(6) == ROW_6


def test_guardrail_is_pinned() -> None:
    expected = " ".join(GUARDRAIL.split())
    assert _guardrail() == expected


def test_rows_5_6_and_guardrail_make_no_retry_claim() -> None:
    block = " ".join([_row(5), _row(6), _guardrail()]).lower()
    for phrase in ("retr", "attempt", "p³"):
        assert phrase not in block, f"{phrase!r} claims an exec-check retry that does not exist"


def test_row_5s_45s_is_the_check_exec_subprocess_timeout() -> None:
    # Row 5 says the exec check is bounded by a 45 s subprocess timeout: that is the
    # timeout on the single _run call inside _check_exec, not a cost of the precheck.
    func = _functions()["_check_exec"]
    timeouts = []
    for node in ast.walk(func):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "_run":
            continue
        for kw in node.keywords:
            if kw.arg == "timeout" and isinstance(kw.value, ast.Constant):
                timeouts.append(kw.value.value)
    assert timeouts == [45]


def test_row_6_quarantine_is_a_configured_list_with_no_code_gate() -> None:
    # Row 6 says quarantine is manual with no failure-count gate in code:
    # _quarantined_providers only reads an env var and loops over nothing.
    func = _functions()["_quarantined_providers"]
    strings = [
        n.value for n in ast.walk(func) if isinstance(n, ast.Constant) and isinstance(n.value, str)
    ]
    assert "SMOKE_QUARANTINE_PROVIDERS" in strings
    loops = [n for n in ast.walk(func) if isinstance(n, (ast.For, ast.While, ast.AsyncFor))]
    assert not loops
