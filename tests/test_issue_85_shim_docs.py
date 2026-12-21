"""Doc guards: the issue-#85 shim wording in ARCHITECTURE.md and MODULE_REFERENCE.md.

``LeaseShellTransport._dispatch_frame`` (``just_akash/transport/lease_shell.py``)
returns 0 for exactly two result-frame shapes — a result payload that is a JSON
object with a null ``exit_code``, or with no ``exit_code`` key — and raises for
every other malformed frame; a clean close before any result frame raises too.
Both docs said a malformed frame AND a clean close "both raise", which is false
for those two shapes. The guards pin the corrected wording, not loosely:

- the return-0 must attach to the two shapes only, as "still returns 0" — a
  rewording to "reports a nonzero code" or "raises RuntimeError" fails;
- the shim must be described as logging a warning and being able to emit the
  ``EXEC_EXIT_CODE_UNKNOWN`` diagnostic, with the survey
  (``analyze-telemetry --shim-survey``) counting the probe records — the shim
  itself does not count;
- the exception clause must follow the clean-close statement, so it attaches to
  the malformed-frame clause, not to the clean close.

Doc tests only: they read the markdown and assert pinned phrasings; nothing in
``just_akash`` is imported or executed.
"""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

# Pinned contiguous runs of words, compared after whitespace is normalised so a
# re-wrap of the doc does not read as a rewording.
ARCH_CLEAN_CLOSE = "A clean close with no 102 now raises rather than return 0"
ARCH_MALFORMED = "A malformed 102 raises too, with one temporary exception (issue #85)"
REF_CLEAN_CLOSE = "a clean close before any result now raises rather than return 0"
REF_MALFORMED = "A malformed result frame raises too, with one temporary exception (issue #85)"
# The shim keeps the old behaviour: 0. A "nonzero code" or a raise here is the
# exact regression these guards exist to fail.
SHIM_RETURNS_ZERO = (
    "a result payload that is a JSON object with a null `exit_code` or no "
    "`exit_code` key still returns 0"
)
SHIM_OBSERVABILITY = "it logs a warning and can emit an `EXEC_EXIT_CODE_UNKNOWN` diagnostic"
SHIM_SURVEY = "the survey (`analyze-telemetry --shim-survey`) counts the probe records"


def _normalized(doc: str) -> str:
    path = REPO_ROOT / "docs" / doc
    assert path.is_file(), f"missing doc: {path}"
    return " ".join(path.read_text(encoding="utf-8").split())


def _pins(doc: str) -> str:
    text = _normalized(doc)
    for phrasing in (
        "clean close",
        "malformed",
        SHIM_RETURNS_ZERO,
        SHIM_OBSERVABILITY,
        SHIM_SURVEY,
    ):
        assert phrasing in text, (
            f"{doc} no longer says the issue-#85 shim keeps returning 0 for the "
            f"null/missing exit_code shapes (or says every malformed frame raises) "
            f"while {phrasing!r} is missing: the doc and lease_shell.py disagree"
        )
    return text


def test_architecture_pins_the_shim_exception_on_the_malformed_clause():
    text = _pins("ARCHITECTURE.md")
    for phrasing in (ARCH_CLEAN_CLOSE, ARCH_MALFORMED):
        assert phrasing in text, f"ARCHITECTURE.md rewording lost the pinned claim: {phrasing!r}"
    # The exception must sit on the malformed 102 clause: the clean-close
    # statement comes first and stands on its own.
    assert text.find(ARCH_MALFORMED) > text.find(ARCH_CLEAN_CLOSE), (
        "ARCHITECTURE.md lets the issue-#85 exception attach to the clean close "
        "instead of to the malformed 102"
    )


def test_module_reference_pins_the_shim_exception_on_the_malformed_clause():
    text = _pins("MODULE_REFERENCE.md")
    for phrasing in (REF_CLEAN_CLOSE, REF_MALFORMED):
        assert phrasing in text, (
            f"MODULE_REFERENCE.md rewording lost the pinned claim: {phrasing!r}"
        )
    assert text.find(REF_MALFORMED) > text.find(REF_CLEAN_CLOSE), (
        "MODULE_REFERENCE.md lets the issue-#85 exception attach to the clean close "
        "instead of to the malformed result frame"
    )
