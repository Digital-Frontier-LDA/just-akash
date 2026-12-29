"""Bid-probe: pinning, verdict classification, and the metric contract.

The metric tests are not decoration. The per-cluster alert multiplies by a
`skipped == bool 0` factor, so if `just_akash_bidprobe_skipped` is ever absent
for a pair the alert evaluates to an empty vector and CANNOT page — the failure
is silent and looks exactly like health. That contract is asserted here.
"""

from __future__ import annotations

from typing import Any

import pytest

from just_akash.bid_probe import (
    GPU_PROBE_MODELS,
    M_PAIR_TS,
    M_RESULT,
    M_SKIPPED,
    OUTCOME_BID,
    OUTCOME_ERROR,
    OUTCOME_INDEX_LAG,
    OUTCOME_NO_BID,
    OUTCOME_NO_BID_UNVERIFIED,
    OUTCOME_NO_CREDIT,
    OUTCOME_NO_GPU_CAPACITY,
    PROVIDERS,
    SCENARIOS,
    ProbeRecord,
    ProviderTarget,
    eligible_pairs,
    inject_placement_attributes,
    render_prom,
    run_probe,
)

ONIDC = next(p for p in PROVIDERS if p.cluster == "onidc")
HETZNER = next(p for p in PROVIDERS if p.cluster == "hetzner_hel")


# --------------------------------------------------------------------------
# Eligibility — a cluster's probe must never ask for hardware it does not have
# --------------------------------------------------------------------------


def test_only_the_gpu_clusters_are_asked_about_gpu():
    gpu = {p.cluster for p, s in eligible_pairs() if s.name == "gpu"}
    # Not porto_h6i or oni_h6i: both sell GPUs only 4 or 8 per pod and refuse
    # the 1-GPU scenario on purpose (see the notes on their ProviderTargets).
    # porto has no GPUs.
    assert gpu == {"onidc"}


def test_porto_h6i_mirrors_its_in_cluster_capabilities():
    # CLUSTER_CAPABILITIES["porto_h6i"] in the autobidder repo is
    # {cpu, gpu, persistent-beta3}; nodeport is on every provider (#257). No
    # ip-lease (no ip-operator) and no gpu-supply (onidc's pricing shape).
    # gpu is left out deliberately: the autobidder's GPU-units gate (4,8 per
    # pod) refuses the 1-GPU order from these wallets, so it would page on
    # every run. The in-cluster probe, which the gate exempts, covers it.
    pairs = {s.name for p, s in eligible_pairs() if p.cluster == "porto_h6i"}
    assert pairs == {"cpu", "persistent-beta3", "nodeport"}


def test_oni_h6i_mirrors_its_in_cluster_capabilities():
    # porto_h6i's twin: CLUSTER_CAPABILITIES["oni_h6i"] is {cpu, gpu,
    # persistent-beta3}, plus nodeport (#257), minus gpu for the same 4,8
    # GPU-units gate. No ip-lease: `ipoperator: false`, signed
    # capabilities/ip-lease=false.
    pairs = {s.name for p, s in eligible_pairs() if p.cluster == "oni_h6i"}
    assert pairs == {"cpu", "persistent-beta3", "nodeport"}


def test_porto_is_asked_about_ip_lease():
    # CLUSTER_CAPABILITIES["porto"] is {cpu, persistent-beta3}, written before
    # porto's ip-operator went in (2026-12-08, `ipoperator: true` in
    # akash-providers-IaC, signed capabilities/ip-lease=true). This list says
    # what a cluster is EXPECTED to serve, so leaving ip-lease out would make
    # the probe blind to porto losing it. No gpu: the site has none.
    pairs = {s.name for p, s in eligible_pairs() if p.cluster == "porto"}
    assert pairs == {"cpu", "persistent-beta3", "ip-lease", "nodeport"}


def test_hetzner_is_not_asked_about_ip_lease():
    pairs = {(p.cluster, s.name) for p, s in eligible_pairs()}
    assert ("hetzner_hel", "ip-lease") not in pairs
    assert ("hetzner_hel", "cpu") in pairs


def test_every_provider_has_pinning_attributes():
    # An unpinned order loses the 20-bid cap race and reads as a false NO-BID.
    for p in PROVIDERS:
        assert p.attributes, f"{p.cluster} has no placement attributes"


def test_pinning_attributes_are_unique_per_provider():
    seen = {}
    for p in PROVIDERS:
        key = tuple(sorted(p.attributes.items()))
        assert key not in seen, (
            f"{p.cluster} and {seen[key]} share placement attributes — an order "
            "pinned with them could be bid on by either, so a NO-BID would be "
            "attributed to the wrong provider"
        )
        seen[key] = p.cluster


