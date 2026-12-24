"""Task-local logging boundary for credential-bearing tenant SDL.

This changes diagnostics, never request data, retries, create receipts or delivery.
Public operations retain their existing messages. Do not identify secrets by value:
remote responses may escape or transform a credential before echoing it.
"""

from __future__ import annotations

import inspect
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from functools import wraps
from http.client import IncompleteRead
from pathlib import Path
from typing import Any, NoReturn

import yaml
from yaml.nodes import MappingNode, ScalarNode, SequenceNode

from .address import is_canonical_akash_address

_ACTIVE: ContextVar[bool] = ContextVar("akash_confidential_sdl", default=False)
_READER_KEYS = ("DOCKERHUB_PULL_USERNAME", "DOCKERHUB_PULL_TOKEN")
# These phrases already control existing create, lease and credit decisions.
_RETRY_MARKERS = (
    "already exists",
    "no longer open",
    "no lease for deployment",
    "jwt has invalid claims",
    "insufficient credit",
    "insufficient balance",
    "payment required",
    "http 402",
    "status 402",
    "status_code=402",
    "(402)",
)


def active() -> bool:
    return _ACTIVE.get()


def credential_content(content: str) -> bool:
    """Inspect YAML nodes without constructing objects or losing duplicate keys.

    JSON manifests are YAML too. Parse failures are confidential: a malformed private
    document must not expose its contents through a parser error before submission.
    The visited set bounds aliases, including cycles; every unique node is inspected.
    """
    try:
        root = yaml.compose(content, Loader=yaml.SafeLoader)
    except (yaml.YAMLError, RecursionError):
        return True
    pending = [root] if root is not None else []
    seen: set[int] = set()
    while pending:
        node = pending.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, MappingNode):
            for key, value in node.value:
                if isinstance(key, ScalarNode) and key.value == "credentials":
                    return True
                pending.extend((key, value))
        elif isinstance(node, SequenceNode):
            pending.extend(node.value)
        elif isinstance(node, ScalarNode) and any(
            node.value.partition("=")[0] == key for key in _READER_KEYS
        ):
            return True
    return False


