"""Flynn openmix-h2l7: just_akash/lease_intent.py records WHY a canary lease exists.

A fake transport stands in for the network, so the request shapes, the modes and the secret
handling are what is tested. No test reaches Keycloak, Flynn or the chain.
"""

from __future__ import annotations

import json
import math
import urllib.parse
from pathlib import Path
from typing import cast

import pytest
import yaml

from just_akash import lease_intent as LI

SECRET = "client-secret-0123456789abcdef"  # pragma: allowlist secret
TOKEN = "tok-from-keycloak"  # pragma: allowlist secret
CONSOLE2 = "akash1n4uut3vxmkdp8wsrya3q0qyddgqey0rh9as4ee"  # pragma: allowlist secret
IID = "11111111-2222-3333-4444-555555555555"


class Fake:
    """Records every request; answers by path."""

    def __init__(self, **codes):
        self.calls: list[dict] = []
        self.codes = {
            "token": 200,
            "create": 201,
            "bind": 200,
            "close": 200,
            "abandon": 200,
            "renew": 200,
        }
        self.codes.update(codes)
        self.chain: dict[str, dict] = {}
        # Per-endpoint response bodies (default b"{}"), so a 409 can carry its words.
        self.bodies: dict[str, bytes] = {}

    def __call__(self, req):
        url = req.full_url
        body = req.data.decode() if req.data else ""
        self.calls.append({"url": url, "body": body, "headers": dict(req.header_items())})
        if url.endswith("/token"):
            code = self.codes["token"]
            return code, json.dumps({"access_token": TOKEN}).encode() if code == 200 else b""
        if "/akash/" in url or "/cosmos/" in url:
            for key, doc in self.chain.items():
                if key in url:
                    return 200, json.dumps(doc).encode()
            return 404, b""
        if url.endswith("/lease-intents"):
            code = self.codes["create"]
            return code, json.dumps({"id": IID, "state": "requested"}).encode()
        if "/renew" in url:
            return self.codes["renew"], self.bodies.get("renew", b"{}")
        if url.endswith("/bind"):
            return self.codes["bind"], self.bodies.get("bind", b"{}")
        if "/by-dseq/" in url:
            return self.codes["close"], b"{}"
        if url.endswith("/close"):
            return self.codes["abandon"], b"{}"
        return 500, b""

    def flynn(self):
        return [c for c in self.calls if "/api/v1/lease-intents" in c["url"]]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in (
        LI.SECRET_ENV,
        LI.MODE_ENV,
        "JUST_AKASH_INTENT_TOKEN_URL",
        "JUST_AKASH_INTENT_FLYNN_URL",
        "GITHUB_RUN_ID",
        "GITHUB_WORKFLOW",
        "GITHUB_ACTOR",
        "GITHUB_SERVER_URL",
        "GITHUB_REPOSITORY",
    ):
        monkeypatch.delenv(k, raising=False)


CREATE = [
    "create",
    "--owner",
    CONSOLE2,
    "--group-name",
    "just-akash-canary",
    "--reason",
    "persistent provider canary for onidc",
    "--bead",
    "openmix-h2l7",
]


def test_without_the_secret_every_command_is_inert_and_silent(capsys):
    fake = Fake()
    for argv in (
        CREATE,
        ["bind", "--id", IID, "--dseq", "1789100636167"],
        ["close", "--dseq", "1789100636167"],
        ["abandon", "--id", IID],
    ):
        assert LI.main(argv, transport=fake) == 0
    assert fake.calls == []
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_create_registers_a_capacity_intent_with_the_secret_off_argv_and_logs(monkeypatch, capsys):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "Digital-Frontier-LDA/just-akash")
    monkeypatch.setenv("GITHUB_RUN_ID", "42")
    monkeypatch.setenv("GITHUB_WORKFLOW", "Provider canary (persistent)")
    fake = Fake()
    assert LI.main(CREATE, transport=fake) == 0
    out = capsys.readouterr()
    assert out.out.strip() == IID
    token, create = fake.calls
    form = urllib.parse.parse_qs(token["body"])
    assert form["client_id"] == ["just-akash-lease-intent"]
    assert form["scope"] == ["flynn-lease-intent"] and form["client_secret"] == [SECRET]
    assert token["url"].startswith(
        "https://auth.console.digitalfrontier.so/realms/console-staging"
    )
    assert create["url"] == "https://api.flynn.digitalfrontier.so/api/v1/lease-intents"
    assert create["headers"]["Authorization"] == f"Bearer {TOKEN}"
    assert json.loads(create["body"]) == {
        "repo": "Digital-Frontier-LDA/just-akash",
        "reason": "persistent provider canary for onidc",
        "charter": "CAPACITY",
        "wallet": "console-2",
        "max_hours": 720.0,
        "workflow": "Provider canary (persistent)",
        "run_url": "https://github.com/Digital-Frontier-LDA/just-akash/actions/runs/42",
        "bead": "openmix-h2l7",
        "group_name": "just-akash-canary",
    }
    assert SECRET not in out.out + out.err and TOKEN not in out.out + out.err