def test_no_pin_is_satisfied_by_another_providers_pin():
    # Unique is not enough: a provider matches every attribute it HAS, so if
    # A's pin is a subset of B's, B is eligible for all of A's orders. That is
    # exactly what porto did to onidc's pin before `city` was added
    # (both are region=eu-west, hosting-provider=oni).
    for a in PROVIDERS:
        for b in PROVIDERS:
            if a is b:
                continue
            assert not a.attributes.items() <= b.attributes.items(), (
                f"{b.cluster} carries every attribute of {a.cluster}'s pin, so it "
                f"can bid on {a.cluster}'s probe orders"
            )


def test_onidc_pin_excludes_porto_by_city():
    # porto is on chain with every location attribute of onidc's pin but the
    # city, so onidc's orders must keep carrying the city that tells the two
    # apart. (The general on-chain check below covers this too; this one names
    # the case that first went wrong.)
    porto_on_chain = {
        "region": "eu-west",
        "organization": "digital frontier",
        "hosting-provider": "oni",
        "city": "OPO",
    }
    assert ONIDC.attributes["city"] == "LIS"
    assert not ONIDC.attributes.items() <= porto_on_chain.items()


# What each of OUR providers has SIGNED by the audit authority, for the keys any
# pin uses. Read 2026-12-29 from
# https://api.akashnet.net/akash/audit/v1/audit/attributes/<owner>/list
# (auditor sdl_validate.AUDIT_AUTHORITY_ADDRESS). Signed values, not the
# provider's self-declared ones: Console probe orders carry signedBy, so only a
# signed attribute can admit a provider to an order.
#
# ⛔ THE PIN TESTS ABOVE COMPARE PINS ONLY WITH EACH OTHER, AND THAT MISSED A REAL
# COLLISION. onidc's pin (eu-west, oni, LIS) was a subset of oni_h6i's attributes
# from the day oni_h6i was audited, but oni_h6i was not in PROVIDERS, so no pin
# test could see it, and every onidc probe order drew oni_h6i's bid. A provider
# matches every attribute it HAS, probed by us or not, so the question is asked
# of the chain here, for every provider we run.
ON_CHAIN_PIN_ATTRIBUTES: dict[str, dict[str, str]] = {
    "alphavps": {
        "region": "eu-east",
        "organization": "digital frontier",
        "hosting-provider": "alphavps",
        "city": "SOF",
        "hardware-disk": "nvme",
    },
    "onidc": {
        "region": "eu-west",
        "organization": "digital frontier",
        "hosting-provider": "oni",
        "city": "LIS",
        "hardware-disk": "nvme",
    },
    "hetzner_hel": {
        "region": "eu-north",
        "organization": "digital frontier",
        "hosting-provider": "hetzner",
        "city": "HEL",
        "hardware-disk": "nvme",
    },
    "porto_h6i": {
        "region": "eu-west",
        "organization": "digital frontier",
        "hosting-provider": "oni",
        "city": "OPO",
        "hardware-disk": "ssd",
    },
    "porto": {
        "region": "eu-west",
        "organization": "digital frontier",
        "hosting-provider": "oni",
        "city": "OPO",
        "hardware-disk": "nvme",
    },
    "oni_h6i": {
        "region": "eu-west",
        "organization": "digital frontier",
        "hosting-provider": "oni",
        "city": "LIS",
        "hardware-disk": "ssd",
    },
}


def test_every_probed_provider_has_an_on_chain_record():
    missing = {p.cluster for p in PROVIDERS} - set(ON_CHAIN_PIN_ATTRIBUTES)
    assert not missing, (
        f"{sorted(missing)} probed without a record of its signed attributes: "
        "read them from the audit endpoint and add them to ON_CHAIN_PIN_ATTRIBUTES"
    )


def test_every_pin_uses_only_attributes_its_provider_has_signed():
    # An unsigned key fails the order's signedBy clause, so the provider would
    # decline every probe order and read as a NO-BID on every run.
    for p in PROVIDERS:
        signed = ON_CHAIN_PIN_ATTRIBUTES[p.cluster]
        unsigned = {k: v for k, v in p.attributes.items() if signed.get(k) != v}
        assert not unsigned, (
            f"{p.cluster}'s pin uses {unsigned}, which its audit record does not "
            f"sign with that value ({ {k: signed.get(k) for k in unsigned} })"
        )


def test_each_pin_admits_only_its_own_provider_on_chain():
    for p in PROVIDERS:
        admitted = sorted(
            cluster
            for cluster, signed in ON_CHAIN_PIN_ATTRIBUTES.items()
            if p.attributes.items() <= signed.items()
        )
        assert admitted == [p.cluster], (
            f"{p.cluster}'s pin {p.attributes} admits {admitted} on chain: each "
            "order would draw the others' bids, at their gas and bid deposit"
        )


def test_porto_is_probed():
    # porto was held out first for its audit (until 2026-12-14), then because
    # its attributes equalled porto_h6i's pin. `hardware-disk` separates the two
    # (2026-12-29).
    assert "porto" in {p.cluster for p in PROVIDERS}


def test_oni_h6i_is_probed():
    # Same story at the Lisbon site: its attributes were onidc's pin, so every
    # onidc order drew its bid. `hardware-disk` separates them (2026-12-29).
    assert "oni_h6i" in {p.cluster for p in PROVIDERS}


