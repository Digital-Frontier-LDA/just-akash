"""The e2e cleanup retries its two-source group check, and says which source missed.

On 2026-12-29 the E2E lease-shell job passed every test step, then held its own lease
open: one read of the two registered chain sources did not prove the group population
(DSEQ 1798588405663, CI run 52640632277). The same check passed when replayed minutes
later. These tests pin the fix: a short, bounded retry inside the cleanup's ceiling, the
full check on every attempt, and a hold that names what each source said.
"""

from __future__ import annotations

import time

import pytest

from just_akash import _e2e, chain, wallet_pool

OWNER = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"
DSEQ = "1001"
GROUPS = [{"gseq": 1, "name": "just-akash-e2e.abc123def456"}]


class _Client:
    closes: list[str] = []

    def close_deployment(self, dseq: str) -> dict:
        _Client.closes.append(dseq)
        return {"closed": True}


@pytest.fixture
def world(monkeypatch):
    """robust_destroy with everything after the group check faked to succeed."""
    _Client.closes = []
    state: dict = {"answers": [], "calls": [], "sleeps": [], "sources": ["allnodes: x"]}

    def population(owner, dseq, groups):
        state["calls"].append((owner, dseq, groups))
        answer = state["answers"].pop(0) if state["answers"] else []
        if isinstance(answer, Exception):
            raise answer
        return answer

    def describe(owner, dseq):
        sources = state["sources"]
        if isinstance(sources, Exception):
            raise sources
        return sources

    monkeypatch.setattr(chain, "corroborated_deployment_group_population", population)
    monkeypatch.setattr(chain, "describe_deployment_group_sources", describe)
    monkeypatch.setattr(wallet_pool, "configured_api_keys", lambda: ["console-key"])
    monkeypatch.setattr(_e2e, "_select_owner_credential", lambda *a, **kw: (_Client(), "MATCH"))
    monkeypatch.setattr(_e2e, "_confirm_settled", lambda dseq, owner: True)
    monkeypatch.setattr(_e2e.time, "sleep", state["sleeps"].append)
    return state


def _destroy(ceiling_in: float = 600.0) -> bool:
    return _e2e.robust_destroy(
        DSEQ, owner=OWNER, groups=GROUPS, retries=0, ceiling_at=time.time() + ceiling_in
    )


def test_a_miss_then_a_proof_closes_the_deployment(world, capsys) -> None:
    world["answers"] = [[], GROUPS]

    assert _destroy() is True
    assert _Client.closes == [DSEQ]
    assert world["sleeps"][:1] == [_e2e.CLEANUP_POPULATION_BACKOFFS[0]]
    assert "group population proven on attempt 2" in capsys.readouterr().out


def test_a_check_that_raises_is_a_miss_not_a_crash(world) -> None:
    world["answers"] = [RuntimeError("LCD reset"), GROUPS]

    assert _destroy() is True
    assert _Client.closes == [DSEQ]


def test_every_attempt_is_the_full_check(world) -> None:
    world["answers"] = [[], [], GROUPS]

    assert _destroy() is True
    assert world["calls"] == [(OWNER, DSEQ, GROUPS)] * 3


def test_a_population_that_never_proves_holds_without_closing(world, capsys) -> None:
    world["sources"] = [
        "allnodes: ChainResponseError: chain query returned HTTP 503",
        "polkachu: gseq 1 just-akash-e2e.abc123def456",
    ]

    assert _destroy() is False
    assert _Client.closes == [], "an unproven population must never close anything"
    attempts = len(_e2e.CLEANUP_POPULATION_BACKOFFS) + 1
    assert len(world["calls"]) == attempts
    assert world["sleeps"] == list(_e2e.CLEANUP_POPULATION_BACKOFFS)
    out = capsys.readouterr().out
    assert "two sources did not prove the exact group population" in out
    assert f"after {attempts} attempt(s)" in out
    assert "nothing closed" in out
    assert "allnodes: ChainResponseError: chain query returned HTTP 503" in out
    assert "polkachu: gseq 1 just-akash-e2e.abc123def456" in out