def test_an_account_that_is_not_ours_is_never_recorded_under_a_guessed_wallet(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    argv = list(CREATE)
    argv[argv.index(CONSOLE2)] = "akash1notours"
    assert LI.main(argv, transport=fake) == 0
    assert fake.flynn() == []


@pytest.mark.parametrize("var", ["JUST_AKASH_INTENT_TOKEN_URL", "JUST_AKASH_INTENT_FLYNN_URL"])
@pytest.mark.parametrize("url", ["http://evil.example/token", "file:///etc/passwd"])
def test_a_non_https_override_is_refused_before_any_request(monkeypatch, var, url):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(var, url)
    fake = Fake()
    assert LI.main(CREATE, transport=fake) == 0  # warn: the canary goes on
    assert fake.calls == []
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(CREATE, transport=fake) == 1
    assert fake.calls == []


def test_warn_mode_never_fails_the_caller_enforce_does(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    assert LI.main(CREATE, transport=Fake(create=403)) == 0
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(CREATE, transport=Fake(create=403)) == 1
    assert LI.main(CREATE, transport=Fake(token=401)) == 1


def test_enforce_without_the_secret_refuses_create_and_renew(monkeypatch, tmp_path):
    # create refuses in enforce; renew does too, so an enabled step is never green on
    # an absent secret (round 4); close stays inert (a no-op on a dseq with no intent).
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(CREATE, transport=Fake()) == 1
    t = _targets_file(tmp_path, D1, max_hours=860)
    assert LI.main(_renew_argv(t), transport=Fake()) == 1
    assert LI.main(["close", "--dseq", "1789100636167"], transport=Fake()) == 0


def test_off_does_nothing(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "off")
    fake = Fake()
    assert LI.main(CREATE, transport=fake) == 0 and fake.calls == []


def test_bind_posts_the_dseq_and_refuses_a_non_dseq(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    assert LI.main(["bind", "--id", IID, "--dseq", "1789100636167"], transport=fake) == 0
    (bind,) = fake.flynn()
    assert bind["url"].endswith(f"/api/v1/lease-intents/{IID}/bind")
    assert json.loads(bind["body"]) == {"dseq": "1789100636167"}
    fake = Fake()
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(["bind", "--id", IID, "--dseq", "01"], transport=fake) == 1
    urls = [c["url"] for c in fake.flynn()]
    # no bind is sent for a non-canonical dseq; the intent it was meant for is abandoned
    assert not any(u.endswith("/bind") for u in urls)
    assert urls == ["https://api.flynn.digitalfrontier.so/api/v1/lease-intents/" + IID + "/close"]


def test_abandon_closes_the_requested_intent_by_id(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    assert LI.main(["abandon", "--id", IID, "--reason", "onidc did not bid"], transport=fake) == 0
    (call,) = fake.flynn()
    assert call["url"].endswith(f"/api/v1/lease-intents/{IID}/close")
    assert json.loads(call["body"]) == {"reason": "onidc did not bid"}


def test_close_by_dseq_and_a_404_is_not_an_error(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    assert LI.main(["close", "--dseq", "1789100636167"], transport=fake) == 0
    (call,) = fake.flynn()
    assert call["url"].endswith("/api/v1/lease-intents/by-dseq/1789100636167/close")
    assert LI.main(["close", "--dseq", "1789100636167"], transport=Fake(close=404)) == 0
    assert LI.main(["close", "--dseq", "1789100636167"], transport=Fake(close=500)) == 1


def test_close_quietly_is_inert_without_the_secret_and_never_raises(monkeypatch):
    fake = Fake()
    LI.close_quietly("1789100636167", "orphan closed", transport=fake)
    assert fake.calls == []
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)

    def boom(req):
        raise LI.IntentError("request failed (URLError)")

    LI.close_quietly("1789100636167", "orphan closed", transport=boom)  # must not raise


# ── backfill: limits measured from the LEASE's chain creation ───────────────────────────────


def test_backfill_limits_are_age_plus_horizon_never_a_bare_horizon():
    blocks_800h = int(800 * 3600 / LI.BLOCK_TIME_S)
    hours, spend = LI.backfill_limits(
        created_height=1_000,
        latest_height=1_000 + blocks_800h,
        price_uact_per_block=2.0,
        horizon_h=720,
    )
    assert 1519 <= hours <= 1521  # ~800 h old + 720 h, rounded up
    per_day = LI.act_per_day(2.0)
    assert spend >= per_day * hours / 24.0  # never below what that rate implies
    assert spend == pytest.approx(per_day * hours / 24.0 * LI.SPEND_HEADROOM, abs=0.01)


def test_backfill_refuses_an_age_past_flynns_cap():
    blocks = int(2000 * 3600 / LI.BLOCK_TIME_S)
    with pytest.raises(LI.IntentError):
        LI.backfill_limits(created_height=1, latest_height=1 + blocks, price_uact_per_block=2.0)


def _chain(fake, dseq, *, created, latest, price="2", group="just-akash-canary.09a75b4f3236"):
    fake.chain[f"filters.dseq={dseq}"] = {
        "leases": [
            {
                "lease": {
                    "id": {"owner": CONSOLE2, "dseq": dseq, "gseq": 1, "oseq": 1},
                    "state": "active",
                    "price": {"denom": "uact", "amount": price},
                    "created_at": str(created),
                }
            }
        ]
    }
    fake.chain[f"id.dseq={dseq}"] = {
        "groups": [{"id": {"gseq": 1}, "group_spec": {"name": group}}]
    }
    fake.chain["blocks/latest"] = {"block": {"header": {"height": str(latest)}}}


def test_backfill_registers_and_binds_each_canary_with_chain_derived_limits(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    latest = 29_103_211
    _chain(fake, "1789100636167", created=28_572_385, latest=latest)
    rc = LI.main(
        [
            "backfill",
            "--owner",
            CONSOLE2,
            "--dseq",
            "1789100636167",
            "--reason",
            "just-akash persistent provider canary (backfill)",
        ],
        transport=fake,
    )
    assert rc == 0
    create, bind = fake.flynn()
    doc = json.loads(create["body"])
    age_h = (latest - 28_572_385) * LI.BLOCK_TIME_S / 3600
    assert doc["max_hours"] >= age_h + 720 and doc["charter"] == "CAPACITY"
    assert doc["wallet"] == "console-2" and doc["group_name"].startswith("just-akash-canary")
    assert doc["max_spend_act"] > 0
    assert json.loads(bind["body"]) == {"dseq": "1789100636167"}


def test_backfill_refuses_a_lease_that_is_not_a_canary(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    _chain(fake, "1789116940502", created=28_575_154, latest=29_103_211, group="flynn-qwen3-coder")
    rc = LI.main(
        ["backfill", "--owner", CONSOLE2, "--dseq", "1789116940502", "--reason", "not a canary"],
        transport=fake,
    )
    assert rc == 1 and fake.flynn() == []


def test_a_backfill_whose_bind_fails_abandons_the_intent_it_created(monkeypatch):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake(bind=409)
    _chain(fake, "1789100636167", created=28_572_385, latest=29_103_211)
    LI.main(
        [
            "backfill",
            "--owner",
            CONSOLE2,
            "--dseq",
            "1789100636167",
            "--reason",
            "just-akash persistent provider canary (backfill)",
        ],
        transport=fake,
    )
    urls = [c["url"] for c in fake.flynn()]
    assert urls[-1].endswith(f"/api/v1/lease-intents/{IID}/close")  # abandoned


def test_backfill_a_409_naming_another_intent_is_an_error_not_a_bind(monkeypatch, capsys):
    """Round 5: the same 409 rule for the backfill's bind: a 409 that does not name
    THIS intent (the dseq is already bound to another) is a refusal, the just-created
    intent is abandoned, and nothing is logged as bound -- the operator must not pick
    up an id from the log that was never bound to the lease."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake(bind=409)
    fake.bodies["bind"] = json.dumps(
        {"detail": "900001 is already bound to 99999999-8888-7777-6666-555555555555"}
    ).encode()
    latest = 29_600_000
    _chain(fake, "900001", created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    rc = LI.main(
        [
            "backfill",
            "--owner",
            CONSOLE2,
            "--dseq",
            "900001",
            "--reason",
            "backfill",
        ],
        transport=fake,
    )
    err = capsys.readouterr().err
    assert rc == 1, err
    urls = [c["url"] for c in fake.flynn()]
    assert urls[-1].endswith(f"/api/v1/lease-intents/{IID}/close"), urls  # abandoned
    assert "bound" not in err.lower(), err  # never logged as a made bind


def test_the_close_plane_ends_the_intent_after_a_verified_close():
    """close_orphans calls the ledger AFTER the read-back proves the close, never before."""
    import inspect

    from just_akash import close_orphans

    src = inspect.getsource(close_orphans.run)
    assert src.index("TERMINAL_DEPLOYMENT_STATES") < src.index("lease_intent.close_quietly")


# ── renew: raise the bound intent in place, only when it is due (just-akash-v1x) ─────────

# Synthetic dseqs and a synthetic intent id: no real lease id may live in a test of this
# public repo.
D1, D2, D3 = "900001", "900002", "900003"
I1 = "aaaa1111-2222-3333-4444-555555555555"
I2 = "bbbb1111-2222-3333-4444-555555555555"
I3 = "cccc1111-2222-3333-4444-555555555555"


def _renew_argv(targets: Path) -> list[str]:
    # renew reads its dseqs, liveness and recorded intent ids from the targets file; there
    # is no per-dseq command line to craft or split.
    return [
        "renew",
        "--owner",
        CONSOLE2,
        "--targets",
        str(targets),
        "--horizon-hours",
        "720",
        "--margin-hours",
        "72",
    ]


def _targets_file(
    tmp_path: Path, dseq: str, *, intent_id: str | None = I1, max_hours: float | None = None
) -> Path:
    """The canary targets: the live canary's dseq, and next to it the bound intent's id
    and declared hours -- the durable state the workflow carries between runs."""
    entry: dict = {"uri": "canary.example.com", "dseq": dseq, "live": True}
    if intent_id:
        entry["intent_id"] = intent_id
    if max_hours is not None:
        entry["intent_max_hours"] = max_hours
    p = tmp_path / "targets.json"
    p.write_text(json.dumps({"provider": entry}))
    return p


def test_renew_limits_are_age_plus_horizon_with_the_backfill_spend_formula():
    blocks_800h = int(800 * 3600 / LI.BLOCK_TIME_S)
    plan = LI.renew_limits(
        created_height=1_000,
        latest_height=1_000 + blocks_800h,
        price_uact_per_block=2.0,
        horizon_h=720,
    )
    assert plan["status"] == "renew"
    assert 1519 <= plan["max_hours"] <= 1521  # ~800 h old + 720 h, rounded up
    assert plan["max_hours"] <= LI.FLYNN_MAX_HOURS  # never asks for more than the cap
    per_day = LI.act_per_day(2.0)
    assert plan["max_spend_act"] == pytest.approx(
        per_day * plan["max_hours"] / 24.0 * LI.SPEND_HEADROOM, abs=0.01
    )


def test_renew_limits_clip_at_the_cap_and_only_needs_replacement_at_the_cap():
    # ~2150 h old: with a 10 h horizon the ask is exactly the wall ...
    blocks = int(2150 * 3600 / LI.BLOCK_TIME_S)
    plan = LI.renew_limits(
        created_height=1, latest_height=1 + blocks, price_uact_per_block=2.0, horizon_h=10
    )
    assert plan["status"] == "renew" and plan["max_hours"] == LI.FLYNN_MAX_HOURS
    # ... and with an 11 h horizon the ask is CLIPPED at the wall, not refused. The old
    # stop line (age + horizon == cap) halted renewals ~720 h before the cap, left a
    # missed-renewal canary undeclared for its last 720 h, and logged a false "at or
    # past the cap" for every run in that window (round 2 B1).
    plan = LI.renew_limits(
        created_height=1, latest_height=1 + blocks, price_uact_per_block=2.0, horizon_h=11
    )
    assert plan["status"] == "renew" and plan["max_hours"] == LI.FLYNN_MAX_HOURS
    # a lease whose AGE alone has reached the wall needs replacing, any horizon (ceil:
    # a floored block count lands a hair UNDER the wall and would renew, not report):
    blocks = math.ceil(2160 * 3600 / LI.BLOCK_TIME_S)
    plan = LI.renew_limits(
        created_height=1, latest_height=1 + blocks, price_uact_per_block=2.0, horizon_h=720
    )
    assert plan["status"] == "needs_replacement"


def test_renew_a_lease_between_the_old_stop_and_the_cap_is_declared_to_the_wall():
    # 1500 h old with the default 720 h horizon: the old code stopped renewing here
    # (age + horizon > cap). The cap clips the ask; it does not stop it.
    blocks = int(1500 * 3600 / LI.BLOCK_TIME_S)
    plan = LI.renew_limits(created_height=1, latest_height=1 + blocks, price_uact_per_block=2.0)
    assert plan["status"] == "renew"
    assert plan["max_hours"] == LI.FLYNN_MAX_HOURS
    per_day = LI.act_per_day(2.0)
    assert plan["max_spend_act"] == pytest.approx(
        per_day * plan["max_hours"] / 24.0 * LI.SPEND_HEADROOM, abs=0.01
    )


def test_backfill_still_refuses_what_renew_now_clips():
    # The backfill refusal is its own rule (round 2 B1: keep it as it is): a backfill
    # declares a lease that already runs and must not declare hours nobody asked for, so
    # it still refuses an age + horizon past the cap that a renewal now clips and makes.
    blocks = int(1500 * 3600 / LI.BLOCK_TIME_S)
    with pytest.raises(LI.IntentError, match="cap"):
        LI.backfill_limits(created_height=1, latest_height=1 + blocks, price_uact_per_block=2.0)


def test_renew_raises_the_bound_intent_in_place(monkeypatch, tmp_path):
    """Round 2: renewal is a single POST /api/v1/lease-intents/{id}/renew -- no close, no
    create, no bind. The id comes from the targets state, and because nothing is closed
    first, a failure can never leave the canary without an intent."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=800)
    assert LI.main(_renew_argv(t), transport=fake) == 0
    (renew,) = fake.flynn()
    assert renew["url"].endswith(f"/api/v1/lease-intents/{I1}/renew")
    doc = json.loads(renew["body"])
    assert doc["max_hours"] == math.ceil(800 + 720)  # age + horizon, from creation
    assert doc["max_hours"] <= LI.FLYNN_MAX_HOURS
    assert doc["max_spend_act"] > 0
    # the raised hours are remembered next to the dseq for the next run's margin
    assert json.loads(t.read_text())["provider"]["intent_max_hours"] == math.ceil(800 + 720)


def test_renew_skips_when_the_bound_intent_still_has_margin(monkeypatch, tmp_path, capsys):
    """Round 2 (B): the step runs twice an hour, but a healthy intent is left alone: no
    ledger call at all, one log line, the state untouched."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=2160)  # ~800 h old: 1360 h left > 72 h margin
    assert LI.main(_renew_argv(t), transport=fake) == 0
    assert fake.flynn() == []  # chain reads are public; the LEDGER is not touched
    assert "still has" in capsys.readouterr().err
    assert json.loads(t.read_text())["provider"]["intent_max_hours"] == 2160.0


def test_renew_renews_when_the_margin_is_used_up(monkeypatch, tmp_path):
    # ~800 h old, declared to 860 h: 60 h left, under the 72 h margin -> raise it.
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=860)
    assert LI.main(_renew_argv(t), transport=fake) == 0
    assert [c["url"] for c in fake.flynn()] == [
        "https://api.flynn.digitalfrontier.so/api/v1/lease-intents/" + I1 + "/renew"
    ]


def test_renew_in_off_mode_makes_no_call_at_all_even_with_the_secret(monkeypatch, tmp_path):
    # Round 2 (A): off is the workflow's default; in off the command is inert before any
    # transport call, the secret present or not.
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "off")
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=860)
    assert LI.main(_renew_argv(t), transport=fake) == 0
    assert fake.calls == []


def _multi_chains(fake: Fake) -> None:
    """All three synthetic leases ~800 h old, so each is due for renewal."""
    latest = 29_600_000
    created = latest - int(800 * 3600 / LI.BLOCK_TIME_S)
    for dseq in (D1, D2, D3):
        _chain(fake, dseq, created=created, latest=latest)


def _multi_targets_file(tmp_path: Path, middle_hours: object) -> Path:
    """Three live canaries in one targets file, each with its own dseq and intent id:
    the multi-target state the workflow carries between runs (D2 finally gets a test)."""
    p = tmp_path / "targets.json"
    p.write_text(
        json.dumps(
            {
                "p1": {
                    "uri": "p1.example.com",
                    "dseq": D1,
                    "live": True,
                    "intent_id": I1,
                    "intent_max_hours": 860.0,
                },
                "p2": {
                    "uri": "p2.example.com",
                    "dseq": D2,
                    "live": True,
                    "intent_id": I2,
                    "intent_max_hours": middle_hours,
                },
                "p3": {
                    "uri": "p3.example.com",
                    "dseq": D3,
                    "live": True,
                    "intent_id": I3,
                    "intent_max_hours": 860.0,
                },
            }
        )
    )
    return p


def test_one_red_target_does_not_stop_the_renewal_of_the_others(monkeypatch, tmp_path, capsys):
    """The agreed multi-target rule: try ALL targets, then end red. The middle target's
    intent_max_hours is not a number: that is the middle target's ERROR, the two
    healthy canaries are still renewed and their raised hours are still saved, every
    target is named in the report, and the run ends red."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    _multi_chains(fake)
    t = _multi_targets_file(tmp_path, middle_hours="bad")
    rc = LI.main(_renew_argv(t), transport=fake)
    err = capsys.readouterr().err
    assert rc == 1, err
    for dseq in (D1, D2, D3):  # every target named in the report
        assert dseq in err, err
    assert f"{D2}: ERROR" in err, err
    assert f"{D1}: RENEWED" in err and f"{D3}: RENEWED" in err, err
    urls = [c["url"] for c in fake.flynn()]
    assert any(u.endswith(f"/{I1}/renew") for u in urls), urls
    assert any(u.endswith(f"/{I3}/renew") for u in urls), urls
    assert not any(I2 in u for u in urls), urls  # the red target was never called
    saved = json.loads(t.read_text())
    assert saved["p1"]["intent_max_hours"] == math.ceil(800 + 720)
    assert saved["p3"]["intent_max_hours"] == math.ceil(800 + 720)
    assert saved["p2"]["intent_max_hours"] == "bad"  # the red target's state untouched


def test_an_hour_count_too_large_for_a_float_is_one_red_target(monkeypatch, tmp_path, capsys):
    """CodeRabbit on #582: a JSON integer outside the float range (10**400) makes float()
    raise OverflowError, not ValueError. It must be that target's ERROR like any other bad
    number: the two healthy canaries are still renewed and their raised hours saved."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    _multi_chains(fake)
    t = _multi_targets_file(tmp_path, middle_hours=10**400)
    rc = LI.main(_renew_argv(t), transport=fake)
    err = capsys.readouterr().err
    assert rc == 1, err
    assert f"{D2}: ERROR" in err, err
    assert f"{D1}: RENEWED" in err and f"{D3}: RENEWED" in err, err
    saved = json.loads(t.read_text())
    assert saved["p1"]["intent_max_hours"] == math.ceil(800 + 720)
    assert saved["p3"]["intent_max_hours"] == math.ceil(800 + 720)
    assert saved["p2"]["intent_max_hours"] == 10**400  # the red target's state untouched


def test_one_ledger_error_target_does_not_stop_the_others_either(monkeypatch, tmp_path, capsys):
    """The same multi-target rule for the IntentError shape: the middle target's renew is
    refused by the ledger (HTTP 500), the healthy ones are still renewed and saved,
    the run is red behind them."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    _multi_chains(fake)

    def transport(req):
        if req.full_url.endswith(f"/{I2}/renew"):
            return 500, b""
        return fake(req)

    t = _multi_targets_file(tmp_path, middle_hours=860.0)
    rc = LI.main(_renew_argv(t), transport=transport)
    err = capsys.readouterr().err
    assert rc == 1, err
    for dseq in (D1, D2, D3):
        assert dseq in err, err
    assert f"{D2}: ERROR" in err, err
    assert f"{D1}: RENEWED" in err and f"{D3}: RENEWED" in err, err
    saved = json.loads(t.read_text())
    assert saved["p1"]["intent_max_hours"] == math.ceil(800 + 720)
    assert saved["p3"]["intent_max_hours"] == math.ceil(800 + 720)


def test_a_must_extend_409_records_the_asked_hours_and_turns_red_at_the_cap(
    monkeypatch, tmp_path, capsys
):
    """Round 5: the 409 'must extend' proves the ledger already allows at least the
    ask, so the ask becomes the recorded value - stale recorded hours can no longer
    hide what the ledger allows. Below the cap that is still a measured pass (green);
    at the cap the canary is due for replacement, decided by the MEASURED lease age,
    and the run is red."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    latest = 29_600_000
    must_extend = json.dumps(
        {"detail": f"intent {I1} must extend: the ask is not above the current declaration"}
    ).encode()

    # ~800 h old, recorded hours stale at 800: the ask is 1520 h, below the cap.
    fake = Fake(renew=409)
    fake.bodies["renew"] = must_extend
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=800.0)
    assert LI.main(_renew_argv(t), transport=fake) == 0
    err = capsys.readouterr().err
    assert "NOTHING_TO_EXTEND" in err, err
    assert json.loads(t.read_text())["provider"]["intent_max_hours"] == math.ceil(800 + 720)

    # ~2100 h old, recorded hours stale at 2100: the ask is the cap itself, and the
    # 409 proves the intent is already declared to it with the margin used up.
    fake = Fake(renew=409)
    fake.bodies["renew"] = must_extend
    _chain(fake, D1, created=latest - int(2100 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=2100.0)
    assert LI.main(_renew_argv(t), transport=fake) == 1
    err = capsys.readouterr().err
    assert "DUE_FOR_REPLACEMENT" in err, err
    assert json.loads(t.read_text())["provider"]["intent_max_hours"] == LI.FLYNN_MAX_HOURS


def test_a_targets_save_failure_is_red_not_green(monkeypatch, tmp_path, capsys):
    """Round 7: a renewal that cannot be SAVED is not a pass. The write is a temp
    file renamed over the original, so a failed save leaves the original file
    untouched (a truncate-then-write would have rewritten it), and the run ends red
    with the failure named -- a green would re-measure the stale hours next run."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=800.0)
    before = t.read_text()

    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(LI.os, "replace", boom)
    rc = LI.main(_renew_argv(t), transport=fake)
    err = capsys.readouterr().err
    assert rc == 1, err
    assert "ERROR" in err and "save" in err.lower(), err
    assert t.read_text() == before, "a failed save must not truncate or change the file"
    assert not (t.parent / f"{t.name}.tmp").exists(), "the temp file must be cleaned up"


# The one renew decision, crossed: age x recorded hours x ledger answer (round 6).
# Every expected cell is written by hand from the rule: a lease at or past the cap is
# not renewable; a recorded declaration that still covers the measured age past the
# 72 h margin is left alone (no call); otherwise the ledger is asked for the measured
# age plus the 720 h horizon, clipped at the 2160 h cap -- a raise is RENEWED and
# recorded, and the 409 'must extend' (the ledger already allows at least the ask) is
# NOTHING_TO_EXTEND with the ask recorded, EXCEPT at the cap when the MEASURED age has
# used up the margin: that canary is DUE_FOR_REPLACEMENT, because no renewal can extend
# an intent declared to the wall -- and so is a successful RAISE to the cap made
# inside the margin (round 7): the raise is recorded, and the report comes now.
# The cells from 1440 h to 2087 h with a must-extend 409 are the old code's mistake:
# it read a cap-sized ask as the margin being used up.
RENEW_ONE_CROSS = [
    dict(
        row="age 100 h, nothing recorded, ledger raises",
        age_h=100,
        declared=0.0,
        answer="raised",
        expect=("RENEWED", 1, 820.0),
    ),
    dict(
        row="age 100 h, nothing recorded, 409 must extend",
        age_h=100,
        declared=0.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 820.0),
    ),
    dict(
        row="age 100 h, stale 160 h recorded, ledger raises",
        age_h=100,
        declared=160.0,
        answer="raised",
        expect=("RENEWED", 1, 820.0),
    ),
    dict(
        row="age 100 h, stale 160 h recorded, 409 must extend",
        age_h=100,
        declared=160.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 820.0),
    ),
    dict(
        row="age 100 h, declared to the cap, ledger raises",
        age_h=100,
        declared=2160.0,
        answer="raised",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 100 h, declared to the cap, 409 must extend",
        age_h=100,
        declared=2160.0,
        answer="must-extend",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 1439 h, ask 2159 h below the cap, nothing recorded, ledger raises",
        age_h=1439,
        declared=0.0,
        answer="raised",
        expect=("RENEWED", 1, 2159.0),
    ),
    dict(
        row="age 1439 h, ask 2159 h below the cap, nothing recorded, 409 must extend",
        age_h=1439,
        declared=0.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2159.0),
    ),
    dict(
        row="age 1439 h, stale 1400 h recorded, ledger raises",
        age_h=1439,
        declared=1400.0,
        answer="raised",
        expect=("RENEWED", 1, 2159.0),
    ),
    dict(
        row="age 1439 h, stale 1400 h recorded, 409 must extend",
        age_h=1439,
        declared=1400.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2159.0),
    ),
    dict(
        row="age 1439 h, declared to the cap, ledger raises",
        age_h=1439,
        declared=2160.0,
        answer="raised",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 1439 h, declared to the cap, 409 must extend",
        age_h=1439,
        declared=2160.0,
        answer="must-extend",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 1440 h, ask at the cap with 720 h left, nothing recorded, ledger raises",
        age_h=1440,
        declared=0.0,
        answer="raised",
        expect=("RENEWED", 1, 2160.0),
    ),
    dict(
        row="age 1440 h, ask at the cap with 720 h left, nothing recorded, 409 must extend",
        age_h=1440,
        declared=0.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2160.0),
    ),
    dict(
        row="age 1440 h, stale 1400 h recorded, ledger raises",
        age_h=1440,
        declared=1400.0,
        answer="raised",
        expect=("RENEWED", 1, 2160.0),
    ),
    dict(
        row="age 1440 h, stale 1400 h recorded, 409 must extend",
        age_h=1440,
        declared=1400.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2160.0),
    ),
    dict(
        row="age 1440 h, declared to the cap, ledger raises",
        age_h=1440,
        declared=2160.0,
        answer="raised",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 1440 h, declared to the cap, 409 must extend",
        age_h=1440,
        declared=2160.0,
        answer="must-extend",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 1500 h, 660 h left at the cap, nothing recorded, ledger raises",
        age_h=1500,
        declared=0.0,
        answer="raised",
        expect=("RENEWED", 1, 2160.0),
    ),
    dict(
        row="age 1500 h, 660 h left at the cap, nothing recorded, 409 must extend",
        age_h=1500,
        declared=0.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2160.0),
    ),
    dict(
        row="age 1500 h, stale 1400 h recorded, ledger raises",
        age_h=1500,
        declared=1400.0,
        answer="raised",
        expect=("RENEWED", 1, 2160.0),
    ),
    dict(
        row="age 1500 h, stale 1400 h recorded, 409 must extend",
        age_h=1500,
        declared=1400.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2160.0),
    ),
    dict(
        row="age 1500 h, declared to the cap, ledger raises",
        age_h=1500,
        declared=2160.0,
        answer="raised",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 1500 h, declared to the cap, 409 must extend",
        age_h=1500,
        declared=2160.0,
        answer="must-extend",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 2087 h, 73 h left, outside the margin, nothing recorded, ledger raises",
        age_h=2087,
        declared=0.0,
        answer="raised",
        expect=("RENEWED", 1, 2160.0),
    ),
    dict(
        row="age 2087 h, 73 h left, outside the margin, nothing recorded, 409 must extend",
        age_h=2087,
        declared=0.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2160.0),
    ),
    dict(
        row="age 2087 h, stale 2000 h recorded, ledger raises",
        age_h=2087,
        declared=2000.0,
        answer="raised",
        expect=("RENEWED", 1, 2160.0),
    ),
    dict(
        row="age 2087 h, stale 2000 h recorded, 409 must extend",
        age_h=2087,
        declared=2000.0,
        answer="must-extend",
        expect=("NOTHING_TO_EXTEND", 1, 2160.0),
    ),
    dict(
        row="age 2087 h, declared to the cap, ledger raises",
        age_h=2087,
        declared=2160.0,
        answer="raised",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 2087 h, declared to the cap, 409 must extend",
        age_h=2087,
        declared=2160.0,
        answer="must-extend",
        expect=("ALREADY_BOUND_SAME", 0, None),
    ),
    dict(
        row="age 2088 h, 72 h left, at the margin, nothing recorded, ledger raises",
        age_h=2088,
        declared=0.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2088 h, 72 h left, at the margin, nothing recorded, 409 must extend",
        age_h=2088,
        declared=0.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2088 h, stale 2000 h recorded, ledger raises",
        age_h=2088,
        declared=2000.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2088 h, stale 2000 h recorded, 409 must extend",
        age_h=2088,
        declared=2000.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2088 h, declared to the cap, ledger raises",
        age_h=2088,
        declared=2160.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2088 h, declared to the cap, 409 must extend",
        age_h=2088,
        declared=2160.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2100 h, 60 h left, inside the margin, nothing recorded, ledger raises",
        age_h=2100,
        declared=0.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2100 h, 60 h left, inside the margin, nothing recorded, 409 must extend",
        age_h=2100,
        declared=0.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2100 h, stale 2100 h recorded, ledger raises",
        age_h=2100,
        declared=2100.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2100 h, stale 2100 h recorded, 409 must extend",
        age_h=2100,
        declared=2100.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 1, 2160.0),
    ),
    dict(
        row="age 2100 h, declared to the cap, ledger raises",
        age_h=2100,
        declared=2160.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2100 h, declared to the cap, 409 must extend",
        age_h=2100,
        declared=2160.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2160 h, at the cap, nothing recorded, ledger raises",
        age_h=2160,
        declared=0.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2160 h, at the cap, nothing recorded, 409 must extend",
        age_h=2160,
        declared=0.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2160 h, stale 2100 h recorded, ledger raises",
        age_h=2160,
        declared=2100.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2160 h, stale 2100 h recorded, 409 must extend",
        age_h=2160,
        declared=2100.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2160 h, declared to the cap, ledger raises",
        age_h=2160,
        declared=2160.0,
        answer="raised",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
    dict(
        row="age 2160 h, declared to the cap, 409 must extend",
        age_h=2160,
        declared=2160.0,
        answer="must-extend",
        expect=("DUE_FOR_REPLACEMENT", 0, None),
    ),
]