# --------------------------------------------------------------------------
# Pinning
# --------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_attributes_inject_into_every_scenario_sdl(name):
    out = inject_placement_attributes(SCENARIOS[name].sdl, {"region": "eu-west"})
    assert "      attributes:\n        region: eu-west\n" in out
    assert "      pricing:" in out


def test_injection_refuses_an_unpinned_order():
    with pytest.raises(ValueError, match="unpinned"):
        inject_placement_attributes(SCENARIOS["cpu"].sdl, {})


def test_injection_refuses_an_unexpected_sdl_shape():
    # The in-cluster original warned and submitted anyway, which produces the
    # exact false NO-BID the pinning exists to prevent.
    with pytest.raises(ValueError, match="placement block"):
        inject_placement_attributes('version: "2.0"\n', {"region": "eu-west"})


# --------------------------------------------------------------------------
# Verdicts
# --------------------------------------------------------------------------


def _chain_verdict(value):
    """monkeypatch stand-in for _chain_bids_exist(dseq, owner=None) -> value.

    A factory rather than an inline lambda at each call site: the signature
    gained an `owner` argument (the LCD owner filter), and eight inline lambdas
    would each have to be updated — and each was already at the line-length
    limit.
    """
    return lambda dseq, owner=None, provider=None: value


class FakeClient:
    """Minimal Console API stand-in. Records every close so leaks are visible.

    Payload shapes mirror the real Console responses that `_extract_dseq` and
    `_is_open_bid` actually parse (see tests/test_capacity.py) — a fake with an
    invented shape passes while the production path fails.

    That warning was ignored here once: create_deployment used to return a
    nested `deployment.id.owner` that the Console never sends, so the chain
    cross-check's owner looked wired while every real run queried without one
    (2026-08-30 → 10-21). The real body is `{dseq, manifest, signTx}`
    (Akash-Console deployment.schema.ts CreateDeploymentResponseSchema); the
    owner comes from account_address(), as it does in production.
    """

    def __init__(self, bidders_per_call):
        self._bidders = list(bidders_per_call)
        self.created = 0
        self.closed: list[str] = []
        self.address_calls = 0

    def create_deployment(self, sdl, deposit=0.5):
        self.created += 1
        return {
            "dseq": str(1000 + self.created),
            "manifest": "[]",
            "signTx": {"code": 0, "transactionHash": "ABC", "rawLog": ""},
        }

    def account_address(self):
        self.address_calls += 1
        return "akash1me"

    def get_bids(self, dseq):
        return self._bidders.pop(0) if self._bidders else []

    def close_deployment(self, dseq):
        self.closed.append(dseq)
        return {}


def _bid_from(provider):
    return [
        {
            "id": {"provider": provider},
            "price": {"denom": "uact", "amount": "1200"},
            "state": "open",
        }
    ]


def test_our_bid_is_recorded_and_the_order_is_always_closed(monkeypatch):
    client = FakeClient([_bid_from(HETZNER.wallet)])
    recs = run_probe(
        client,
        providers=[
            ProviderTarget("hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes)
        ],
        sleep=lambda _s: None,
        wait_s=0,
    )
    assert [r.outcome for r in recs] == [OUTCOME_BID]
    assert recs[0].skipped is False
    assert client.closed, "probe leaked an open order — escrow stays locked"


def test_no_bid_is_confirmed_by_a_retry_before_being_believed(monkeypatch):
    monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(False))
    # First poll empty, retry finds our bid -> a flake must not page.
    client = FakeClient([[], _bid_from(HETZNER.wallet)])
    slept = []
    recs = run_probe(
        client,
        providers=[
            ProviderTarget("hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes)
        ],
        sleep=slept.append,
        wait_s=0,
    )
    assert recs[0].outcome == OUTCOME_BID
    assert recs[0].retried is True
    assert slept == [60]
    assert len(client.closed) == 2, "both the probe and its retry must close"


def test_sustained_no_bid_survives_the_retry(monkeypatch):
    monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(False))
    client = FakeClient([[], []])
    recs = run_probe(
        client,
        providers=[
            ProviderTarget("hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes)
        ],
        sleep=lambda _s: None,
        wait_s=0,
    )
    assert recs[0].outcome == OUTCOME_NO_BID
    assert recs[0].skipped is False, "a real no-bid is an ANSWER, not a skip"


def test_index_lag_is_a_skip_not_a_provider_fault(monkeypatch):
    # Console returned no bids but the chain says bids exist: our index lied.
    monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(True))
    client = FakeClient([[], []])
    recs = run_probe(
        client,
        providers=[
            ProviderTarget("hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes)
        ],
        sleep=lambda _s: None,
        wait_s=0,
    )
    assert recs[0].outcome == OUTCOME_INDEX_LAG
    assert recs[0].skipped is True


def test_credit_exhaustion_marks_every_remaining_pair_skipped():
    """A dry grant must be LOUD. Emitting nothing looks like a run that never
    happened and is only caught by staleness hours later."""

    class BrokeClient(FakeClient):
        def create_deployment(self, sdl, deposit=0.5):
            raise RuntimeError("HTTP 402: insufficient credit")

    recs = run_probe(BrokeClient([]), providers=PROVIDERS, sleep=lambda _s: None)
    assert len(recs) == len(eligible_pairs()), "every pair must still be reported"
    assert all(r.outcome == OUTCOME_NO_CREDIT for r in recs)
    assert all(r.skipped for r in recs)


def test_probe_error_is_a_skip_and_does_not_abort_the_run(monkeypatch):
    # The second pair reaches the no-bid path, which cross-checks the chain.
    # Without this stub the test would make live calls to the public LCD
    # endpoints — slow, flaky, and dependent on someone else's uptime.
    monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(False))

    class FlakyClient(FakeClient):
        def create_deployment(self, sdl, deposit=0.5):
            self.created += 1
            if self.created == 1:
                raise RuntimeError("connection reset")
            return {"deployment": {"deployment_id": {"dseq": "42"}}}

    client = FlakyClient([[], _bid_from(ONIDC.wallet)])
    recs = run_probe(
        client,
        providers=[
            ProviderTarget("onidc", ONIDC.wallet, frozenset({"cpu", "gpu"}), ONIDC.attributes)
        ],
        sleep=lambda _s: None,
        wait_s=0,
    )
    assert recs[0].outcome == OUTCOME_ERROR
    assert recs[0].skipped is True
    assert len(recs) == 2, "one pair erroring must not abandon the others"


