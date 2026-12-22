"""Pin: one LEASE_DOWN identifier, under Code (GH #394, GA ruling D-20261222-153 (a)).

``Code.LEASE_DOWN`` in ``just_akash/_diagnostics.py`` is the single source of the
lease-down outcome; ``just_akash/smoke_providers.py`` must use that value instead of
its own literal.

The old spelling is forbidden in smoke_providers.py ONLY. Telemetry accrued before
the change still says "LEASE-DOWN", so its readers (analyze_telemetry, and the
exporter through it) keep that spelling on purpose, as a compatibility mapping.

Every check reads source with ast, so a comment or a longer docstring that merely
mentions a spelling never counts; only a string constant exactly equal to the
target spelling is an occurrence.
"""

from __future__ import annotations

import ast
from pathlib import Path

from just_akash import smoke_providers
from just_akash._diagnostics import Code

PKG = Path(__file__).resolve().parents[1] / "just_akash"

# Planted scanner input. The hyphenated word appears exactly three times in it:
# once inside a longer docstring sentence, once in a comment, and once as the
# returned constant. Only the third is a bare literal, so the honest count is 1.
PLANTED_SOURCE = (
    "def classify():\n"
    '    """Return LEASE-DOWN when the lease died on-chain."""\n'
    "    # the sweep reports LEASE-DOWN for this provider\n"
    '    return "LEASE-DOWN"\n'
)


def _exact_string_constants(source: str, value: str) -> list[ast.Constant]:
    """The string constants of ``source`` exactly equal to ``value``, read via ast.

    A comment never reaches the AST. A docstring mentioning ``value`` inside a
    longer sentence is one constant of a different value. Only a bare literal
    spelled exactly ``value`` is returned.
    """
    return [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value == value
    ]


def _code_lease_down_assignments(source: str) -> list[ast.Assign]:
    """The ``LEASE_DOWN = "..."`` assignments made in class Code, if any."""
    assignments: list[ast.Assign] = []
    for classdef in ast.walk(ast.parse(source)):
        if not (isinstance(classdef, ast.ClassDef) and classdef.name == "Code"):
            continue
        for assign in ast.walk(classdef):
            if (
                isinstance(assign, ast.Assign)
                and len(assign.targets) == 1
                and isinstance(assign.targets[0], ast.Name)
                and assign.targets[0].id == "LEASE_DOWN"
                and isinstance(assign.value, ast.Constant)
                and isinstance(assign.value.value, str)
            ):
                assignments.append(assign)
    return assignments


def test_lease_down_string_constant_occurs_exactly_once_in_the_package() -> None:
    """The string constant "LEASE_DOWN" occurs exactly once in all of
    just_akash/**/*.py, and that occurrence is the value of the LEASE_DOWN
    assignment in class Code in _diagnostics.py."""
    hits: list[tuple[Path, int]] = []
    for path in sorted(PKG.rglob("*.py")):
        for node in _exact_string_constants(path.read_text(encoding="utf-8"), "LEASE_DOWN"):
            hits.append((path, node.lineno))
    where = ", ".join(f"{p.relative_to(PKG)}:{line}" for p, line in hits)
    assert len(hits) == 1, (
        f"'LEASE_DOWN' occurs as a string constant {len(hits)} times in just_akash: "
        f"{where}; option A keeps exactly one, the LEASE_DOWN value in _diagnostics.py"
    )
    only_path, only_line = hits[0]
    diag_path = PKG / "_diagnostics.py"
    assignments = _code_lease_down_assignments(diag_path.read_text(encoding="utf-8"))
    assert len(assignments) == 1, (
        "class Code in _diagnostics.py must assign LEASE_DOWN to a string constant "
        "exactly once; the single-source decision lives in that one assignment"
    )
    value = assignments[0].value
    assert isinstance(value, ast.Constant) and value.value == "LEASE_DOWN", (
        "the LEASE_DOWN assignment in class Code must be spelled "
        "'LEASE_DOWN' (underscore); it is the source the smoke must consume"
    )
    assert only_path == diag_path and only_line == assignments[0].lineno, (
        f"the one 'LEASE_DOWN' constant lives at {only_path.relative_to(PKG)}:{only_line}, "
        "not the LEASE_DOWN value in class Code in _diagnostics.py"
    )


def test_smoke_providers_lease_down_equals_code_lease_down() -> None:
    """smoke_providers.LEASE_DOWN and Code.LEASE_DOWN must be the same value: one
    identifier under Code, consumed by the smoke, never a second literal.
    """
    assert smoke_providers.LEASE_DOWN == Code.LEASE_DOWN, (
        f"smoke_providers.LEASE_DOWN is {smoke_providers.LEASE_DOWN!r} but "
        f"Code.LEASE_DOWN is {Code.LEASE_DOWN!r}; change just_akash/smoke_providers.py "
        "to use Code.LEASE_DOWN instead of its own literal"
    )


def test_smoke_providers_has_no_lease_down_string_constant() -> None:
    """smoke_providers.py must carry no string constant exactly equal to "LEASE-DOWN":
    the outcome arrives from Code.LEASE_DOWN, never as a second literal.
    """
    source = (PKG / "smoke_providers.py").read_text(encoding="utf-8")
    literals = _exact_string_constants(source, "LEASE-DOWN")
    lines = ", ".join(str(node.lineno) for node in literals)
    assert not literals, (
        f"smoke_providers.py still spells 'LEASE-DOWN' as a string constant at line(s) "
        f"{lines}; change just_akash/smoke_providers.py to use Code.LEASE_DOWN"
    )


def test_scanner_control_finds_the_literal_and_ignores_mentions() -> None:
    """Scanner control on the planted source: it finds the one real "LEASE-DOWN"
    constant and ignores the word inside a comment and inside a longer docstring."""
    assert PLANTED_SOURCE.count("LEASE-DOWN") == 3, (
        "the planted source must hold the hyphenated word exactly three times: "
        "once in the docstring, once in a comment, once as the returned constant"
    )
    found = _exact_string_constants(PLANTED_SOURCE, "LEASE-DOWN")
    assert [node.lineno for node in found] == [4], (
        "the scanner must count only the returned constant (line 4); the docstring "
        "mention (line 2) and the comment (line 3) are not literals"
    )