def _renew_one_lease(fake: Fake, age_h: float) -> None:
    """One canary lease at the given age, for the RENEW_ONE_CROSS table.

    BLOCK_TIME_S (5.883 s) does not divide the hour, so the truncated block delta
    measures a hair BELOW the nominal age: at 2088 h that hair sits just OUTSIDE the
    72 h margin at the cap, and at 2160 h it keeps the lease renewable. Those two rows
    need the measured age AT the nominal (2088: at the margin; 2160: at the cap, the
    needs-replacement branch), so they take the next block.
    """
    blocks = int(age_h * 3600 / LI.BLOCK_TIME_S)
    if age_h in (2088, 2160):
        blocks += 1
    _chain(fake, D1, created=29_600_000 - blocks, latest=29_600_000)


@pytest.mark.parametrize("row", RENEW_ONE_CROSS, ids=[r["row"] for r in RENEW_ONE_CROSS])
def test_renew_one_maps_age_recorded_hours_and_answer_to_one_outcome(row):
    """Round 6: every cell of the cross table is written by hand from the rule above.
    The old code (which read a cap-sized ask as the margin being used up) fails
    exactly the 409 'must extend' cells from 1440 h to 2087 h, where the measured age
    still has more than the 72 h margin left at the cap."""
    fake = Fake()
    _renew_one_lease(fake, row["age_h"])
    if row["answer"] == "must-extend":
        fake.codes["renew"] = 409
        fake.bodies["renew"] = json.dumps(
            {"detail": f"intent {I1} must extend: the ask is not above the current declaration"}
        ).encode()
    outcome, detail, hours = LI.renew_one(
        ledger=LI.Ledger(SECRET, transport=fake),
        owner=CONSOLE2,
        dseq=D1,
        intent_id=I1,
        declared_hours=row["declared"],
        transport=fake,
        group_prefix="just-akash-canary",
        horizon_h=720.0,
        margin_h=72.0,
    )
    want_outcome, want_calls, want_hours = row["expect"]
    assert outcome == want_outcome, f"{row['row']}: {outcome} - {detail}"
    assert len(fake.flynn()) == want_calls, f"{row['row']}: {fake.flynn()}"
    assert hours == want_hours, f"{row['row']}: recorded {hours!r}, want {want_hours!r}"