# --------------------------------------------------------------------------
# Metric contract — the part the alert rules stand on
# --------------------------------------------------------------------------


def _samples(text, metric):
    return [ln for ln in text.splitlines() if ln.startswith(metric + "{")]


def test_skipped_is_emitted_for_every_pair_including_the_zero_case():
    recs = [
        ProbeRecord("onidc", ONIDC.wallet, "cpu", OUTCOME_BID, ts=100),
        ProbeRecord("onidc", ONIDC.wallet, "gpu", OUTCOME_NO_BID, ts=100),
        ProbeRecord("onidc", ONIDC.wallet, "ip-lease", OUTCOME_NO_CREDIT, ts=100),
    ]
    out = render_prom(recs, run_ts=100)
    skipped = _samples(out, M_SKIPPED)
    assert len(skipped) == 3, "a missing skipped series makes the alert unable to fire"
    assert any(s.endswith(" 0") and 'scenario="cpu"' in s for s in skipped)
    assert any(s.endswith(" 0") and 'scenario="gpu"' in s for s in skipped)
    assert any(s.endswith(" 1") and 'scenario="ip-lease"' in s for s in skipped)


def test_a_skipped_pair_asserts_no_result_in_either_direction():
    recs = [ProbeRecord("onidc", ONIDC.wallet, "gpu", OUTCOME_NO_CREDIT, ts=100)]
    out = render_prom(recs, run_ts=100)
    assert _samples(out, M_RESULT) == [], "untestable must not claim healthy OR failed"
    assert _samples(out, M_PAIR_TS) == [], "a skip must not refresh freshness"


def test_result_carries_per_pair_freshness_so_a_dead_producer_is_detectable():
    # Prometheus re-ingests a static file forever; freshness must live IN the data.
    recs = [ProbeRecord("onidc", ONIDC.wallet, "cpu", OUTCOME_BID, ts=1786600000)]
    out = render_prom(recs, run_ts=1786600000)
    assert any("1786600000" in s for s in _samples(out, M_PAIR_TS))
    assert "just_akash_bidprobe_run_timestamp 1786600000" in out


def test_bid_price_is_absent_rather_than_zero_when_there_was_no_bid():
    recs = [ProbeRecord("onidc", ONIDC.wallet, "cpu", OUTCOME_NO_BID, ts=100)]
    out = render_prom(recs, run_ts=100)
    assert "just_akash_bidprobe_bid_price{" not in out


def test_every_metric_family_is_declared_before_use():
    recs = [
        ProbeRecord(
            "onidc",
            ONIDC.wallet,
            "cpu",
            OUTCOME_BID,
            price_amount=1200,
            price_denom="uact",
            ts=100,
        )
    ]
    out = render_prom(recs, run_ts=100)
    declared = {ln.split()[2] for ln in out.splitlines() if ln.startswith("# TYPE ")}
    used = {
        ln.split("{")[0].split()[0] for ln in out.splitlines() if ln and not ln.startswith("#")
    }
    assert used <= declared, f"undeclared families: {used - declared}"


