"""A caller that runs a paid create as a child must outlast its one read-back (#266).

After an upstream timeout, deploy waits, reads back, and may POST once more. A caller that
kills it during that wait leaves a receipt nobody can settle, where it used to get a
handled failure and an orphan report.
"""

from __future__ import annotations

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "just_akash"
UPSTREAM_SECONDS = 125  # measured: the proxy gave up on a create after this long
LONGEST_BID_WAIT = 180  # smoke_providers passes --bid-wait-retry 180


def test_the_budget_covers_two_timed_out_posts_the_longest_wait_and_the_auction():
    from just_akash import deploy, paid_create

    needed = 2 * UPSTREAM_SECONDS + deploy.READ_BACK_MAX_WAIT_S + LONGEST_BID_WAIT
    assert needed < paid_create.PAID_CREATE_TIMEOUT_S


@pytest.mark.parametrize(
    "module", ["smoke_providers", "test_lifecycle", "test_shell_e2e", "test_secrets_e2e"]
)
def test_every_paid_create_child_gets_that_budget(module):
    source = (PACKAGE / f"{module}.py").read_text(encoding="utf-8")
    assert "timeout=PAID_CREATE_TIMEOUT_S" in source
