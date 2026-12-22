"""Deploy is owned-only by default (just-akash-nke, GA D-20261222-111/113).

Owner rule: our workloads take bids only from our own providers. Before anything is created,
a deploy refuses any preferred or backup provider not in OWNED_PROVIDERS, and with no allowlist
the auction is restricted to OWNED_PROVIDERS, so a non-owned bid is FOREIGN and rejected.
The one opt-out, --allow-third-party-providers, admits ONLY the ci_only providers of the CI
runner registry, ONLY for a non-GPU SDL, and NEVER for a Flynn wallet or an account that
cannot be resolved (fail closed). An SDL whose GPU count cannot be read counts as GPU.
"""

from __future__ import annotations

import logging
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
    assert STRANGER in str(err.value)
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


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_the_opt_out_admits_a_ci_only_provider_for_a_cpu_deploy_loudly(
    MockAPI, mock_time, tmp_path, monkeypatch, caplog
):
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, providers=H4I, bids=(HURRICANE,))
    with caplog.at_level(logging.WARNING):
        result = deploy(
            sdl_path=str(sdl),
            bid_wait=10,
            bid_wait_retry=10,
            backup_providers=[HURRICANE],
            allow_third_party_providers=True,
        )
    assert result["provider"] == HURRICANE
    assert any(
        "THIRD-PARTY" in r.getMessage()
        and HURRICANE in r.getMessage()
        and r.levelno >= logging.WARNING
        for r in caplog.records
    )


@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_the_opt_out_never_admits_a_provider_outside_the_ci_only_set(
    MockAPI, mock_time, tmp_path, monkeypatch
):
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, providers=H4I)
    with pytest.raises(RuntimeError, match="ci_only") as err:
        deploy(
            sdl_path=str(sdl),
            bid_wait=10,
            bid_wait_retry=10,
            backup_providers=[STRANGER],
            allow_third_party_providers=True,
        )
    assert STRANGER in str(err.value)
    client.create_deployment.assert_not_called()


@pytest.mark.parametrize("account", [CONSOLE_3, None])
@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_the_opt_out_is_refused_for_a_flynn_or_unresolved_account(
    MockAPI, mock_time, tmp_path, monkeypatch, account
):
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, account=account, providers=H4I)
    with pytest.raises(RuntimeError, match="--allow-third-party-providers"):
        deploy(
            sdl_path=str(sdl),
            bid_wait=10,
            bid_wait_retry=10,
            backup_providers=[FALLBACK_1],
            allow_third_party_providers=True,
        )
    client.create_deployment.assert_not_called()


@pytest.mark.parametrize("sdl_text", [GPU_SDL, "services: [unclosed"])
@patch("just_akash.deploy.time")
@patch("just_akash.deploy.AkashConsoleAPI")
def test_the_opt_out_is_refused_for_a_gpu_or_unreadable_sdl(
    MockAPI, mock_time, tmp_path, monkeypatch, sdl_text
):
    client, sdl = _run(MockAPI, mock_time, tmp_path, monkeypatch, providers=H4I, sdl_text=sdl_text)
    with pytest.raises((RuntimeError, ValueError)) as err:
        deploy(
            sdl_path=str(sdl),
            bid_wait=10,
            bid_wait_retry=10,
            backup_providers=[FALLBACK_1],
            allow_third_party_providers=True,
        )
    if sdl_text == GPU_SDL:
        assert "GPU" in str(err.value)
    # An SDL that cannot be parsed makes the run confidential (_confidential), so the reason is
    # withheld from the message; what matters is that nothing was created.
    client.create_deployment.assert_not_called()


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


def test_b1_the_opt_out_is_refused_when_the_quiet_recheck_swaps_onto_a_flynn_wallet(
    monkeypatch, tmp_path
):
    created: list[str] = []
    sdl = _swap(
        monkeypatch,
        tmp_path,
        _QClient(OTHER, created),
        _QClient(CONSOLE_2, created),
        providers=H4I,
    )
    with pytest.raises(RuntimeError, match="--allow-third-party-providers"):
        deploy(
            sdl_path=sdl,
            bid_wait=2,
            bid_wait_retry=3,
            backup_providers=[FALLBACK_1],
            allow_third_party_providers=True,
        )
    assert created == []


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