def test_a_non_finite_price_is_omitted_rather_than_poisoning_the_scrape():
    # _extract_bid_price falls back to float('inf') on a malformed bid, and an
    # `inf` sample is a parse error that drops EVERY series in the document.
    # Typed Any deliberately: the point is that a value the type system says
    # cannot arrive here does arrive here, from _extract_bid_price's fallback.
    bad_values: list[Any] = [float("inf"), float("nan"), None, "not-a-number"]
    for bad in bad_values:
        recs = [
            ProbeRecord(
                "onidc",
                ONIDC.wallet,
                "cpu",
                OUTCOME_BID,
                price_amount=bad,
                price_denom="uact",
                ts=100,
            )
        ]
        out = render_prom(recs, run_ts=100)
        assert "just_akash_bidprobe_bid_price{" not in out, f"rendered {bad!r}"
        # The verdict itself must still be published — the price is incidental.
        assert _samples(out, M_RESULT), f"{bad!r} suppressed the verdict too"


def test_carriage_returns_cannot_split_a_sample_line():
    recs = [ProbeRecord("oni\rdc", ONIDC.wallet, "cpu", OUTCOME_BID, ts=100)]
    body = [ln for ln in render_prom(recs, run_ts=100).splitlines() if ln]
    assert all("\r" not in ln for ln in body)


def test_retry_delay_zero_disables_the_retry_entirely(monkeypatch):
    # The CLI documents 0 as "disables the retry", so it must not merely make
    # the confirming re-probe instant — that doubles the orders on every no-bid.
    monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(False))
    client = FakeClient([[], []])
    recs = run_probe(
        client,
        providers=[
            ProviderTarget("hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes)
        ],
        sleep=lambda _s: None,
        wait_s=0,
        retry_delay_s=0,
    )
    assert recs[0].outcome == OUTCOME_NO_BID
    assert recs[0].retried is False
    assert client.created == 1, "retry_delay=0 must not submit a second order"


def test_an_unknown_capability_fails_loudly_instead_of_probing_nothing():
    # A typo'd capability silently drops that order shape from the sweep and the
    # series simply never appears, which reads as health forever.
    bad = ProviderTarget(
        "onidc", ONIDC.wallet, frozenset({"gpu", "presistent-beta3"}), ONIDC.attributes
    )
    with pytest.raises(ValueError, match="presistent-beta3"):
        eligible_pairs([bad])


@pytest.mark.parametrize(
    "msg",
    [
        "order 402318 could not be created",
        "read 402 bytes then failed",
    ],
)
def test_a_bare_402_in_prose_is_not_a_credit_verdict(msg):
    # A credit verdict aborts every remaining pair, so a false positive blinds
    # the whole fleet for the run.
    class Client(FakeClient):
        def create_deployment(self, sdl, deposit=0.5):
            raise RuntimeError(msg)

    recs = run_probe(Client([]), providers=PROVIDERS, sleep=lambda _s: None, wait_s=0)
    assert all(r.outcome == OUTCOME_ERROR for r in recs), (
        "a coincidental 402 must not be read as credit exhaustion"
    )
    assert len(recs) == len(eligible_pairs())


def test_a_real_credit_error_still_aborts_the_sweep():
    class Client(FakeClient):
        def create_deployment(self, sdl, deposit=0.5):
            raise RuntimeError("Console API returned HTTP 402: payment required")

    recs = run_probe(Client([]), providers=PROVIDERS, sleep=lambda _s: None, wait_s=0)
    assert all(r.outcome == OUTCOME_NO_CREDIT for r in recs)


def test_a_scoped_run_refuses_to_publish_a_partial_fleet_exposition(tmp_path, monkeypatch):
    """The .prom is overwritten wholesale, so a one-cluster run publishing it
    would delete every other cluster's series — measured live on 2026-08-13."""
    from just_akash import bid_probe

    prom = tmp_path / "out.prom"
    jsonl = tmp_path / "out.jsonl"
    monkeypatch.setenv("AKASH_API_KEY", "x")
    monkeypatch.setattr(
        bid_probe,
        "run_probe",
        lambda *a, **k: [ProbeRecord("onidc", ONIDC.wallet, "cpu", OUTCOME_BID, ts=100)],
    )
    monkeypatch.setattr("just_akash.api.AkashConsoleAPI", lambda key: object())

    rc = bid_probe.main(["--cluster", "onidc", "--prom-out", str(prom), "--jsonl-out", str(jsonl)])
    assert rc == 0
    assert not prom.exists(), "a scoped run must not overwrite the fleet exposition"
    assert jsonl.exists(), "the append-only audit trail must still record it"


def test_a_fleet_run_does_publish(tmp_path, monkeypatch):
    from just_akash import bid_probe

    prom = tmp_path / "out.prom"
    monkeypatch.setenv("AKASH_API_KEY", "x")
    monkeypatch.setattr(
        bid_probe,
        "run_probe",
        lambda *a, **k: [ProbeRecord("onidc", ONIDC.wallet, "cpu", OUTCOME_BID, ts=100)],
    )
    monkeypatch.setattr("just_akash.api.AkashConsoleAPI", lambda key: object())

    assert bid_probe.main(["--prom-out", str(prom)]) == 0
    assert M_RESULT in prom.read_text()


def test_exposition_survives_the_consumer_allowlist_shape():
    """The autobidder/df-grafana consumers drop the WHOLE document on one
    malformed line, so every line must match the strict sample grammar."""
    import re

    recs = [
        ProbeRecord(
            "onidc",
            ONIDC.wallet,
            "cpu",
            OUTCOME_BID,
            price_amount=1200,
            price_denom="uact",
            ts=100,
        ),
        ProbeRecord("onidc", ONIDC.wallet, "gpu", OUTCOME_ERROR, ts=100),
    ]
    sample = re.compile(
        r'^just_akash_[A-Za-z0-9_]+(\{[A-Za-z_][A-Za-z0-9_]*="[^"\\]*"'
        r'(,[A-Za-z_][A-Za-z0-9_]*="[^"\\]*")*\})? -?\d+(\.\d+)?$'
    )
    for ln in render_prom(recs, run_ts=100).splitlines():
        if not ln or ln.startswith("#"):
            continue
        assert sample.match(ln), f"line would poison the whole scrape: {ln!r}"


class TestUnverifiableCrossCheckIsNotAProviderFault:
    """`_chain_bids_exist` returns True / False / **None**, and only the first
    two were ever tested. None means neither the Console index nor the LCDs
    could answer — an absence of evidence, not evidence of absence.

    It used to fall into the same OUTCOME_NO_BID as a chain-CONFIRMED absence,
    separated only by a note string that the exported metric — and therefore the
    critical alert — cannot see. Measured on onidc 2026-08-29: **55 of 55**
    no-bids in the entire 480-record history carried
    note="chain cross-check unverifiable" and ZERO were chain-confirmed, so
    every critical page this rule had ever produced was false.

    Root cause of the unverifiability: the LCD `bids/list?filters.dseq=` query
    answers a malformed request in 0.2s but times out past 30s on a real dseq,
    while the cross-check allows 8s — so it can never reach the two agreeing
    endpoints it needs. That is worth fixing separately; this class only ensures
    the failure cannot masquerade as a provider verdict.
    """

    @staticmethod
    def _target():
        return ProviderTarget(
            "hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes
        )

    def test_unverifiable_is_a_skip(self, monkeypatch):
        monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(None))
        client = FakeClient([[], []])
        recs = run_probe(
            client,
            providers=[self._target()],
            sleep=lambda _s: None,
            wait_s=0,
        )
        assert recs[0].outcome == OUTCOME_NO_BID_UNVERIFIED
        assert recs[0].skipped is True, (
            "an unverifiable cross-check reached the alert as a provider "
            "failure — the exact mistake this module's docstring forbids"
        )

    def test_chain_confirmed_absence_is_still_a_real_no_bid(self, monkeypatch):
        """The fix must not silence genuine no-bids: False is still an ANSWER."""
        monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(False))
        client = FakeClient([[], []])
        recs = run_probe(
            client,
            providers=[self._target()],
            sleep=lambda _s: None,
            wait_s=0,
        )
        assert recs[0].outcome == OUTCOME_NO_BID
        assert recs[0].skipped is False

    def test_unverifiable_still_gets_its_confirming_retry(self, monkeypatch):
        """Reclassifying must not drop the retry — an unverifiable answer is
        exactly the case worth asking twice."""
        monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", _chain_verdict(None))
        client = FakeClient([[], []])
        slept = []
        recs = run_probe(
            client,
            providers=[self._target()],
            sleep=slept.append,
            wait_s=0,
            retry_delay_s=17,
        )
        assert recs[0].retried is True
        # An explicit, non-default value: this proves the sleep is wired to
        # retry_delay_s rather than coincidentally matching whatever the
        # default happens to be today.
        assert slept == [17]