def test_renew_refuses_a_lease_that_is_not_a_canary(monkeypatch, tmp_path):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    latest = 29_600_000
    _chain(
        fake,
        D3,
        created=latest - int(800 * 3600 / LI.BLOCK_TIME_S),
        latest=latest,
        group="flynn-qwen3-coder",
    )
    t = _targets_file(tmp_path, D3, max_hours=800)
    assert LI.main(_renew_argv(t), transport=fake) == 1 and fake.flynn() == []


def test_renew_is_inert_and_silent_without_the_secret(monkeypatch, tmp_path, capsys):
    fake = Fake()
    t = _targets_file(tmp_path, D1, max_hours=860)
    assert LI.main(_renew_argv(t), transport=fake) == 0
    assert fake.calls == []
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_renew_without_live_canaries_is_an_error_not_a_green(monkeypatch, tmp_path, capsys):
    # An empty target list with the switch on is not a measured pass (round 5):
    # ERROR, and the run is red behind it. There is nothing to read, so no call.
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    t = tmp_path / "targets.json"
    t.write_text(json.dumps({"provider": {"uri": "x.example.com", "dseq": D1, "live": False}}))
    assert LI.main(_renew_argv(t), transport=fake) == 1
    assert fake.calls == []
    err = capsys.readouterr().err
    assert "ERROR" in err and "no live canary" in err, err
    # and the same for a targets file with no entries at all:
    t2 = tmp_path / "empty.json"
    t2.write_text("{}")
    fake2 = Fake()
    assert LI.main(_renew_argv(t2), transport=fake2) == 1
    assert fake2.calls == []
    assert "ERROR" in capsys.readouterr().err


