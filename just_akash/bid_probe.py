"""Bid-health probe — does each of OUR providers still bid, on every order shape we sell?

This is the outside-in replacement for the autobidder's in-cluster synthetic
probe (``scripts/synthetic_probe.py`` in DePIN-LiveAutobidder). Same question,
different vantage: submit a real order shaped like a customer's, wait for OUR
provider's bid, close the order, record the verdict. It never creates a lease —
the bid IS the signal — so it costs escrow churn and no lease spend.

Why it exists at all: the provider holds ONE long-lived websocket for order
events and an unclean RPC restart leaves it half-open, looking healthy while
bidding on nothing (4 silent full-bid outages Jun-Jul 2026). Nothing else in
the fleet notices, because a provider that bids on nothing emits no errors.

Three properties are load-bearing and were learned the hard way:

1. **Placement attributes pin the order to one provider.** Filtering bids by
   address client-side is not enough: a public order attracts 20+ bidders and
   Akash caps the bid set at 20, so ours can lose the race and read as a
   NO-BID that never happened. The attributes make everyone else ineligible.

2. **"Couldn't test" is not "failed".** Every eligible pair emits
   ``just_akash_bidprobe_skipped`` on EVERY run — 0 when the pair was genuinely
   tested, 1 when something on our side (no credit, index lag, probe error)
   made the answer meaningless. An alert that cannot tell those apart pages the
   operator for its own broken plumbing; on 2026-08-13 a drained probe wallet
   did exactly that on all three clusters at once. The zero case matters as
   much as the one case: a metric that is only emitted when skipped leaves the
   alert's join factor absent, and `x * on(...) (skipped == bool 0)` silently
   evaluates to nothing rather than to a page.

3. **A credit lapse must be loud, not empty.** When Console credit runs out we
   emit ``skipped=1`` for every remaining pair rather than emitting nothing at
   all. Emitting nothing looks identical to "the run never happened", which the
   staleness rule catches hours later; emitting skipped=1 is visible now.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

import yaml

# ---------------------------------------------------------------------------
# Scenarios — ported from DePIN-LiveAutobidder src/synthetic_probe_scenarios.py
#
# Kept byte-compatible in shape with the in-cluster probe's SDLs so that during
# the parallel soak the two systems are asking the provider the SAME question.
# Diverging these while comparing verdicts would make the comparison worthless.
# ---------------------------------------------------------------------------

# A stocked model missing from this list lets the probe submit while all of its
# eligible models are sold out, and the provider's correct "insufficient
# capacity" decline pages a false critical (2026-07-05: every rtx4000ada +
# rtx3090ti was leased while v100/t4/p40/p4/m4000 sat free). Keep in sync with
# the cluster's real inventory.
GPU_PROBE_MODELS: tuple[str, ...] = (
    "rtx4000ada",
    "rtx3090ti",
    "v100",
    "t4",
    "p40",
    "p4",
    "m4000",
)

_SDL_CPU = """\
---
version: "2.0"
services:
  probe:
    image: alpine:3.19
    command: ["sh", "-c", "sleep 60"]
    expose:
      - port: 80
        as: 80
        to:
          - global: true
profiles:
  compute:
    probe:
      resources:
        cpu:
          units: 1
        memory:
          size: 512Mi
        storage:
          size: 128Mi
  placement:
    akash:
      pricing:
        probe:
          denom: uact
          amount: 1000000
deployment:
  probe:
    akash:
      profile: probe
      count: 1
"""

_SDL_GPU = """\
---
version: "2.0"
services:
  probe:
    image: alpine:3.19
    command: ["sh", "-c", "sleep 60"]
    expose:
      - port: 80
        as: 80
        to:
          - global: true
profiles:
  compute:
    probe:
      resources:
        cpu:
          units: 1
        memory:
          size: 512Mi
        storage:
          size: 256Mi
        gpu:
          units: 1
          attributes:
            vendor:
              nvidia:
{models}
  placement:
    akash:
      pricing:
        probe:
          denom: uact
          amount: 5000000
deployment:
  probe:
    akash:
      profile: probe
      count: 1
""".format(models="\n".join(f"                - model: {m}" for m in GPU_PROBE_MODELS))

# ⭐ THE SHAPE WE ACTUALLY SELL, WHICH IS NOT THE SHAPE ABOVE.
# `_SDL_GPU` asks for the smallest thing that can carry a GPU (1 cpu, 512Mi, 256Mi) because
# it answers ONE question: is the provider bidding at all. That is the right shape for a
# health probe and the wrong shape for a PRICE, and the difference is not small --
# proxy-akash's catalog renders 8 cores / 32Gi / 200Gi per GPU instance, which is 64x the
# memory and 800x the storage. A bid measured on the minimal order cannot size a price
# ceiling for the order that fleet actually submits to its own provider.
# ⚠ THIS EXISTS BECAUSE A REVIEWER CAUGHT THE SUBSTITUTION (Copilot, proxy-akash #51): a
# ceiling derived from the minimal shape can sit BELOW the real bid, and the order then
# draws no bid and expires -- a failure that reads as "the provider is down" rather than
# "we asked the wrong question".
# ⛔ KEEP THE TWO SEPARATE. Do not widen `_SDL_GPU` to this shape: the health question wants
# the cheapest order that proves the provider bids, the price question wants the order we
# sell, and one SDL cannot answer both without making the cheaper answer more expensive.
_SDL_GPU_SUPPLY = """\
---
version: "2.0"
services:
  probe:
    image: alpine:3.19
    command: ["sh", "-c", "sleep 60"]
    expose:
      - port: 80
        as: 80
        to:
          - global: true
profiles:
  compute:
    probe:
      resources:
        cpu:
          units: 8
        memory:
          size: 32Gi
        storage:
          size: 200Gi
        gpu:
          units: 1
          attributes:
            vendor:
              nvidia:
{models}
  placement:
    akash:
      pricing:
        probe:
          denom: uact
          amount: 5000000