class TestCrossCheckCarriesTheOwner:
    """The cross-check is only able to answer when it filters by owner.

    `bids/list` by dseq alone times out on both default LCDs; owner+dseq answers
    in about a second. The owner used to come from the create response, which
    the Console never puts it in, so from 2026-08-30 every no-bid went out
    without one and came back unverifiable, a skip: bidprobe-nobid could not
    fire for seven weeks while alphavps and onidc had multi-hour bid outages.
    """

    @staticmethod
    def _targets():
        return [
            ProviderTarget(
                "hetzner_hel", HETZNER.wallet, frozenset({"cpu", "nodeport"}), HETZNER.attributes
            )
        ]

    @staticmethod
    def _recording(monkeypatch, verdict):
        calls: list[tuple[str, Any]] = []

        def fake(dseq, owner=None, provider=None):
            calls.append((dseq, owner))
            return verdict

        monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", fake)
        return calls

    def test_the_cross_check_filters_by_the_account_owner(self, monkeypatch):
        calls = self._recording(monkeypatch, False)
        client = FakeClient([[], []])
        recs = run_probe(client, providers=self._targets()[:1], sleep=lambda _s: None, wait_s=0)
        assert calls, "a no-bid must be cross-checked against the chain"
        assert {owner for _, owner in calls} == {"akash1me"}, (
            "the cross-check went out without the owner, so the LCD query scans, "
            "times out, and every no-bid is unverifiable"
        )
        assert recs[0].outcome == OUTCOME_NO_BID

    def test_the_owner_is_resolved_once_per_run(self, monkeypatch):
        self._recording(monkeypatch, False)
        # Two pairs, each a no-bid with its confirming retry: four orders.
        client = FakeClient([[], [], [], []])
        run_probe(client, providers=self._targets(), sleep=lambda _s: None, wait_s=0)
        assert client.created == 4
        assert client.address_calls == 1

    def test_an_unresolvable_owner_is_unverifiable_and_says_why(self, monkeypatch):
        calls = self._recording(monkeypatch, None)

        class NoAddress(FakeClient):
            def account_address(self):
                raise RuntimeError("API Error (503): unavailable")

        client = NoAddress([[], []])
        recs = run_probe(client, providers=self._targets()[:1], sleep=lambda _s: None, wait_s=0)
        assert {owner for _, owner in calls} == {None}
        assert recs[0].outcome == OUTCOME_NO_BID_UNVERIFIED
        assert recs[0].skipped is True
        assert "owner unknown" in recs[0].note

    def test_a_malformed_address_is_not_used_as_an_owner(self, monkeypatch):
        calls = self._recording(monkeypatch, None)

        class Garbled(FakeClient):
            def account_address(self):
                return "not-an-address"

        run_probe(
            Garbled([[], []]), providers=self._targets()[:1], sleep=lambda _s: None, wait_s=0
        )
        assert {owner for _, owner in calls} == {None}