def test_renew_refuses_a_targets_dseq_that_is_not_plain_digits(monkeypatch, tmp_path):
    # The dseqs come from the targets file, not a shell word split: a crafted or broken
    # value is a refusal in the CLI, and it never reaches a command line (round 2 L1).
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    fake = Fake()
    t = tmp_path / "targets.json"
    t.write_text(
        json.dumps({"provider": {"uri": "x.example.com", "dseq": "90000x", "live": True}})
    )
    assert LI.main(_renew_argv(t), transport=fake) == 1
    assert fake.calls == []


def test_renew_a_missing_targets_file_is_a_refusal_not_an_empty_fleet(monkeypatch, tmp_path):
    # ABSENT INPUT IS NOT EVIDENCE OF HEALTH: an absent file is a refusal, never
    # "nothing to renew".
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(_renew_argv(tmp_path / "absent.json"), transport=Fake()) == 1


# ── Round 4: faults and outcomes, one per target, from a closed list ──────────────────────
#
# Every reader finding from round 4 is a row below: the input on the left, the expected
# outcome (the closed list) and greenness on the right. Each target starts as
# NOT_MEASURED and ends in exactly one outcome; the exit code and the report both come
# from one function over those outcomes, so a row states completely what happens.
# rc 0 = the step may end green; rc 1 = it must not. Ledger calls are requests to the
# ledger; the public chain reads are not counted.
#
# The renew path needs two green outcomes of its own, beyond the list's core:
# RENEWED -- a measured, confirmed raise, the new hours recorded next to the dseq --
# and NOTHING_TO_EXTEND -- the ledger's 409 'must extend' naming THIS intent: the current
# declaration already allows at least the ask, a measured pass, not an error. And
# ALREADY_BOUND_SAME is also the renew outcome for a bound intent that already covers
# the measured age with margin to spare (no call): the steady state of a healthy fleet,
# and it must be green, or a healthy canary fails the run every 30 minutes.

ABSENT = object()


def _targets_doc(
    *,
    live: bool = True,
    dseq: str = D1,
    intent_id: str | None = I1,
    max_hours: float | None = None,
) -> dict:
    """The one-provider targets document the renew rows run against."""
    entry: dict = {"uri": "canary.example.com", "dseq": dseq, "live": live}
    if intent_id:
        entry["intent_id"] = intent_id
    if max_hours is not None:
        entry["intent_max_hours"] = max_hours
    return {"provider": entry}


RENEW_FAULTS_AND_OUTCOMES = [
    dict(
        row="off switch: no call, no state read, green",
        mode="off",
        expect=(0, "OFF", 0, None),
    ),
    dict(
        row="no secret, default mode: inert and silent (unchanged)",
        secret=False,
        expect=(0, None, 0, None),
        silent=True,
    ),
    dict(
        row="switch on (enforce) with no secret: ERROR before the first call",
        mode="enforce",
        secret=False,
        expect=(1, "ERROR", 0, "secret"),
    ),
    dict(
        row="missing targets.json: ERROR, a refusal not an empty fleet",
        mode="enforce",
        targets=ABSENT,
        expect=(1, "ERROR", 0, None),
    ),
    dict(
        row="targets.json is []: ERROR, a wrong shape not an empty fleet",
        mode="enforce",
        targets="[]",
        expect=(1, "ERROR", 0, None),
    ),
    dict(
        row="targets.json is null: ERROR, a wrong shape not an empty fleet",
        mode="enforce",
        targets="null",
        expect=(1, "ERROR", 0, None),
    ),
    dict(
        row="a target entry that is not an object: ERROR, not silently skipped",
        mode="enforce",
        targets={"provider": ["not", "an", "object"]},
        expect=(1, "ERROR", 0, None),
    ),
    dict(
        row="the owner is not a Console wallet: ERROR before the first call",
        mode="enforce",
        owner="akash1notours",
        expect=(1, "ERROR", 0, None),
    ),
    dict(
        row="no live canary, switch on: ERROR, an empty target list is not a pass",
        mode="enforce",
        targets={"provider": {"uri": "x.example.com", "dseq": D1, "live": False}},
        expect=(1, "ERROR", 0, "no live canary"),
    ),
    dict(
        row="a missing live key: ERROR, a refusal not a silent skip",
        mode="enforce",
        targets={"provider": {"uri": "x.example.com", "dseq": D1, "intent_id": I1}},
        expect=(1, "ERROR", 0, "live key"),
    ),
    dict(
        row="a non-boolean live key: ERROR, a refusal not a silent skip",
        mode="enforce",
        targets={
            "provider": {
                "uri": "x.example.com",
                "dseq": D1,
                "live": "false",
                "intent_id": I1,
            }
        },
        expect=(1, "ERROR", 0, "live key"),
    ),
    dict(
        row="no intent id recorded: NO_INTENT_ID, reported, not green",
        mode="enforce",
        age_h=800,
        intent_id=None,
        expect=(1, "NO_INTENT_ID", 0, "no intent id recorded"),
    ),
    dict(
        row="age past the cap: DUE_FOR_REPLACEMENT, no ledger call",
        mode="enforce",
        age_h=2200,
        declared=2160.0,
        expect=(1, "DUE_FOR_REPLACEMENT", 0, "needs replacement"),
    ),
    dict(
        row="declared to the cap within the margin (~2100 h old): due now, no call",
        mode="enforce",
        age_h=2100,
        declared=2160.0,
        expect=(1, "DUE_FOR_REPLACEMENT", 0, "needs replacement"),
    ),
    dict(
        row="margin still there: ALREADY_BOUND_SAME, no ledger call",
        mode="enforce",
        age_h=800,
        declared=2160.0,
        expect=(0, "ALREADY_BOUND_SAME", 0, "still has"),
    ),
    dict(
        row="due renewal answered 200: RENEWED, the hours are recorded",
        mode="enforce",
        age_h=800,
        declared=860.0,
        expect=(0, "RENEWED", 1, None),
    ),
    dict(
        row=(
            "a raise to the cap inside the margin answered 200: "
            "DUE_FOR_REPLACEMENT, not RENEWED; the raise is recorded"
        ),
        mode="enforce",
        age_h=2100,
        declared=2100.0,
        expect=(1, "DUE_FOR_REPLACEMENT", 1, "needs replacement"),
        recorded=2160.0,
    ),
    dict(
        row="409 'must extend' naming the intent: NOTHING_TO_EXTEND, a measured pass",
        mode="enforce",
        age_h=800,
        declared=860.0,
        renew=(
            409,
            json.dumps(
                {
                    "detail": f"intent {I1} must extend: the ask is not above "
                    "the current declaration"
                }
            ).encode(),
        ),
        expect=(0, "NOTHING_TO_EXTEND", 1, "nothing to extend"),
    ),
    dict(
        row="409 'must extend' below the cap: NOTHING_TO_EXTEND stays green (the ask is recorded)",
        mode="enforce",
        age_h=800,
        declared=800.0,
        renew=(
            409,
            json.dumps(
                {
                    "detail": f"intent {I1} must extend: the ask is not above "
                    "the current declaration"
                }
            ).encode(),
        ),
        expect=(0, "NOTHING_TO_EXTEND", 1, "nothing to extend"),
    ),
    dict(
        row=(
            "409 'must extend' at the cap with stale recorded hours: "
            "DUE_FOR_REPLACEMENT, not green"
        ),
        mode="enforce",
        age_h=2100,
        declared=2100.0,
        renew=(
            409,
            json.dumps(
                {
                    "detail": f"intent {I1} must extend: the ask is not above "
                    "the current declaration"
                }
            ).encode(),
        ),
        expect=(1, "DUE_FOR_REPLACEMENT", 1, "cap"),
    ),
    dict(
        row=(
            "409 'must extend' at the cap with 660 h left (age 1500, no recorded hours): "
            "NOTHING_TO_EXTEND, the ask is recorded"
        ),
        mode="enforce",
        age_h=1500,
        renew=(
            409,
            json.dumps(
                {
                    "detail": f"intent {I1} must extend: the ask is not above "
                    "the current declaration"
                }
            ).encode(),
        ),
        expect=(0, "NOTHING_TO_EXTEND", 1, "nothing to extend"),
        recorded=2160.0,
    ),
    dict(
        row=(
            "409 'must extend' at the cap with 660 h left (age 1500, stale recorded hours): "
            "NOTHING_TO_EXTEND, the ask is recorded"
        ),
        mode="enforce",
        age_h=1500,
        declared=1400.0,
        renew=(
            409,
            json.dumps(
                {
                    "detail": f"intent {I1} must extend: the ask is not above "
                    "the current declaration"
                }
            ).encode(),
        ),
        expect=(0, "NOTHING_TO_EXTEND", 1, "nothing to extend"),
        recorded=2160.0,
    ),
    dict(
        row="409 'must extend' naming another intent: ERROR",
        mode="enforce",
        age_h=800,
        declared=860.0,
        renew=(
            409,
            json.dumps(
                {"detail": "intent 99999999-8888-7777-6666-555555555555 must extend"}
            ).encode(),
        ),
        expect=(1, "ERROR", 1, None),
    ),
    dict(
        row=(
            "409 'must extend' naming this id only inside a longer token: "
            "ERROR, the id is matched as a whole value"
        ),
        mode="enforce",
        age_h=800,
        declared=860.0,
        renew=(
            409,
            json.dumps(
                {
                    "detail": f"intent {I1}5 must extend: the ask is not above "
                    "the current declaration"
                }
            ).encode(),
        ),
        expect=(1, "ERROR", 1, None),
    ),
    dict(
        row="409 that is not 'must extend' (intent closed): ERROR",
        mode="enforce",
        age_h=800,
        declared=860.0,
        renew=(409, json.dumps({"detail": "intent is closed"}).encode()),
        expect=(1, "ERROR", 1, None),
    ),
    dict(
        row="ledger 500 in enforce: ERROR, visible",
        mode="enforce",
        age_h=800,
        declared=860.0,
        renew=(500, b""),
        expect=(1, "ERROR", 1, "500"),
    ),
    dict(
        row="ledger 500 in default mode: still not green (outcomes, not modes)",
        age_h=800,
        declared=860.0,
        renew=(500, b""),
        expect=(1, "ERROR", 1, "500"),
    ),
    dict(
        row="lease is not a canary group: ERROR before the first ledger call",
        mode="enforce",
        age_h=800,
        declared=800.0,
        group="flynn-qwen3-coder",
        expect=(1, "ERROR", 0, None),
    ),
    dict(
        row="targets dseq is not digits: ERROR, a refusal",
        mode="enforce",
        targets={"provider": {"uri": "x.example.com", "dseq": "90000x", "live": True}},
        expect=(1, "ERROR", 0, None),
    ),
    dict(
        row="intent_max_hours above the cap: ERROR before any call",
        mode="enforce",
        age_h=800,
        targets={
            "provider": {
                "uri": "x.example.com",
                "dseq": D1,
                "live": True,
                "intent_id": I1,
                "intent_max_hours": 99999.0,
            }
        },
        expect=(1, "ERROR", 0, "intent_max_hours"),
    ),
    dict(
        row="intent_max_hours not a number: ERROR before any call",
        mode="enforce",
        age_h=800,
        targets={
            "provider": {
                "uri": "x.example.com",
                "dseq": D1,
                "live": True,
                "intent_id": I1,
                "intent_max_hours": "bad",
            }
        },
        expect=(1, "ERROR", 0, "intent_max_hours"),
    ),
    dict(
        row="intent_max_hours negative: ERROR before any call",
        mode="enforce",
        age_h=800,
        targets={
            "provider": {
                "uri": "x.example.com",
                "dseq": D1,
                "live": True,
                "intent_id": I1,
                "intent_max_hours": -5.0,
            }
        },
        expect=(1, "ERROR", 0, "intent_max_hours"),
    ),
    dict(
        row="intent_max_hours not finite: ERROR before any call",
        mode="enforce",
        age_h=800,
        targets={
            "provider": {
                "uri": "x.example.com",
                "dseq": D1,
                "live": True,
                "intent_id": I1,
                "intent_max_hours": float("inf"),
            }
        },
        expect=(1, "ERROR", 0, "intent_max_hours"),
    ),
]