deployment:
  probe:
    akash:
      profile: probe
      count: 1
""".format(models="\n".join(f"                - model: {m}" for m in GPU_PROBE_MODELS))

_SDL_PERSISTENT_BETA3 = """\
---
version: "2.0"
services:
  probe:
    image: alpine:3.19
    command: ["sh", "-c", "sleep 60"]
    expose:
      - port: 80
        as: 80
        to:
          - global: true
    params:
      storage:
        data:
          mount: /data
profiles:
  compute:
    probe:
      resources:
        cpu:
          units: 1
        memory:
          size: 512Mi
        storage:
          - size: 128Mi
          - name: data
            size: 1Gi
            attributes:
              persistent: true
              class: beta3
  placement:
    akash:
      pricing:
        probe:
          denom: uact
          amount: 2000000
deployment:
  probe:
    akash:
      profile: probe
      count: 1
"""

_SDL_IP_LEASE = """\
---
version: "2.0"
endpoints:
  web:
    kind: ip
services:
  probe:
    image: alpine:3.19
    command: ["sh", "-c", "sleep 60"]
    expose:
      - port: 80
        as: 80
        to:
          - global: true
            ip: web
profiles:
  compute:
    probe:
      resources:
        cpu:
          units: 1
        memory:
          size: 512Mi
        storage:
          size: 128Mi
  placement:
    akash:
      pricing:
        probe:
          denom: uact
          amount: 1500000
deployment:
  probe:
    akash:
      profile: probe
      count: 1
"""


# ⛔ THE ONLY THING THAT DIFFERS FROM _SDL_CPU IS THE PORT.
#
# Resources, image, command, count and price are byte-identical on purpose, so
# that `cpu` bids while `nodeport` declines is unambiguous: it cannot be
# capacity, price, or image pull. The port is the independent variable and the
# comparison is the measurement.
#
# WHY A NON-80 PORT IS ITS OWN ORDER SHAPE. `global: true` on 80/443 is served
# by the provider's HTTP ingress; any other port is served by allocating from
# the NodePort range instead. Those are different code paths in the provider,
# and a provider can serve one while refusing the other.
#
# WHY THIS EXISTS (just-akash#257). Every routine signal we own — /status, all
# four existing bid-probe scenarios, provider-canary, github-runner-probe —
# exposes `as: 80`, so ALL of them ride the ingress path. The single NodePort
# exercise in the fleet was the E2E secrets job, which is not a required check,
# runs only on push, and picks its provider BY PRICE. On 2026-09-04 m3a declined
# the NodePort-requiring E2E order while bidding normally on this probe's port-80
# cpu scenario hours later; the E2E simply moved to alphavps and went green. A
# price-selected test cannot detect one provider losing a capability, because
# losing it just makes that provider stop winning.
_SDL_NODEPORT = """\
---
version: "2.0"
services:
  probe:
    image: alpine:3.19
    command: ["sh", "-c", "sleep 60"]
    expose:
      - port: 8080
        as: 8080
        to:
          - global: true
profiles:
  compute:
    probe:
      resources:
        cpu:
          units: 1
        memory:
          size: 512Mi
        storage:
          size: 128Mi
  placement:
    akash:
      pricing:
        probe:
          denom: uact
          amount: 1000000
deployment:
  probe:
    akash:
      profile: probe
      count: 1
