"""just-akash-o69: no test may leave deploy.AkashConsoleAPI replaced.

test_adversarial.py's concurrent-deploy test entered and left
`patch("just_akash.deploy.AkashConsoleAPI")` from five threads at once. A patch
saves whatever is bound when it enters, so a thread entering while another's
mock was bound later "restored" that mock, and `deploy.AkashConsoleAPI` stayed a
MagicMock for the rest of the session: any later test driving deploy() against
a fake Console silently talked to a mock. This file sorts after
test_adversarial.py, so a full run checks the binding after it.
"""

from __future__ import annotations

from just_akash import api, deploy


def test_deploy_uses_the_real_console_client() -> None:
    assert deploy.AkashConsoleAPI is api.AkashConsoleAPI, deploy.AkashConsoleAPI
