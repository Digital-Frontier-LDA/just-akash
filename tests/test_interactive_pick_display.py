"""just-akash-4syf: the deployment picker shows the Console's fields as text, never as is.

It lists what the Console answered: a DSEQ, a provider, an ssh host and port. Terminal
control sequences in them must not reach the terminal, long values must not wrap the menu
(it redraws by moving up one line per row), and while error text is withheld only fields
that are what they claim to be are shown. A fresh random marker stands for remote text.
"""

from __future__ import annotations

import sys

import pytest

from just_akash._confidential import withheld_scope
from tests.test_coverage_gaps import _make_tty_pick_test
from tests.test_env_withholding import OWNER, _assert_absent, _body

REFUSED = "the Console listed a deployment without a valid DSEQ; pass --dseq"
FIELDS = ("provider", "host", "port")
# Everything the picker itself sends to style and redraw the menu.
OWN_SEQUENCES = ("\033[K", "\033[1m", "\033[0m", "\033[92m")


def _row(dseq: object = "11111", **fields: object) -> dict:
    port = {
        "port": 22,
        "host": fields.get("host", "host.example"),
        "externalPort": fields.get("port", 31234),
    }
    return {
        "dseq": dseq,
        "deployment": {"state": "active"},
        "leases": [
            {
                "id": {"provider": fields.get("provider", OWNER)},
                "status": {"forwarded_ports": {"ssh": [port]}},
            }
        ],
    }


def _hostile(body: str) -> str:
    """The marker with a colour, a window title, a C1 control, a forged line and a bidi
    override around it."""
    return f"\x1b[31m{body}\x1b]0;{body}\x07\x9b2J\r\n::error::{body}\u202e"


@pytest.mark.parametrize("field", FIELDS)
def test_control_sequences_in_a_field_never_reach_the_terminal(
    monkeypatch, tmp_path, capsys, field
):
    rows = [_row(**{field: _hostile(_body())}), _row("22222")]
    assert _make_tty_pick_test(["\r"], rows, tmp_path, monkeypatch) == "11111"
    out = capsys.readouterr().out
    assert out.count("\n") == 5, "header, two rows, the closing line, the selection"
    for own in OWN_SEQUENCES:
        out = out.replace(own, "")
    assert [c for c in out if not c.isprintable() and c not in "\r\n"] == []


@pytest.mark.parametrize("field", FIELDS)
def test_a_field_that_is_not_what_it_claims_is_withheld(monkeypatch, tmp_path, capsys, field):
    """As in the wallet lookup of update and inject, which runs with withholding on."""
    body = _body()
    rows = [_row(**{field: _hostile(body)}), _row("22222")]
    with withheld_scope(True):
        assert _make_tty_pick_test(["\r"], rows, tmp_path, monkeypatch) == "11111"
    out = capsys.readouterr().out
    _assert_absent(body, out)
    assert "<withheld>" in out
    assert "11111" in out and "22222" in out and OWNER[:24] in out, "still usable"


@pytest.mark.parametrize("field", ["host", "port"])
def test_a_long_field_is_cut(monkeypatch, tmp_path, capsys, field):
    rows = [_row(**{field: "9" * 500}), _row("22222")]
    assert _make_tty_pick_test(["\r"], rows, tmp_path, monkeypatch) == "11111"
    assert max(len(line) for line in capsys.readouterr().out.splitlines()) < 160


@pytest.mark.parametrize("tty", [True, False])
def test_a_dseq_that_is_not_one_is_refused(monkeypatch, tmp_path, capsys, tty):
    body = _body()
    rows = [_row(_hostile(body)), _row("22222")]
    with withheld_scope(True), pytest.raises(RuntimeError) as caught:
        if tty:
            _make_tty_pick_test(["\r"], rows, tmp_path, monkeypatch)
        else:
            from just_akash.api import AkashConsoleAPI, _interactive_pick

            monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
            _interactive_pick(rows, AkashConsoleAPI("key"))
    assert str(caught.value) == REFUSED
    out, err = capsys.readouterr()
    _assert_absent(body, out, err)


def test_a_row_without_a_dseq_cannot_be_selected(monkeypatch, tmp_path, capsys):
    """It is shown, so the menu stays usable, but "?" is never handed to a command."""
    rows = [_row(None), _row("22222")]
    with pytest.raises(RuntimeError, match="without a valid DSEQ"):
        _make_tty_pick_test(["\r"], rows, tmp_path, monkeypatch)
    assert "Selected" not in capsys.readouterr().out


def test_control_ordinary_fields_are_shown(monkeypatch, tmp_path, capsys):
    rows = [_row(), _row("22222"), {"dseq": "33333", "leases": []}]
    picked = _make_tty_pick_test(["\x1b", "[B", "\r"], rows, tmp_path, monkeypatch)
    assert picked == "22222"
    out = capsys.readouterr().out
    assert f"11111  {OWNER[:24]}  host.example:31234" in out
    assert "33333  no lease  no SSH" in out
    assert "Selected: 22222" in out