"""


@dataclass(frozen=True)
class Scenario:
    name: str
    sdl: str


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in (
        Scenario("cpu", _SDL_CPU),
        Scenario("gpu", _SDL_GPU),
        Scenario("gpu-supply", _SDL_GPU_SUPPLY),
        Scenario("persistent-beta3", _SDL_PERSISTENT_BETA3),
        Scenario("ip-lease", _SDL_IP_LEASE),
        Scenario("nodeport", _SDL_NODEPORT),
    )
}


def _scenario_requests_a_gpu(sdl: str) -> bool:
    """Does this order ask for a GPU? Read from the SDL, never from the name."""
    document = yaml.safe_load(sdl) or {}
    profiles = ((document.get("profiles") or {}).get("compute") or {}).values()
    for profile in profiles:
        gpu = ((profile or {}).get("resources") or {}).get("gpu") or {}
        if int(gpu.get("units") or 0) > 0:
            return True
    return False


#: Every scenario whose order asks for a GPU, and therefore every scenario the capacity
#: gate below must cover.
#:
#: ⛔ DERIVED FROM THE SDL, NOT FROM THE NAME, AND THAT IS THE WHOLE POINT. The gate read
#: `scenario.name == "gpu"` -- an exact match -- so the moment a second GPU-shaped scenario
#: was added (`gpu-supply`) it walked straight past the check. The consequence is the exact
#: fault this module exists to prevent: with no free GPU the provider returns a CORRECT
#: `insufficient capacity` decline, the probe scores it as a provider NO-BID, and the fleet
#: pages for an outage that never happened. (Copilot, review of #399.)
#: ⚠ A name-based list would have to be remembered; this cannot be forgotten, because a new
#: GPU scenario joins it by asking for a GPU.
GPU_SCENARIOS: frozenset[str] = frozenset(
    name for name, scenario in SCENARIOS.items() if _scenario_requests_a_gpu(scenario.sdl)
)


@dataclass(frozen=True)
class ProviderTarget:
    """One of our providers, and the order shapes it is expected to bid on.

    ``attributes`` must narrow the order to THIS provider alone — they are the
    pinning mechanism described in the module docstring, not decoration. They
    started as each cluster's live PROBE_ATTRIBUTES dotenv value; the oni-site
    pins carry `hardware-disk` on top (2026-12-29), which the in-cluster values
    may not have yet. Uniqueness is judged against what each provider has SIGNED
    on chain (ON_CHAIN_PIN_ATTRIBUTES in tests/test_bid_probe.py), not against
    the other pins alone.

    ``capabilities`` mirrors CLUSTER_CAPABILITIES in the autobidder repo. A
    cluster missing from that map made its in-cluster probe die silently for 18
    days (hetzner_hel, 2026-06/07), so here an unknown cluster is a hard error
    rather than an empty scenario list.

    ⚠️ THIS LIST SAYS WHAT THE CLUSTER IS EXPECTED TO SERVE, NOT WHAT WE HAVE
    CONFIRMED IT SERVES. The distinction decides who gets a new capability, and
    getting it backwards is self-defeating: listing a scenario only where we
    already believe it works means the probe can never detect a provider LOSING
    that capability, which is the entire question it is asked to answer. A
    provider that declines emits PROVIDER_NO_BID — that is the finding, not a
    misconfiguration to be tuned away by removing the capability.

    ``nodeport`` is therefore on every provider (#257). Directly evidenced for
    alphavps, which served the two-NodePort E2E workload on 2026-09-04. For
    onidc and hetzner_hel it is INFERENCE from their running the same provider
    stack — and that unverified inference is precisely what needs measuring.
    """

    cluster: str
    wallet: str
    capabilities: frozenset[str]
    attributes: dict[str, str] = field(default_factory=dict)


PROVIDERS: tuple[ProviderTarget, ...] = (
    ProviderTarget(
        cluster="alphavps",
        wallet="akash1aaul837r7en7hpk9wv2svg8u78fdq0t2j2e82z",  # pragma: allowlist secret
        capabilities=frozenset({"cpu", "persistent-beta3", "ip-lease", "nodeport"}),
        attributes={"region": "eu-east", "organization": "digital frontier"},
    ),
    ProviderTarget(
        cluster="onidc",
        wallet="akash1hgulk6aekakqzc0v6wukrd3dy9n90f5gkl4ezk",  # pragma: allowlist secret
        capabilities=frozenset(
            {"cpu", "gpu", "gpu-supply", "persistent-beta3", "ip-lease", "nodeport"}
        ),
        # `city` is load-bearing since porto (2026-10-06): porto is ALSO
        # region=eu-west + hosting-provider=oni, so without it porto is eligible
        # for every onidc probe order. Both cities are on chain (LIS / OPO).
        #
        # `hardware-disk` is load-bearing since oni_h6i (on chain 2026-11-11):
        # it shares the whole site, LIS included, so city alone admitted it to
        # every onidc order. The site's two clusters differ in their disks,
        # nvme here and ssd on oni_h6i, both SIGNED by the audit authority
        # (read 2026-12-29 from /akash/audit/v1/audit/attributes/<owner>/list),
        # which the Console's signedBy clause requires. See ON_CHAIN_PIN_ATTRIBUTES
        # in tests/test_bid_probe.py.
        attributes={
            "region": "eu-west",
            "organization": "digital frontier",
            "hosting-provider": "oni",
            "city": "LIS",
            "hardware-disk": "nvme",
        },
    ),
    ProviderTarget(
        cluster="hetzner_hel",
        wallet="akash1z9nr23cgweu45g2jktfx95v7g2xp8qlsa3ys2x",  # pragma: allowlist secret
        capabilities=frozenset({"cpu", "persistent-beta3", "nodeport"}),
        attributes={"region": "eu-north", "organization": "digital frontier"},
    ),
    # porto_h6i (added 2026-12-14): Porto, 5 workers x 8 V100 SXM2 32GB, Rook-Ceph
    # beta3, no ip-operator. Capabilities are its CLUSTER_CAPABILITIES in the
    # autobidder repo ({cpu, gpu, persistent-beta3}) plus nodeport (#257), MINUS gpu.
    #
    # ⛔ NO GPU ORDER. Its autobidder sells GPUs only 4 or 8 per pod
    # (GPU_UNITS_PER_REPLICA_ALLOWED=4,8, src/gpu_units_gate.py in the autobidder
    # repo: it keeps whole 8-GPU nodes free). The gpu scenario asks for 1, so
    # every run would be a real refusal and a critical NO-BID page. The first run
    # (2026-12-14 15:18Z) logged exactly that: `SKIP ... skip_reason=
    # gpu_units_not_allowed gpu_units_per_replica=1 allowed=4,8`. The gate exempts
    # only the in-cluster synthetic-probe wallet, whose 1-GPU scenario keeps
    # covering this cluster's GPU path. These wallets are not exempt on purpose:
    # they hold real long-lived leases.
    #
    # Its pin is unique on chain since 2026-12-29: `hardware-disk` separates it
    # from porto, which shares every location attribute (region/organization/
    # hosting-provider/city/country/location-region/tier, checked 2026-12-14).
    # porto signs `nvme`, this cluster `ssd`. Before that the pin admitted both,
    # which was tolerable only because attribution is by address (probe_order_sdl
    # keeps only this wallet's bid, and the chain cross-check filters by
    # provider). It is no longer tolerable with porto probed too: each cluster's
    # order would draw the other's bid, and the other's gas and bid deposit.
    ProviderTarget(
        cluster="porto_h6i",
        wallet="akash1cm6f79lw736kceh7t7mw4rf8nxr553jfnz2s3t",  # pragma: allowlist secret
        capabilities=frozenset({"cpu", "persistent-beta3", "nodeport"}),
        attributes={
            "region": "eu-west",
            "organization": "digital frontier",
            "hosting-provider": "oni",
            "city": "OPO",
            "hardware-disk": "ssd",
        },
    ),
    # porto (m5i.eu-sw-2, added 2026-12-29): the second provider at the Porto
    # site, CPU only, on chain since 2026-10-06 and audited since 2026-12-14.
    # Capabilities are its CLUSTER_CAPABILITIES in the autobidder repo ({cpu,
    # persistent-beta3}) plus nodeport (#257) PLUS ip-lease: akash-providers-IaC
    # runs it with `ipoperator: true` since 2026-12-08 and its signed attributes
    # say capabilities/ip-lease=true. That list says what porto is EXPECTED to
    # serve (see ProviderTarget), and the autobidder's map predates the
    # operator, so it is the stale side, not this.
    #
    # Pinned apart from porto_h6i by `hardware-disk` (nvme here, ssd there),
    # both signed by the audit authority. It was first added and then pulled on
    # 2026-10-09 because it was not audited yet and declined every Console
    # order ("attribute signature requirements not met", run 37919590986).
    ProviderTarget(
        cluster="porto",
        wallet="akash1jk3v62a5kf7m4ee0lqpagwvvjyw6e3vnl5ggr9",  # pragma: allowlist secret
        capabilities=frozenset({"cpu", "persistent-beta3", "ip-lease", "nodeport"}),
        attributes={
            "region": "eu-west",
            "organization": "digital frontier",
            "hosting-provider": "oni",
            "city": "OPO",
            "hardware-disk": "nvme",
        },
    ),
    # oni_h6i (h6i.eu-sw-2, added 2026-12-29): the second provider at the onidc
    # site and porto_h6i's twin, 5 workers x 8 V100 SXM2 32GB, rook-ceph beta3
    # since 2026-11-18, no ip-operator (`ipoperator: false`, signed
    # capabilities/ip-lease=false). Capabilities are its CLUSTER_CAPABILITIES
    # ({cpu, gpu, persistent-beta3}) plus nodeport, MINUS gpu for porto_h6i's
    # reason: its autobidder sells GPUs only 4 or 8 per pod (the seed
    # autobidder.env says 4,8; akash-providers-IaC clusters/porto_h6i/README.md),
    # so the 1-GPU scenario would be a real refusal and a NO-BID on every run.
    # Its in-cluster probe, which the GPU-units gate exempts, covers the GPU path.
    #
    # Pinned apart from onidc by `hardware-disk` (ssd here, nvme there).
    ProviderTarget(
        cluster="oni_h6i",
        wallet="akash1qv3w9w2lt6xpxvtpuaf0hxwm2kn4xg9wmzpl7x",  # pragma: allowlist secret
        capabilities=frozenset({"cpu", "persistent-beta3", "nodeport"}),
        attributes={
            "region": "eu-west",
            "organization": "digital frontier",
            "hosting-provider": "oni",
            "city": "LIS",
            "hardware-disk": "ssd",
        },
    ),
)

# ⛔ EVERY PIN ATTRIBUTE MUST BE SIGNED BY THE AUDIT AUTHORITY. Probe orders
# placed through the Console carry `signedBy` the audit authority
# (sdl_validate.AUDIT_AUTHORITY_ADDRESS), and a provider declines an order whose
# attributes its auditor has not signed: "attribute signature requirements not
# met" (porto's Loki, all three pairs of run 37919590986, 2026-10-09, before its
# audit). A pin built from an unsigned attribute would read as a NO-BID on every
# run. Check a new key on /akash/audit/v1/audit/attributes/<owner>/list first,
# and record the provider's signed values in ON_CHAIN_PIN_ATTRIBUTES
# (tests/test_bid_probe.py), which checks that each pin admits only its own
# provider.


def eligible_pairs(
    providers: Iterable[ProviderTarget] = PROVIDERS,
) -> list[tuple[ProviderTarget, Scenario]]:
    """Every (provider, scenario) this fleet can legitimately be asked about.

    Order is stable so a run's output is diffable against the previous run.

    An unknown capability is a hard error, not a silent no-op. A capability
    that matches no scenario means that order shape is never probed, and the
    exported series simply never appears — which reads as "nothing wrong"
    forever. That exact failure (a cluster missing from the capability map)
    left hetzner_hel's in-cluster probe dead for 18 days while its metric sat
    frozen green.
    """
    pairs: list[tuple[ProviderTarget, Scenario]] = []
    for p in providers:
        unknown = sorted(p.capabilities - set(SCENARIOS))
        if unknown:
            raise ValueError(
                f"{p.cluster}: capabilities {unknown} match no scenario "
                f"(known: {sorted(SCENARIOS)}). A typo here silently stops "
                "probing that order shape."
            )
        for name, scenario in SCENARIOS.items():
            if name in p.capabilities:
                pairs.append((p, scenario))
    return pairs


def inject_placement_attributes(sdl_text: str, attrs: dict[str, str]) -> str:
    """Inject ``placement.akash.attributes`` so only matching providers may bid.

    Ported from the in-cluster probe. Without it a public probe order attracts
    20+ unrelated providers and ours loses Akash's per-order bid cap race
    ("too many existing bids (20)") — which reads as a NO-BID from a provider
    that was never given the chance.

    Raises rather than warning if the SDL's placement block is not in the
    expected shape: the in-cluster version printed a warning and continued,
    which would submit an unpinned order and produce exactly the false NO-BID
    this function exists to prevent.
    """
    if not attrs:
        raise ValueError("refusing to submit an unpinned probe order: no attributes")
    attrs_yaml = (
        "      attributes:\n" + "\n".join(f"        {k}: {v}" for k, v in attrs.items()) + "\n"
    )
    needle = "  placement:\n    akash:\n      pricing:"
    if needle not in sdl_text:
        raise ValueError(
            "SDL placement block not in the expected shape — cannot pin the order "
            "to a single provider, so the run would produce meaningless NO-BIDs"
        )
    replacement = f"  placement:\n    akash:\n{attrs_yaml}      pricing:"
    return sdl_text.replace(needle, replacement, 1)


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

# Terminal verdicts. Only "bid" and "no-bid" are ANSWERS; everything else means
# we failed to ask the question properly and must not be alerted on as a
# provider fault.
OUTCOME_BID = "bid"
OUTCOME_NO_BID = "no-bid"
OUTCOME_INDEX_LAG = "bid-index-lag"
# The chain cross-check could not confirm the absence. NOT the same as
# "the chain says nobody bid" — see the block where this is returned.
OUTCOME_NO_BID_UNVERIFIED = "no-bid-unverified"
OUTCOME_NO_CREDIT = "no-credit"
OUTCOME_ERROR = "probe-error"
# The GPU question could not be ASKED of this provider: it advertises no free
# GPU at all, or owns none of the models we pin. Submitting anyway earns a
# correct "insufficient capacity" decline that scores as a provider failure.
OUTCOME_NO_GPU_CAPACITY = "no-gpu-capacity"

# "Couldn't test" is not "failed" (rule 2 in this module's docstring). An
# unverifiable cross-check belongs here for exactly the reason index-lag does:
# the answer is meaningless, so it must not reach the operator as a provider
# verdict. Measured on onidc 2026-08-29: 55 of 55 no-bids in the entire
# 480-record history carried note="chain cross-check unverifiable" and ZERO
# were chain-confirmed — i.e. every critical page this rule has ever produced
# was false.
# ⚠ THAT LAST INFERENCE WAS WRONG. Zero were confirmed because the cross-check
# could not answer at all: it went out without an owner (see _account_owner) and
# with urllib's default User-Agent, which Cloudflare in front of both LCDs
# rejects (see smoke_providers._chain_bids_exist). Not because the no-bids were
# false. Measured 2026-10-21 against the autobidder's own pending_bids: 53 of 56
# unverified no-bids on alphavps since 08-30 were orders the provider never
# priced, most of them inside multi-hour total bid outages. Unverified stays a
# skip; the fix was making verification work, not paging on the unverified.
_SKIPPED_OUTCOMES = frozenset(
    {
        OUTCOME_INDEX_LAG,
        OUTCOME_NO_BID_UNVERIFIED,
        OUTCOME_NO_CREDIT,
        OUTCOME_ERROR,
        OUTCOME_NO_GPU_CAPACITY,
    }
)


@dataclass
class ProbeRecord:
    cluster: str
    provider: str
    scenario: str
    outcome: str
    dseq: str | None = None
    price_amount: float | None = None
    price_denom: str | None = None
    waited_s: int = 0
    retried: bool = False
    note: str = ""
    ts: float = 0.0

    @property
    def skipped(self) -> bool:
        return self.outcome in _SKIPPED_OUTCOMES

    @property
    def bid(self) -> bool:
        return self.outcome == OUTCOME_BID

    def as_json(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "cluster": self.cluster,
            "provider": self.provider,
            "scenario": self.scenario,
            "outcome": self.outcome,
            "dseq": self.dseq,
            "price_amount": self.price_amount,
            "price_denom": self.price_denom,
            "waited_s": self.waited_s,
            "retried": self.retried,
            "note": self.note[:300],
        }


# Deliberately narrow. A credit verdict aborts probing for EVERY remaining pair,
# so a false positive blinds the whole fleet for the run. A bare "402" matched
# anywhere would do that on any message that happens to contain those digits —
# a dseq, a byte count, a timestamp — so the HTTP status must look like a status
# and the prose markers must be unambiguous.
_CREDIT_MARKERS = (
    "insufficient credit",
    "insufficient balance",
    "payment required",
    "http 402",
    "status 402",
    "status_code=402",
    "(402)",
)


def _is_credit_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(m in msg for m in _CREDIT_MARKERS)


def _gpu_probe_is_answerable(client: Any, target: ProviderTarget) -> tuple[bool, str]:
    """(can_ask, reason) — may a GPU-pinned probe be submitted to this provider?

    A GPU probe that lands when the provider cannot possibly serve it earns a
    CORRECT `insufficient capacity` decline, which this module then scores as a
    provider failure and pages on. That is the same "couldn't test is not
    failed" rule the chain cross-check already enforces (rule 2 in the module
    docstring); it just was never applied to capacity. The in-cluster probe got
    this in its PR #74 and self-skips when the fleet is fully leased — this one
    never did, so the comment above GPU_PROBE_MODELS carries the burden as a
    hand-maintained list instead.

    Measured on onidc 2026-08-30: m4000 1/1 leased and p4 2/2 leased, the
    provider logging `insufficient capacity for reservation` for every pinned
    order, while the probe recorded them as no-bid.

    TWO conditions are decidable from outside the cluster, and only two:

      * `stats.gpu.available <= 0` — no free GPU of ANY model, so nothing we
        could pin is servable.
      * the provider owns NONE of GPU_PROBE_MODELS — every model we pin is
        absent from its `gpuModels`, so the order is unfillable by definition.
        This also removes the manual-sync footgun: the list above must track
        each cluster's real inventory, and nothing enforced that.

    What is NOT decidable: "the provider has free GPUs, but none of the pinned
    MODEL". The Console publishes only an AGGREGATE free count
    (`stats.gpu: {active, available, total}`) plus the model catalogue — never
    free-by-model. So a probe pinning a sold-out model while a different model
    sits free still reads as no-bid, and closing that needs an API that can
    answer it. Do not fake it by inferring from the aggregate.

    FAIL-OPEN, like _provider_room in the smoke: an unreadable stat must never
    suppress a real probe. Absence of evidence is not evidence of capacity.
    """
    try:
        info = client.get_provider(target.wallet) or {}
    except Exception as e:  # noqa: BLE001 — capacity is advisory, never fatal
        return True, f"capacity unknown ({type(e).__name__}); probing anyway"
    if not isinstance(info, dict) or not info:
        return True, "provider not in registry; probing anyway"

    stats = info.get("stats")
    gpu = stats.get("gpu") if isinstance(stats, dict) else None
    if isinstance(gpu, dict):
        avail = gpu.get("available")
        # `is not None` and not a truthiness test: 0 is the whole point here.
        if isinstance(avail, (int, float)) and avail <= 0:
            total = gpu.get("total")
            return False, f"provider advertises 0 free GPU (total {total})"

    models = info.get("gpuModels")
    # An EMPTY gpuModels is deliberately NOT decisive, though it looks like it
    # should be ("every pinned model is absent"). Measured against the live
    # Console 2026-08-30: a genuinely GPU-less provider reports BOTH
    # `stats.gpu.available: 0` AND `gpuModels: []` (alphavps and hetzner_hel
    # both), so the aggregate check above already catches that case decisively.
    # The only situation where empty-is-decisive would change the outcome is the
    # INCONSISTENT one -- available > 0 while the catalogue is empty, i.e. a
    # stale or partially-populated Console record -- and there it would suppress
    # a probe of a provider that does have free GPUs. That trades a false page
    # for a false silence, which is the worse failure. Fail open.
    if isinstance(models, list) and models:
        owned = {
            str(m.get("model", "")).strip().lower()
            for m in models
            if isinstance(m, dict) and m.get("model")
        }
        if owned and not (owned & {m.lower() for m in GPU_PROBE_MODELS}):
            return False, (
                "provider owns none of the probed models "
                f"(has {sorted(owned)}, probes {sorted(GPU_PROBE_MODELS)})"
            )
    return True, "ok"


def _account_owner(client: Any) -> str | None:
    """The account that owns every order this run creates, or None.

    The chain cross-check needs it: `bids/list` filtered by dseq alone times out
    on both default LCDs, while owner+dseq answers in about a second.

    ⛔ THE CREATE RESPONSE DOES NOT CARRY IT. Console's POST /v1/deployments
    returns `{dseq, manifest, signTx}` and nothing else, so probe_order_sdl's
    `owner` is None for every real order. #229 read it from there, against a test
    fake that invented a nested `deployment.id.owner`; the cross-check therefore
    went out without an owner on every run from 2026-08-30, could never
    confirm, and bidprobe-nobid could not fire for seven weeks (the LCDs'
    Cloudflare also 403'd the request's agent; both are fixed). One API key
    means one account, so the run resolves it once from the key itself.

    Best effort: a failure here only costs the verdict (no-bid-unverified, a
    skip), never the run.
    """
    try:
        addr = client.account_address()
    except Exception as exc:  # noqa: BLE001 - degrades to unverifiable, never aborts
        print(
            f"  chain cross-check: account owner unknown ({type(exc).__name__}: {exc}); "
            "every no-bid this run will be unverifiable",
            file=sys.stderr,
        )
        return None
    return addr if isinstance(addr, str) and addr.startswith("akash1") else None


def probe_pair(
    client: Any,
    target: ProviderTarget,
    scenario: Scenario,
    *,
    wait_s: int = 45,
    poll_s: int = 5,
    deposit: float = 0.5,
    now: float | None = None,
    owner: str | None = None,
) -> ProbeRecord:
    """Submit one pinned order, wait for THIS provider's bid, always close it.

    Never raises for an ordinary probe failure — the failure IS the datum. It
    re-raises only a credit error, which the caller must treat as fleet-wide.
    ``owner`` is the account behind ``client`` (see _account_owner); without it
    a no-bid cannot be chain-confirmed.
    """
    from .capacity import probe_order_sdl

    ts = now if now is not None else time.time()
    # Ask only questions this provider can answer. See _gpu_probe_is_answerable:
    # an unservable GPU probe earns a correct decline that would page as a fault.
    if scenario.name in GPU_SCENARIOS:
        answerable, why = _gpu_probe_is_answerable(client, target)
        if not answerable:
            return ProbeRecord(
                cluster=target.cluster,
                provider=target.wallet,
                scenario=scenario.name,
                outcome=OUTCOME_NO_GPU_CAPACITY,
                dseq=None,
                waited_s=0,
                note=why,
                ts=ts,
            )
    sdl = inject_placement_attributes(scenario.sdl, target.attributes)
    try:
        res = probe_order_sdl(
            client,
            sdl,
            provider=target.wallet,
            wait_s=wait_s,
            poll_s=poll_s,
            deposit=deposit,
        )
    except Exception as exc:  # noqa: BLE001 - classified, not swallowed
        if _is_credit_error(exc):
            raise
        return ProbeRecord(
            cluster=target.cluster,
            provider=target.wallet,
            scenario=scenario.name,
            outcome=OUTCOME_ERROR,
            note=f"{type(exc).__name__}: {exc}",
            ts=ts,
        )

    bidders = res.get("bidders") or []
    if bidders:
        b = bidders[0]
        return ProbeRecord(
            cluster=target.cluster,
            provider=target.wallet,
            scenario=scenario.name,
            outcome=OUTCOME_BID,
            dseq=res.get("dseq"),
            price_amount=b.get("price_amount"),
            price_denom=b.get("price_denom"),
            waited_s=int(res.get("waited_s") or 0),
            ts=ts,
        )

    # No bid from us. Before believing it, ask the chain: the Console bid index
    # answering HTTP-200-empty during indexer lag is indistinguishable from
    # "nobody bid" (2026-07-23 audit). An index lag is NOT a provider fault.
    from .smoke_providers import _chain_bids_exist

    owner = res.get("owner") or owner
    # provider= is load-bearing: another of OUR providers can be eligible for
    # this pinned order (see the pin notes under PROVIDERS), and its bid must
    # not read as evidence that THIS provider bid.
    on_chain = _chain_bids_exist(str(res.get("dseq") or ""), owner, provider=target.wallet)
    if on_chain is True:
        return ProbeRecord(
            cluster=target.cluster,
            provider=target.wallet,
            scenario=scenario.name,
            outcome=OUTCOME_INDEX_LAG,
            dseq=res.get("dseq"),
            waited_s=int(res.get("waited_s") or 0),
            note="chain reports bids the Console index did not return",
            ts=ts,
        )
    # on_chain is False -> the chain positively confirms nobody bid. That is a
    # real NO-BID and must page.
    # on_chain is None  -> neither the Console index nor the LCDs could answer.
    #                      That is an absence of evidence, not evidence of
    #                      absence, and scoring it as a provider failure is the
    #                      exact mistake this module's docstring forbids. It was
    #                      previously separated only by a note string, which the
    #                      exported metric and therefore the alert cannot see.
    return ProbeRecord(
        cluster=target.cluster,
        provider=target.wallet,
        scenario=scenario.name,
        outcome=OUTCOME_NO_BID if on_chain is False else OUTCOME_NO_BID_UNVERIFIED,
        dseq=res.get("dseq"),
        waited_s=int(res.get("waited_s") or 0),
        note=(
            ""
            if on_chain is False
            else "chain cross-check unverifiable" + ("" if owner else " (owner unknown)")
        ),
        ts=ts,
    )


def run_probe(
    client: Any,
    *,
    providers: Iterable[ProviderTarget] = PROVIDERS,
    wait_s: int = 45,
    poll_s: int = 5,
    deposit: float = 0.5,
    retry_delay_s: int = 60,
    sleep: Any = time.sleep,
    now: Any = time.time,
) -> list[ProbeRecord]:
    """Probe every eligible pair once, confirming any NO-BID with one retry.

    The retry ports the in-cluster probe's 15-minute confirming re-probe into a
    single run: a lone poll that missed a bid by a second is a flake, and a
    flake that pages critical trains people to ignore the page. A real outage
    survives the retry.

    On a credit error every REMAINING pair is recorded as skipped rather than
    omitted, so a dry grant is visible immediately instead of looking like a
    run that never happened.
    """
    pairs = eligible_pairs(providers)
    records: list[ProbeRecord] = []
    credit_exhausted_note = ""
    # Once per run, not per order: every order below is created with this client.
    owner = _account_owner(client) if pairs else None

    for idx, (target, scenario) in enumerate(pairs):
        if credit_exhausted_note:
            records.append(
                ProbeRecord(
                    cluster=target.cluster,
                    provider=target.wallet,
                    scenario=scenario.name,
                    outcome=OUTCOME_NO_CREDIT,
                    note=credit_exhausted_note,
                    ts=now(),
                )
            )
            continue

        try:
            rec = probe_pair(
                client,
                target,
                scenario,
                wait_s=wait_s,
                poll_s=poll_s,
                deposit=deposit,
                now=now(),
                owner=owner,
            )
        except Exception as exc:  # noqa: BLE001 - credit only, per probe_pair
            credit_exhausted_note = f"{type(exc).__name__}: {exc}"[:300]
            records.append(
                ProbeRecord(
                    cluster=target.cluster,
                    provider=target.wallet,
                    scenario=scenario.name,
                    outcome=OUTCOME_NO_CREDIT,
                    note=credit_exhausted_note,
                    ts=now(),
                )
            )
            continue

        if rec.outcome in (OUTCOME_NO_BID, OUTCOME_NO_BID_UNVERIFIED) and retry_delay_s > 0:
            print(
                f"  {target.cluster}/{scenario.name}: no bid — confirming in {retry_delay_s}s",
                file=sys.stderr,
            )
            sleep(retry_delay_s)
            try:
                confirm = probe_pair(
                    client,
                    target,
                    scenario,
                    wait_s=wait_s,
                    poll_s=poll_s,
                    deposit=deposit,
                    now=now(),
                    owner=owner,
                )
                confirm.retried = True
                rec = confirm
            except Exception as exc:  # noqa: BLE001
                credit_exhausted_note = f"{type(exc).__name__}: {exc}"[:300]
                rec = ProbeRecord(
                    cluster=target.cluster,
                    provider=target.wallet,
                    scenario=scenario.name,
                    outcome=OUTCOME_NO_CREDIT,
                    note=credit_exhausted_note,
                    retried=True,
                    ts=now(),
                )

        records.append(rec)
        print(f"  [{idx + 1}/{len(pairs)}] {target.cluster}/{scenario.name}: {rec.outcome}")

    return records


# ---------------------------------------------------------------------------
# Prometheus rendering
# ---------------------------------------------------------------------------

M_RESULT = "just_akash_bidprobe_result"
M_SKIPPED = "just_akash_bidprobe_skipped"
M_PAIR_TS = "just_akash_bidprobe_pair_timestamp"
M_RUN_TS = "just_akash_bidprobe_run_timestamp"
M_PRICE = "just_akash_bidprobe_bid_price"
M_SKIP_INFO = "just_akash_bidprobe_skip_info"


def _esc(v: str) -> str:
    # \r matters as much as \n: the consumers parse line-by-line and a stray
    # carriage return splits one sample into two malformed ones, which drops the
    # WHOLE document at the allowlist.
    return v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")


def _finite(value: Any) -> float | None:
    """Return ``value`` as a float only if it is a real, finite number.

    ``_extract_bid_price`` falls back to ``float('inf')`` on a malformed bid
    payload, and Prometheus exposition has no representation for that: an
    ``inf`` sample is a parse error, and one bad line makes the consumers drop
    every series in the file — including the no-bid signal this exists to
    carry. A price we cannot render is simply omitted; the alert never reads it.
    """
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):  # NaN or ±inf
        return None
    return f


def render_prom(records: list[ProbeRecord], *, run_ts: float | None = None) -> str:
    """Render the exposition consumed by each cluster's Prometheus.

    Contract, and the reason each line exists:

    * ``result`` 1/0 — did OUR provider bid. Emitted for tested pairs only; a
      skipped pair has no answer and must not assert one, in either direction.
    * ``skipped`` 0/1 — emitted for EVERY eligible pair on EVERY run. This is
      the join factor the per-cluster no-bid rule multiplies by, so its zero
      case is what allows the alert to fire at all.
    * ``pair_timestamp`` — per pair, so a rule can refuse to trust a result
      older than one cadence. Scraping a static file means the last good values
      are re-ingested forever if the producer dies; freshness has to be carried
      IN the data, not inferred from the scrape.
    * ``run_timestamp`` — fleet-level staleness, single owner.
    * ``bid_price`` — absent when there was no bid. Never zero: a zero price
      would be indistinguishable from a free bid.
    """
    ts = run_ts if run_ts is not None else time.time()
    out: list[str] = []
    out.append(f"# HELP {M_RESULT} 1 if our provider bid on this order shape, 0 if it did not")
    out.append(f"# TYPE {M_RESULT} gauge")
    out.append(
        f"# HELP {M_SKIPPED} 1 if the pair could not be tested this run (never a provider fault)"
    )
    out.append(f"# TYPE {M_SKIPPED} gauge")
    out.append(f"# HELP {M_PAIR_TS} Unix time this pair last produced a real answer")
    out.append(f"# TYPE {M_PAIR_TS} gauge")
    out.append(f"# HELP {M_RUN_TS} Unix time of the most recent bid-probe run")
    out.append(f"# TYPE {M_RUN_TS} gauge")
    out.append(f"# HELP {M_PRICE} Bid price our provider offered, in the bid's denom")
    out.append(f"# TYPE {M_PRICE} gauge")
    out.append(f"# HELP {M_SKIP_INFO} Reason a pair was untestable this run")
    out.append(f"# TYPE {M_SKIP_INFO} gauge")

    for r in sorted(records, key=lambda x: (x.cluster, x.scenario)):
        lbl = (
            f'cluster="{_esc(r.cluster)}",provider="{_esc(r.provider)}"'
            f',scenario="{_esc(r.scenario)}"'
        )
        out.append(f"{M_SKIPPED}{{{lbl}}} {1 if r.skipped else 0}")
        if r.skipped:
            out.append(f'{M_SKIP_INFO}{{{lbl},reason="{_esc(r.outcome)}"}} 1')
            continue
        out.append(f"{M_RESULT}{{{lbl}}} {1 if r.bid else 0}")
        out.append(f"{M_PAIR_TS}{{{lbl}}} {r.ts:.0f}")
        price = _finite(r.price_amount) if r.bid else None
        if price is not None:
            denom = _esc(r.price_denom or "")
            out.append(f'{M_PRICE}{{{lbl},denom="{denom}"}} {price}')

    out.append(f"{M_RUN_TS} {ts:.0f}")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    """The CLI surface, as a value rather than a side effect of ``main``.

    Extracted so the DEFAULTS are importable. The bid-probe workflow's step
    timeout is arithmetic over `--wait` and `--retry-delay`, and it does not
    pass `--wait` at all — so that default IS the operative value on every
    scheduled run, and a change to it silently invalidates the budget. A test
    that re-declared the numbers instead of reading them would be the same
    hand-copied-constant defect it exists to catch (see
    tests/test_bid_probe_budget.py).
    """
    ap = argparse.ArgumentParser(description="Probe whether our providers still bid.")
    ap.add_argument(
        "--cluster",
        action="append",
        default=[],
        help="limit to these clusters (repeatable); default all",
    )
    ap.add_argument("--wait", type=int, default=45, help="seconds to wait for a bid")
    ap.add_argument("--deposit", type=float, default=0.5, help="order deposit (ACT)")
    ap.add_argument(
        "--retry-delay",
        type=int,
        default=60,
        help="seconds before confirming a NO-BID; 0 disables the retry",
    )
    ap.add_argument("--prom-out", default="", help="write the exposition here")
    ap.add_argument("--jsonl-out", default="", help="append raw records here")
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="print the eligible pairs and exit without spending anything",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    targets = [p for p in PROVIDERS if not args.cluster or p.cluster in args.cluster]
    if not targets:
        print(f"ERROR: no provider matches --cluster {args.cluster}", file=sys.stderr)
        return 1

    if args.dry_run:
        for t, s in eligible_pairs(targets):
            print(f"{t.cluster:12} {s.name:18} {t.wallet}")
        return 0

    api_key = os.environ.get("AKASH_API_KEY", "").strip()
    if not api_key:
        print("ERROR: AKASH_API_KEY is not set", file=sys.stderr)
        return 1

    from .api import AkashConsoleAPI

    client = AkashConsoleAPI(api_key)
    started = time.time()
    records = run_probe(
        client,
        providers=targets,
        wait_s=args.wait,
        deposit=args.deposit,
        retry_delay_s=args.retry_delay,
        sleep=(lambda _s: None) if args.retry_delay <= 0 else time.sleep,
    )

    # A SCOPED run must not publish an exposition. The published .prom is
    # overwritten wholesale each run, so a one-cluster run would delete every
    # other cluster's series — and each of those clusters' Prometheus would
    # watch its own metrics vanish because somebody was debugging a third one.
    # Measured on 2026-08-13: three consecutive scoped dispatches left the
    # published file describing alphavps alone.
    #
    # The JSONL is still appended: it is the audit trail and is append-only, so
    # a scoped run adds to it without erasing anything.
    if args.prom_out and args.cluster:
        print(
            f"NOT writing {args.prom_out}: this run covered only "
            f"{sorted(set(args.cluster))}, and publishing it would drop every "
            "other cluster's series. Run without --cluster to publish.",
            file=sys.stderr,
        )
    elif args.prom_out:
        with open(args.prom_out, "w", encoding="utf-8") as fh:
            fh.write(render_prom(records, run_ts=started))
        print(f"wrote {args.prom_out}")
    if args.jsonl_out:
        with open(args.jsonl_out, "a", encoding="utf-8") as fh:
            for r in records:
                fh.write(json.dumps(r.as_json()) + "\n")
        print(f"appended {len(records)} records to {args.jsonl_out}")

    tested = [r for r in records if not r.skipped]
    no_bid = [r for r in tested if not r.bid]
    print(
        f"\n{len(records)} pairs: {len(tested)} tested, "
        f"{len(records) - len(tested)} skipped, {len(no_bid)} NO-BID"
    )
    for r in no_bid:
        print(f"  NO-BID {r.cluster}/{r.scenario} (dseq={r.dseq})")

    # Exit 0 even on NO-BID: the alerting path is the metrics, not CI status.
    # A red CI run for a provider outage trains people to ignore red CI runs,
    # and the same mistake at daily cadence kept a warning pinned for 26h
    # (onidc `update`, 2026-07-21). Only a broken PROBE is a failed run.
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
