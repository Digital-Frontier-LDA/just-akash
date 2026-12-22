"""Pin: workflow_call.outputs.failure_reason must declare every Code member.

`just_akash/_diagnostics.py`'s `Code` is the closed vocabulary of deploy
failure reasons. `.github/workflows/runner-pool.yml` declares what a caller
may actually see in one sentence of the failure_reason description:
"One of ... — or empty on success." That sentence must name every Code member
(GH #392, GA ruling D-20261222-153 (b)). Later paragraphs of the same description
mention names again as prose; prose is not the declaration.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

from just_akash._diagnostics import Code

REPO = Path(__file__).resolve().parents[1]
WORKFLOW = REPO / ".github" / "workflows" / "runner-pool.yml"

# One whole UPPER_SNAKE name: a token, never a substring of a longer token.
_NAME = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9_]*(?![A-Za-z0-9_])")
# The single declarative sentence; everything after it is prose.
_DECLARED = re.compile(r"One of (.*?)(?:[—–-])\s*or empty on success", re.DOTALL)
_LITERAL = re.compile(r"failure_reason=([A-Z][A-Z0-9_]*)(?![A-Za-z0-9_])")
_REASON_ASSIGN = re.compile(r"(?<![A-Za-z0-9_])REASON=([A-Z][A-Z0-9_]*)(?![A-Za-z0-9_])")
# The one way a REASON= assignment reaches the caller.
_EMITS_REASON_VAR = re.compile(r"failure_reason=\$\{?REASON\}?\b.*GITHUB_OUTPUT")


def _name_token(token: str) -> bool:
    # `failure_reason=PUBLIC_PROFILE_%s` must not contribute `PUBLIC_PROFILE_`.
    return bool(token) and not token.endswith("_")


def _code_members() -> set[str]:
    # Code is a plain class, not an Enum: membership is its public string attrs.
    return {v for k, v in vars(Code).items() if not k.startswith("_") and isinstance(v, str)}


def _declared_names(description: str) -> set[str]:
    """The names in "One of ... — or empty on success", as whole-name sets.

    Raises ValueError when the sentence is missing or names no reasons, so a
    reflow of the description can never make the pin silently blind.
    """
    match = _DECLARED.search(description)
    if match is None:
        raise ValueError(
            'the "One of ... — or empty on success" sentence is missing from the '
            "failure_reason description; the declared list is gone"
        )
    names = {token for token in _NAME.findall(match.group(1)) if _name_token(token)}
    if not names:
        raise ValueError('the "One of ... — or empty on success" sentence names no reasons')
    return names


def _workflow_own_reasons(text: str, members: set[str]) -> set[str]:
    """Reasons the workflow writes itself, derived from its text.

    A literal `failure_reason=NAME` on a non-comment line that writes
    GITHUB_OUTPUT, or an assignment `REASON=NAME` when the workflow emits
    `failure_reason=${REASON}` to GITHUB_OUTPUT, minus the Code members
    (those belong to the pin).
    """
    lines = [line for line in text.splitlines() if not line.lstrip().startswith("#")]
    emits_reason_var = any(_EMITS_REASON_VAR.search(line) for line in lines)
    found: set[str] = set()
    for line in lines:
        patterns = []
        if "GITHUB_OUTPUT" in line:
            patterns.append(_LITERAL)
        if emits_reason_var:
            patterns.append(_REASON_ASSIGN)
        for pattern in patterns:
            for match in pattern.finditer(line):
                if _name_token(match.group(1)):
                    found.add(match.group(1))
    return found - members


def _pin_mismatches(
    declared: set[str], own: set[str], members: set[str]
) -> tuple[list[str], list[str]]:
    """(Code members the declaration never names, names it does name that are
    neither Code members nor workflow-written reasons)."""
    undeclared = sorted(members - declared)
    stale = sorted(declared - own - members)
    return undeclared, stale


# --------------------------------------------------------------------------- #
# Controls: the machinery above, on planted data.
# --------------------------------------------------------------------------- #


def test_code_has_members() -> None:
    """Non-vacuity: an empty Code would make the pin a tautology."""
    assert _code_members()


def test_the_parser_reads_only_the_one_of_list() -> None:
    """Listed names in, prose names out; tokens stay whole.

    A parser that scanned the whole description would pull ZETA_EAGLE in from
    later prose; one that matched substrings would also pull ALPHA_BIRD out
    of MEGA_ALPHA_BIRD.
    """
    planted = (
        "WHY a fallback happened, when it did. One of ALPHA_BIRD, "
        "GAMMA_FISH, DELTA_LION — or empty on success. ZETA_EAGLE is prose "
        "only, ALPHA_BIRD is mentioned again in prose, and so is MEGA_ALPHA_BIRD."
    )
    assert _declared_names(planted) == {"ALPHA_BIRD", "GAMMA_FISH", "DELTA_LION"}
    lone = "Nothing useful. One of MEGA_ALPHA_BIRD, GAMMA_FISH — or empty on success."
    assert _declared_names(lone) == {"MEGA_ALPHA_BIRD", "GAMMA_FISH"}
    # A lowercase or digit prefix garbles a name; it must not still count as declared.
    garbled = "Nothing useful. One of xALPHA_BIRD, 9DELTA_LION, GAMMA_FISH — or empty on success."
    assert _declared_names(garbled) == {"GAMMA_FISH"}
    # A garbled END must not yield a shorter name by backtracking either.
    tail = "Nothing useful. One of ALPHA_BIRDx, DELTA_LION9x, GAMMA_FISH — or empty on success."
    assert _declared_names(tail) == {"GAMMA_FISH"}


@pytest.mark.parametrize(
    "description",
    [
        "WHY a fallback happened. Or empty on success.",
        "WHY a fallback happened. One of — or empty on success.",
    ],
    ids=["sentence_missing", "no_names"],
)
def test_the_parser_fails_loudly_when_the_sentence_is_missing_or_empty(
    description: str,
) -> None:
    with pytest.raises(ValueError):
        _declared_names(description)


def test_the_comparison_reports_missing_members_and_stale_names() -> None:
    undeclared, stale = _pin_mismatches(
        declared={"ALPHA_BIRD", "STALE_REASON"},
        own=set(),
        members={"ALPHA_BIRD", "GAMMA_FISH"},
    )
    assert undeclared == ["GAMMA_FISH"]
    assert stale == ["STALE_REASON"]


def test_own_reasons_count_only_writes_that_reach_the_output() -> None:
    """A literal counts only on a line that writes GITHUB_OUTPUT, and a
    REASON= assignment only when the workflow emits failure_reason=${REASON}.

    Otherwise a declared name the workflow no longer emits would survive the
    stale check because its literal lingers on some other line.
    """
    members: set[str] = set()
    emitted = 'echo "failure_reason=EMITTED_ONE" >> "$GITHUB_OUTPUT"\n'
    lingering = 'MSG="failure_reason=LINGERING_ONE is retired"\n'
    commented = '# echo "failure_reason=COMMENTED_ONE" >> "$GITHUB_OUTPUT"\n'
    assigned = "REASON=VIA_VAR\n"
    assert _workflow_own_reasons(emitted + lingering + commented + assigned, members) == {
        "EMITTED_ONE"
    }
    via = 'echo "failure_reason=${REASON}" >> "$GITHUB_OUTPUT"\n'
    assert _workflow_own_reasons(assigned + via, members) == {"VIA_VAR"}
    # Garbled ends yield nothing, not a shorter name.
    garbled = 'echo "failure_reason=EMITTED_ONEx" >> "$GITHUB_OUTPUT"\nREASON=VIA_VARx\n'
    assert _workflow_own_reasons(garbled + via, members) == set()


# --------------------------------------------------------------------------- #
# The pin itself.
# --------------------------------------------------------------------------- #


def test_declared_set_names_every_code_member() -> None:
    """A new Code member must be added to the "One of" list in
    .github/workflows/runner-pool.yml in the same change."""
    text = WORKFLOW.read_text(encoding="utf-8")
    doc = yaml.safe_load(text)
    trigger = doc.get("on") or doc.get(True)
    assert isinstance(trigger, dict), "the workflow's `on:` trigger did not parse"
    call = trigger.get("workflow_call")
    assert isinstance(call, dict), "the workflow lost its `on.workflow_call`"
    outputs = call.get("outputs")
    assert isinstance(outputs, dict), "the workflow lost its workflow_call outputs"
    spec = outputs.get("failure_reason")
    description = spec.get("description") if isinstance(spec, dict) else spec
    assert isinstance(description, str) and description, (
        "workflow_call.outputs.failure_reason has no readable description"
    )
    members = _code_members()
    assert members, "Code has no members; the pin is vacuous"
    declared = _declared_names(description)
    own = _workflow_own_reasons(text, members)
    undeclared, stale = _pin_mismatches(declared, own, members)
    assert not (undeclared or stale), (
        "the declared failure_reason set must name every Code member. "
        f"Undeclared Code members (add them to the 'One of' list): "
        f"{undeclared}. Declared names that are neither Code members nor "
        f"workflow-written reasons (remove them): {stale}."
    )
