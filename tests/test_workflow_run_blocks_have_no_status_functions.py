"""No workflow may put a status function inside an expression in a run: block.

GitHub evaluates ${{ }} everywhere in a run: script, comments included, and the
status functions (success, failure, cancelled, always) are allowed only in a job's
or a step's if:. One in a run: block makes the whole file invalid: the workflow
fails at once with 0 jobs (#582 at f659e369, provider-canary.yml, a shell comment
quoting the publish step's if:).
"""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
WORKFLOWS = sorted((ROOT / ".github" / "workflows").glob("*.y*ml")) + sorted(
    (ROOT / ".github" / "actions").glob("*/action.y*ml")
)
_EXPR = re.compile(r"\$\{\{(.*?)\}\}", re.S)
_STATUS = re.compile(r"\b(success|failure|cancelled|always)\s*\(")


def _runs(node, where):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "run" and isinstance(v, str):
                yield where, v
            else:
                yield from _runs(v, f"{where}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _runs(v, f"{where}/{i}")


def test_the_workflows_are_found():
    assert len(WORKFLOWS) > 5, WORKFLOWS


@pytest.mark.parametrize("path", WORKFLOWS, ids=lambda p: p.name)
def test_no_status_function_in_a_run_block(path):
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    bad = []
    for where, script in _runs(doc, ""):
        for m in _EXPR.finditer(script):
            if _STATUS.search(m.group(1)):
                line = script[: m.start()].count("\n") + 1
                bad.append(f"{where} (line {line} of the script): {m.group(0)}")
    assert not bad, (
        "a status function inside ${{ }} in a run: block (comments included) makes "
        "the whole workflow invalid; GitHub allows it only in if: -> " + "; ".join(bad)
    )
