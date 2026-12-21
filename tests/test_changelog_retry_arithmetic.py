"""The v1.17.0 entry's rejected-retry bullet has the probability backwards.

With per-try failure probability p, three tries fail together only with p³, so a
3x retry pushes the observed *failure* rate to ~p³ (the pass-rate to ~1 − p³).
The released text did the swap: it sent the pass-rate to ~p³. Every clause is
pinned separately below, so re-swapping the terms in ANY clause fails here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_CHANGELOG = Path(__file__).resolve().parents[1] / "CHANGELOG.md"

_RETRY_CUE = "Rejected the alternative of retrying inside"

# "1 − p³" must match before bare "p³" or the complement's power is double-counted.
_TOKEN_RE = re.compile(r"1\s*[-−]\s*p(?:³|\^3)|p(?:³|\^3)")
_ALL_FAIL_RE = re.compile(r"all\s+(?:three|3)\s+tries?\s+fail", re.IGNORECASE)
_FAIL_RATE_RE = re.compile(r"failure[-\s]?rate", re.IGNORECASE)
_PASS_RATE_RE = re.compile(r"pass[-\s]?rate", re.IGNORECASE)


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


def _clauses(bullet: str) -> tuple[str, str, str]:
    all_fail = _ALL_FAIL_RE.search(bullet)
    fail_rate = _FAIL_RATE_RE.search(bullet)
    pass_rate = _PASS_RATE_RE.search(bullet)
    if all_fail is None or fail_rate is None or pass_rate is None:
        pytest.fail("the bullet lost one of its three probability clauses")
    if not all_fail.start() < fail_rate.start() < pass_rate.start():
        pytest.fail("the clauses must read all-tries-fail, failure rate, pass-rate")
    return (
        bullet[all_fail.start() : fail_rate.start()],
        bullet[fail_rate.start() : pass_rate.start()],
        bullet[pass_rate.start() :],
    )


def _counts(region: str) -> tuple[int, int]:
    bare = 0
    one_minus = 0
    for match in _TOKEN_RE.finditer(region):
        token = region[match.start() : match.end()]
        if token.startswith("1"):
            one_minus += 1
        else:
            bare += 1
    return bare, one_minus


class TestRetryArithmetic:
    """v1.17.0 printed the retry backwards: p³ is the chance ALL three tries
    fail, so the retry moves the observed *failure* rate to ~p³ — the
    pass-rate goes to the complement 1 − p³. Each clause is pinned so a
    re-swap of the terms in ANY clause fails here, not in a reader's diff."""

    def test_changelog_lives_at_the_repo_root(self):
        assert _CHANGELOG.is_file()

    def test_the_v1170_release_heading_is_untouched(self):
        text = _CHANGELOG.read_text(encoding="utf-8")
        assert "## [1.17.0] — 2026-07-15" in text

    def test_the_rejected_retry_alternative_is_named(self, retry_bullet):
        assert "_check_exec" in retry_bullet
        assert "transport-layer drain" in retry_bullet

    def test_all_three_tries_failing_is_the_p_cubed_clause(self, retry_bullet):
        all_fail, _, _ = _clauses(retry_bullet)
        assert _counts(all_fail) == (1, 0), "all-tries-fail clause: " + all_fail

    def test_the_observed_failure_rate_goes_to_p_cubed(self, retry_bullet):
        _, fail_rate, _ = _clauses(retry_bullet)
        assert _counts(fail_rate) == (1, 0), "failure-rate clause: " + fail_rate

    def test_the_pass_rate_goes_to_one_minus_p_cubed(self, retry_bullet):
        _, _, pass_rate = _clauses(retry_bullet)
        assert _counts(pass_rate) == (0, 1), "pass-rate clause: " + pass_rate

    def test_the_bullet_carries_exactly_two_powers_and_one_complement(self, retry_bullet):
        assert _counts(retry_bullet) == (2, 1), "whole bullet: " + retry_bullet

    def test_the_rejection_still_explains_the_masking(self, retry_bullet):
        assert "raw ~5% rate" in retry_bullet
        assert "masking, not fixing" in retry_bullet

    @pytest.mark.parametrize("per_try_failure", [0.05, 0.3, 0.9])
    def test_the_retry_math_moves_failure_down_and_pass_up(self, per_try_failure: float):
        all_fail = per_try_failure**3
        assert all_fail < per_try_failure
        assert 1 - all_fail > 1 - per_try_failure
