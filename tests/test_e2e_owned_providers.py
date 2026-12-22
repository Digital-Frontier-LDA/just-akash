"""The e2e bidder check must prove a lease landed on one of OUR providers (just-akash-5d5).

assert_provider_in_tiers took its allowlist only from env (AKASH_PROVIDERS /
AKASH_PROVIDERS_BACKUP, read from a secret), PASSED when both were empty, and
accepted any address in the backup tier. So a paid e2e run could not show that
its lease sat on a provider we own. Now it fails closed on an empty allowlist and
on any provider that is not in the in-repo OWNED_PROVIDERS, whichever tier
listed it.
"""

from __future__ import annotations

import pytest

from just_akash._e2e import assert_provider_in_tiers

# Our providers, written out here so these tests do not trust the module under test.
H4I = "akash1hgulk6aekakqzc0v6wukrd3dy9n90f5gkl4ezk"  # pragma: allowlist secret
H6I = "akash1aaul837r7en7hpk9wv2svg8u78fdq0t2j2e82z"  # pragma: allowlist secret
HEL = "akash1z9nr23cgweu45g2jktfx95v7g2xp8qlsa3ys2x"  # pragma: allowlist secret
# A canonical address that is not ours (the Akash audit authority).
NOT_OURS = "akash1365yvmc4s7awdyj3n2sav7xfx76adc6dnmlx63"  # pragma: allowlist secret


def test_an_empty_allowlist_fails_closed(capsys):
    assert assert_provider_in_tiers(H4I, [], []) is False
    assert "allowlist" in capsys.readouterr().out.lower()


def test_an_empty_allowlist_fails_closed_for_a_missing_provider():
    assert assert_provider_in_tiers(None, [], []) is False


def test_a_preferred_provider_that_is_not_ours_fails(capsys):
    assert assert_provider_in_tiers(NOT_OURS, [NOT_OURS, H4I], []) is False
    assert "OWNED_PROVIDERS" in capsys.readouterr().out


def test_a_backup_provider_that_is_not_ours_fails(capsys):
    assert assert_provider_in_tiers(NOT_OURS, [H4I], [NOT_OURS]) is False
    assert "OWNED_PROVIDERS" in capsys.readouterr().out


@pytest.mark.parametrize("addr", [H4I, H6I, HEL])
def test_our_provider_in_the_preferred_tier_passes(addr):
    assert assert_provider_in_tiers(addr, [addr], []) is True


def test_our_provider_in_the_backup_tier_passes():
    assert assert_provider_in_tiers(HEL, [H4I], [HEL]) is True


def test_our_provider_outside_the_configured_tiers_still_fails():
    # Owned is necessary, not sufficient: the run's own allowlist still binds.
    assert assert_provider_in_tiers(H6I, [H4I], [HEL]) is False


def test_the_owned_list_is_in_repo_canonical_and_sourced():
    from just_akash.address import is_canonical_akash_address
    from just_akash.owned_providers import OWNED_PROVIDERS

    assert {H4I, H6I, HEL} <= set(OWNED_PROVIDERS)
    assert NOT_OURS not in OWNED_PROVIDERS
    for addr, (name, source) in OWNED_PROVIDERS.items():
        assert is_canonical_akash_address(addr), addr
        assert name and "digitalfrontier." in source, (addr, source)


def test_every_provider_the_repo_already_treats_as_ours_is_owned():
    from just_akash.bid_probe import PROVIDERS
    from just_akash.deploy import FLYNN_OWN_PROVIDERS
    from just_akash.owned_providers import OWNED_PROVIDERS
    from just_akash.runner_image import NATIVE_READER_PROVIDERS

    ours = {p.wallet for p in PROVIDERS} | set(FLYNN_OWN_PROVIDERS.values())
    ours |= set(NATIVE_READER_PROVIDERS)
    assert ours <= set(OWNED_PROVIDERS), ours - set(OWNED_PROVIDERS)
