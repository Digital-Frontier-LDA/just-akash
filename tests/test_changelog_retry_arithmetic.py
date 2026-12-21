"""The v1.17.0 entry's rejected-retry bullet makes no probability claim.

The released text did the arithmetic backwards (it sent the pass-rate to ~p³), and the
corrected form still needed an unstated assumption: that the three tries fail
independently, each with the same probability. Neither is needed to say why the retry
was rejected, so the bullet now gives the reason without the arithmetic (GA ruling on
just-akash-9uz and CodeRabbit on #556). These tests pin that.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"

_RETRY_CUE = "Rejected the alternative of retrying inside"

# Any power-of-p or complement claim: p³, p^3, 1 − p³, 1-p^3, and "p cubed".
_PROBABILITY_RE = re.compile(r"p\s*(?:³|\^\s*3)|p\s+cubed|1\s*[-−]\s*p", re.IGNORECASE)


def _section(text: str, version: str) -> str:
    match = re.search(
        rf"## \[{re.escape(version)}\][^\n]*\n(.*?)(?=\n## \[|\Z)",
        text,
        flags=re.DOTALL,
    )
    section = match.group(1) if match else None
    assert section is not None, f"## [{version}] section is gone from CHANGELOG.md"
    return section


@pytest.fixture
def retry_bullet() -> str:
    """The rejected-retry sub-bullet of the v1.17.0 Fixed section."""
    section = _section(_CHANGELOG.read_text(encoding="utf-8"), "1.17.0")
    lines = [candidate for candidate in section.splitlines() if _RETRY_CUE in candidate]
    assert lines, "the rejected-retry bullet is gone from v1.17.0"
    return lines[0].strip()


def test_changelog_lives_at_the_repo_root():
    assert _CHANGELOG.is_file()


def test_the_v1170_release_heading_is_untouched():
    text = _CHANGELOG.read_text(encoding="utf-8")
    assert "## [1.17.0] — 2026-07-15" in text


def test_the_rejected_retry_alternative_is_named(retry_bullet):
    assert "_check_exec" in retry_bullet
    assert "transport-layer drain" in retry_bullet


def test_the_bullet_makes_no_probability_claim(retry_bullet):
    assert not _PROBABILITY_RE.search(retry_bullet), retry_bullet


def test_the_rejection_still_explains_the_masking(retry_bullet):
    assert "raw ~5% rate" in retry_bullet
    assert "masking, not fixing" in retry_bullet


@pytest.mark.parametrize(
    "claim",
    ["fail with p³", "fail with p^3", "~1 − p³", "1-p^3", "p cubed", "pass-rate ~1 - p"],
)
def test_the_probability_pattern_catches_each_form(claim):
    assert _PROBABILITY_RE.search(claim)