@pytest.mark.parametrize("module", ["smoke_providers", "runner_probe"])
def test_b2_in_repo_callers_pass_the_opt_out_only_for_a_ci_only_provider(module):
    import importlib
    import inspect

    mod = importlib.import_module(f"just_akash.{module}")
    assert mod._owned_policy_flags(HURRICANE) == ["--allow-third-party-providers"]
    assert mod._owned_policy_flags(H4I) == []
    assert mod._owned_policy_flags(STRANGER) == []
    assert "_owned_policy_flags(provider)" in inspect.getsource(mod._deploy)


_POLICY_MARKERS = (
    "_enforce_owned_providers",
    "_refuse_opt_out_account",
    "_refuse_gpu_opt_out",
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


def test_szc_runner_pool_deploy_carries_the_opt_out_flag():
    # just-akash-szc: the pool's candidate list (PREFERRED_CANDIDATES / FALLBACK_CANDIDATES) can
    # carry the CI runner registry's ci_only third parties, which the nke owned-only default
    # refuses before create. The pool's deploy must therefore pass --allow-third-party-providers,
    # so a ci_only candidate is nameable. deploy.py still admits only CI_ONLY_PROVIDERS, never a
    # GPU SDL, and refuses a Flynn or unresolvable wallet, so passing it always is safe.
    import pathlib

    import yaml

    doc = yaml.safe_load(
        (pathlib.Path(__file__).parents[1] / ".github/workflows" / "runner-pool.yml").read_text()
    )
    steps = doc["jobs"]["pool"]["steps"]
    provision = next(s for s in steps if s.get("id") == "provision")
    body = provision["run"]

    # This is the candidate-built deploy: PROV_ARGS is assembled from the two candidate lists.
    assert "for p in $PREFERRED_CANDIDATES" in body
    assert "for p in $FALLBACK_CANDIDATES" in body
    assert "PROV_ARGS+=(--provider" in body
    assert "PROV_ARGS+=(--backup-provider" in body

    # The pool has exactly one deploy call; it expands the candidate-built PROV_ARGS.
    assert body.count('"${JA[@]}" deploy') == 1
    start = body.index('"${JA[@]}" deploy')
    end = body.index(" 2>&1", start)
    invocation = body[start:end]
    assert "${PROV_ARGS[@]}" in invocation, "the deploy must use the candidate-built PROV_ARGS"
    assert "--allow-third-party-providers" in invocation, (
        "the pool deploy must pass --allow-third-party-providers: its PREFERRED/FALLBACK "
        "candidates can be ci_only third parties, which the nke owned-only default would "
        "refuse before create (just-akash-szc)"
    )


# --- claude read of 75638a75, N1: the GPU count must not net to zero or skip a profile -----------


def _gpu_sdl(compute_yaml: str) -> str:
    return "profiles:\n  compute:\n" + compute_yaml


@pytest.mark.parametrize(
    "compute_yaml",
    [
        # 1 + -1 nets to 0 and would pass the opt-out's no-GPU check.
        "    a:\n      resources:\n        gpu:\n          units: 1\n"
        "    b:\n      resources:\n        gpu:\n          units: -1\n",
        # A negative count alone, and as a string.
        "    a:\n      resources:\n        gpu:\n          units: -2\n",
        '    a:\n      resources:\n        gpu:\n          units: "-1"\n',
        # A compute profile written as a list was skipped, i.e. counted 0.
        "    a:\n      - resources:\n          gpu:\n            units: 1\n",
    ],
    ids=["nets_to_zero", "negative", "negative_string", "list_profile"],
)
def test_the_gpu_count_refuses_negative_units_and_non_mapping_profiles(compute_yaml):
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=_gpu_sdl(compute_yaml))


def test_the_gpu_count_still_reads_a_plain_cpu_and_gpu_sdl():
    cpu_only = "    a:\n      resources:\n        cpu:\n          units: 1\n"
    assert deploy_mod._sdl_gpu_units(text=_gpu_sdl(cpu_only)) == 0
    two = "    a:\n      resources:\n        gpu:\n          units: 2\n"
    assert deploy_mod._sdl_gpu_units(text=_gpu_sdl(two)) == 2


# --- claude delta read of 21850003, F1: duplicate keys and repeated merge keys ---------------
# PyYAML keeps the LAST of two duplicate keys (or two '<<' merges); js-yaml keeps the first or
# throws. Where parsers disagree, the count must not pick a side: refuse.