# --------------------------------------------------------------------------
# GPU answerability — never ask a question the provider cannot answer
# --------------------------------------------------------------------------
#
# A GPU probe that lands when the provider cannot serve it earns a CORRECT
# `insufficient capacity` decline, which this module then scored as a provider
# failure and paged on. Measured on onidc 2026-08-30: m4000 1/1 leased and p4
# 2/2 leased, the provider logging `insufficient capacity for reservation` for
# every pinned order while the probe recorded no-bid.
#
# Only two conditions are decidable from outside the cluster: zero free GPUs of
# ANY model, and "the provider owns none of the models we pin". The Console
# publishes an AGGREGATE free count plus a model catalogue, never free-by-model,
# so "has free GPUs but not of the pinned model" stays unanswerable and MUST NOT
# be faked from the aggregate.


class _CapClient(FakeClient):
    """FakeClient plus a Console provider record, and a call counter."""

    def __init__(self, bidders_per_call, provider_info, raises=False):
        super().__init__(bidders_per_call)
        self._info = provider_info
        self._raises = raises
        self.provider_lookups = 0

    def get_provider(self, owner):
        self.provider_lookups += 1
        if self._raises:
            raise RuntimeError("console unreachable")
        return self._info


def _gpu_target():
    return ProviderTarget("onidc", ONIDC.wallet, frozenset({"gpu"}), ONIDC.attributes)


def _stats(available: int, total: int = 14) -> dict[str, Any]:
    """A Console provider record carrying only the GPU aggregate.

    Typed dict[str, Any] because callers add a `gpuModels` LIST alongside the
    `stats` DICT; a narrower inferred value type makes that assignment a type
    error under pyright.
    """
    return {
        "stats": {"gpu": {"active": total - available, "available": available, "total": total}}
    }


def _run_gpu(client):
    return run_probe(client, providers=[_gpu_target()], sleep=lambda _s: None, wait_s=0)


def test_zero_free_gpu_is_a_skip_not_a_no_bid():
    """The exact 2026-08-30 shape: nothing free, so the decline is correct."""
    client = _CapClient([[]], _stats(available=0))
    recs = _run_gpu(client)
    assert [r.outcome for r in recs] == [OUTCOME_NO_GPU_CAPACITY]
    assert recs[0].skipped is True, "a skip that does not set skipped still pages"
    assert client.created == 0, "submitted an order that could not possibly be served"
    assert client.closed == [], "nothing was created, so nothing should be closed"


def test_owning_none_of_the_probed_models_is_a_skip():
    """Removes the manual-sync footgun above GPU_PROBE_MODELS: if the list and
    the provider's real inventory disjoin, every probe is unfillable."""
    info: dict[str, Any] = dict(_stats(available=4))
    info["gpuModels"] = [
        {"vendor": "nvidia", "model": "h100"},
        {"vendor": "nvidia", "model": "a100"},
    ]
    client = _CapClient([[]], info)
    recs = _run_gpu(client)
    assert recs[0].outcome == OUTCOME_NO_GPU_CAPACITY
    assert client.created == 0


def _stub_submit(monkeypatch, calls):
    """Replace the real order submission so the GATE can be tested hermetically.

    These tests are about whether probe_pair SUBMITS, not about what submitting
    does. Stubbing also drops the akash_lease_core dependency that
    capacity.probe_order_sdl pulls in, so the gate is verifiable anywhere.
    """

    def _fake(client, sdl, *, wait_s=45, poll_s=5, provider=None, deposit=0.5):
        calls.append(provider)
        # bidders are BID DICTS, not addresses — probe_pair reads .get on each.
        # Reuses _bid_from so the fake matches the shape production parses.
        return {
            "placeable": True,
            "bidders": _bid_from(provider),
            "dseq": "1234",
            "owner": "akash1me",
            "waited_s": 1,
        }

    monkeypatch.setattr("just_akash.capacity.probe_order_sdl", _fake)