BIND_FAULTS_AND_OUTCOMES = [
    dict(
        row="bind 200: BOUND, green, the id may be recorded",
        bind=(200, b"{}"),
        expect=(0, "BOUND", True, False),
    ),
    dict(
        row="bind 409 naming this intent and this dseq: ALREADY_BOUND_SAME, no abandon",
        bind=(
            409,
            json.dumps({"detail": f"intent {IID} is already bound to 900001"}).encode(),
        ),
        expect=(0, "ALREADY_BOUND_SAME", True, False),
    ),
    dict(
        row="bind 409 naming the dseq but not the intent: ERROR, abandoned, not recorded",
        bind=(409, json.dumps({"detail": "intent already bound to 900001"}).encode()),
        expect=(1, "ERROR", True, True),
    ),
    dict(
        row="bind 409 naming the dseq and ANOTHER intent: ERROR, abandoned, not recorded",
        bind=(
            409,
            json.dumps(
                {"detail": "900001 is already bound to 99999999-8888-7777-6666-555555555555"}
            ).encode(),
        ),
        expect=(1, "ERROR", True, True),
    ),
    dict(
        row="bind 409 that does not say that: ERROR, abandoned, not recorded",
        bind=(409, b"{}"),
        expect=(1, "ERROR", True, True),
    ),
    dict(
        row="bind 500 in default mode: ERROR, abandoned, not recorded",
        bind=(500, b""),
        expect=(1, "ERROR", True, True),
    ),
    dict(
        row="non-canonical dseq: ERROR before the first call, abandoned",
        dseq="01",
        mode="enforce",
        expect=(1, "ERROR", False, True),
    ),
]


@pytest.mark.parametrize(
    "row", RENEW_FAULTS_AND_OUTCOMES, ids=[r["row"] for r in RENEW_FAULTS_AND_OUTCOMES]
)
def test_the_renew_fault_and_outcome_table(row, monkeypatch, tmp_path, capsys):
    fake = Fake()
    if row.get("secret", True):
        monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    if row.get("mode"):
        monkeypatch.setenv(LI.MODE_ENV, row["mode"])
    targets = row.get(
        "targets", _targets_doc(intent_id=row.get("intent_id", I1), max_hours=row.get("declared"))
    )
    t = tmp_path / "targets.json"
    if targets is not ABSENT:
        t.write_text(targets if isinstance(targets, str) else json.dumps(targets))
    if row.get("age_h") is not None:
        latest = 29_600_000
        _chain(
            fake,
            D1,
            created=latest - int(row["age_h"] * 3600 / LI.BLOCK_TIME_S),
            latest=latest,
            group=row.get("group", "just-akash-canary.09a75b4f3236"),
        )
    if row.get("renew") is not None:
        code, body = row["renew"]
        fake.codes["renew"] = code
        fake.bodies["renew"] = body
    rc = LI.main(
        [
            "renew",
            "--owner",
            row.get("owner", CONSOLE2),
            "--targets",
            str(t),
            "--horizon-hours",
            "720",
            "--margin-hours",
            "72",
        ],
        transport=fake,
    )
    err = capsys.readouterr().err
    rc_want, outcome, calls, text = row["expect"]
    assert rc == rc_want, f"{row['row']}: rc {rc}, want {rc_want}\n{err}"
    if outcome is not None:
        assert outcome in err, f"{row['row']}: {outcome!r} not in the report\n{err}"
    if text is not None:
        assert text in err, f"{row['row']}: {text!r} not in the report\n{err}"
    assert len(fake.flynn()) == calls, (
        f"{row['row']}: {len(fake.flynn())} ledger calls, want {calls}"
    )
    if row.get("recorded") is not None:
        saved = json.loads(t.read_text())
        assert saved["provider"]["intent_max_hours"] == row["recorded"], (
            f"{row['row']}: intent_max_hours "
            f"{saved['provider'].get('intent_max_hours')!r} recorded, "
            f"want {row['recorded']!r}\n{err}"
        )
    if row.get("silent"):
        assert err == "", f"{row['row']}: expected silence\n{err}"


@pytest.mark.parametrize(
    "row", BIND_FAULTS_AND_OUTCOMES, ids=[r["row"] for r in BIND_FAULTS_AND_OUTCOMES]
)
def test_the_bind_fault_and_outcome_table(row, monkeypatch, capsys):
    # A refused or failed bind must never be read as bound: it is ERROR in every mode, the
    # intent is abandoned, and only BOUND / ALREADY_BOUND_SAME may end green (round 4).
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    if row.get("mode"):
        monkeypatch.setenv(LI.MODE_ENV, row["mode"])
    fake = Fake()
    if row.get("bind") is not None:
        code, body = row["bind"]
        fake.codes["bind"] = code
        fake.bodies["bind"] = body
    dseq = row.get("dseq", "900001")
    rc = LI.main(["bind", "--id", IID, "--dseq", dseq], transport=fake)
    err = capsys.readouterr().err
    rc_want, outcome, bind_called, abandoned = row["expect"]
    assert rc == rc_want, f"{row['row']}: rc {rc}, want {rc_want}\n{err}"
    if outcome is not None:
        assert outcome in err, f"{row['row']}: {outcome!r} not in the report\n{err}"
    urls = [c["url"] for c in fake.flynn()]
    assert any(u.endswith("/bind") for u in urls) == bind_called, f"{row['row']}: {urls}"
    assert any(u.endswith("/close") for u in urls) == abandoned, f"{row['row']}: {urls}"