def canonical_dseq(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return False
    text = str(value)
    return re.fullmatch(r"[1-9][0-9]{0,19}", text) is not None and int(text) <= 2**64 - 1


def display(value: object, kind: str) -> str:
    """Private diagnostics expose only structurally verified lifecycle metadata.

    This never rewrites the transport or auction data. A malformed remote field
    may echo any part of a payload; printable string/type alone is insufficient.
    """
    if not active():
        return str(value)
    valid = False
    if kind == "address_list":
        return (
            str([display(item, "address") for item in value])
            if isinstance(value, list)
            else "<withheld>"
        )
    if kind == "number":
        valid = type(value) is int or type(value) is float and math.isfinite(value)
    elif kind == "bool":
        valid = type(value) is bool
    elif kind == "dseq":
        valid = canonical_dseq(value)
    elif kind == "address":
        valid = isinstance(value, str) and is_canonical_akash_address(value)
    elif kind == "state":
        valid = isinstance(value, str) and value in {"open", "active", "closed", "lost", "?"}
    elif kind == "denom":
        valid = isinstance(value, str) and value in {"uakt", "uact"}
    return str(value) if valid else "<withheld>"


def diagnostic_context(context: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in context.items():
        if key in {"dseq", "provider", "account"}:
            kind = "dseq" if key == "dseq" else "address"
            result[key] = display(value, kind)
        elif (
            isinstance(value, bool)
            or value is None
            or type(value) is int
            or type(value) is float
            and math.isfinite(value)
        ):
            result[key] = value
        else:
            result[key] = "<withheld>"
    return result


def protect_content(content: str) -> None:
    """Check the actual read/transformed bytes, not only the preflight file snapshot."""
    if credential_content(content):
        _ACTIVE.set(True)


def request_is_confidential(data: Any) -> bool:
    if active():
        return True
    if isinstance(data, dict):
        for key, value in data.items():
            if key in ("credentials", "sealedSecrets"):
                return True
            if key in ("sdl", "manifest") and isinstance(value, str) and credential_content(value):
                return True
            if request_is_confidential(value):
                return True
    elif isinstance(data, list):
        return any(request_is_confidential(value) for value in data)
    return False


# Fixed local refusals for an "already exists" create reply (#545). Neither carries upstream
# prose, so both may cross the private error boundary verbatim.
RECEIPT_CREATE_ALREADY_EXISTS = (
    "Receipt-bound create already exists; reconcile the recorded operation before retrying"
)
CREATE_ALREADY_EXISTS_UNRESOLVED = (
    "Create returned 'already exists'; the create outcome is unresolved. No deployment was "
    "closed and no second create was sent. Reconcile by exact DSEQ, or re-run with "
    "--recover-stale-on-conflict to opt in to the stale-deployment recovery."
)
_FIXED_REFUSALS = frozenset({RECEIPT_CREATE_ALREADY_EXISTS, CREATE_ALREADY_EXISTS_UNRESOLVED})

INVALID_LISTED_DSEQ = "the Console listed a deployment without a valid DSEQ; pass --dseq"

# update()'s refusals of a sealed-secrets request. They name no secret and no variable.
SEALED_NAMES_REQUIRED = (
    "sealed_secrets and sealed_names must be given together; no update submitted"
)
SEALED_NAME_UNLISTED = (
    "the SDL references a secret that sealed_names does not list; no update submitted"
)
SEALED_ENV_CONFLICT = "an --env name is also a sealed secret; no update submitted"
SEALED_NOT_A_JWE = "sealed_secrets is not a compact JWE; no update submitted"
SEALED_FOR_OTHER_SDL = "sealed_secrets is bound to a different SDL text; no update submitted"

# Our own fixed local refusals: they carry no upstream text at all, so they cross
# the boundary unchanged. Exact strings first; the parameterized ones (a position,
# a line/column, a path) by shape. Anything that is not one of these is treated as
# upstream prose and reduced to its fixed classification.
_FIXED_LOCAL_MESSAGES = frozenset(
    {
        # The lease-shell transport's own errors (transport/lease_shell.py).
        "the stdin channel never became ready (no ready marker from the remote command "
        "within its deadline); nothing was sent",
        "the stdin channel never became ready (no ready marker from the remote command); "
        "nothing was sent",
        "provider-proxy closed the session before the stdin channel was ready",
        "the remote command exited before its stdin channel was ready",
        "the provider reported a failure before stdin was ready",
        "the session ended after the payload was sent, before the write was confirmed; "
        "its outcome is unknown, so retry the inject",
        "the provider reported a failure while writing stdin",
        "the write was never confirmed (no completion marker or result)",
        "provider-proxy closed the connection without sending a result (exit-code) frame; "
        "the command's exit code is unknown. Re-run; if this persists the provider may be "
        "closing the session early.",
        "Cannot resolve provider hostUri: no provider address found in lease data.",
        "receipt SDL is not valid YAML",
        "receipt SDL must be a YAML mapping",
        "receipt placement group names must be scalar strings",
        "receipt requires at least one placement group in the submitted SDL",
        "receipt group population contains duplicate placement names",
        "receipt deployment entries must map service names to placements",
        "receipt deployment placement names must be scalar strings",
        "receipt requires profiles.placement and deployment references to contain the "
        "same complete group population in the same gseq order",
        "receipt owner must be a canonical akash1 address",
        "receipt operation ID has an invalid or empty shape",
        "receipt credential binding has an invalid shape",
        "receipt path must be absolute",
        "receipt parent must be a real directory, not a symlink",
        "receipt parent must be owned by the current user",
        "receipt parent must have exact private mode 0700",
        "create returned a non-canonical DSEQ; submitting receipt retained",
        "create returned a DSEQ outside uint64; submitting receipt retained",
        "AKASH_API_KEY or AKASH_API_KEYS must be set",
        "No deployment selected",
        INVALID_LISTED_DSEQ,
        SEALED_NAMES_REQUIRED,
        SEALED_NAME_UNLISTED,
        SEALED_ENV_CONFLICT,
        SEALED_NOT_A_JWE,
        SEALED_FOR_OTHER_SDL,
        # The one-shot create client's refusals (authorized_console.py), raised in _request.
        "Console request differs from the registered HTTPS origin",
        "Only the bound status-only owner probe is supported",
        "Only the exact deployment create mutation is supported",
        "Console create POST already consumed",
        "Console create requires exact prepared bytes",
        "No bound Console create authority",
        "Console create authority differs from the exact current request",
    }
)
_FIXED_LOCAL_PATTERNS = (
    # The lease-shell transport's own errors that carry a count, a time or the DSEQ.
    re.compile(
        r"Failed to re-authenticate after [0-9]+ attempts\."
        r"( Check that AKASH_API_KEY is valid and the deployment is active\.)?"
    ),
    re.compile(
        r"provider-proxy sent nothing for [0-9.e+-]+s\. The command may still be running on the "
        r"container, or the provider may have stopped responding\. Raise recv_timeout in "
        r"TransportConfig if the command is expected to stay silent for longer\."
    ),
    re.compile(
        r"No leases found for deployment [0-9]{1,20}\. "
        r"The deployment may not have an active lease yet\."
    ),
    re.compile(
        r"Deployment [0-9]{1,20} has not reported any service in its lease status yet, so the "
        r"target container cannot be inferred\. This usually means the deployment is still "
        r"starting -- but note the Console API populates lease\.status\.services LAZILY, so it "
        r"can stay empty even after a container is demonstrably running\. If you know which "
        r"container you want, pass --service <name> \(CLI\) or service_name \(TransportConfig\) "
        r"to skip inference entirely\."
    ),
    re.compile(
        r"provider_proxy_url must use a TLS scheme \(https/wss\); got '(http|ws)?'\. "
        r"A plaintext proxy endpoint is not supported\."
    ),
    re.compile(r"SDL is not valid YAML: line \d+, column \d+"),
    re.compile(r"SDL is not valid YAML \(unknown location\)"),
    re.compile(r"Invalid --env #\d+: expected KEY=VALUE"),
    re.compile(r"receipt SDL must contain exactly one mapping at .+"),
    re.compile(r"receipt parent does not exist: .+"),
    re.compile(r"receipt path already exists; refusing to overwrite: .+"),
    # The wallet lookup's own refusals: a DSEQ, counts and our verdict, nothing remote.
    re.compile(
        r"deployment [0-9]{1,20} was not readable under any of [0-9]+ configured Console wallets"
    ),
    re.compile(
        r"OWNER_LOOKUP_UNREACHABLE: deployment [0-9]{1,20} could not be read: the owner-lookup "
        r"wall-clock deadline \([0-9]+s\) expired with [0-9]+ of [0-9]+ configured wallet\(s\) "
        r"tried \(attempts per wallet position: \[[0-9, ]*\]\); "
        r"ownership is unproven, not disproven"
    ),
    re.compile(
        r"OWNER_LOOKUP_UNREACHABLE: deployment [0-9]{1,20} could not be read: at least one "
        r"configured Console wallet did not answer within its retry budget \(attempts per wallet "
        r"position: \[[0-9, ]*\]\), so ownership is unproven, not disproven"
    ),
)
_API_ERROR_PREFIX = re.compile(r"API Error \([0-9]{3}\): ")
# Our own fixed operational wrappers. Their tail always carries the output of
# error_text() (an already-classified refusal) or of display() (structurally
# verified when active), never raw upstream prose: a tail that survives
# re-classification unchanged is safe to carry through the boundary.
_OWN_MESSAGE_PREFIXES = (
    "Failed to create deployment: ",
    "Failed to create deployment after retry: ",
    "Failed to create lease: ",
)
_OWN_UPDATE_MESSAGE = re.compile(r"Failed to update deployment \d+: ")


def _fixed_local_message(message: str) -> bool:
    """True for our own fixed text: fixed refusals, fixed shapes, and fixed
    operational wrappers over an already-classified tail."""
    if message in _FIXED_LOCAL_MESSAGES:
        return True
    if any(pattern.fullmatch(message) for pattern in _FIXED_LOCAL_PATTERNS):
        return True
    for prefix in _OWN_MESSAGE_PREFIXES:
        if message.startswith(prefix):
            tail = message[len(prefix) :]
            return withheld_error(tail) == tail
    match = _OWN_UPDATE_MESSAGE.match(message)
    if match:
        tail = message[match.end() :]
        return withheld_error(tail) == tail
    return False


def withheld_error(error: object) -> str:
    """Only fixed classifications may cross the private error boundary."""
    message = str(error)
    if message in _FIXED_REFUSALS:
        return message  # Fixed local refusal, not upstream prose or replay authority.
    if _fixed_local_message(message):
        # Our own fixed local refusals: the position-only --env error, the YAML
        # line/column refusal, the receipt refusals, and the fixed operational
        # wrappers over an already-classified tail. They name nothing upstream.
        return message
    # _request puts the real HTTP status in front of the errors it raises: keep it.
    api = _API_ERROR_PREFIX.match(message)
    return _classification(message, api.group(0) if api else "")


def withheld_upstream_error(message: str) -> str:
    """Classify text that came from the Console. Our own fixed local messages and status
    prefix are never recognised here: a remote message can copy their shape and carry
    input in it. The caller adds the real HTTP status."""
    return _classification(message)


def _classification(message: str, prefix: str = "") -> str:
    """The fixed phrases found in ``message``, after ``prefix``; nothing else of it."""
    text = message.lower()
    if "non-retryable create outcome ambiguous" in text:
        return "NON-RETRYABLE CREATE OUTCOME AMBIGUOUS: credential-bearing operation failed"
    markers = [marker for marker in _RETRY_MARKERS if marker in text]
    if text.startswith("connection error:"):
        prefix = "Connection error: "
    detail = "; ".join(markers) if markers else "credential-bearing operation failed"
    return f"{prefix}{detail} (details withheld)"


def error_text(error: object) -> str:
    if not active():
        return str(error)
    if isinstance(error, Exception):
        # A structured error name/body may be interpolated separately after its
        # message. Sanitize the object too, before any such diagnostic is emitted.
        sanitize_exception(error)
    return withheld_error(error)


class WithheldError(RuntimeError):
    """Stands in for an exception class that carries input and is not a RuntimeError.

    The CLIs report it like any error, but without deploy's completion line: such a
    failure (a response cut off mid-read, say) leaves the create's outcome unknown, so a
    "submitting" receipt must stay pending.
    """


class WithheldTransportError(WithheldError):
    """Stands in for a response cut off mid-read, which the owner lookup must still read as
    an outage (owner_lookup.is_transport_error), not as an answer."""


# str() of these classes reads only args (and, for OSError, the slots cleared below).
# Any other class builds its text from its own fields, so new args would not clean it.
_ARGS_ONLY_STR = (BaseException.__str__, OSError.__str__, KeyError.__str__)
# Text a field may keep: our own fixed codes, which callers decide on.
_FIELD_CODES = frozenset(
    {
        "origin_response_timeout",
        "OWNER_LOOKUP_UNREACHABLE",
        "NO_CREDENTIAL_MATCHES_OWNER",
        "OWNER_LOOKUP_UNREADABLE",
    }
)


def _clear_fields(error: Exception) -> bool:
    """Empty every field of ``error`` that may hold text; True if there was one.

    Numbers, booleans and _FIELD_CODES stay: callers read the HTTP status, the retry
    metadata and the lookup verdict.
    """
    fields = vars(error)
    found = False
    for name, value in list(fields.items()):
        if value is None or isinstance(value, (bool, int, float)):
            continue
        if isinstance(value, str) and (not value or value in _FIELD_CODES):
            continue
        fields[name] = type(value)() if type(value) in (str, bytes, list, dict) else None
        found = True
    return found


# Fields that built-in classes keep outside __dict__. `obj` is the object that was read.
_BUILTIN_FIELDS: tuple[tuple[type[Exception], tuple[str, ...]], ...] = (
    (AttributeError, ("name", "obj")),
    (NameError, ("name",)),
    (StopIteration, ("value",)),
    (ImportError, ("name", "path", "name_from")),
    (SyntaxError, ("filename", "text", "print_file_and_line")),
    (OSError, ("filename", "filename2")),
    (UnicodeError, ("object", "reason", "encoding")),
)


def _clear_builtin_fields(error: Exception, text: str) -> None:
    """Empty the fields above; ``text`` is the fixed text that takes a message's place."""
    for base, names in _BUILTIN_FIELDS:
        if not isinstance(error, base):
            continue
        for name in names:
            value = getattr(error, name, None)
            if value is not None:
                # str() of a UnicodeError needs these fields to keep their type.
                setattr(error, name, type(value)() if base is UnicodeError else None)
    if isinstance(error, (ImportError, SyntaxError)):
        error.msg = text  # their str() reads it before args


def sanitize_exception(error: Exception) -> Exception:
    """Return an exception that is safe to print, log or raise in place of ``error``.

    Our own and most built-in classes stay the same object, with every field that may hold
    text emptied. UnicodeError keeps its whole input, and some classes (YAML, websocket
    close, subprocess) build their text from other fields: those are replaced by their
    built-in base class with fixed text, or by WithheldError when they have none the
    callers know. So is any library class that kept text in a field (a malformed status
    line, a JSON error's document). The original's args, chain and built-in fields are
    cleaned too, for a caller that ignores the return value.
    To raise the result, use raise_sanitized.
    """
    text = withheld_error(error)
    error.args = (text,)
    error.__cause__ = None
    error.__context__ = None
    _clear_builtin_fields(error, text)
    if isinstance(error, OSError):
        # OSError.__str__ may use this slot instead of args. Keep errno, but not an
        # untrusted strerror echo (including a socket exception's reason).
        error.strerror = "details withheld" if error.errno is not None else None
    package = type(error).__module__.partition(".")[0]
    replace = isinstance(error, UnicodeError) or type(error).__str__ not in _ARGS_ONLY_STR
    # A library class with its own str() keeps its __dict__: it may be classified again.
    if (not replace or package == "builtins") and _clear_fields(error):
        replace = replace or package not in ("builtins", "just_akash")
    if replace:
        for base in (
            UnicodeError,
            yaml.YAMLError,
            ConnectionError,
            OSError,
            ValueError,
            RuntimeError,
        ):
            if isinstance(error, base):
                return base(text)
        return (
            WithheldTransportError(text)
            if isinstance(error, IncompleteRead)
            else WithheldError(text)
        )
    return error


def raise_unchained(error: Exception) -> NoReturn:
    """Raise ``error`` with no chain, also while another exception is being handled."""
    try:
        raise error from None
    except Exception:
        # `from None` only hides the context: the error would still hold the exception
        # being handled there. A bare raise does not set it again.
        error.__context__ = None
        raise


def raise_sanitized(error: Exception) -> NoReturn:
    """Raise the sanitized form of the exception being handled, with no chain."""
    raise_unchained(sanitize_exception(error))


@contextmanager
def withheld_scope(private: bool) -> Iterator[None]:
    """The one withholding boundary, used by deploy, update and inject.

    Withholding is on inside when ``private`` is true or it was already on. An Exception
    that leaves while it is on is sanitized. KeyboardInterrupt and SystemExit pass
    through. The switch is reset on every exit, so a library caller's next public
    command stays public.
    """
    token = _ACTIVE.set(private or active())
    try:
        yield
    except Exception as error:
        if active():
            raise_sanitized(error)
        raise
    finally:
        _ACTIVE.reset(token)


def sdl_operation(function):
    """Scope the complete lifecycle, including read-back/cleanup error diagnostics.

    The final transformed SDL is checked again by the preparation decorator. Context
    tokens reset even on failure, so a later public operation cannot inherit this mode.
    This reads only the explicit SDL path; it never reads a dotenv or ambient token.
    """
    signature = inspect.signature(function)

    @wraps(function)
    def scoped(*args, **kwargs):
        values = signature.bind(*args, **kwargs).arguments
        private = False
        path = values.get("sdl_path")
        if path is not None:
            source = Path(path)
            if values.get("gpu"):
                variant = source.with_name(f"{source.stem}-gpu{source.suffix}")
                if variant.exists():
                    source = variant
            # Preserve the operation's existing missing/unreadable-file error.
            with suppress(OSError):
                private |= credential_content(source.read_text())
        # An explicit --env / --env-file value is withheld by declaration, not by
        # content: without looking at it, any supplied value can end up in a parser
        # error or an upstream echo. protect_content still covers embedded
        # credentials for SDLs that carry no --env input at all.
        private |= any(isinstance(value, str) and value for value in values.get("env_vars") or [])
        private |= values.get("sealed_secrets") is not None
        with withheld_scope(private):
            return function(*args, **kwargs)

    return scoped
