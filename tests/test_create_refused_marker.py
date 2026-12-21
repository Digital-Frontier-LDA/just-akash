"""deploy prints its own refusal line only for a Console refusal of THIS create (cbht79)."""

from __future__ import annotations

import pytest

from just_akash import deploy as deploy_mod
from just_akash.api import AkashAPIError
from just_akash.deployment_receipt import create_refusal_status, create_refused_line


def _api_error(status: int, error_name: str = "") -> AkashAPIError:
    return AkashAPIError(f"API Error ({status}): x", status=status, error_name=error_name)


@pytest.mark.parametrize("status", [401, 402, 403])
def test_a_console_refusal_prints_one_line_for_this_operation(capsys, status):
    deploy_mod.report_create_refused("op-1", _api_error(status))
    assert capsys.readouterr().out.splitlines() == [create_refused_line("op-1", status)]


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("Connection error"),
        RuntimeError("API Error (401): looks like one but is not an AkashAPIError"),
        _api_error(524),
    ],
)
def test_no_line_without_a_console_status_or_on_an_upstream_timeout(capsys, error):
    deploy_mod.report_create_refused("op-1", error)
    assert capsys.readouterr().out == ""


def test_no_line_without_a_receipt_operation(capsys):
    deploy_mod.report_create_refused(None, _api_error(401))
    assert capsys.readouterr().out == ""


def test_the_status_is_read_only_from_whole_lines_of_this_operation():
    line = create_refused_line("op-1", 402)
    assert create_refusal_status(f"x\n{line}\n", "op-1") == 402
    assert create_refusal_status(f"  {line}  \n{line}\n", "op-1") == 402
    assert create_refusal_status(f"said {line}", "op-1") is None
    assert create_refusal_status(create_refused_line("op-2", 402), "op-1") is None
    assert create_refusal_status(f"{line}\n{create_refused_line('op-1', 401)}", "op-1") is None
    assert create_refusal_status(None, "op-1") is None
    assert create_refusal_status(line, "") is None
