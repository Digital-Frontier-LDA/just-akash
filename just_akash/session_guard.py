"""Prevent accidental use of session commands in a public repository's job.

This offline check cannot stop a hostile workflow. Whoever writes the job controls
its environment, its event file and its log. The guard makes no API call.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, NoReturn

REFUSAL = (
    "refused: this command requires a private or internal repository in a job. "
    "Run it at a keyboard or set JUST_AKASH_REPO_VISIBILITY to match the job's "
    "repository visibility (private or internal)."
)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate event field")
    return fields


def _invalid_constant(_value: str) -> NoReturn:
    raise ValueError("invalid JSON constant")


def repo_visibility_guard(capture: str | Path | None = None) -> str | None:
    """Return a fixed refusal for a job unless its environment and event agree.

    Both must say private or internal, with the event's private flag set to true.
    This prevents accidental runs in a public repository's job. A hostile workflow
    can bypass it because the job author controls the environment, event file and log.
    """
    if "GITHUB_ACTIONS" not in os.environ:
        return None
    visibility = os.environ.get("JUST_AKASH_REPO_VISIBILITY")
    if visibility not in ("private", "internal"):
        return REFUSAL
    try:
        event = Path(os.environ["GITHUB_EVENT_PATH"])
        if capture is not None and event.resolve().is_relative_to(Path(capture).resolve()):
            return REFUSAL
        with event.open(encoding="utf-8") as fh:
            payload = json.load(
                fh, object_pairs_hook=_unique_fields, parse_constant=_invalid_constant
            )
    except (OSError, ValueError, RuntimeError, KeyError):
        return REFUSAL
    if not isinstance(payload, dict):
        return REFUSAL
    repo = payload.get("repository")
    if not isinstance(repo, dict):
        return REFUSAL
    if repo.get("visibility") != visibility or repo.get("private") is not True:
        return REFUSAL
    return None