@pytest.mark.parametrize(
    "sdl_text",
    [
        "profiles:\n  compute:\n    a:\n      resources:\n"
        "        gpu:\n          units: 1\n        gpu:\n          units: 0\n",
        "g: &g\n  gpu:\n    units: 1\nz: &z\n  gpu:\n    units: 0\n"
        "profiles:\n  compute:\n    a:\n      resources:\n        <<: *g\n        <<: *z\n",
        "profiles:\n  compute:\n    a:\n      resources:\n        gpu:\n"
        "          units: 1\n          units: 0\n",
        "profiles:\n  compute:\n    a:\n      resources: {}\n  compute:\n    b: {}\n",
    ],
    ids=["duplicate_gpu", "two_merge_keys", "duplicate_units", "duplicate_compute"],
)
def test_the_gpu_count_refuses_duplicate_and_repeated_merge_keys(sdl_text):
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=sdl_text)


# --- claude delta read of d29d8a56 (BLOCK B1): keys equal in Python but not as text -------------
# PyYAML (YAML 1.1) reads yes/on/true as the same bool, 1/0x1 as the same int, null/~ as None,
# so two such profile names collapse and the GPU one can vanish; js-yaml (YAML 1.2) keeps
# yes and on as two strings. Fix the class: every mapping key must be a plain string.


@pytest.mark.parametrize(
    "names",
    [("yes", "on"), ("yes", "true"), ("1", "0x1"), ("null", "~")],
    ids=["yes_on", "yes_true", "int_spellings", "null_spellings"],
)
def test_the_gpu_count_refuses_keys_that_collapse_in_pyyaml(names):
    first, second = names
    sdl_text = (
        "profiles:\n  compute:\n"
        f"    {first}:\n      resources:\n        gpu:\n          units: 1\n"
        f"    {second}:\n      resources:\n        cpu:\n          units: 1\n"
    )
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=sdl_text)


@pytest.mark.parametrize("key", ["yes", "1", "null", "[a, b]"])
def test_the_gpu_count_refuses_a_lone_non_string_key(key):
    sdl_text = "profiles:\n  compute:\n" + f"    {key}:\n      resources:\n        cpu: {{}}\n"
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=sdl_text)


def test_the_repo_sdls_still_count(tmp_path):
    import pathlib

    from just_akash import runner_probe

    root = pathlib.Path(__file__).resolve().parent.parent / "sdl"
    files = sorted(root.glob("*.yaml"))
    assert files, "no SDL under sdl/"
    for f in files:
        if f == runner_probe.SDL_TEMPLATE:
            # A template ({{CPU}} ...), never deployed as is: count what render_sdl writes.
            text = runner_probe.render_sdl(
                tmp_path / "probe.yaml",
                cpu="1",
                memory="1Gi",
                storage="1Gi",
                org="org",
                token="",
                label="x",
            ).read_text(encoding="utf-8")
        else:
            text = f.read_text(encoding="utf-8")
        assert deploy_mod._sdl_gpu_units(text=text) >= 0, f.name
    quoted = "profiles:\n  compute:\n    'yes':\n      resources:\n        cpu: {}\n"
    assert deploy_mod._sdl_gpu_units(text=quoted) == 0


# --- claude read of 3662b0fc (BLOCK B1, B2): the opt-out counts only a YAML subset -------------
# PyYAML and js-yaml disagree on U+0085/U+2028/U+2029 (a line break to one, text to the
# other), on a non-specific '!' tag on '<<', and on '__proto__'. GA option (a): refuse every
# explicit tag, directive, anchor, alias, merge key and those breaks, so what is counted and
# what the Console reads are the same document by construction.


@pytest.mark.parametrize("brk", ["\u0085", "\u2028", "\u2029"], ids=["nel", "ls", "ps"])
def test_the_gpu_count_refuses_breaks_the_parsers_disagree_on(brk):
    sdl_text = (
        "profiles:\n  compute:\n    web:\n      resources:\n"
        "        cpu: {units: 1}\n"
        f'        #{brk}        note: "\n'
        '        gpu:\n          units: 1\n        # "\n'
    )
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=sdl_text)