def test_the_outcomes_come_from_a_closed_list_and_one_function():
    """The exit code and the report both come from summarize() over the outcomes; only
    the named outcomes are green; every outcome the table expects is in the closed list."""
    assert LI.OFF in LI.GREEN_OUTCOMES
    assert LI.BOUND in LI.GREEN_OUTCOMES
    assert LI.ALREADY_BOUND_SAME in LI.GREEN_OUTCOMES
    assert LI.RENEWED in LI.GREEN_OUTCOMES
    assert LI.NOTHING_TO_EXTEND in LI.GREEN_OUTCOMES
    for outcome in (LI.NOT_MEASURED, LI.NO_INTENT_ID, LI.DUE_FOR_REPLACEMENT, LI.ERROR):
        assert outcome not in LI.GREEN_OUTCOMES
    known = set(LI.GREEN_OUTCOMES) | {
        LI.NOT_MEASURED,
        LI.NO_INTENT_ID,
        LI.DUE_FOR_REPLACEMENT,
        LI.ERROR,
    }
    for row in RENEW_FAULTS_AND_OUTCOMES + BIND_FAULTS_AND_OUTCOMES:
        # the sentinel (ABSENT) among the table values widens the row dicts, so the
        # expect tuple is cast back to its shape before it is indexed (pyright)
        expect = cast("tuple[int, object, object, object]", row["expect"])
        outcome = expect[1]
        assert outcome is None or (isinstance(outcome, str) and outcome in known)


def test_summarize_is_red_on_an_unmeasured_or_unknown_outcome():
    """The unknown-outcome test, calling summarize() directly: a target still
    NOT_MEASURED at the end is red, an outcome string nobody listed is red, a green
    names the targets it is green for, and an empty list names nothing -- red, never
    a green. A later change to a deny-list would show up here."""
    rc, lines = LI.summarize([(D1, LI.NOT_MEASURED, "the target was never measured")])
    assert rc == 1
    assert lines == [f"{D1}: NOT_MEASURED - the target was never measured"]
    rc, _ = LI.summarize([(D1, "SOME_UNLISTED_OUTCOME", "a future outcome")])
    assert rc == 1, "an outcome outside the closed list is never green"
    rc, lines = LI.summarize([(D1, LI.RENEWED, "raised")])
    assert rc == 0
    assert lines == [f"{D1}: RENEWED - raised"]
    rc, lines = LI.summarize([])
    assert rc == 1 and lines == [], "an empty list names nothing: red, never a green"


def test_backfill_a_failed_bind_and_abandon_keeps_the_bind_error_and_names_the_id(
    monkeypatch, capsys
):
    """Round 2 (M3): when the abandon after a failed bind ALSO fails, its error must not
    replace the bind error, and the leftover intent id must be named. The `bind` command
    already did this; backfill had the same gap."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake(bind=409, abandon=500)
    latest = 29_600_000
    _chain(fake, "900004", created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    assert (
        LI.main(
            ["backfill", "--owner", CONSOLE2, "--dseq", "900004", "--reason", "backfill"],
            transport=fake,
        )
        == 0
    )
    err = capsys.readouterr().err
    assert IID in err and "could not abandon" in err and "900004" in err


def test_the_canary_workflow_renews_on_every_run_not_only_on_deploy():
    """just-akash-v1x (a): the renew step has no `if:` gate, so a run that deploys nothing
    still runs it; whether an intent is raised is the command's call, off the targets
    state (missing, exceeded, or within the margin). It runs after the targets are
    (re-)resolved and before the collection."""
    doc = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/provider-canary.yml").read_text()
    )
    steps = doc["jobs"]["canary"]["steps"]
    names = [s.get("name", "") for s in steps]
    renew = [i for i, n in enumerate(names) if "renew" in n.lower()]
    assert len(renew) == 1, names
    step = steps[renew[0]]
    assert "if" not in step  # no deploy gate: a non-deploying run still runs this step
    run = step["run"]
    assert "just_akash.lease_intent renew" in run
    assert "targets.json" in run
    assert (
        names.index("Re-resolve targets after any deploy")
        < renew[0]
        < names.index("Collect from inside every deployment")
    )


def _canary_steps() -> dict:
    doc = yaml.safe_load(
        (Path(__file__).resolve().parents[1] / ".github/workflows/provider-canary.yml").read_text()
    )
    return {str(s.get("name", "")): s for s in doc["jobs"]["canary"]["steps"]}


def _canary_step(fragment: str) -> dict:
    steps = _canary_steps()
    for name, step in steps.items():
        if fragment.lower() in name.lower():
            return step
    raise AssertionError(f"no canary step matching {fragment!r}: {sorted(steps)}")


def test_the_renew_step_makes_no_ledger_call_unless_the_repository_variable_says_so():
    """Round 2 (A), tightened in round 4 (M1): the step's mode comes from a repository
    variable, default OFF. The gate is checked before the command can run, and the off
    branch leaves without it. An unset variable is the empty string, which maps to off,
    never to a live write. The assertion is on the WHOLE expression, and the exit 0 is
    tied to the off branch itself: an inverted default, or an exit 0 taken by another
    branch, would fail it (round 3's reader found the substring version could not)."""
    step = _canary_step("Renew the bound intent")
    expr = step.get("env", {}).get("JUST_AKASH_INTENT_MODE", "")
    assert expr == "${{ vars.CANARY_INTENT_RENEW == 'true' && 'enforce' || 'off' }}"
    run = step["run"]
    gate = run.index("JUST_AKASH_INTENT_MODE")
    cmd = run.index("lease_intent renew")
    assert gate < cmd, "the gate must be checked before the renew command can run"
    lines = run.splitlines()
    star = next(i for i, line in enumerate(lines) if line.strip().startswith("*)"))
    branch = []
    for line in lines[star + 1 :]:
        if line.strip() == ";;":
            break
        branch.append(line)
    assert "exit 0" in "\n".join(branch), "the off branch itself must leave without the command"
    assert "--targets targets.json" in run  # ids and dseqs come from the targets state


def test_a_missing_targets_json_fails_the_renew_step_visibly():
    """Round 2 (D), tightened in round 3 (A): absent input is not evidence of
    health, and it is no longer a quiet pass either: the branch exits non-zero.
    Round 2's continue-on-error made that red step a non-event for the run; the
    agreed design is that a renew error is visible AND fails the step (and the
    run), so nothing on the step may absorb the exit 1. Collect + Publish carry
    if: !cancelled(), so the telemetry is still published after the red step."""
    step = _canary_step("Renew the bound intent")
    assert not step.get("continue-on-error"), "a renew error must fail the step, not be absorbed"
    lines = step["run"].splitlines()
    i = next(k for k, line in enumerate(lines) if "if [ ! -f targets.json ]" in line)
    block = []
    for line in lines[i + 1 :]:
        if line.strip() == "fi":
            break
        block.append(line)
    block = "\n".join(block)
    assert "exit 1" in block, "the absent-file branch must fail the step"
    assert "exit 0" not in block, "...and not also pass it"


def test_renew_fails_closed_when_the_prior_state_cannot_be_fetched():
    """Round 7 (M4): a failed fetch of the prior state leaves the recorded intent ids
    UNKNOWN, not lost. A renew on unknown state would report every canary as having
    lost its id; instead the step makes no ledger call, says so, and fails the run,
    so the loss is visible the moment it happens (and the publish step keeps the
    ids, so the next run renews them)."""
    run = _canary_step("Renew the bound intent")["run"]
    gate = run.index("prior/STATUS")
    cmd = run.index("lease_intent renew")
    assert gate < cmd, "the prior-state check must run before the renew command"
    lines = run.splitlines()
    i = next(k for k, line in enumerate(lines) if "prior/STATUS" in line)
    block = []
    for line in lines[i + 1 :]:
        if line.strip() == "fi":
            break
        block.append(line)
    block = "\n".join(block)
    assert "exit 1" in block, "unknown prior state must fail the step and the run"
    assert "exit 0" not in block, "...and not also pass it"


def test_a_failed_fetch_keeps_the_recorded_intent_ids_at_publish(tmp_path):
    """Round 7 (M4): a run whose prior-state fetch failed starts from {} and would
    publish canary-targets.json WITHOUT the recorded intent ids the branch still
    has: every later renew would fail (NO_INTENT_ID) until someone restored them by
    hand. The publish merges them back from the branch for the SAME dseq -- a
    replaced lease has a new dseq, so its old id is never resurrected -- and says
    so."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "keep_intent_state",
        Path(__file__).resolve().parents[1] / ".github" / "scripts" / "keep_intent_state.py",
    )
    assert spec and spec.loader, "keep_intent_state.py not importable"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    branch = tmp_path / "branch.json"
    branch.write_text(
        json.dumps(
            {
                "p1": {
                    "uri": "a.example.com",
                    "dseq": D1,
                    "live": True,
                    "intent_id": I1,
                    "intent_max_hours": 2160.0,
                },
                "p2": {
                    "uri": "b.example.com",
                    "dseq": D2,
                    "live": True,
                    "intent_id": I2,
                    "intent_max_hours": 720.0,
                },
            }
        )
    )
    incoming = tmp_path / "targets.json"
    # the run's targets lost both ids (prior fetch failed); p2 was replaced (new dseq)
    incoming.write_text(
        json.dumps(
            {
                "p1": {"uri": "a.example.com", "dseq": D1, "live": True},
                "p2": {"uri": "b.example.com", "dseq": "900004", "live": True},
            }
        )
    )
    kept = mod.merge_intent_state(str(incoming), str(branch))
    doc = json.loads(incoming.read_text())
    assert doc["p1"]["intent_id"] == I1
    assert doc["p1"]["intent_max_hours"] == 2160.0
    assert "intent_id" not in doc["p2"] and "intent_max_hours" not in doc["p2"]
    assert kept, "the preservation must be said"
    assert json.loads(branch.read_text())["p1"]["intent_id"] == I1  # branch untouched
    # a run that still has the ids is left alone (no overwrite of newer state)
    incoming.write_text(
        json.dumps(
            {
                "p1": {
                    "uri": "a.example.com",
                    "dseq": D1,
                    "live": True,
                    "intent_id": I1,
                    "intent_max_hours": 720.0,
                }
            }
        )
    )
    assert mod.merge_intent_state(str(incoming), str(branch)) == []
    assert json.loads(incoming.read_text())["p1"]["intent_max_hours"] == 720.0


def _keep_mod():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "keep_intent_state",
        Path(__file__).resolve().parents[1] / ".github" / "scripts" / "keep_intent_state.py",
    )
    assert spec and spec.loader, "keep_intent_state.py not importable"
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _branch_two(tmp_path):
    branch = tmp_path / "branch.json"
    branch.write_text(
        json.dumps(
            {
                "p1": {
                    "uri": "a.example.com",
                    "dseq": D1,
                    "live": True,
                    "intent_id": I1,
                    "intent_max_hours": 2160.0,
                },
                "p2": {
                    "uri": "b.example.com",
                    "dseq": D2,
                    "live": True,
                    "intent_id": I2,
                    "intent_max_hours": 720.0,
                },
            }
        )
    )
    return branch


def test_an_unobserved_canary_keeps_its_dseq_and_intent_after_a_failed_fetch(tmp_path):
    """Round 8 (Claude B1 at 1d7a0dfe): after a failed fetch a canary the run could not
    observe is written with an EMPTY dseq. Empty means "not observed", not "replaced":
    its dseq, intent id and hours come back from the branch, so the next good run still
    matches the lease. A different, non-empty dseq is still a replaced lease."""
    mod = _keep_mod()
    branch = _branch_two(tmp_path)
    incoming = tmp_path / "targets.json"
    incoming.write_text(
        json.dumps(
            {
                "p1": {"uri": "", "dseq": "", "live": False},
                "p2": {"uri": "b.example.com", "dseq": "900004", "live": True},
            }
        )
    )
    kept = mod.merge_intent_state(str(incoming), str(branch))
    doc = json.loads(incoming.read_text())
    assert doc["p1"]["dseq"] == D1
    assert doc["p1"]["intent_id"] == I1
    assert doc["p1"]["intent_max_hours"] == 2160.0
    assert "intent_id" not in doc["p2"]
    assert any("p1" in k for k in kept)


def test_empty_run_targets_keep_every_branch_entry(tmp_path):
    """Round 8 (same root): if the run's targets are {} (the fetch failed and the
    targets step wrote nothing), publishing must not overwrite every recorded id:
    the branch's entries are kept whole."""
    mod = _keep_mod()
    branch = _branch_two(tmp_path)
    incoming = tmp_path / "targets.json"
    incoming.write_text("{}")
    kept = mod.merge_intent_state(str(incoming), str(branch))
    doc = json.loads(incoming.read_text())
    assert doc == json.loads(branch.read_text())
    assert kept


