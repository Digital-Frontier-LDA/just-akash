"""One redaction context per command for the values its --env / --env-file input carries.

Installed once per command (inject, deploy, update) as early as the values are known,
it remembers every value the input can put on its way out: the VALUE part of each
KEY=VALUE, the whole entry when it has no '=', and each line of a multi-line value
(parser errors quote one line at a time). Error texts, exception messages and log
lines that can carry the input pass `redact()` on their way out. Outside a command
that installed values (or with none installed) every call is a no-op.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from typing import Any, TypeVar

REDACTED = "<redacted>"
# A one-character token would redact ordinary letters out of every message.
_MIN_TOKEN_LENGTH = 2

_ACTIVE: ContextVar[frozenset[str] | None] = ContextVar(
    "just_akash_env_value_redaction", default=None
)

F = TypeVar("F", bound=Callable[..., Any])


def env_tokens(entries: Iterable[str]) -> frozenset[str]:
    """Every value the given --env / --env-file entries can put on output."""
    tokens: set[str] = set()
    for entry in entries:
        if not isinstance(entry, str) or not entry:
            continue
        _key, sep, value = entry.partition("=")
        # No '=': the whole entry is the input value (a bare secret).
        body = value if sep else entry
        tokens.add(body)
        # A parser error quotes one line at a time, so every line of a multi-line
        # value is a value in its own right.
        tokens.update(body.splitlines())
    return frozenset(t for t in tokens if len(t) >= _MIN_TOKEN_LENGTH)


def install(entries: Iterable[str]) -> Any:
    """Remember the values for the rest of this command. Returns the reset token."""
    return _ACTIVE.set(env_tokens(entries) or None)


def reset(token: Any) -> None:
    if token is not None:
        _ACTIVE.reset(token)


def active() -> bool:
    return _ACTIVE.get() is not None


def redact(text: str) -> str:
    """Replace every known value in `text`. A no-op when no values are installed."""
    values = _ACTIVE.get()
    if not values:
        return text
    out = text
    for value in sorted(values, key=len, reverse=True):
        if value in out:
            out = out.replace(value, REDACTED)
    return out


def env_redacted(function: F) -> F:
    """Install the redactor for one deploy()/update() call, from that call's env_vars."""
    signature = inspect.signature(function)

    @functools.wraps(function)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        entries = signature.bind(*args, **kwargs).arguments.get("env_vars") or []
        token = install(entries)
        try:
            return function(*args, **kwargs)
        finally:
            reset(token)

    return wrapped  # type: ignore[return-value]
