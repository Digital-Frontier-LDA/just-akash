"""docs/DEVELOPING.md must name every direct runtime dependency in pyproject.toml.

just-akash-a5w: the Setup section claimed the runtime has only `websockets`,
`pexpect` and `pyyaml`, but pyproject.toml declares `akash-lease-core` as a
fourth direct runtime dependency, so the "only" list was false. The doc's
backticked list of direct runtime dependencies must name exactly the packages
in `[project].dependencies`. The comparison is order-insensitive: the doc does
not promise an order. Transitive dependencies (e.g. ptyprocess pulled in by
pexpect) are out of scope — the doc claims to list the DIRECT dependencies,
and that qualification is itself asserted below.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEVELOPING = REPO_ROOT / "docs" / "DEVELOPING.md"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# Backticked names without dots: the four package names match, while file
# references in the same sentence (`pyproject.toml`) do not.
_BACKTICKED_NAME = re.compile(r"`([A-Za-z0-9][A-Za-z0-9-]*)`")
# Leading name of a PEP 508 requirement ("websockets>=16.0",
# "akash-lease-core @ https://...", ...).
_REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _declared_direct_dependencies() -> set[str]:
    """Names from `[project].dependencies`, PEP 503-normalized, unordered."""
    text = PYPROJECT.read_text(encoding="utf-8")
    match = re.search(r"dependencies\s*=\s*\[(.*?)\]", text, re.DOTALL)
    assert match is not None, f"[project].dependencies not found in {PYPROJECT}"
    names = set()
    for requirement in re.findall(r'"([^"]+)"', match.group(1)):
        name = _REQUIREMENT_NAME.match(requirement)
        assert name is not None, f"unparseable requirement: {requirement!r}"
        names.add(re.sub(r"[-_.]+", "-", name.group(1)).lower())
    return names


def _dependency_claim_paragraph() -> str:
    """The Setup paragraph that makes the runtime-dependency claim."""
    text = DEVELOPING.read_text(encoding="utf-8")
    section = text.split("## Setup", 1)[1].split("\n## ", 1)[0]
    for paragraph in section.split("\n\n"):
        if "runtime" in paragraph.lower():
            return paragraph
    pytest.fail("DEVELOPING.md's Setup section no longer contains the runtime-dependency claim")


def test_developing_names_every_declared_direct_dependency() -> None:
    """The doc's backticked list must equal [project].dependencies, as a set.

    The old wording listed only websockets, pexpect and pyyaml, silently
    dropping akash-lease-core; adding or dropping a package on either side
    without updating the other must fail here.
    """
    documented = set(_BACKTICKED_NAME.findall(_dependency_claim_paragraph()))
    declared = _declared_direct_dependencies()
    assert documented == declared, (
        "DEVELOPING.md's direct runtime dependency list and "
        "[project].dependencies diverged (order does not matter):\n"
        f"  documented: {sorted(documented)}\n"
        f"  declared:   {sorted(declared)}"
    )


def test_developing_qualifies_the_list_as_direct() -> None:
    """The claim must say "direct": the full runtime set also holds transitive
    dependencies (ptyprocess under pexpect), so an unqualified "only" list is
    false even when it names all four declared packages."""
    paragraph = _dependency_claim_paragraph().lower()
    assert "direct" in paragraph and "runtime" in paragraph and "dependenc" in paragraph
