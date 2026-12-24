"""Flynn openmix-h2l7: just_akash/lease_intent.py records WHY a canary lease exists.

A fake transport stands in for the network, so the request shapes, the modes and the secret
handling are what is tested. No test reaches Keycloak, Flynn or the chain.
"""

from __future__ import annotations

import json
import math
import urllib.parse
from pathlib import Path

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
            return self.codes["renew"], b"{}"
        if url.endswith("/bind"):
            return self.codes["bind"], b"{}"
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


def test_enforce_without_the_secret_refuses_create_only(monkeypatch):
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(CREATE, transport=Fake()) == 1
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


def test_the_close_plane_ends_the_intent_after_a_verified_close():
    """close_orphans calls the ledger AFTER the read-back proves the close, never before."""
    import inspect

    from just_akash import close_orphans

    src = inspect.getsource(close_orphans.run)
    assert src.index("TERMINAL_DEPLOYMENT_STATES") < src.index("lease_intent.close_quietly")


def test_a_failed_bind_abandons_the_intent_even_in_warn_mode(monkeypatch):
    """CodeRabbit on #457: a requested intent left behind can never be closed by dseq."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake(bind=409)
    assert LI.main(["bind", "--id", IID, "--dseq", "1789100636167"], transport=fake) == 0
    urls = [c["url"] for c in fake.flynn()]
    assert urls[0].endswith("/bind") and urls[-1].endswith(f"/api/v1/lease-intents/{IID}/close")
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(["bind", "--id", IID, "--dseq", "1789100636167"], transport=Fake(bind=409)) == 1


# ── renew: raise the bound intent in place, only when it is due (just-akash-v1x) ─────────

# Synthetic dseqs and a synthetic intent id: no real lease id may live in a test of this
# public repo.
D1, D2, D3 = "900001", "900002", "900003"
I1 = "aaaa1111-2222-3333-4444-555555555555"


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


def test_renew_a_409_is_nothing_to_extend_not_an_error(monkeypatch, tmp_path, capsys):
    # The ledger answers 409 ('must extend') when the ask is not above what is already
    # allowed: log one line, leave the state alone, rc 0.
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake(renew=409)
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=860)
    assert LI.main(_renew_argv(t), transport=fake) == 0
    err = capsys.readouterr().err
    assert "nothing to extend" in err and D1 in err
    assert json.loads(t.read_text())["provider"]["intent_max_hours"] == 860.0


def test_renew_a_ledger_error_is_visible_and_fails_in_enforce(monkeypatch, tmp_path, capsys):
    # Round 2: any answer other than 409 is an error -- visible, and failing (the step
    # runs in enforce mode when enabled). The dseq and the answer are named.
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake(renew=500)
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, max_hours=860)
    monkeypatch.setenv(LI.MODE_ENV, "enforce")
    assert LI.main(_renew_argv(t), transport=fake) == 1
    err = capsys.readouterr().err
    assert D1 in err and "renew" in err and "500" in err
    monkeypatch.setenv(LI.MODE_ENV, "warn")
    capsys.readouterr()
    assert LI.main(_renew_argv(t), transport=fake) == 0


def test_renew_a_lost_intent_id_stops_with_a_clear_line_and_no_calls(
    monkeypatch, tmp_path, capsys
):
    """Round 2: the ledger has no read-by-dseq, so a lease without a recorded id is
    stopped for -- no close, no create, not even a chain read -- and named."""
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D1, intent_id=None)
    assert LI.main(_renew_argv(t), transport=fake) == 0
    assert fake.calls == []
    err = capsys.readouterr().err
    assert "no intent id recorded" in err and D1 in err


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


def test_renew_a_canary_at_the_cap_is_reported_needing_replacement_not_renewed(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D2, created=latest - int(2200 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = _targets_file(tmp_path, D2, max_hours=2160)
    assert LI.main(_renew_argv(t), transport=fake) == 0  # a report is not a ledger failure
    assert fake.flynn() == []  # nothing raised, nothing closed
    err = capsys.readouterr().err
    assert "needs replacement" in err and D2 in err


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


def test_renew_without_live_canaries_does_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(LI.SECRET_ENV, SECRET)
    fake = Fake()
    latest = 29_600_000
    _chain(fake, D1, created=latest - int(800 * 3600 / LI.BLOCK_TIME_S), latest=latest)
    t = tmp_path / "targets.json"
    t.write_text(json.dumps({"provider": {"uri": "x.example.com", "dseq": D1, "live": False}}))
    assert LI.main(_renew_argv(t), transport=fake) == 0
    assert fake.calls == []
    assert "nothing to renew" in capsys.readouterr().err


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
    """Round 2 (A): the step's mode comes from a repository variable, default OFF. The
    gate is checked before the command can run, and the off branch leaves without it.
    An unset variable is the empty string, which maps to off, never to a live write."""
    step = _canary_step("Renew the bound intent")
    expr = step.get("env", {}).get("JUST_AKASH_INTENT_MODE", "")
    assert "vars.CANARY_INTENT_RENEW" in expr
    assert "'off'" in expr
    run = step["run"]
    gate = run.index("JUST_AKASH_INTENT_MODE")
    cmd = run.index("lease_intent renew")
    assert gate < cmd, "the gate must be checked before the renew command can run"
    assert "exit 0" in run[gate:cmd], "the off branch must leave without the command"
    assert "--targets targets.json" in run  # ids and dseqs come from the targets state


def test_a_missing_targets_json_fails_the_renew_step_visibly():
    """Round 2 (D), tightened in round 3 (A): absent input is not evidence of
    health, and it is no longer a quiet pass either: the branch exits non-zero.
    Round 2's continue-on-error made that red step a non-event for the run; the
    agreed design is that a renew error is visible AND fails the step (and the
    run), so nothing on the step may absorb the exit 1. Collect + Publish carry
    if: always(), so the telemetry is still published after the red step."""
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
    Collect + Publish carry if: always(), which runs them after a failed step,
    so the telemetry this job exists to publish is published."""
    steps = _canary_steps()
    renew = steps["Renew the bound intent for every live canary"]
    assert not renew.get("continue-on-error"), "a renew error must fail the step and the run"
    run = renew["run"]
    assert "|| rc=" in run, "the command's rc is captured so the ledger answer is read"
    assert "::error::" in run, "the failure must leave an error line"
    assert 'exit "$rc"' in run, "the captured rc must be the step's exit code"
    for name in ("Collect from inside every deployment", "Publish to the telemetry branch"):
        assert steps[name].get("if") == "always()"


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