def test_a_partial_population_is_not_a_proof(world) -> None:
    world["answers"] = [[{"gseq": 1, "name": "some-other-group"}]] * 4

    assert _destroy() is False
    assert _Client.closes == []


def test_retries_stop_before_the_cleanup_ceiling(world, capsys) -> None:
    # 30s left: less than one backoff plus the reserve the lookup and close need.
    assert _destroy(ceiling_in=30.0) is False
    assert _Client.closes == []
    assert len(world["calls"]) == 1
    assert world["sleeps"] == []
    assert "stopped at this cleanup's ceiling" in capsys.readouterr().out


def test_the_diagnostic_never_decides_a_close(world) -> None:
    # Every source agrees in the diagnostic, but the check itself never proved it.
    world["sources"] = ["allnodes: gseq 1 g", "polkachu: gseq 1 g"]

    assert _destroy() is False
    assert _Client.closes == []


def test_an_unreadable_diagnostic_still_holds_cleanly(world, capsys) -> None:
    world["sources"] = RuntimeError("boom")

    assert _destroy() is False
    assert "Sources now, diagnostic only: unreadable (RuntimeError)" in capsys.readouterr().out


# ── chain.describe_deployment_group_sources ───────────────────────────────────


def _record(owner: str, dseq: str, name: str) -> dict:
    return {
        "deployment": {"id": {"owner": owner, "dseq": dseq}},
        "groups": [
            {"id": {"owner": owner, "dseq": dseq, "gseq": 1}, "group_spec": {"name": name}}
        ],
    }


def test_describe_names_each_source_and_what_it_said(monkeypatch) -> None:
    def lcd_get(path, timeout=15, base=None, **kw):
        assert f"id.owner={OWNER}" in path and f"id.dseq={DSEQ}" in path
        if "publicnode" in (base or ""):
            raise chain.ChainResponseError(f"chain query returned HTTP 503 ({base}{path})")
        return _record(OWNER, DSEQ, "just-akash-e2e.abc123def456")

    monkeypatch.setattr(chain, "_lcd_get", lcd_get)

    lines = chain.describe_deployment_group_sources(OWNER, DSEQ)

    assert lines[0].startswith("allnodes: ChainResponseError: chain query returned HTTP 503")
    assert lines[1] == "polkachu: gseq 1 just-akash-e2e.abc123def456"
    assert len(lines) == len(chain.OWNER_CORROBORATION_SOURCES_V2)


def test_describe_reports_a_record_for_another_deployment_as_incomplete(monkeypatch) -> None:
    monkeypatch.setattr(
        chain, "_lcd_get", lambda path, timeout=15, base=None, **kw: _record(OWNER, "999", "g")
    )

    lines = chain.describe_deployment_group_sources(OWNER, DSEQ)

    incomplete = "answered, but not a complete record of this deployment"
    assert all(line.endswith(incomplete) for line in lines)


def test_describe_never_raises(monkeypatch) -> None:
    def lcd_get(*a, **kw):
        raise ConnectionResetError("reset by peer")

    monkeypatch.setattr(chain, "_lcd_get", lcd_get)

    lines = chain.describe_deployment_group_sources(OWNER, DSEQ)

    assert all("ConnectionResetError: reset by peer" in line for line in lines)


@pytest.mark.parametrize("owner,dseq", [("", DSEQ), (OWNER, "0"), (OWNER, "12a"), (OWNER, "")])
def test_describe_reads_nothing_for_an_invalid_identity(monkeypatch, owner, dseq) -> None:
    def lcd_get(*a, **kw):
        raise AssertionError("must not read the chain for an invalid identity")

    monkeypatch.setattr(chain, "_lcd_get", lcd_get)

    assert chain.describe_deployment_group_sources(owner, dseq) == []
