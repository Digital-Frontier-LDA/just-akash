"""The Akash providers we own and operate (just-akash-5d5).

The single in-repo answer to "is this lease on one of ours?". It is not a secret:
provider addresses are public on chain. Each entry names its cluster and the public
evidence that it is ours: the provider's on-chain hostUri sits under a domain we
control (digitalfrontier.so / digitalfrontier.network), read from the public
Console API (GET https://console-api.akash.network/v1/providers/<address>) on
2026-12-22 (oni_h6i on 2026-12-29). All six also carry organization=digital
frontier on chain, but that attribute is self-declared, so the domain is the
evidence that counts.

The e2e bidder check (_e2e.assert_provider_in_tiers) refuses any provider not
listed here, whichever env tier named it. Adding a provider here is a deliberate,
reviewed change; just-akash-d3q tracks generating this list from the providers IaC.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

#: address -> (cluster, public source)
OWNED_PROVIDERS: Mapping[str, tuple[str, str]] = MappingProxyType(
    {
        "akash1hgulk6aekakqzc0v6wukrd3dy9n90f5gkl4ezk": (  # pragma: allowlist secret
            "h4i (onidc, Lisbon)",
            "on-chain hostUri https://provider.h4i-dedicated.eu-sw-2.digitalfrontier.so:8443",
        ),
        "akash1aaul837r7en7hpk9wv2svg8u78fdq0t2j2e82z": (  # pragma: allowlist secret
            "h6i (alphavps, Sofia)",
            "on-chain hostUri https://provider.h6i-dedicated.eu-se-1.digitalfrontier.so:8443",
        ),
        "akash1z9nr23cgweu45g2jktfx95v7g2xp8qlsa3ys2x": (  # pragma: allowlist secret
            "hetzner_hel (Helsinki)",
            "on-chain hostUri https://provider.m3a.eu-n-3.digitalfrontier.network:8443",
        ),
        "akash1cm6f79lw736kceh7t7mw4rf8nxr553jfnz2s3t": (  # pragma: allowlist secret
            "porto_h6i (oni, Porto)",
            "on-chain hostUri https://provider.h6i.opo1.eu-sw-2.digitalfrontier.network:8443",
        ),
        "akash1jk3v62a5kf7m4ee0lqpagwvvjyw6e3vnl5ggr9": (  # pragma: allowlist secret
            "porto m5i (oni, Porto)",
            "on-chain hostUri https://provider.m5i.eu-sw-2.digitalfrontier.so:8443",
        ),
        # Added 2026-12-29 with its bid-probe entry: the bid probe's providers must
        # all be listed here (test_e2e_owned_providers). Read from the Console API
        # that day.
        "akash1qv3w9w2lt6xpxvtpuaf0hxwm2kn4xg9wmzpl7x": (  # pragma: allowlist secret
            "oni_h6i (oni, Lisbon)",
            "on-chain hostUri https://provider.h6i.eu-sw-2.digitalfrontier.so:8443",
        ),
    }
)


def is_owned_provider(address: str | None) -> bool:
    """True only for an exact OWNED_PROVIDERS address."""
    return bool(address) and address in OWNED_PROVIDERS


#: The CI runner registry's third-party providers, tagged ci_only (df-cicd
#: templates/akash-runner-ci.yml, the providers input of just-akash's runner-pool workflow, read
#: 2026-12-22). NOT ours, and refused like any other third party: deploy is owned-only and
#: --allow-third-party-providers is disabled (GA D-20261222-244). Kept as the reference set for
#: just-akash-at3, which may bring a narrow ci_only opt-out back; tests pin that it is refused.
_CI_FALLBACK_1 = "akash1s3hq36mpas4nmkqasn7fgwhs9968cgl3u5esnw"  # pragma: allowlist secret
_CI_FALLBACK_2 = "akash1ggfvyhr9sar4uxjs4hth3p4kzrwk7lysnenj3g"  # pragma: allowlist secret
_HURRICANE = "akash15tl6v6gd0nte0syyxnv57zmmspgju4c3xfmdhk"  # pragma: allowlist secret
_RUNNER_TRAP = "akash19zzh7whjt4vfwxd5wtj3tjtyatnpntfhldshd8"  # pragma: allowlist secret
CI_ONLY_PROVIDERS: Mapping[str, str] = MappingProxyType(
    {
        _CI_FALLBACK_1: "Qualified CI fallback 1",
        _CI_FALLBACK_2: "Qualified CI fallback 2",
        _HURRICANE: "Hurricane Electric (last-resort fallback)",
        _RUNNER_TRAP: "Standing runner trap (runner_deny)",
    }
)


def is_ci_only_provider(address: object) -> bool:
    """True only for an exact address in CI_ONLY_PROVIDERS."""
    return isinstance(address, str) and address in CI_ONLY_PROVIDERS