def test_free_gpu_of_a_probed_model_still_probes(monkeypatch):
    """The gate must not swallow the real question — this is the case that MUST
    still reach the provider, or the probe silently stops testing anything."""
    calls: list[Any] = []
    _stub_submit(monkeypatch, calls)
    info: dict[str, Any] = dict(_stats(available=2))
    info["gpuModels"] = [{"vendor": "nvidia", "model": GPU_PROBE_MODELS[0]}]
    recs = _run_gpu(_CapClient([], info))
    assert recs[0].outcome == OUTCOME_BID
    assert calls == [ONIDC.wallet], "the gate blocked a probe it should have allowed"


def test_capacity_lookup_failure_fails_open(monkeypatch):
    """An unreadable stat must never suppress a real probe: absence of evidence
    is not evidence of capacity."""
    calls: list[Any] = []
    _stub_submit(monkeypatch, calls)
    recs = _run_gpu(_CapClient([], None, raises=True))
    assert recs[0].outcome != OUTCOME_NO_GPU_CAPACITY
    assert calls, "a Console hiccup silently stopped probing"


def test_client_without_get_provider_fails_open(monkeypatch):
    """Older/partial clients lack the method entirely — still must probe."""
    calls: list[Any] = []
    _stub_submit(monkeypatch, calls)
    recs = run_probe(FakeClient([]), providers=[_gpu_target()], sleep=lambda _s: None, wait_s=0)
    assert recs[0].outcome != OUTCOME_NO_GPU_CAPACITY
    assert calls, "a client without get_provider silently stopped probing"


def test_non_gpu_scenarios_never_consult_capacity(monkeypatch):
    """A cpu probe must not pay a Console round-trip, nor be gated by GPU stats."""
    calls: list[Any] = []
    _stub_submit(monkeypatch, calls)
    client = _CapClient([], _stats(available=0))
    run_probe(
        client,
        providers=[
            ProviderTarget("hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes)
        ],
        sleep=lambda _s: None,
        wait_s=0,
    )
    assert client.provider_lookups == 0
    assert calls == [HETZNER.wallet], "the cpu probe was wrongly gated by a GPU stat"


def test_skip_reaches_the_metric_contract():
    """The per-cluster alert multiplies by `skipped == bool 0`. If this outcome
    did not render skipped=1 the alert would still page on it."""
    client = _CapClient([[]], _stats(available=0))
    recs = _run_gpu(client)
    text = render_prom(recs)
    assert f"{M_SKIPPED}{{" in text
    line = [ln for ln in text.splitlines() if ln.startswith(M_SKIPPED + "{")][0]
    assert line.rstrip().endswith(" 1"), f"skipped must be 1 for a skip, got: {line}"


class TestChainCrossCheckIsPerProvider:
    """A NO-BID's chain cross-check must ask about THIS provider's bid only.

    onidc and oni_h6i carried identical location attributes, as did porto and
    porto_h6i, so an order pinned for one was open to the other. The cross-check
    used to count any bidder: with onidc silent and oni_h6i bidding, the chain
    "had bids", the run scored INDEX_LAG (a skip) and a real onidc outage could
    not page. The pins are unique on chain since 2026-12-29 (`hardware-disk`),
    but this stays: a pin is a snapshot of attributes a provider can change.
    """

    def test_the_cross_check_names_the_target_provider(self, monkeypatch):
        seen: list[Any] = []

        def fake(dseq, owner=None, provider=None):
            seen.append(provider)
            return False

        monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", fake)
        target = ProviderTarget(
            "hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes
        )
        recs = run_probe(FakeClient([[], []]), providers=[target], sleep=lambda _s: None, wait_s=0)
        assert seen and set(seen) == {HETZNER.wallet}, (
            "the chain cross-check went out without the target wallet, so another "
            "of our providers' bids can mask this one's NO-BID as index lag"
        )
        assert recs[0].outcome == OUTCOME_NO_BID

    def test_another_providers_bid_does_not_mask_a_no_bid(self, monkeypatch):
        # The chain holds a bid, but from a different provider: per-provider it is
        # "no bid from us", which must stay a NO-BID, not become INDEX_LAG.
        def fake(dseq, owner=None, provider=None):
            return provider != HETZNER.wallet

        monkeypatch.setattr("just_akash.smoke_providers._chain_bids_exist", fake)
        target = ProviderTarget(
            "hetzner_hel", HETZNER.wallet, frozenset({"cpu"}), HETZNER.attributes
        )
        recs = run_probe(FakeClient([[], []]), providers=[target], sleep=lambda _s: None, wait_s=0)
        assert recs[0].outcome == OUTCOME_NO_BID