def test_a_canary_needing_replacement_or_a_lost_id_reaches_a_warning_and_the_summary():
    """Round 2 (M2): both non-fatal reports must leave the green-run log and land as a
    ::warning:: and a step summary, like every other refusal in this job."""
    run = _canary_step("Renew the bound intent")["run"]
    for marker in ("needs replacement", "no intent id recorded"):
        assert marker in run
    assert "::warning::" in run and "GITHUB_STEP_SUMMARY" in run


def test_a_renew_error_fails_the_step_and_the_run_but_not_the_collection():
    """Round 3 (A): the agreed design replaces round 2's continue-on-error. A renew
    error must be visible AND fail the step: the command's rc is captured so the
    ledger answer is read, lands on an ::error line, and is the step's exit code,
    so the run is red behind it. The collection is never lost to a red renew:
    Collect + Publish carry if: !cancelled(), which runs them after a failed step
    (but not after a cancel), so the telemetry this job exists to publish is
    published."""
    steps = _canary_steps()
    renew = steps["Renew the bound intent for every live canary"]
    assert not renew.get("continue-on-error"), "a renew error must fail the step and the run"
    run = renew["run"]
    assert "|| rc=" in run, "the command's rc is captured so the ledger answer is read"
    assert "::error::" in run, "the failure must leave an error line"
    assert 'exit "$rc"' in run, "the captured rc must be the step's exit code"
    for name in ("Collect from inside every deployment", "Publish to the telemetry branch"):
        # `${{ !cancelled() }}`: the bare `!cancelled()` would be an unknown YAML tag
        # to the parser these tests use, so the condition wears its expression form.
        assert steps[name].get("if") == "${{ !cancelled() }}"


def test_the_deploy_step_records_the_bound_intent_id_next_to_the_dseq():
    """Round 2: renew raises an intent in place and needs its id, but the ledger has no
    read-by-dseq. The id therefore lives next to the dseq in targets.json, the state the
    workflow already carries between runs, written by the deploy step that binds it.
    The three live leases have no recorded id yet: they predate this, and renew stops
    for them with a clear per-dseq line until the id is recovered from the run log."""
    deploy = _canary_step("Deploy canaries")
    after_bind = deploy["run"][deploy["run"].index("lease_intent bind") :]
    assert "intent_id" in after_bind, "the bound id must be recorded after a successful bind"
    assert "intent_max_hours" in after_bind
    # and the file it is recorded in is the one renew reads and publish carries on:
    assert "targets.json" in _canary_step("Renew the bound intent")["run"]
    publish = _canary_step("Publish to the telemetry branch")
    assert publish.get("env", {}).get("SRC_TARGETS") == "targets.json"


def test_a_refused_bind_is_never_recorded_in_the_deploy_step():
    """Round 4 (B1): a refused or failed bind must never be persisted as a bound intent.
    The bind's rc is the guard, and the record lives in the branch a refusal does not
    take: the refusal warns and abandons (inside the command), the elif records. A
    refusal that exited 0 would fall into the record and carry the abandoned id from
    run to run as if it were bound."""
    run = _canary_step("Deploy canaries")["run"]
    line = next(ln for ln in run.splitlines() if "lease_intent bind" in ln)
    assert "! uv run" in line, "the bind's rc must guard the record: a refusal must not take it"
    bind_at = run.index("lease_intent bind")
    record_at = run.index("intent_id", bind_at)
    assert "elif" in run[bind_at:record_at], (
        "the record must sit in the else-branch of the bind guard"
    )


def test_a_missing_owner_fails_the_renew_step_visibly_when_renew_is_enabled():
    """Round 4 (B3.1): with the switch on, the step has committed to renewal. An owner
    it cannot read is not a quiet pass: ::error + exit 1, so the run is red behind
    Collect + Publish (if: !cancelled()) instead of green with nothing measured."""
    step = _canary_step("Renew the bound intent")
    lines = step["run"].splitlines()
    i = next(k for k, line in enumerate(lines) if '[ -z "$owner" ]' in line)
    block = []
    for line in lines[i + 1 :]:
        if line.strip() == "fi":
            break
        block.append(line)
    block = "\n".join(block)
    assert "exit 1" in block, "an enabled renew that measured nothing must fail the step"
    assert "exit 0" not in block
    assert "::error::" in block


def test_the_renew_texts_state_that_an_error_fails_the_step_and_the_run():
    """Round 4 (M2): round 3 removed continue-on-error, but two texts still said a renew
    error is 'never the run' -- and the invariants table is what a reader sees before
    setting the variable. The texts state the behaviour: the step and the run fail."""
    root = Path(__file__).resolve().parents[1]
    inv = (root / ".github" / "scripts" / "check_repo_invariants.py").read_text()
    start = inv.index('"CANARY_INTENT_RENEW"')
    end = inv.index("\n    ),", start)
    entry = inv[start:end]
    assert "never the run" not in entry
    assert "continue-on-error" not in entry
    assert "fails the step and the run" in entry
    cl = (root / "CHANGELOG.md").read_text()
    i = cl.index("CANARY_INTENT_RENEW")
    line = cl[i : cl.index("\n", i)]
    assert "never the run" not in line
    assert "fails the step and the run" in line


def test_the_merge_main_operation_checks_the_branch_diff_with_three_dots():
    """Round 2 (B3): before the merge, `git diff origin/main HEAD` also contains the
    reverse of main's new commits, so the patch-ids differ even for a clean merge.
    Three dots diff against the merge base, which the merge does not move."""
    op = (
        Path(__file__).resolve().parents[1]
        / ".flynn"
        / "factory"
        / "maintenance"
        / "merge-main"
        / "OPERATION.md"
    ).read_text()
    assert "origin/main...HEAD" in op
    assert "git diff origin/main HEAD" not in op


def test_a_redirect_is_never_followed_with_the_bearer_token():
    """CodeRabbit on #457: urllib's default handler would re-send Authorization to a target the
    https guard never checked, and a redirected 200 would read as success."""
    import http.server
    import threading

    seen: list[str] = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            seen.append(self.path)
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def do_GET(self):  # noqa: N802
            seen.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = __import__("urllib.request").request.Request(
            f"http://127.0.0.1:{srv.server_port}/bind",
            data=b"{}",
            method="POST",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        status, _ = LI._urlopen(req)
    finally:
        srv.shutdown()
    assert status == 302 and seen == ["/bind"], "the redirect target must never be requested"