@pytest.mark.parametrize(
    "sdl_text",
    [
        'profiles:\n  compute:\n    {! "<<": {resources: {gpu: {units: 1}}}}\n',
        "profiles:\n  compute:\n    ! <<: {resources: {gpu: {units: 1}}}\n",
        "profiles:\n  compute:\n    a:\n      resources: !!map {}\n",
        "%YAML 1.1\n---\nprofiles: {}\n",
        "g: &g {units: 1}\nprofiles:\n  compute:\n    a:\n      resources:\n        gpu: *g\n",
        "g: &g\n  gpu: {units: 1}\n"
        "profiles:\n  compute:\n    a:\n      resources:\n        <<: *g\n",
        "profiles:\n  compute:\n    a:\n      resources:\n        __proto__: {gpu: {units: 1}}\n",
    ],
    ids=[
        "bang_merge_flow",
        "bang_merge_block",
        "explicit_tag",
        "directive",
        "alias",
        "merge",
        "proto",
    ],
)
def test_the_gpu_count_refuses_tags_anchors_merges_and_proto(sdl_text):
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=sdl_text)


def test_the_gpu_count_still_reads_unicode_in_comments_and_quoted_keys():
    sdl_text = (
        "# a note \u2014 with \u26a0 in a comment\n"
        "profiles:\n  compute:\n    'web':\n      resources:\n"
        '        "gpu":\n          units: 1\n'
    )
    assert deploy_mod._sdl_gpu_units(text=sdl_text) == 1


# --- GA ruling D-20261222-233 (option a): an allowlist of characters, tokens and unit text -----


@pytest.mark.parametrize(
    "bad",
    ["a\rb", "\ufeff", "\x07", "\t", "\x00", "\x1b"],
    ids=["lone_cr", "late_bom", "bel", "tab", "nul", "esc"],
)
def test_the_gpu_count_refuses_characters_outside_the_allowlist(bad):
    sdl_text = (
        f"# note {bad}\nprofiles:\n  compute:\n    a:\n      resources:\n        cpu: {{}}\n"
    )
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=sdl_text)


def test_the_gpu_count_takes_crlf_and_a_leading_bom():
    sdl_text = (
        "profiles:\n  compute:\n    a:\n      resources:\n        gpu:\n          units: 1\n"
    )
    assert deploy_mod._sdl_gpu_units(text=sdl_text.replace("\n", "\r\n")) == 1
    assert deploy_mod._sdl_gpu_units(text="\ufeff" + sdl_text) == 1


def test_the_gpu_count_refuses_more_than_one_document():
    one = "profiles:\n  compute:\n    a:\n      resources:\n        cpu: {}\n"
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=one + "---\n" + one)


@pytest.mark.parametrize(
    "units",
    ["010", '"1"', "'1'", "1_0", "0x1", "+1", "1.0", "\uff11", "1e0", "00"],
    ids=[
        "octal",
        "dquoted",
        "squoted",
        "underscore",
        "hex",
        "plus",
        "float",
        "fullwidth",
        "exp",
        "double_zero",
    ],
)
def test_gpu_units_must_be_a_plain_ascii_decimal(units):
    sdl_text = (
        "profiles:\n  compute:\n    a:\n      resources:\n"
        f"        gpu:\n          units: {units}\n"
    )
    with pytest.raises(ValueError):
        deploy_mod._sdl_gpu_units(text=sdl_text)


@pytest.mark.parametrize("units,count", [("0", 0), ("1", 1), ("16", 16)])
def test_gpu_units_plain_decimals_still_count(units, count):
    sdl_text = (
        "profiles:\n  compute:\n    a:\n      resources:\n"
        f"        gpu:\n          units: {units}\n"
    )
    assert deploy_mod._sdl_gpu_units(text=sdl_text) == count


def test_the_opt_out_gate_runs_on_the_bytes_submitted():
    """D-233 (4): the last gate runs after the charter stamp, on the content create sends.
    The run stamp and env injection happen inside _prepare_sdl_content, before both gates."""
    import inspect

    src = inspect.getsource(deploy_mod.deploy)
    stamp = src.index("sdl_content, _stamped = _stamp_charter_or_refuse(")
    final_gate = src.index("_gate_opt_out_content(sdl_content", stamp)
    create = src.index("client.create_deployment(sdl_content", final_gate)
    assert stamp < final_gate < create
    assert src.count("sdl_content =") == src[:final_gate].count("sdl_content =")
