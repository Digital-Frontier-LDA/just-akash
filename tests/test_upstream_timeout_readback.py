"""After an upstream timeout on create, read back first; re-send at most once (#266).

A create is not idempotent and a proxy timeout can land after the origin committed, so
``retryable: true`` alone is never grounds to re-send it (tests/test_upstream_timeout.py).
What may follow a timeout is decided by a read-back of the chain AND the Console, made
after waiting ``retry_after``, and never less than READ_BACK_DEFAULT_WAIT_S:

- exactly one deployment proven to be this run's: adopt it, no second POST;
- nothing that could be ours in two complete chain listings, each from a source whose latest
  block is newer than the end of the read-back wait, less a small block-time grace (a source
  whose latest block time cannot be read never counts, and the decision fails closed without
  one), and the Console lists the same deployments as they do: one more POST;
- anything else: fail as before.

RED at b9e790f9: every test here except those named ``test_control_*``.
RED at 98844273: section (g), except the test described there as a control; the 0 and 30
cases of the wait; and the create still in flight.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from just_akash import deploy as dp
from just_akash.api import AkashAPIError, AkashConsoleAPI
from just_akash.deployment_receipt import artifact_identity, create_refusal_status
from tests.test_env_withholding import (
    FAKE_PROVIDER,
    OWNER,
    _make_bid,
    _wallet_stub,
    _write_sdl,
)

STAMPED = "just-akash-ci"  # deploy adds this run's id to it
UNSTAMPED = "somebody-else"  # deploy leaves it alone, so it proves nothing about the run
OPERATION = "op-266"
UPSTREAM_SECONDS = 125  # how long the proxy took to give up in #266
LCDS = [dp.chain.DEFAULT_REST_URL, *dp.chain.DEFAULT_REST_FALLBACKS]
ANOTHER_OWNER = "akash1" + "2" * 38
A_DAY_MS = 86_400_000


def _timeout(retry_after: int | None = 120) -> AkashAPIError:
    return AkashAPIError(
        "API Error (524): origin timeout",
        status=524,
        retryable=True,
        retry_after=retry_after,
        error_name="origin_response_timeout",
    )


class World:
    """A fake Console, the chain's LCDs, and the clock they share.

    ``answers`` says what each POST does, in order: "ok" creates and answers, "landed" creates
    and times out, "late" times out and creates a minute later, "lost" times out having created
    nothing, an exception is just raised.

    Each LCD answers from its own latest block, so one can lag behind the others and behind
    the Console.
    """

    def __init__(self, *answers: Any, retry_after: int | None = 120):
        self.answers = list(answers)
        self.retry_after = retry_after
        self.now = 1_800_000_000.0
        self.events: list[tuple[str, Any]] = []
        self.names: dict[str, list[str]] = {}
        self.commits_at: dict[str, float] = {}  # when not at the time its DSEQ says
        self.leased: set[str] = set()
        self.malformed: list[dict] = []
        self.started_ms = 0
        self.timed_out_at = 0.0
        self.sdl_names: list[str] = []
        self.on_timeout: Callable[[], object] = lambda: None
        self.console_error: Exception | None = None
        self.console_hides_everything = False
        self.console_adds: list[dict] = []
        self.rest_url: str | None = None  # AKASH_REST_URL: the one LCD that may be asked
        self.behind: dict[str, float] = {}  # LCD: its latest block, from the first timeout
        self.lcd_errors: dict[str, Exception] = {}
        self.blockless: set[str] = set()  # LCDs whose latest block has no readable time
        self.corroborates = True

    # The clock. Every reading moves it, so a polling loop always ends.
    def time(self) -> float:
        self.now += 0.01
        return self.now

    def sleep(self, seconds: float) -> None:
        self.events.append(("sleep", seconds))
        self.now += seconds

    # The Console.
    def create(self, sdl: str, deposit: float = 5.0) -> dict:
        self.events.append(("post", None))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        dseq = str(int(self.now * 1000) + 1)
        self.started_ms = self.started_ms or int(dseq)
        self.sdl_names = [str(g["name"]) for g in artifact_identity(sdl)[0]]
        if answer in ("ok", "landed"):
            self.names[dseq] = self.sdl_names
        if answer == "ok":
            return {"dseq": dseq, "manifest": "m"}
        self.now += UPSTREAM_SECONDS
        self.timed_out_at = self.timed_out_at or self.now
        if answer == "late":
            self.names[dseq] = self.sdl_names
            self.commits_at[dseq] = self.now + 60
        self.on_timeout()
        raise _timeout(self.retry_after)

    def add(self, offset_ms: int, names: list[str]) -> str:
        """Another deployment of the account, `offset_ms` from the first POST."""
        dseq = str(self.started_ms + offset_ms)
        self.names[dseq] = names
        return dseq

    def row(self, dseq: str, owner: str = OWNER) -> dict:
        return {
            "deployment": {"id": {"owner": owner, "dseq": dseq}, "state": "active"},
            "leases": [{"id": {"provider": FAKE_PROVIDER}}] if dseq in self.leased else [],
        }

    def _rows(self, at: float) -> list[dict]:
        """What had been committed by `at`."""
        return [
            self.row(dseq)
            for dseq in self.names
            if self.commits_at.get(dseq, int(dseq) / 1000) <= at
        ] + self.malformed

    def console_listing(self, active_only: bool = True) -> list[dict]:
        self.events.append(("console", None))
        if self.console_error is not None:
            raise self.console_error
        return ([] if self.console_hides_everything else self._rows(self.now)) + self.console_adds

    # The chain, one LCD at a time.
    def lcd(self, path: str, timeout: float = 15, base: str | None = None, **_k: Any) -> dict:
        base = base or LCDS[0]
        latest = "/blocks/latest" in path
        if not latest and "/deployments/list" not in path:
            raise RuntimeError(f"not faked: {path}")
        self.events.append(("chain", base))
        if base in self.lcd_errors:
            raise self.lcd_errors[base]
        block_time = self.now - 3
        if base in self.behind:
            block_time = self.timed_out_at + self.behind[base]
        if not latest:
            return {"deployments": self._rows(block_time), "pagination": {"next_key": None}}
        if base in self.blockless:
            return {"block": {"header": {}}}
        stamp = datetime.fromtimestamp(block_time, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        return {"block": {"header": {"time": stamp}}}

    def group_names(self, owner: str, dseq: str) -> list[str]:
        return list(self.names.get(dseq, []))

    def corroborate(self, owner: str, dseq: str, population: list) -> list:
        return population if self.corroborates else []

    # What the tests ask.
    @property
    def posts(self) -> int:
        return sum(1 for kind, _ in self.events if kind == "post")

    @property
    def reads(self) -> int:
        return sum(1 for kind, _ in self.events if kind in ("chain", "console"))

    def before_first_read(self) -> list[tuple[str, Any]]:
        kinds = [kind for kind, _ in self.events]
        first = min(kinds.index(k) for k in ("chain", "console") if k in kinds)
        return self.events[:first]


def _run(
    monkeypatch,
    tmp_path,
    world: World,
    *,
    key: str = STAMPED,
    receipt: bool = False,
    **kwargs: Any,
) -> SimpleNamespace:
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    monkeypatch.delenv("AKASH_PROVIDERS_BACKUP", raising=False)
    monkeypatch.setattr(dp, "_check_wallet_credit", lambda *a, **k: None)
    monkeypatch.setattr(dp, "time", SimpleNamespace(time=world.time, sleep=world.sleep))
    if world.rest_url is None:
        monkeypatch.delenv("AKASH_REST_URL", raising=False)
    else:
        monkeypatch.setenv("AKASH_REST_URL", world.rest_url)
    monkeypatch.setattr(dp.chain, "_lcd_get", world.lcd)
    monkeypatch.setattr(dp.chain, "deployment_group_names", world.group_names)
    monkeypatch.setattr(dp.chain, "corroborated_deployment_group_population", world.corroborate)
    orphans = Mock()
    monkeypatch.setattr(dp, "_report_suspected_orphans", orphans)

    client = Mock()
    client.account_address.return_value = OWNER
    client.create_deployment.side_effect = world.create
    client.list_deployments.side_effect = world.console_listing
    client.get_bids.return_value = [_make_bid(FAKE_PROVIDER, 100)]
    client.create_lease.side_effect = kwargs.pop("lease", None)
    client.create_lease.return_value = {"data": {"lease": "created"}}
    monkeypatch.setattr(dp, "AkashConsoleAPI", Mock(return_value=client))
    monkeypatch.setattr(
        "just_akash.wallet_pool.select_client_for_create", lambda *a, **k: _wallet_stub(client)
    )
    receipt_path = tmp_path / "private" / "receipt.json"
    if receipt:
        receipt_path.parent.mkdir(mode=0o700)
        kwargs.update(receipt_path=str(receipt_path), receipt_operation_id=OPERATION)
    out = SimpleNamespace(client=client, orphans=orphans, result=None, error=None)
    try:
        out.result = dp.deploy(
            sdl_path=_write_sdl(tmp_path, key), bid_wait=2, bid_wait_retry=2, **kwargs
        )
    except RuntimeError as e:
        out.error = e
    out.receipt = json.loads(receipt_path.read_text()) if receipt else None
    return out


def _assert_failed_as_before(out: SimpleNamespace, text: str, world: World, posts: int) -> None:
    assert world.posts == posts
    assert out.result is None
    assert "Failed to create deployment: API Error (524)" in str(out.error)
    assert "UPSTREAM TIMEOUT, not this change" in text
    out.orphans.assert_called_once()
    out.client.create_lease.assert_not_called()


def _assert_read_back(world: World) -> None:
    """The failure was reached THROUGH a read-back, not by skipping it."""
    assert world.reads >= 1, "the timeout was never read back"


# ── (a) it landed: adopt it ────────────────────────────────────────────────


@pytest.mark.parametrize("receipt", [False, True])
def test_a_timed_out_create_that_landed_is_adopted_without_a_second_post(
    monkeypatch, tmp_path, receipt
):
    world = World("landed")
    out = _run(monkeypatch, tmp_path, world, receipt=receipt)
    assert out.error is None
    (landed,) = world.names
    assert world.posts == 1
    assert out.result["dseq"] == landed
    assert out.client.create_lease.call_args.kwargs["dseq"] == landed
    out.client.close_deployment.assert_not_called()
    out.orphans.assert_not_called()
    if receipt:
        assert out.receipt["state"] == "create_response_received"
        assert out.receipt["dseq"] == landed


def test_a_silently_empty_console_listing_does_not_hide_a_landed_create(monkeypatch, tmp_path):
    """The Console listing can answer an empty page for an account that is not empty."""
    world = World("landed")
    world.console_hides_everything = True
    out = _run(monkeypatch, tmp_path, world)
    assert (world.posts, out.error) == (1, None)
    assert out.result["dseq"] == next(iter(world.names))


# ── (b) it did not land: one more POST ─────────────────────────────────────


@pytest.mark.parametrize("receipt", [False, True])
def test_a_timed_out_create_proven_absent_is_sent_once_more(monkeypatch, tmp_path, receipt):
    world = World("lost", "ok")
    out = _run(monkeypatch, tmp_path, world, receipt=receipt)
    assert out.error is None
    assert world.posts == 2
    assert out.result["dseq"] == next(iter(world.names))
    kinds = [kind for kind, _ in world.events]
    second = [i for i, kind in enumerate(kinds) if kind == "post"][1]
    assert "chain" in kinds[:second] and "console" in kinds[:second], "both are asked first"
    if receipt:
        assert out.receipt["dseq"] == out.result["dseq"]


def test_other_deployments_that_are_provably_not_ours_do_not_block_the_retry(
    monkeypatch, tmp_path
):
    world = World("lost", "ok")

    def others() -> None:
        world.add(+5_000, ["another-repo-key"])  # new, but another SDL's group name
        world.add(-86_400_000, [])  # a day older than this create

    world.on_timeout = others
    out = _run(monkeypatch, tmp_path, world)
    assert (world.posts, out.error) == (2, None)


# ── (c) more than one candidate, or one that proves nothing ────────────────


def test_two_candidates_fail_without_a_second_post(monkeypatch, tmp_path, capsys):
    world = World("landed")
    world.on_timeout = lambda: world.add(+5_000, world.sdl_names)
    out = _run(monkeypatch, tmp_path, world)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


def _unreadable(world: World) -> None:
    world.add(+5_000, [])


def _same_name_from_before(world: World) -> None:
    world.add(-1_000, world.sdl_names)


def _already_leased(world: World) -> None:
    world.leased.add(world.add(+5_000, world.sdl_names))


@pytest.mark.parametrize("other", [_unreadable, _same_name_from_before, _already_leased])
def test_a_candidate_that_proves_nothing_fails_without_a_second_post(
    monkeypatch, tmp_path, capsys, other
):
    world = World("lost")
    world.on_timeout = lambda: other(world)
    out = _run(monkeypatch, tmp_path, world)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


def test_a_name_without_this_runs_id_is_not_adopted(monkeypatch, tmp_path, capsys):
    """A group name anyone could have used matches, but does not say who created it."""
    world = World("landed")
    out = _run(monkeypatch, tmp_path, world, key=UNSTAMPED)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


def test_receipt_mode_adopts_only_what_two_chain_sources_agree_on(monkeypatch, tmp_path, capsys):
    world = World("landed")
    world.corroborates = False
    out = _run(monkeypatch, tmp_path, world, receipt=True)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)
    assert out.receipt["state"] == "submitting", "still a recovery seed for the caller"


# ── (d) the read-back itself failed ────────────────────────────────────────


def _chain_unknown(world: World) -> None:
    world.lcd_errors = {base: RuntimeError("HTTP 503") for base in LCDS}


def _chain_raises(world: World) -> None:
    world.lcd_errors = {base: ValueError("bad endpoint") for base in LCDS}


def _console_inconsistent(world: World) -> None:
    world.console_error = RuntimeError("the Console listing stayed inconsistent")


def _row_without_identity(world: World) -> None:
    world.malformed = [{"deployment": {"state": "active"}}]


@pytest.mark.parametrize(
    "broken", [_chain_unknown, _chain_raises, _console_inconsistent, _row_without_identity]
)
def test_an_unreadable_or_inconsistent_listing_fails_without_a_second_post(
    monkeypatch, tmp_path, capsys, broken
):
    world = World("lost")
    broken(world)
    out = _run(monkeypatch, tmp_path, world)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


# ── (e) the one retry is the last POST, whatever it answers ────────────────


def test_a_second_timeout_fails_with_no_third_post(monkeypatch, tmp_path, capsys):
    world = World("lost", "lost")
    out = _run(monkeypatch, tmp_path, world)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=2)
    consoles = [kind for kind, _ in world.events if kind == "console"]
    assert len(consoles) == 1, "one read-back, not one per timeout"


def test_an_already_exists_answer_to_the_retry_closes_nothing_and_sends_nothing(
    monkeypatch, tmp_path
):
    """Even with the opt-in stale recovery, which would close by prefix and POST again."""
    world = World("lost", RuntimeError("API Error (409): already exists"))
    recovery = Mock()
    monkeypatch.setattr(dp, "_close_stale_for_retry", recovery)
    monkeypatch.setattr(dp, "_stale_recovery_refusal", lambda **_k: None)
    out = _run(monkeypatch, tmp_path, world, recover_stale_on_conflict=True)
    assert world.posts == 2
    assert out.error is not None
    recovery.assert_not_called()


def test_a_refused_retry_is_the_outcome_but_not_a_refusal_of_the_operation(
    monkeypatch, tmp_path, capsys
):
    """The refusal line lets a caller skip. It would speak for the timed-out POST too."""
    world = World("lost", AkashAPIError("API Error (402): no credit", status=402))
    out = _run(monkeypatch, tmp_path, world, receipt=True)
    assert world.posts == 2
    assert "Failed to create deployment: API Error (402)" in str(out.error)
    assert create_refusal_status(capsys.readouterr().out, OPERATION) is None


def test_the_redeploy_round_is_not_spent_on_top_of_the_retry(monkeypatch, tmp_path):
    world = World("lost", "ok")
    gone = RuntimeError("API Error (404): no lease for deployment")
    out = _run(monkeypatch, tmp_path, world, lease=gone)
    assert world.posts == 2
    assert out.error is not None
    out.client.close_deployment.assert_called_once_with(next(iter(world.names)))


# ── the wait ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("advertised", "waited"),
    [(0, 120), (30, 120), (None, 120), (150, 150), (86_400, 180)],
)
def test_the_read_back_waits_retry_after_within_bounds(monkeypatch, tmp_path, advertised, waited):
    world = World("landed", retry_after=advertised)
    out = _run(monkeypatch, tmp_path, world)
    assert out.error is None
    assert world.before_first_read() == [("post", None), ("sleep", waited)]


def test_a_create_still_in_flight_at_the_timeout_is_not_sent_again(monkeypatch, tmp_path):
    """The proxy stopped waiting; the origin did not. ``retry_after: 0`` does not say the
    create has settled, and right after the timeout every truthful listing is still empty."""
    world = World("late", "ok", retry_after=0)
    out = _run(monkeypatch, tmp_path, world)
    assert (world.posts, out.error) == (1, None)
    assert out.result["dseq"] == next(iter(world.names))


# ── (g) absence needs two current chain sources and a Console that agrees ──


def test_a_landed_create_the_first_source_has_not_seen_is_adopted(monkeypatch, tmp_path):
    """The first LCD answers 200 with its older set and the Console answers an empty page."""
    world = World("landed", "ok")
    world.behind = {LCDS[0]: -600}
    world.console_hides_everything = True
    out = _run(monkeypatch, tmp_path, world)
    assert (world.posts, out.error) == (1, None)
    assert out.result["dseq"] == next(iter(world.names))


def _every_source_is_behind(world: World) -> None:
    world.behind = dict.fromkeys(LCDS, -600.0)


def _every_latest_block_is_from_during_the_post(world: World) -> None:
    world.behind = dict.fromkeys(LCDS, -60.0)


def _only_one_source_is_current(world: World) -> None:
    world.behind = dict.fromkeys(LCDS[:2], -600.0)


def _only_one_source_answers(world: World) -> None:
    world.lcd_errors = {base: RuntimeError("HTTP 503") for base in LCDS[1:]}


def _only_one_source_dates_its_answer(world: World) -> None:
    world.blockless = set(LCDS[1:])


def _the_source_is_pinned(world: World) -> None:
    world.rest_url = LCDS[0]


def _the_console_is_empty_and_the_chain_is_not(world: World) -> None:
    world.on_timeout = lambda: world.add(-A_DAY_MS, ["another-repo-key"])
    world.console_hides_everything = True


def _the_console_lists_what_the_chain_does_not(world: World) -> None:
    world.on_timeout = lambda: world.console_adds.append(
        world.row(str(world.started_ms - A_DAY_MS))
    )


def _the_console_lists_only_another_owners(world: World) -> None:
    world.on_timeout = lambda: world.console_adds.append(
        world.row(str(world.started_ms - A_DAY_MS), ANOTHER_OWNER)
    )


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize(
    "doubt",
    [
        _every_source_is_behind,
        _every_latest_block_is_from_during_the_post,
        _only_one_source_is_current,
        _only_one_source_answers,
        _only_one_source_dates_its_answer,
        _the_source_is_pinned,
        _the_console_is_empty_and_the_chain_is_not,
        _the_console_lists_what_the_chain_does_not,
        _the_console_lists_only_another_owners,
    ],
)
def test_an_absence_that_is_not_proven_fails_without_a_second_post(
    monkeypatch, tmp_path, capsys, doubt, receipt
):
    world = World("lost", "ok")
    doubt(world)
    out = _run(monkeypatch, tmp_path, world, receipt=receipt)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


def test_a_landed_create_no_current_source_shows_is_not_sent_again(monkeypatch, tmp_path, capsys):
    """The double spend itself: it landed, every LCD is behind and the Console is empty."""
    world = World("landed", "ok")
    _every_source_is_behind(world)
    world.console_hides_everything = True
    out = _run(monkeypatch, tmp_path, world)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


@pytest.mark.parametrize("third", ["behind", "down"])
def test_two_current_sources_prove_absence_without_the_third(monkeypatch, tmp_path, third):
    """Control at 98844273: the rule is two sources, not every source."""
    world = World("lost", "ok")
    if third == "behind":
        world.behind = {LCDS[0]: -600}
    else:
        world.lcd_errors = {LCDS[0]: RuntimeError("HTTP 503")}
    out = _run(monkeypatch, tmp_path, world)
    assert (world.posts, out.error) == (2, None)


# ── (h) freshness is measured at the END of the wait, less a block-time grace ──


def test_sources_stalled_between_the_timeout_and_the_end_of_the_wait_do_not_prove_absence(
    monkeypatch, tmp_path, capsys
):
    """The narrow window the timeout comparison left open: the LCDs answer from blocks
    NEWER than the timeout (so they read as current) but stalled long before the end of
    the wait; the origin commits in the gap; the Console answers an empty page. Every
    listing is truthful about its own block — and every one of them is stale, so the
    absence they show proves nothing and nothing is re-sent."""
    world = World("late", "ok")
    # 30s past the timeout: past the old floor, and before the commit (60s later), so a
    # stalled listing shows nothing while the origin's commit is still invisible to it.
    world.behind = dict.fromkeys(LCDS, 30.0)
    world.console_hides_everything = True
    out = _run(monkeypatch, tmp_path, world)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


def test_a_source_newer_than_the_end_of_the_wait_less_the_grace_still_proves_absence(
    monkeypatch, tmp_path
):
    """The grace is small: a source that caught up to the end of the wait (less a few
    block times) still counts, and a proven absence still gets its one more POST."""
    world = World("lost", "ok")
    # The floor is the end of the wait (the default 120s here) less READ_BACK_BLOCK_GRACE_S;
    # sit just past it.
    world.behind = dict.fromkeys(
        LCDS, dp.READ_BACK_DEFAULT_WAIT_S - dp.READ_BACK_BLOCK_GRACE_S + 10
    )
    out = _run(monkeypatch, tmp_path, world)
    assert (world.posts, out.error) == (2, None)


def test_no_source_dates_its_latest_block_no_absence_is_proven(monkeypatch, tmp_path, capsys):
    """A source whose latest block time cannot be read cannot count, whatever it lists:
    with none current the decision fails closed."""
    world = World("lost", "ok")
    world.blockless = set(LCDS)
    out = _run(monkeypatch, tmp_path, world)
    _assert_failed_as_before(out, capsys.readouterr().out, world, posts=1)
    _assert_read_back(world)


# ── (f) controls: every other create error behaves as before ───────────────


@pytest.mark.parametrize(
    "error",
    [
        AkashAPIError("API Error (400): bad sdl", status=400),
        AkashAPIError("API Error (500): oops", status=500, retryable=True, retry_after=5),
        RuntimeError("Connection error"),
    ],
    ids=["400", "500-retryable", "connection"],
)
def test_control_any_other_error_is_neither_read_back_nor_retried(monkeypatch, tmp_path, error):
    world = World(error)
    out = _run(monkeypatch, tmp_path, world)
    assert (world.posts, world.reads) == (1, 0)
    assert not [e for e in world.events if e[0] == "sleep"]
    assert str(error) in str(out.error)
    out.orphans.assert_called_once()


# ── the lease of an adopted deployment ─────────────────────────────────────


def test_a_lease_without_a_known_manifest_omits_the_field(monkeypatch):
    """An adopted deployment has no create response, so no manifest. The Console then uses
    the definition it recorded; an empty string is not a manifest."""
    client = AkashConsoleAPI("test-key")
    request = Mock(return_value={"data": {}})
    monkeypatch.setattr(client, "_request", request)
    client.create_lease("42", FAKE_PROVIDER, "")
    assert "manifest" not in request.call_args.args[2]
