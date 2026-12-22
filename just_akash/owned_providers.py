"""The Akash providers we own and operate (just-akash-5d5).

The single in-repo answer to "is this lease on one of ours?". It is not a secret:
provider addresses are public on chain. Each entry names its cluster and the public
evidence that it is ours: the provider's on-chain hostUri sits under a domain we
control (digitalfrontier.so / digitalfrontier.network), read from the public
Console API (GET https://console-api.akash.network/v1/providers/<address>) on
2026-12-22. All five also carry organization=digital frontier on chain, but that
attribute is self-declared, so the domain is the evidence that counts.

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
    }
)


def is_owned_provider(address: str | None) -> bool:
    """True only for an exact OWNED_PROVIDERS address."""
    return bool(address) and address in OWNED_PROVIDERS
