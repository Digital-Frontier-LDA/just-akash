"""Suite-wide fixtures."""

from __future__ import annotations

import pytest

#: A wallet that is NOT one of Flynn's: deploy() refuses a Flynn wallet without a provider
#: allowlist (FLYNN_WALLETS), and most deploy tests run with no allowlist and a mocked Console
#: client whose account cannot be resolved. Tests about the Flynn rule override this.
NON_FLYNN_TEST_WALLET = "akash1testwalletnotflynnxxxxxxxxxxxxxxxxxxxx"


@pytest.fixture(autouse=True)
def _a_non_flynn_wallet(monkeypatch):
    from just_akash import deploy as deploy_mod

    monkeypatch.setattr(
        deploy_mod, "_wallet_account", lambda wallet, client: NON_FLYNN_TEST_WALLET
    )


#: Modules that test the owned-only provider policy itself (just-akash-nke). Every other test
#: exercises auction mechanics with synthetic provider addresses (akash1prov, ...), so for them
#: the policy passes the tiers through unchanged: the policy is pinned where it is tested.
_OWNED_POLICY_MODULES = ("test_deploy_owned_only", "test_deploy_canonical_sdl")


@pytest.fixture(autouse=True)
def _synthetic_providers_pass_the_owned_policy(request, monkeypatch):
    if request.module.__name__.rsplit(".", 1)[-1] in _OWNED_POLICY_MODULES:
        return
    from just_akash import deploy as deploy_mod

    monkeypatch.setattr(
        deploy_mod,
        "_enforce_owned_providers",
        lambda preferred, backup, *args, **kwargs: (preferred, backup),
    )
