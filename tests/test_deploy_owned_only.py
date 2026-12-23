"""Deploy is owned-only (just-akash-nke, GA D-20261222-111/113, D-20261222-244).

Owner rule: our workloads take bids only from our own providers. Before anything is created,
a deploy refuses any preferred or backup provider not in OWNED_PROVIDERS, and with no allowlist
the auction is restricted to OWNED_PROVIDERS, so a non-owned bid is FOREIGN and rejected.
--allow-third-party-providers is DISABLED: it refuses always, before anything is created,
until just-akash-at3 counts and submits the same canonical SDL text (GA D-20261222-244, the
D-233 stop rule: four reads each found PyYAML and js-yaml disagreeing on what an SDL asks for).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from just_akash import deploy as deploy_mod
from just_akash import owned_providers as op
from just_akash.deploy import deploy
from tests.test_deploy import SDL_YAML, _make_bid, _time_mock

H4I = "akash1hgulk6aekakqzc0v6wukrd3dy9n90f5gkl4ezk"
H6I = "akash1aaul837r7en7hpk9wv2svg8u78fdq0t2j2e82z"
HURRICANE = "akash15tl6v6gd0nte0syyxnv57zmmspgju4c3xfmdhk"  # pragma: allowlist secret
FALLBACK_1 = "akash1s3hq36mpas4nmkqasn7fgwhs9968cgl3u5esnw"  # ci_only third party
STRANGER = "akash16yr3wxt97ae045a06kr3ycde9srcgpg8syjxxm"  # third party, not ci_only
CONSOLE_3 = "akash14n4rkmz64rn0tey0r5g07l8q5x0fh2h4hu44kt"  # Flynn
OURS_CI = "akash1rja3y2ctj3tzmesvh0zfhzzx95rfjw405hwt8d"  # a resolved, non-Flynn account

GPU_SDL = (
    SDL_YAML
    + """
profiles:
  compute:
    web:
      resources:
        cpu:
          units: 1
        gpu:
          units: 1
          attributes:
            vendor:
              nvidia:
"""
)


def _run(
    MockAPI,
    mock_time,
    tmp_path,
    monkeypatch,
    *,
    account=OURS_CI,
    providers=None,
    bids=(H4I,),
    sdl_text=SDL_YAML,
):
    monkeypatch.setenv("AKASH_API_KEY", "test-key")
    monkeypatch.delenv("AKASH_PROVIDERS_BACKUP", raising=False)
    if providers is None:
        monkeypatch.delenv("AKASH_PROVIDERS", raising=False)
    else:
        monkeypatch.setenv("AKASH_PROVIDERS", providers)
    monkeypatch.setattr(deploy_mod, "_wallet_account", lambda wallet, client: account)
    sdl = tmp_path / "sdl.yaml"
    sdl.write_text(sdl_text)
    client = MockAPI.return_value
    client.create_deployment.return_value = {"dseq": "12345", "manifest": "abc"}
    client.get_bids.return_value = [_make_bid(p, 50 + i) for i, p in enumerate(bids)]
    client.create_lease.return_value = {"data": {"lease": "created"}}
    mock_time.time.side_effect = _time_mock()
    mock_time.sleep.return_value = None
    return client, sdl


def test_the_ci_only_set_is_the_runner_registrys_third_parties():
    assert {
        "akash1s3hq36mpas4nmkqasn7fgwhs9968cgl3u5esnw",
        "akash1ggfvyhr9sar4uxjs4hth3p4kzrwk7lysnenj3g",
        HURRICANE,
        "akash19zzh7whjt4vfwxd5wtj3tjtyatnpntfhldshd8",
    } == set(op.CI_ONLY_PROVIDERS)
    assert not set(op.CI_ONLY_PROVIDERS) & set(op.OWNED_PROVIDERS)


@pytest.mark.parametrize("tier", ["preferred", "backup"])
@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_a_non_owned_provider_in_either_tier_is_refused_before_create(
    MockAPI, mock_time, tmp_path, monkeypatch, tier
):
    client, sdl = _run(
        MockAPI,
        mock_time,
        tmp_path,
        monkeypatch,
        providers=H4I if tier == "backup" else f"{H4I},{STRANGER}",
    )
    kw: dict[str, Any] = {"backup_providers": [STRANGER]} if tier == "backup" else {}
    with pytest.raises(RuntimeError, match="not one of our own providers") as err:
        deploy(sdl_path=str(sdl), bid_wait=10, bid_wait_retry=10, **kw)
    msg = str(err.value)
    # The refusal lists no full address: count, position, shortened form only (GA D-20261223-126).
    assert STRANGER not in msg, msg
    assert "1 provider(s)" in msg and "first refused at position 2 of the input list" in msg
    assert f"{STRANGER[:10]}…{STRANGER[-4:]}" in msg
    client.create_deployment.assert_not_called()


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_with_no_allowlist_a_third_party_bid_is_rejected(
    MockAPI, mock_time, tmp_path, monkeypatch
):
    # Only a stranger bids (cheaper than anyone): the auction must not lease it.
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, bids=(STRANGER,))
    with pytest.raises((RuntimeError, SystemExit)):
        deploy(sdl_path=str(sdl), bid_wait=10, bid_wait_retry=10)
    client.create_lease.assert_not_called()


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_with_no_allowlist_an_owned_bid_still_deploys(MockAPI, mock_time, tmp_path, monkeypatch):
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, bids=(STRANGER, H6I))
    result = deploy(sdl_path=str(sdl), bid_wait=10, bid_wait_retry=10)
    assert result["provider"] == H6I


def test_the_cli_takes_the_opt_out_flag():
    import inspect

    assert "allow_third_party_providers" in inspect.signature(deploy).parameters
    src = inspect.getsource(deploy_mod.deploy_main)
    assert "--allow-third-party-providers" in src


# --- claude-minimax read of ac5b2a9e (BLOCK): B1, B2, N6, and the conftest footgun -------------

from tests.test_flynn_wallets_require_allowlist import (  # noqa: E402
    CONSOLE_2,
    OTHER,
    _QClient,
    _Stop,
    _swap,
)


def test_b1_with_no_named_allowlist_a_swap_onto_a_flynn_wallet_is_still_refused(
    monkeypatch, tmp_path
):
    created: list[str] = []
    sdl = _swap(monkeypatch, tmp_path, _QClient(OTHER, created), _QClient(CONSOLE_2, created))
    with pytest.raises(RuntimeError, match="No provider allowlist"):
        deploy(sdl_path=sdl, bid_wait=2, bid_wait_retry=3)
    assert created == []


def test_b1_a_swap_between_non_flynn_wallets_still_creates_owned_only(monkeypatch, tmp_path):
    created: list[str] = []
    sdl = _swap(monkeypatch, tmp_path, _QClient(OTHER, created), _QClient(OURS_CI, created))
    with pytest.raises(_Stop):
        deploy(sdl_path=sdl, bid_wait=2, bid_wait_retry=3)
    assert created == [OURS_CI]


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_n6_select_emptiest_never_probes_a_foreign_provider(
    MockAPI, mock_time, tmp_path, monkeypatch
):
    seen: list[list[str]] = []
    monkeypatch.setattr(
        deploy_mod,
        "capacity_by_provider",
        lambda providers, *a, **k: seen.append(list(providers)) or {},
    )
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, bids=(STRANGER, H4I))
    deploy(sdl_path=str(sdl), bid_wait=10, bid_wait_retry=10, select="emptiest")
    assert seen and all(STRANGER not in s for s in seen), seen


_POLICY_MARKERS = (
    "_enforce_owned_providers",
    "named_allowlist",
    "allow_third_party_providers=True",
    "allow_third_party_providers = True",
    "--allow-third-party-providers",
)


def test_every_module_that_exercises_the_policy_runs_it_for_real():
    # conftest passes the policy through for legacy auction tests; a module written to test
    # the policy must be listed, or its assertions would pass vacuously.
    import pathlib

    from tests import conftest

    here = pathlib.Path(__file__).parent
    users = {
        p.stem for p in here.rglob("test_*.py") if any(m in p.read_text() for m in _POLICY_MARKERS)
    }
    assert users <= set(conftest._OWNED_POLICY_MODULES), users - set(
        conftest._OWNED_POLICY_MODULES
    )


def test_n6_both_emptiest_capacity_probes_go_through_the_eligible_filter():
    # Round-2 delta read: the late-arrival probe (fallback window) still probed FOREIGN bidders.
    import inspect

    src = inspect.getsource(deploy_mod)
    # Exactly two probes: the first fetch filters directly; the fallback window's "late" list is
    # built from the same filter (its literal call is pinned by test_emptiest_coverage...).
    assert src.count("capacity_by_provider(") == 2
    assert "capacity_by_provider(_eligible_bidders(bids, preferred, backup))" in src
    assert "for pr in _eligible_bidders(bids, preferred, backup) if pr not in _capacity" in src
    assert "_capacity.update(capacity_by_provider(late))" in src
    bids = [_make_bid(STRANGER, 1), _make_bid(H4I, 2), _make_bid(HURRICANE, 3)]
    assert deploy_mod._eligible_bidders(bids, [H4I], []) == [H4I]
    assert deploy_mod._eligible_bidders(bids, [H4I], [HURRICANE]) == [H4I, HURRICANE]


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_n6_a_late_stranger_bid_in_the_fallback_window_is_never_probed(
    MockAPI, mock_time, tmp_path, monkeypatch
):
    # CodeRabbit thread: the source-text pin above cannot prove the runtime path.
    # The late snapshot is only reached when the FIRST evaluation returns COLLECTING:
    # the one owned bidder present in the collection window bids with a closed state,
    # so it is rejected and the auction keeps polling. Only in the fallback window do
    # the stranger and the second owned bidder H6I first appear — the late probe must
    # fetch capacity for H6I and never for the stranger.
    seen: list[list[str]] = []
    monkeypatch.setattr(
        deploy_mod,
        "capacity_by_provider",
        lambda providers, *a, **k: seen.append(list(providers)) or {},
    )
    client, sdl = _run(
        MockAPI, mock_time, tmp_path, monkeypatch, providers=f"{H4I},{H6I}", bids=()
    )
    polls = {"n": 0}

    def _bids(_dseq):
        polls["n"] += 1
        if polls["n"] <= 5:
            # The collection window runs exactly 5 polls under _time_mock (each poll
            # consumes two ticks of the +1 clock). Our owned H4I is the only bidder
            # but its bid is closed, so the first evaluation returns COLLECTING.
            return [{**_make_bid(H4I, 51), "state": "closed"}]
        # Fallback window: H4I's bid turns open, and the stranger plus the second
        # owned bidder H6I appear for the first time.
        return [_make_bid(H4I, 51), _make_bid(STRANGER, 1), _make_bid(H6I, 60)]

    client.get_bids.side_effect = _bids
    result = deploy(sdl_path=str(sdl), bid_wait=10, bid_wait_retry=15, select="emptiest")
    assert result["provider"] in (H4I, H6I), result
    # Two probes: the initial snapshot (the owned H4I present at the first evaluation)
    # and the late-arrival probe for the bidder that first appeared in the fallback.
    assert seen[0] == [H4I], seen
    assert len(seen) >= 2, "the late block did not run: no second capacity probe"
    assert H6I in seen[1], seen
    assert all(STRANGER not in s for s in seen), seen


# --- GA ruling D-20261222-244: the D-233 stop rule, the opt-out refuses always ----------------


@pytest.mark.parametrize(
    "providers,backup,sdl_text",
    [
        (H4I, None, SDL_YAML),
        (H4I, [FALLBACK_1], SDL_YAML),
        (None, None, SDL_YAML),
        (H4I, None, GPU_SDL),
    ],
    ids=["owned_only", "ci_only_backup", "no_allowlist", "gpu"],
)
@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_the_opt_out_refuses_always_before_anything_is_created(
    MockAPI, mock_time, tmp_path, monkeypatch, providers, backup, sdl_text
):
    client, sdl = _run(
        MockAPI, mock_time, tmp_path, monkeypatch, providers=providers, sdl_text=sdl_text
    )
    MockAPI.reset_mock()
    with pytest.raises(RuntimeError, match="just-akash-at3") as err:
        deploy(
            sdl_path=str(sdl),
            bid_wait=10,
            bid_wait_retry=10,
            backup_providers=backup,
            allow_third_party_providers=True,
        )
    assert "--allow-third-party-providers" in str(err.value)
    assert MockAPI.call_count == 0, "no Console client is made, so nothing can be created"
    client.create_deployment.assert_not_called()


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_a_ci_only_provider_is_refused_like_any_third_party(
    MockAPI, mock_time, tmp_path, monkeypatch
):
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, providers=H4I)
    with pytest.raises(RuntimeError, match="not one of our own providers") as err:
        deploy(sdl_path=str(sdl), bid_wait=10, bid_wait_retry=10, backup_providers=[FALLBACK_1])
    msg = str(err.value)
    assert FALLBACK_1 not in msg, msg
    assert "first refused at position 2 of the input list" in msg
    assert f"{FALLBACK_1[:10]}…{FALLBACK_1[-4:]}" in msg
    client.create_deployment.assert_not_called()


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
@pytest.mark.parametrize("case", ["opt_out_flag", "ci_only_backup"])
def test_a_policy_refusal_emits_config_error(
    MockAPI, mock_time, tmp_path, monkeypatch, capsys, case
):
    # The reader's N5 on 27b39cd4: with no typed code, runner-pool.yml retried the refusal 3
    # times as "unclassified" and reported PROVIDER_CAPACITY, a market cause. CONFIG_ERROR is
    # in the workflow's list, so the run stops at once and names the right remedy.
    import json

    monkeypatch.setenv("AKASH_DIAGNOSTICS", "json")
    _client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, providers=H4I)
    capsys.readouterr()
    with pytest.raises(RuntimeError):
        if case == "opt_out_flag":
            deploy(
                sdl_path=str(sdl), bid_wait=10, bid_wait_retry=10, allow_third_party_providers=True
            )
        else:
            deploy(
                sdl_path=str(sdl), bid_wait=10, bid_wait_retry=10, backup_providers=[FALLBACK_1]
            )
    events = []
    for line in capsys.readouterr().err.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "akash-diag":
            events.append(event)
    codes = [e.get("code") for e in events]
    assert codes == ["CONFIG_ERROR"], codes
    assert events[0].get("level") == "error"
    # GA on 19:35Z: name what caused it, so the run shows which candidate to fix.
    context = events[0].get("context") or {}
    if case == "ci_only_backup":
        # No full address in the context either: the first refused one, shortened.
        assert context.get("provider") == f"{FALLBACK_1[:10]}…{FALLBACK_1[-4:]}", context
        assert context.get("refused_providers") == 1, context
    else:
        assert context.get("option") == "--allow-third-party-providers", context


def test_runner_pool_fails_at_once_on_config_error():
    # GA on 19:35Z: a policy refusal fails the pool at once, without the three retries.
    # In the attempt loop, CONFIG_ERROR is in the typed-code arm, which exits 1; the
    # unclassified fall-through (the one that retries) is only for unknown codes.
    import pathlib

    text = (
        pathlib.Path(__file__).resolve().parents[1] / ".github/workflows/runner-pool.yml"
    ).read_text()
    lines = text.splitlines()
    arm = next(
        i
        for i, line in enumerate(lines)
        if "CONFIG_ERROR" in line and line.strip().endswith(")") and "|" in line
    )
    body = []
    for line in lines[arm + 1 :]:
        if line.strip() == ";;":
            break
        body.append(line.strip())
    assert any(b.endswith("exit 1") for b in body), body
    assert not any(b.endswith("continue") for b in body), body


def test_the_gpu_counting_code_is_gone():
    for name in ("_sdl_gpu_units", "_gate_opt_out_content", "_refuse_gpu_opt_out"):
        assert not hasattr(deploy_mod, name), name


@pytest.mark.parametrize("module", ["smoke_providers", "runner_probe"])
def test_in_repo_callers_no_longer_pass_the_opt_out(module):
    import importlib
    import inspect

    src = inspect.getsource(importlib.import_module(f"just_akash.{module}"))
    assert "--allow-third-party-providers" not in src
    assert "_owned_policy_flags" not in src


def test_szc_reverted_the_runner_pool_deploy_does_not_pass_the_opt_out():
    # D-20261222-244: with the flag refusing always, passing it would fail every pool deploy.
    # The pool is owned-only until just-akash-at3; a ci_only candidate is refused before create.
    import pathlib

    import yaml

    doc = yaml.safe_load(
        (pathlib.Path(__file__).parents[1] / ".github/workflows" / "runner-pool.yml").read_text()
    )
    steps = doc["jobs"]["pool"]["steps"]
    body = next(s for s in steps if s.get("id") == "provision")["run"]
    assert body.count('"${JA[@]}" deploy') == 1
    start = body.index('"${JA[@]}" deploy')
    invocation = body[start : body.index(" 2>&1", start)]
    assert "${PROV_ARGS[@]}" in invocation
    assert "--allow-third-party-providers" not in invocation
