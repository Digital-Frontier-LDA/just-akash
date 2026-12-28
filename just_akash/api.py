#!/usr/bin/env python3
"""
Akash Console API client with CLI dispatch.

Provides:
- AkashConsoleAPI class for interacting with Akash Console API
- CLI subcommands: list, status, close, close-all, tag
- Shared helpers: _confirm, _json_output
"""

import base64
import contextlib
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.client import HTTPException, IncompleteRead
from pathlib import Path
from typing import Any

from ._confidential import (
    CREATE_ALREADY_EXISTS_UNRESOLVED,
    INVALID_LISTED_DSEQ,
    RECEIPT_CREATE_ALREADY_EXISTS,
    WithheldError,
    WithheldTransportError,
    active,
    canonical_dseq,
    display,
    raise_sanitized,
    raise_unchained,
    request_is_confidential,
    sanitize_exception,  # noqa: F401 - kept for callers that import it from here
    withheld_upstream_error,
)

logger = logging.getLogger("akash.api")

# ⛔ THE ONE SOCKET TIMEOUT FOR EVERY CONSOLE HTTP CALL (#368). Without it, a socket
# that connects and then never sends a byte raised nothing at all — a lookup or close
# could hang until the GitHub job timeout, and no retry budget bounds that in wall time.
# 180s rather than something tight because the origin is MEASURED to answer slowly and
# still usefully: a committed-then-500 arrived 103s into the request, Cloudflare's own
# 524 at 125s (deploy.py `_report_suspected_orphans` records the shape). Cutting inside
# that envelope would turn answers we currently get — and can classify — into unknowns.
CONSOLE_HTTP_TIMEOUT = 180.0
CI_CONSOLE_ORIGIN = "https://console-api.akash.network"


CONSOLE_HOST = "console-api.akash.network"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validated_console_url(url: str) -> str:
    """The Console origin the SPENDING key may be sent to, or ValueError (#375).

    Accepted: https://console-api.akash.network (default port, no path) and, for the
    local fake Console in tests, http or https on a loopback host. Anything else (plain
    http to the real host, a look-alike or sibling host, another port, userinfo, a path,
    a query) would hand x-api-key to whoever answers, so it is refused before any
    request is built.
    """
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("Console URL is not a valid URL") from None
    clean = (
        parts.username is None
        and parts.password is None
        and parts.path in ("", "/")
        and not parts.query
        and not parts.fragment
    )
    if clean and parts.scheme == "https" and host == CONSOLE_HOST and port in (None, 443):
        return url
    if clean and parts.scheme in ("http", "https") and host in _LOOPBACK_HOSTS:
        return url
    raise ValueError(
        f"Console URL must be https://{CONSOLE_HOST} or a loopback test console; "
        "refusing to send the Console API key anywhere else"
    )


class _NoConsoleRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


TAGS_FILE = Path(__file__).resolve().parent.parent / ".tags.json"


def _load_tags() -> dict[str, str]:
    if TAGS_FILE.exists():
        try:
            data = json.loads(TAGS_FILE.read_text())
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}
    return {}


def _save_tags(tags: dict[str, str]):
    content = json.dumps(tags, indent=2) + "\n"
    fd, tmp_path = tempfile.mkstemp(dir=TAGS_FILE.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(content)
        os.replace(tmp_path, str(TAGS_FILE))
    except BaseException:
        os.unlink(tmp_path) if os.path.exists(tmp_path) else None
        raise


def _get_tag(dseq: str) -> str:
    return _load_tags().get(str(dseq), "")


def _resolve_dseq(identifier: str) -> str:
    if not identifier:
        return ""
    tags = _load_tags()
    for dseq, tag in tags.items():
        if tag == identifier:
            return dseq
    if identifier.isdigit():
        return identifier
    print(f"Error: No deployment found with tag '{identifier}'")
    print(f"Active tags: {', '.join(tags.values()) or 'none'}")
    sys.exit(1)


def _confirm(prompt: str, yes: bool = False) -> bool:
    if yes:
        return True
    try:
        return input(prompt).strip().lower() == "y"
    except (EOFError, KeyboardInterrupt):
        return False


def _add_bulk_close_scope_args(parser: Any) -> None:
    """The scope flags `destroy-all` and `close-all` share (just-akash-73o)."""
    parser.add_argument(
        "--run-tag",
        default=None,
        help="Close deployments whose group name carries this run id (just-akash-<x>.<run id>)",
    )
    parser.add_argument(
        "--allow-dseq",
        action="append",
        default=[],
        help="Close this dseq (repeatable, comma-separated). Prod placements are still refused.",
    )
    parser.add_argument(
        "--project-id",
        default=None,
        help="The caller's Console project; needed for --yes (or JUST_AKASH_CONSOLE_PROJECT_ID)",
    )
    parser.add_argument(
        "--override-protected",
        action="store_true",
        help=(
            "HUMAN ONLY: close allowlisted prod/protected dseqs. "
            "Refused in CI, from an agent, or without a TTY."
        ),
    )


def _run_scoped_bulk_close(client: Any, args: Any, on_empty_listing: Any = None) -> int:
    """List, print the plan, and close only the scope, only with --yes. Returns an exit code."""
    from . import bulk_close

    run_tag = getattr(args, "run_tag", None)
    allow = getattr(args, "allow_dseq", None) or []
    if not run_tag and not allow:
        # Refused here too, not only in close_all_deployments: the CLI must hold the line
        # whatever client it is handed.
        print(bulk_close.UNSCOPED_MESSAGE)
        return 2
    execute = bool(getattr(args, "yes", False))
    project = (getattr(args, "project_id", None) or "").strip() or bulk_close.project_from_env()
    if execute and not project:
        print(
            "Refusing to close without the caller's Console project: pass --project-id "
            f"(or set {bulk_close.PROJECT_ENV}). An unbound key reaches every project."
        )
        return 2
    try:
        result = client.close_all_deployments(
            run_tag=run_tag,
            allow_dseqs=allow,
            execute=execute,
            override_protected=bool(getattr(args, "override_protected", False)),
            project_id=project,
        )
    except PermissionError as e:
        print(f"Refused: {e}")
        return 2
    except ValueError as e:
        print(f"Refused: {e}")
        return 2
    if not result["plan"] and on_empty_listing is not None:
        on_empty_listing()
    print(bulk_close.format_plan(result["plan"]))
    if result["dry_run"]:
        print("\nDry run: nothing closed. Re-run with --yes to close the CLOSE rows.")
        return 0
    tags = _load_tags()
    for dseq in result["closed_dseqs"]:
        tags.pop(dseq, None)
    _save_tags(tags)
    print(f"\nClosed {len(result['closed_dseqs'])} deployment(s).")
    return 1 if result["failed_dseqs"] else 0


def _json_output(data: dict[str, Any] | list[Any]) -> str:
    return json.dumps(data, indent=2)


def _unwrap_data(response: Any) -> dict[str, Any]:
    """Extract the dict payload from a Console API response.

    Accepts both the ``{"data": {...}}`` envelope and a bare dict body. Returns
    ``{}`` for anything without a usable dict payload — including the
    ``{"data": null}`` shape some endpoints use for "no record", which must NOT
    leak back to callers as a truthy wrapper.
    """
    if not isinstance(response, dict):
        return {}
    data = response.get("data", response)
    return data if isinstance(data, dict) else {}


def withheld_error(error: object) -> str:
    """Kept for callers that import it from here. Only the fixed classifications and the
    two fixed "already exists" refusals pass: stricter than _confidential.withheld_error,
    which also keeps our own local messages."""
    message = str(error)
    if message in (RECEIPT_CREATE_ALREADY_EXISTS, CREATE_ALREADY_EXISTS_UNRESOLVED):
        return message
    return withheld_upstream_error(message)


class AkashAPIError(RuntimeError):
    """An HTTP error from the Console API, carrying the fields that tell an
    UPSTREAM failure from OUR bad request.

    ⛔ EVERY HTTP ERROR USED TO ARRIVE AS THE SAME `RuntimeError`. A Cloudflare
    524 — the proxy giving up on Akash's origin after 120s — was indistinguishable
    from a 400 saying our SDL is wrong, except by substring-matching the message.
    So an upstream outage read as a test failure, the E2E leg looked "flaky", and
    it got re-run by hand at real Akash cost per round (#266).

    ⚠ STILL A RuntimeError SUBCLASS, DELIBERATELY — and the distinction is worth
    stating precisely, because an earlier wording here was not. `except
    RuntimeError` still catches it, so every handler in the tree keeps working.
    But `type(e)` is now `AkashAPIError`, NOT `RuntimeError`: a caller testing
    `type(e) is RuntimeError` would break. Nothing does today. Saying this
    "changes neither the type callers catch" was true of the CATCH and false of
    the TYPE — accurate enough to be believed and imprecise enough to mislead.

    WHAT IS CONTRACTUALLY PRESERVED IS THE STRING. `str(e)` is byte-identical to
    the message this used to raise, because parsing it is what callers actually
    do — `"already exists" in str(e).lower()` in deploy.py, `_is_credit_error` in
    cleanup_stale. The structured fields are added BESIDE the message, never
    inside it, so no substring match can shift underneath those callers.
    Legacy credential-bearing SDL/manifest operations retain only fixed retry
    classifications, withholding arbitrary upstream prose/body. Public legacy
    operations retain the original string. The opt-in CIConsoleAPI deliberately
    omits all response details that can echo runtime secrets.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int,
        body: str = "",
        retryable: bool | None = None,
        retry_after: int | None = None,
        error_name: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body
        # ⚠ `retryable` is the UPSTREAM'S CLAIM, recorded, not believed. See
        # is_upstream_timeout() for why this must not be read as "safe to repeat".
        self.retryable = retryable
        self.retry_after = retry_after
        self.error_name = error_name

    def is_upstream_timeout(self) -> bool:
        """True when the PROXY gave up on the origin — 524, or an explicit
        origin_response_timeout.

        ⛔ THIS DOES NOT MEAN "SAFE TO RETRY", AND THE DISTINCTION IS THE WHOLE
        POINT. Cloudflare's `retryable: true` describes ITS OWN proxy semantics;
        it cannot describe whether Akash's origin committed the transaction,
        because Cloudflare does not know. This repo has MEASURED the other case:
        `_report_suspected_orphans` in deploy.py records that "a gateway 500, a
        PROXY TIMEOUT or a dropped connection can land AFTER the transaction
        committed — measured shape: HTTP 500 returned 103 SECONDS into the
        request". The 524 in #266 arrived at 125s. Same shape.

        So this answers "was the fault ours?" — which is what decides whether a
        red E2E leg indicts the change under test. It does NOT answer "may I send
        it again?", which for a non-idempotent create needs a positive read-back.
        """

        return self.status == 524 or self.error_name == "origin_response_timeout"


class ListingTruncated(RuntimeError):
    """A capped listing stopped before its end (openmix-wxs8). Distinct from an inconsistent
    or failed listing so a caller can report "truncated" rather than "unavailable"."""


#: A canonical Akash account address (bech32 body of 38 lowercase alphanumerics).
_ACCOUNT_RE = re.compile(r"akash1[a-z0-9]{38}")


def _jwt_dseq(dseq: Any) -> int:
    """The dseq a JWT names, as the schema's positive integer. openmix-q2mfu: there is no
    dseq-less JWT -- "0", "", None or a non-integer raise before anything is sent."""
    text = str(dseq) if isinstance(dseq, (str, int)) and not isinstance(dseq, bool) else ""
    if not text.isascii() or not text.isdigit() or int(text) < 1:
        raise ValueError(f"a Console JWT names the deployment it is for; got dseq {dseq!r}")
    return int(text)


class AkashConsoleAPI:
    _protect_runtime_payloads = False
    # PAGE SIZE for list_deployments, which pages with `skip` until the listing is
    # complete (see that method's docstring; it no longer stops at one page).
    #
    # ⛔ 100 IS THE SERVER'S MAXIMUM, NOT A PREFERENCE. This was 1000 until
    # 2026-09-18, when the Console API began rejecting it outright and naming the
    # bound in its own response body:
    #
    #     GET /v1/deployments?limit=1000 -> HTTP 400
    #     {"code":"validation_error","data":[{"code":"too_big","maximum":100,
    #       "inclusive":true,"path":["limit"]}]}
    #
    # Every caller raised AkashAPIError, which took down `Cleanup stale deployments`
    # and `Provider canary` here plus ci_cleanup_runner_deployments.py (Blazing-Back)
    # and akash-stale-sweep.sh (blazing) — 8 consecutive CI failures across 3
    # workflows from 2026-09-17T23:15Z. Raising this above 100 breaks all of them
    # again; the server, not this constant, decides the ceiling.
    #
    # The "over-ask" design survives intact: observed holdings are 15-27
    # deployments, so 100 still keeps ~4x headroom. What DID change is that the
    # `len(deployments) >= LIST_LIMIT` warning was effectively unreachable at 1000 and
    # reachable at 100. Since 2026-09-28 a full page fetches the next page instead.
    LIST_LIMIT = 100
    # This many INCONSISTENT whole passes RAISE (a multi-page listing also needs a
    # second, identical pass before it is trusted).
    LIST_ATTEMPTS = 3
    # The pause before retry k (k = 1, 2, …) is LIST_RETRY_SLEEP_S * LIST_RETRY_BACKOFF**(k-1):
    # 2 s, then 12 s (#281). Bid probe 2026-11-19 saw a single page report total = rows + 1
    # on all 3 passes ~2 s apart, three runs out of four, right after its own create/close
    # cycle. A Console count that settles within ~14 s is accepted; one that never settles
    # still raises after LIST_ATTEMPTS.
    LIST_RETRY_SLEEP_S = 2.0
    LIST_RETRY_BACKOFF = 6.0
    # (rows so far, total) of the last page the last pass read; logged per pass (#281).
    _last_list_shape: tuple[int, int | None] = (0, None)
    # 50 pages x 100 = 5000 deployments; past that, a server ignoring `skip` is likelier.
    LIST_MAX_PAGES = 50

    """Client for Akash Console API (https://console-api.akash.network)"""

    def __init__(self, api_key: str, base_url: str | None = None):
        self.base_url = _validated_console_url(
            base_url or os.environ.get("AKASH_CONSOLE_URL", "https://console-api.akash.network")
        )
        self.api_key = api_key
        self.headers = {
            "x-api-key": api_key,
            "Content-Type": "application/json",
            "User-Agent": "akash-just-targets/1.0",
            "Accept": "application/json",
        }

    def _request(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
    ) -> Any:
        url = f"{self.base_url}{endpoint}"
        confidential = self._protect_runtime_payloads or request_is_confidential(data)
        if method.upper() == "GET":
            # A cache in front of the Console API can answer a GET from an earlier
            # response to the same URL (measured: cf-cache-status HIT, max-age=30), so a
            # read may be stale. A per-request unique parameter keeps every read fresh;
            # a `Cache-Control: no-cache` request header was measured NOT to prevent it.
            sep = "&" if "?" in endpoint else "?"
            url = f"{url}{sep}_cb={secrets.token_hex(8)}"

        request_body = json.dumps(data).encode("utf-8") if data else None
        # SDLs can contain a short-lived JIT configuration. Log the actual byte
        # population rather than request values, even on the legacy client.
        log_endpoint = "<CI Console endpoint>" if confidential else endpoint
        logger.debug(
            f"[{_ts()}] API {method} {log_endpoint} body_bytes={len(request_body or b'')}"
        )

        # S310: the URL is built from base_url, which defaults to the https
        # Console API and is operator-set (env var), not external/attacker input.
        req = urllib.request.Request(  # noqa: S310
            url,
            data=request_body,
            headers={k: v for k, v in self.headers.items() if k.lower() != "x-api-key"},
            method=method,
        )
        # Unredirected: urllib copies ordinary headers onto a redirected request, to any
        # origin, but never unredirected ones. The key goes to base_url and nowhere else
        # (#375); a redirect is answered without it and fails closed (401).
        req.add_unredirected_header("x-api-key", self.headers["x-api-key"])

        try:
            t0 = datetime.now(timezone.utc)
            with self._open_request(req) as response:
                response_bytes = response.read()
                response_data = response_bytes.decode(
                    "utf-8", errors="replace" if confidential else "strict"
                )
                elapsed_ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
                if response_data:
                    try:
                        result = json.loads(response_data)
                        if not isinstance(result, (dict, list)):
                            result = {"raw": result}
                    except json.JSONDecodeError:
                        result = {"raw": response_data}
                else:
                    result = {}
                logger.debug(
                    f"[{_ts()}] API {method} {log_endpoint} -> "
                    f"{response.status} ({elapsed_ms}ms) response_bytes={len(response_bytes)}"
                )
                return result
        except urllib.error.HTTPError as e:
            try:
                raw_body = e.read()
            except (HTTPException, OSError):
                # The status is known, only the error's body is not. As below, a command's
                # own boundary handles this one, so a create's outcome stays unknown there.
                if not confidential or active():
                    raise
                raw_body = b""
            error_body = raw_body.decode("utf-8", errors="replace" if confidential else "strict")
            elapsed_ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
            logger.error(
                f"[{_ts()}] API {method} {log_endpoint} -> HTTP {e.code} ({elapsed_ms}ms)"
            )
            error_json: Any = None
            try:
                error_json = json.loads(error_body)
            except json.JSONDecodeError:
                error_json = None
            if isinstance(error_json, dict):
                message = error_json.get("message")
                if isinstance(message, str):
                    error_msg = message
                elif message is None:
                    # A null "message" carries no text: fall back to the body.
                    error_msg = error_body
                else:
                    # A number, list or object "message" is a value, not text:
                    # stringify it before use, so the failure handling below always
                    # runs and no branch below sees a raw object.
                    error_msg = str(message)
            else:
                error_msg = error_body
            # Structure recorded alongside the unchanged message. Cloudflare puts
            # these at the top level of its JSON error body; absent fields stay None
            # rather than being defaulted, because "the upstream said nothing" and
            # "the upstream said false" are different facts.
            retryable = retry_after = None
            error_name = ""
            if isinstance(error_json, dict):
                raw_retryable = error_json.get("retryable")
                retryable = raw_retryable if isinstance(raw_retryable, bool) else None
                raw_after = error_json.get("retry_after")
                # ⛔ `bool` IS a subclass of `int`, so `isinstance(True, int)` is True
                # and `"retry_after": true` would be stored as True — logged as
                # "retry_after=Trues". Note the mirror: `retryable` above uses
                # isinstance(..., bool), which correctly rejects an int. Same two
                # fields, opposite type confusion, and this is the THIRD asymmetry
                # between them in this PR (absent-vs-False, truthiness-vs-0, now
                # bool-vs-int). A pair of adjacent fields with different rules is
                # where a rule applied once stops being applied twice.
                retry_after = (
                    raw_after
                    if isinstance(raw_after, int) and not isinstance(raw_after, bool)
                    else None
                )
                raw_name = error_json.get("error_name")
                error_name = raw_name if isinstance(raw_name, str) else ""
            if self._protect_runtime_payloads:
                # The mediator can echo the submitted SDL anywhere in its error.
                # CI callers must not expose it through logs, str/repr, body, or
                # formatted tracebacks. Keep status and typed timeout metadata.
                error_msg = "CI runtime response omitted; reconcile create outcome"
                error_body = ""
                error_name = (
                    "origin_response_timeout" if error_name == "origin_response_timeout" else ""
                )
            elif confidential:
                # Legacy private SDL callers retain only the fixed classifications
                # their existing retry decisions use. CIConsoleAPI above keeps its
                # stronger, deliberately classification-free runtime protection.
                error_msg = withheld_upstream_error(error_msg)
                error_body = ""
                error_name = (
                    "origin_response_timeout" if error_name == "origin_response_timeout" else ""
                )
            api_error = AkashAPIError(
                f"API Error ({e.code}): {error_msg}",
                status=e.code,
                body=error_body,
                retryable=retryable,
                retry_after=retry_after,
                error_name=error_name,
            )
            if confidential:
                raise_unchained(api_error)
            raise api_error from e
        except TimeoutError as e:
            # ⛔ TRANSPORT, UNKNOWN OUTCOME (#368). The endpoint connected and then
            # went silent past CONSOLE_HTTP_TIMEOUT: whether the request was applied
            # is as unknown as with a dropped connection, and raising AkashAPIError
            # here would claim an HTTP verdict the server never sent.
            # ⚠ THIS BLOCK LOGS; THE CLASSIFICATION COMES FROM PROPAGATION. The
            # re-raised type is TimeoutError only because it arrived as one —
            # TimeoutError is a SIBLING of URLError, not a subclass, so the
            # handler below never catches it and the raw type reaches the caller
            # whether or not this block exists. Its whole effect is the loud
            # elapsed-time log; deleting it would silence the timeout, not
            # re-classify it.
            elapsed_ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
            logger.error(f"[{_ts()}] API {method} {log_endpoint} -> TIMEOUT after {elapsed_ms}ms")
            if self._protect_runtime_payloads:
                raise_unchained(
                    TimeoutError("Console request timed out; reconcile create outcome")
                )
            if confidential:
                raise_sanitized(e)
            raise
        except urllib.error.URLError as e:
            logger.error(f"[{_ts()}] API {method} {log_endpoint} -> URLError")
            if self._protect_runtime_payloads:
                raise_unchained(RuntimeError("Connection error: Console request failed"))
            if confidential:
                raise_unchained(RuntimeError("Connection error: details withheld"))
            raise RuntimeError(f"Connection error: {e}") from e
        except OSError as e:
            if confidential:
                # Keep transport classification; no HTTP verdict was received.
                raise_sanitized(e)
            raise
        except HTTPException as e:
            # A malformed status line or a truncated body: the error holds that text. Inside
            # a command's withheld_scope it passes through and is replaced at that boundary.
            # A RuntimeError here would read as a finished create, whose outcome is unknown.
            if confidential and not active():
                # A cut-off response stays a transport error for the owner lookup.
                kind = WithheldTransportError if isinstance(e, IncompleteRead) else WithheldError
                raise_sanitized(kind("malformed Console response"))
            raise
        except Exception as e:
            # Anything else, such as an error raised while the request is being built, can
            # hold the request's own values.
            if confidential and not active():
                raise_sanitized(e)
            raise

    def _open_request(self, request: urllib.request.Request) -> Any:
        # S310: the URL is built from the operator-configured Console origin.
        return urllib.request.urlopen(request, timeout=CONSOLE_HTTP_TIMEOUT)  # noqa: S310

    def list_deployments(
        self, active_only: bool = True, max_pages: int | None = None
    ) -> list[dict[str, Any]]:
        """Deployments for this API key, EVERY page of them.

        An empty list means "the account is empty" and NEVER "the request went wrong".
        Two DELETING consumers treat a falsy result as "nothing to do":
          - Borduas-Holdings/Blazing-Back  scripts/ci_cleanup_runner_deployments.py
          - Borduas-Holdings/blazing       scripts/akash-stale-sweep.sh
        Measured consequence of the old fail-open (`return []` on a bad envelope):
        7 of 25 runs of the first logged "Listed 0 active deployment(s)" against a
        wallet on-chain holding 15-27, and exited 0 as "Nothing to do."

        Raises RuntimeError on an unrecognised envelope, and on a listing that stays
        inconsistent after LIST_ATTEMPTS whole passes. A loud break in two downstream
        repos beats a silent misinterpretation in a path that deletes infrastructure.
        Individual malformed ROWS are still dropped — only the envelope is fatal.

        PAGING (#408). This used to send ONE `?limit=100` request and only warn at the
        ceiling, on the strength of an older live reading that `hasMore` was always
        false. Measured against the live Console 2026-09-28 (42 deployments):
          * `?limit=30&skip=0`  -> 30 rows, hasMore=true, total=38
          * `?limit=30&skip=30` -> 12 rows, hasMore=false, total=42 (42 distinct, no overlap)
          * `?limit=100` -> 0 rows with `{"total": 1, "hasMore": false}`, TWICE, and 42
            rows on a later call. An intermittent SILENT EMPTY page.
        So `skip` works, `total` moves between calls, and one page can come back empty
        while claiming otherwise. The loop below therefore:
          * fetches the next page whenever a page is FULL or `hasMore` is true, so it
            completes whether or not the server's `hasMore` is truthful;
          * treats a page as inconsistent when it is empty while `hasMore` is true, or
            is the last page while `total != skip + rows` (the silent-empty page reads
            `total=1`; a short last page reporting only its own size is refused too), or
            repeats a dseq already seen (the set moved under `skip`, or `skip` was
            ignored);
          * accepts a MULTI-page listing only when a second whole pass returns the same
            dseqs in the same order: a deployment closed between page reads shifts a
            live row onto a page already read, and `total` shrinks with it, so no
            single pass can see the loss;
          * refuses to CONTINUE past a page lacking an integer `total` and a boolean
            `hasMore`, and to END a paged listing on a page without an integer `total`
            and `hasMore` exactly false; a
            single short page without pagination only warns (its checks are then
            blind; the live Console sends `data.pagination`);
          * on any inconsistency restarts the WHOLE pass (a page retried alone cannot
            repair rows that shifted between pages) and raises after LIST_ATTEMPTS;
          * raises past LIST_MAX_PAGES rather than looping on a server that ignores skip.
        ⚠ What it CANNOT catch: an empty page that says `total=0` is self-consistent, and
        is indistinguishable here from an empty account. Seen live 2026-09-28 13:01Z for
        ~30 s while a fleet lane closed one deployment and created the next; the next
        reading matched the chain (1 active). Only a chain cross-check (orphan_detect,
        chain.list_active_deployments) is independent of the Console.
        `active_only` is still filtered here, client side, after the complete listing.

        `max_pages` (openmix-wxs8) caps a pass below LIST_MAX_PAGES and raises
        ListingTruncated past it. A caller that only needs RECENT rows cannot stop early on
        age: measured 2026-10-08 on a 67-deployment wallet, every page came back OLDEST-first
        (ascending dseq), so the newest rows are on the LAST page. The cap bounds the cost
        instead, and the caller must treat a truncated listing as unknown, never as empty.
        """
        confirmed: list[str | None] | None = None
        failures = 0
        while True:
            rows, why, pages = self._list_deployments_pass(max_pages)
            # One page is self-checked, unless a multi-page pass was already seen: then a
            # sudden single page must match it like any other pass.
            if rows is not None and pages == 1 and confirmed is None:
                deployments = rows
                self._log_list_converged(failures)
                break
            if rows is not None:
                seq = [_extract_dseq(d) for d in rows]
                if seq == confirmed:
                    deployments = rows
                    self._log_list_converged(failures)
                    break
                if confirmed is None:
                    confirmed = seq  # a multi-page listing is only trusted twice over
                    continue
                confirmed = seq
                why = "a multi-page listing changed between two passes"
            failures += 1
            if failures >= self.LIST_ATTEMPTS:
                raise RuntimeError(
                    f"list_deployments: the Console listing stayed inconsistent across "
                    f"{self.LIST_ATTEMPTS} passes ({why}). Refusing to report a possibly "
                    "partial account — a missing row must not look like 'nothing to do'."
                )
            pause = self.LIST_RETRY_SLEEP_S * self.LIST_RETRY_BACKOFF ** (failures - 1)
            n_rows, total = self._last_list_shape
            print(
                f"WARNING: list_deployments pass {failures}/{self.LIST_ATTEMPTS}: "
                f"rows={n_rows} total={total} — inconsistent ({why}); "
                f"restarting the listing in {pause:g}s.",
                file=sys.stderr,
            )
            time.sleep(pause)
        if active_only:
            result = []
            for d in deployments:
                if not isinstance(d, dict):
                    continue
                dep_field = d.get("deployment", {})
                if not isinstance(dep_field, dict):
                    continue
                if dep_field.get("state") == "active":
                    result.append(d)
            deployments = result
        return deployments

    def _list_deployments_page(self, skip: int) -> tuple[list[dict[str, Any]], int, dict]:
        """One page: (dict rows, raw row count, pagination). Raises on a bad envelope."""
        response = self._request("GET", f"/v1/deployments?limit={self.LIST_LIMIT}&skip={skip}")
        if not isinstance(response, dict):
            raise RuntimeError(
                f"list_deployments: unexpected response type {type(response).__name__} "
                "(expected a JSON object). Refusing to report an empty account — a "
                "malformed response must not look like 'nothing to do' to a sweeper."
            )
        data = response.get("data", response)
        pagination: Any = response.get("pagination")
        if isinstance(data, list):
            raw = data
        elif isinstance(data, dict):
            raw = data.get("deployments", [])
            if not isinstance(raw, list):
                raise RuntimeError(
                    f"list_deployments: data.deployments is {type(raw).__name__}, expected "
                    "a list. Refusing to report an empty account."
                )
            pagination = data.get("pagination", pagination)
        else:
            raise RuntimeError(
                f"list_deployments: data envelope is {type(data).__name__}, expected a list "
                "or an object. Refusing to report an empty account."
            )
        rows = [d for d in raw if isinstance(d, dict)]
        return rows, len(raw), pagination if isinstance(pagination, dict) else {}

    def _log_list_converged(self, failures: int) -> None:
        """After a retry, say how the listing settled, so a run shows whether the backoff
        converged or the Console count really is off (#281). Silent on a first-pass listing."""
        if failures:
            n_rows, total = self._last_list_shape
            print(
                f"list_deployments: consistent on pass {failures + 1}/{self.LIST_ATTEMPTS} "
                f"after {failures} inconsistent: rows={n_rows} total={total}",
                file=sys.stderr,
            )

    def _list_deployments_pass(
        self, max_pages: int | None = None
    ) -> tuple[list[dict[str, Any]] | None, str, int]:
        """One whole listing from skip=0: (rows, "", pages) or (None, why, pages)."""
        rows_out: list[dict[str, Any]] = []
        seen: set[str] = set()
        skip = 0
        cap = self.LIST_MAX_PAGES if max_pages is None else min(max_pages, self.LIST_MAX_PAGES)
        for page_no in range(1, cap + 1):
            rows, n_raw, pg = self._list_deployments_page(skip)
            if not pg:
                print(
                    f"WARNING: list_deployments page at skip={skip} carries no pagination; "
                    "its completeness cannot be checked.",
                    file=sys.stderr,
                )
            has_more = pg.get("hasMore") is True
            total = pg.get("total")
            total = total if isinstance(total, int) and not isinstance(total, bool) else None
            self._last_list_shape = (skip + n_raw, total)
            if n_raw == 0 and has_more:
                return None, f"empty page at skip={skip} with hasMore=true", page_no
            for d in rows:
                dseq = _extract_dseq(d)
                if dseq is not None:
                    if dseq in seen:
                        shown = display(dseq, "dseq")
                        return None, f"dseq {shown} repeated at skip={skip}", page_no
                    seen.add(dseq)
                rows_out.append(d)
            # openmix-wxs8: on the LAST page a cap allows, a full page that states its own end
            # (hasMore=false, total == rows so far) is complete — honour it before the cap,
            # or exactly cap full pages would read as truncated.
            if (
                page_no == cap
                and cap < self.LIST_MAX_PAGES
                and pg.get("hasMore") is False
                and total is not None
                and total == skip + n_raw
            ):
                return rows_out, "", page_no
            if has_more or n_raw >= self.LIST_LIMIT:
                if not isinstance(pg.get("hasMore"), bool) or total is None:
                    return (
                        None,
                        (
                            f"page at skip={skip} continues the listing without an integer "
                            "total and a boolean hasMore"
                        ),
                        page_no,
                    )
                skip += n_raw
                continue
            if skip > 0 and (total is None or pg.get("hasMore") is not False):
                # An earlier page advertised more; only a stated total and an explicit
                # hasMore=false can end the listing.
                return (
                    None,
                    f"last page at skip={skip} carries no integer total and hasMore=false "
                    "to confirm the end",
                    page_no,
                )
            if total is not None and total != skip + n_raw:
                return (
                    None,
                    (f"last page at skip={skip} has {n_raw} rows but reports total={total}"),
                    page_no,
                )
            return rows_out, "", page_no
        if max_pages is not None and cap < self.LIST_MAX_PAGES:
            raise ListingTruncated(
                f"list_deployments: capped at {cap} page(s) of {self.LIST_LIMIT} and the "
                "listing continues"
            )
        raise RuntimeError(
            f"list_deployments: still paging after {self.LIST_MAX_PAGES} pages of "
            f"{self.LIST_LIMIT}; refusing to guess (is the server ignoring skip?)."
        )

    def get_deployment(self, dseq: str) -> dict[str, Any]:
        response = self._request("GET", f"/v1/deployments/{dseq}")
        if not isinstance(response, dict):
            return {}
        data = response.get("data", response)
        if isinstance(data, dict):
            return data
        if isinstance(data, list):
            first = data[0] if data else {}
            return first if isinstance(first, dict) else response
        return response

    def create_deployment(
        self, sdl_content: str, deposit: float = 5.0, sealed_secrets: str | None = None
    ) -> dict[str, Any]:
        """Create a deployment. ``sealed_secrets`` is as in update_deployment."""
        body: dict[str, Any] = {"sdl": sdl_content, "deposit": deposit}
        if sealed_secrets is not None:
            body["sealedSecrets"] = sealed_secrets
        response = self._request("POST", "/v1/deployments", {"data": body})
        if not isinstance(response, dict):
            return response if isinstance(response, dict) else {}
        data = response.get("data", response)
        return data if isinstance(data, dict) else response

    def update_deployment(
        self, dseq: str, sdl_content: str, sealed_secrets: str | None = None
    ) -> dict[str, Any]:
        """Update an active deployment in place with a revised SDL.

        PUTs to /v1/deployments/{dseq}. The on-chain deployment keeps its DSEQ
        and existing lease — no re-bid or new lease is required. Returns the
        full deployment object (same shape as get_deployment).

        ``sealed_secrets`` is the compact JWE of the values the SDL references as
        ``ac-secret://NAME``, sent unchanged. It must cover every reference in the SDL: an
        update replaces all the values the deployment stored.
        """
        body = {"sdl": sdl_content}
        if sealed_secrets is not None:
            body["sealedSecrets"] = sealed_secrets
        response = self._request("PUT", f"/v1/deployments/{dseq}", {"data": body})
        return _unwrap_data(response)

    def deposit_deployment(self, dseq: str, deposit: float) -> dict[str, Any]:
        """Add funds to an existing deployment's escrow.

        POSTs to /v1/deposit-deployment. ``deposit`` is in USD (minimum 0.5 per
        the Console API). Returns the full deployment object after top-up.
        """
        response = self._request(
            "POST",
            "/v1/deposit-deployment",
            {"data": {"dseq": str(dseq), "deposit": deposit}},
        )
        return _unwrap_data(response)

    def get_deployment_settings(self, dseq: str) -> dict[str, Any]:
        """Fetch auto top-up settings for a deployment.

        GETs /v2/deployment-settings/{dseq}. Returns the settings object, or an
        empty dict if no settings have been created yet (some deployments 404
        until settings are first POSTed — callers should treat {} as "unset").
        """
        try:
            response = self._request("GET", f"/v2/deployment-settings/{dseq}")
        except RuntimeError as e:
            # No settings yet is reported as HTTP 404. Match the status code
            # precisely (_request formats errors as "API Error (404): ...");
            # a substring search would misclassify a 400/500 whose body merely
            # contains "404" (e.g. dseq 40400) or the phrase "not found".
            if str(e).startswith("API Error (404)"):
                return {}
            raise
        return _unwrap_data(response)

    def create_deployment_settings(self, dseq: str, auto_top_up_enabled: bool) -> dict[str, Any]:
        """Create deployment settings (first-time auto top-up config).

        POSTs to /v2/deployment-settings. Use update_deployment_settings to
        change settings that already exist.
        """
        response = self._request(
            "POST",
            "/v2/deployment-settings",
            {"data": {"dseq": str(dseq), "autoTopUpEnabled": auto_top_up_enabled}},
        )
        return _unwrap_data(response)

    def update_deployment_settings(self, dseq: str, auto_top_up_enabled: bool) -> dict[str, Any]:
        """Update existing deployment settings.

        PATCHes /v2/deployment-settings/{dseq}.
        """
        response = self._request(
            "PATCH",
            f"/v2/deployment-settings/{dseq}",
            {"data": {"autoTopUpEnabled": auto_top_up_enabled}},
        )
        return _unwrap_data(response)

    def set_auto_top_up(self, dseq: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable auto top-up, upserting settings, then VERIFY it took.

        Reads current settings: PATCHes if they already exist, otherwise POSTs
        to create them. Returns the resulting settings object.

        NEVER TRUST THE WRITE. This used to return the write response and the caller
        printed "Auto top-up enabled" on the strength of it, which is an assumption
        reported as a fact. Two reasons that is not good enough here:

        * This API is already known to answer with a STRING where a boolean belongs --
          `autoTopUpEnabled: "false"` -- which the READ path was hardened against (see
          test_show_does_not_lie_when_enabled_is_string_false). A server loose enough to
          do that on read can accept a write without honouring it.
        * The consequence is silent and expensive. On 2026-08-08 all three canaries were
          created with "Auto top-up enabled" logged for each, and all three had expired
          13-15h later on a $2.00 escrow deposit. Nothing in the pipeline could tell
          "auto top-up is on and insufficient" from "auto top-up was never really on",
          because the only evidence either way was a message we printed ourselves.

        So the setting is read back and compared. Raising here is deliberate: the caller
        in provider-canary.yml already has `|| echo "::warning::auto-topup could not be
        enabled"`, which until now could never fire.
        """
        existing = self.get_deployment_settings(dseq)
        if existing:
            result = self.update_deployment_settings(dseq, enabled)
        else:
            result = self.create_deployment_settings(dseq, enabled)

        settings = self.get_deployment_settings(dseq) or {}
        actual = settings.get("autoTopUpEnabled")
        # IDENTITY, in BOTH directions. The first version of this check read
        # `(actual is True) != enabled`, which demanded a real True to confirm an ENABLE
        # but accepted anything non-True as a confirmed DISABLE -- so "false", "true" and
        # None all passed as verified, and the CLI printed "(verified by read-back)" on an
        # unparseable answer. That is the same defect this method exists to remove, in the
        # direction nobody was looking. Raised independently by Copilot and CodeRabbit.
        if actual is not enabled:
            consequence = (
                "The escrow will drain and the lease will close on its own."
                if enabled
                else "Top-ups may keep charging against the wallet."
            )
            raise RuntimeError(
                f"auto top-up for deployment {dseq} did not take: asked for "
                f"{enabled}, reads back {actual!r} after the write. {consequence}"
            )
        return result

    def close_deployment(self, dseq: str) -> dict[str, Any]:
        response = self._request("DELETE", f"/v1/deployments/{dseq}")
        if not isinstance(response, dict):
            return {}
        data = response.get("data", response)
        return data if isinstance(data, dict) else response

    def close_all_deployments(
        self,
        *,
        run_tag: str | None = None,
        allow_dseqs: Any = (),
        execute: bool = False,
        override_protected: bool = False,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Close only this run's deployments and/or an explicit allowlist (just-akash-73o).

        There is NO unscoped mode: with neither ``run_tag`` nor ``allow_dseqs`` this raises
        before anything is listed. The default is a dry run (``execute=False``). Flynn prod
        placements and ``JUST_AKASH_PROTECTED_DSEQS`` are refused even when allowlisted;
        ``override_protected`` lifts that for allowlisted dseqs only, and only for a human
        at a terminal. See just_akash/bulk_close.py.
        """
        from . import bulk_close

        allow = bulk_close.parse_dseq_list(allow_dseqs)
        if run_tag is not None and not bulk_close.valid_run_tag(run_tag):
            raise ValueError(f"--run-tag must be a run id (6-32 lowercase hex), got {run_tag!r}")
        if not run_tag and not allow:
            raise ValueError("unscoped bulk close refused. " + bulk_close.UNSCOPED_MESSAGE)
        project = (project_id or "").strip() or bulk_close.project_from_env()
        if execute and not project:
            raise ValueError(
                "an actual bulk close needs the caller's Console project (--project-id or "
                f"{bulk_close.PROJECT_ENV}): an unbound key reaches every project of its team."
            )
        if override_protected:
            why = bulk_close.override_refusal()
            if why:
                raise PermissionError(why)

        plan = bulk_close.plan_bulk_close(
            self.list_deployments(),
            run_tag=run_tag,
            allow_dseqs=allow,
            protected_dseqs=bulk_close.protected_dseqs_from_env(),
            override_protected=override_protected,
            project_id=project,
        )
        results: list[Any] = []
        closed: list[str] = []
        failed: list[str] = []
        if execute:
            for item in plan:
                if item.action != bulk_close.CLOSE:
                    continue
                try:
                    results.append(self.close_deployment(item.dseq))
                    closed.append(item.dseq)
                except Exception as e:
                    failed.append(item.dseq)
                    print(f"Warning: Failed to close deployment {item.dseq}: {e}")
        return {
            "closed": results,
            "closed_dseqs": closed,
            "failed_dseqs": failed,
            "plan": plan,
            "dry_run": not execute,
        }

    def get_bids(self, dseq: str) -> list[dict[str, Any]]:
        response = self._request("GET", f"/v1/bids?dseq={dseq}")
        if not isinstance(response, dict):
            return []
        data = response.get("data", response)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            bids = data.get("bids")
            return bids if isinstance(bids, list) else []
        return []

    def get_provider(self, owner: str) -> dict[str, Any] | None:
        try:
            response = self._request("GET", "/v1/providers")
            if isinstance(response, list):
                providers = response
            elif isinstance(response, dict):
                data = response.get("data", response)
                if isinstance(data, list):
                    providers = data
                elif isinstance(data, dict):
                    raw = data.get("providers", [])
                    providers = raw if isinstance(raw, list) else []
                else:
                    providers = []
            else:
                providers = []
            for p in providers:
                if isinstance(p, dict) and p.get("owner") == owner:
                    return p
        except RuntimeError:
            pass
        return None

    def create_lease(
        self, dseq: str, provider: str, manifest: str, gseq: int = 1, oseq: int = 1
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "leases": [
                {
                    "dseq": str(dseq),
                    "gseq": gseq,
                    "oseq": oseq,
                    "provider": provider,
                }
            ],
        }
        if manifest:
            # Unknown for a deployment adopted after a timed-out create (#266): the Console
            # then sends the definition it recorded, so an empty one is left out.
            body["manifest"] = manifest
        response = self._request("POST", "/v1/leases", body)
        if not isinstance(response, dict):
            return {}
        return response

    def create_jwt(
        self,
        dseq: str,
        ttl: int = 3600,
        scope: list[str] | None = None,
        *,
        provider: str | None = None,
        services: list[str] | None = None,
    ) -> str:
        """Request a short-lived JWT for provider access (shell, logs, events…) to ONE lease.

        POSTs to /v1/create-jwt-token with the existing api_key and returns the JWT.

        openmix-q2mfu: the grant is ``granular`` and names the deployment it is for:
        ``{"access": "granular", "permissions": [{"provider", "access": "granular",
        "deployments": [{"dseq", "gseq", "oseq", "scope", "services"}]}]}``. The Console
        refuses a project-limited key any other shape -- a top-level ``scoped`` grant or a
        provider-wide permission -- with HTTP 403 "Name the deployments the token is for"
        (live, 2026-11-19, df-cicd akash-lease runs 44522018790 and 44522346315: the GPU
        check could not read the card and the close could not run, so both leases stayed
        up). There is no dseq-less JWT: a dseq that is not a positive integer raises
        ValueError before anything is sent.

        Args:
            dseq: The deployment the token is for (a positive integer, as str or int).
            ttl:  Requested TTL in seconds.
            scope: Permission scopes (e.g. ["shell"], ["logs"], ["events"]). Defaults to
                  ["shell"]; an explicit [] is passed through (the Console refuses it).
            provider: The lease's provider. When omitted, or when ``services`` is, both
                  are read from GET /v1/deployments/{dseq} (the lease's id and its
                  reported services).
            services: The service names the token may reach.
        """
        dseq_n = _jwt_dseq(dseq)
        # ``is None``, not ``or``: an omitted scope defaults to ["shell"], but an explicitly
        # empty list is passed through unchanged rather than silently widened to shell.
        if scope is None:
            scope = ["shell"]
        if services is not None and not (
            isinstance(services, list) and all(isinstance(s, str) and s for s in services)
        ):
            raise ValueError("services must be a list of service names, each a nonempty string")
        gseq = oseq = None
        if provider is None or not services:
            provider, gseq, oseq, found = self._lease_target(
                dseq_n, provider, need_services=not services
            )
            services = services or found
        deployment: dict[str, Any] = {"dseq": dseq_n}
        if gseq is not None and oseq is not None:
            deployment.update(gseq=gseq, oseq=oseq)
        deployment.update(scope=scope, services=list(services))
        response = self._request(
            "POST",
            "/v1/create-jwt-token",
            {
                "data": {
                    "ttl": ttl,
                    "leases": {
                        "access": "granular",
                        "permissions": [
                            {
                                "provider": provider,
                                "access": "granular",
                                "deployments": [deployment],
                            }
                        ],
                    },
                }
            },
        )
        return self._jwt_from(response)

    def _lease_target(
        self, dseq: int, provider: str | None, *, need_services: bool = True
    ) -> tuple[str, int | None, int | None, list[str]]:
        """(provider, gseq, oseq, services) of the deployment's lease, read from the Console.

        With ``provider`` given, the lease on that provider; otherwise the first lease that
        names one (the lease the lease-shell transport talks to). Services are the names
        the lease status reports. Raises RuntimeError when either cannot be named: a
        token that names no service is one the Console refuses. With need_services=False
        (the caller named its services) only the provider must be found."""
        deployment = self.get_deployment(str(dseq))
        leases = deployment.get("leases") if isinstance(deployment, dict) else None
        for lease in leases if isinstance(leases, list) else []:
            if not isinstance(lease, dict) or not isinstance(lease.get("id"), dict):
                continue
            lease_id = lease["id"]
            lease_provider = lease_id.get("provider")
            if not isinstance(lease_provider, str) or not lease_provider:
                continue
            if provider is not None and lease_provider != provider:
                continue
            status = lease.get("status")
            reported = status.get("services") if isinstance(status, dict) else None
            names = (
                [s for s in reported if isinstance(s, str) and s]
                if isinstance(reported, dict)
                else []
            )
            if not names and need_services:
                raise RuntimeError(
                    f"deployment {dseq}: its lease reports no service yet, so no token "
                    "can name one; pass services (or --service)"
                )
            seqs = [lease_id.get(k) for k in ("gseq", "oseq")]
            gseq, oseq = seqs if all(type(s) is int and s >= 0 for s in seqs) else (None, None)
            return lease_provider, gseq, oseq, names
        raise RuntimeError(
            f"deployment {dseq} has no lease"
            + (f" on provider {provider}" if provider is not None else "")
            + ", so no token can name its provider"
        )

    def _jwt_from(self, response: Any) -> str:
        # Response shape: { "data": { "token": "<JWT>" } }
        if not isinstance(response, dict):
            raise RuntimeError(f"Unexpected JWT response type: {type(response)}")
        data = response.get("data", response)
        if isinstance(data, dict) and "token" in data:
            token = data["token"]
            if isinstance(token, str) and token:
                return token
        if self._protect_runtime_payloads:
            raise RuntimeError("JWT token not found in CI runtime response")
        raise RuntimeError(f"JWT token not found in response: {response}")

    def account_address(self, dseq: str | None = None) -> str:
        """The on-chain account address behind this API key.

        Three reads, the first that answers wins (just-akash-1tm.15, Sentinel option a on
        the q2mfu spike):

        1. The iss probe: a short-lived wallet-wide token whose ``iss`` claim is the
           account. Every key that could mint it before still takes this path, unchanged.
        2. Only on a 403 (a key limited to a Console project may not mint it: "Name the
           deployments the token is for"), with a ``dseq`` this key can read: a read-only
           ``status`` token naming that deployment (create_jwt), whose ``iss`` is the
           same wallet.
        3. Only on a 403 without a usable ``dseq``: GET /v1/user/me, then
           GET /v1/wallets?userId=<it>, which must name exactly one akash1 address.
           Mints no JWT. Zero or several addresses raise RuntimeError: never a guess.

        Any other error from the probe is raised unchanged.
        """
        try:
            token = self._account_probe_token()
        except AkashAPIError as e:
            if e.status != 403:
                raise
            if _positive_dseq(dseq):
                token = self.create_jwt(str(dseq), ttl=300, scope=["status"])
            else:
                return self._account_from_user_wallets()
        return _iss_of(token)

    def _account_probe_token(self) -> str:
        """The wallet-wide identity probe: the one dseq-less token, minted only here and
        only to read its ``iss``. Never used as a credential. create_jwt() refuses dseq 0."""
        response = self._request(
            "POST",
            "/v1/create-jwt-token",
            {"data": {"ttl": 300, "leases": {"access": "scoped", "scope": ["shell"]}}},
        )
        return self._jwt_from(response)

    def _account_from_user_wallets(self) -> str:
        """The key's account from GET /v1/user/me and GET /v1/wallets (mints no JWT).

        UNVERIFIED whether a key limited to a Console project may read either: if one
        answers 403, this fails closed with that cause named, never a guess or an empty
        value."""
        try:
            return self._read_user_wallet()
        except AkashAPIError as e:
            if e.status != 403:
                raise
            raise RuntimeError(
                "project-bound key cannot read account (the Console answered 403 to "
                "/v1/user/me or /v1/wallets); pass the address explicitly"
            ) from e

    def _read_user_wallet(self) -> str:
        me = self._request("GET", "/v1/user/me")
        me_data = me.get("data", me) if isinstance(me, dict) else None
        user_id = me_data.get("userId") if isinstance(me_data, dict) else None
        if not isinstance(user_id, str) or not user_id:
            raise RuntimeError("the Console's /v1/user/me named no user for this key")
        listed = self._request("GET", f"/v1/wallets?userId={urllib.parse.quote(user_id, safe='')}")
        wallets = listed.get("data", listed) if isinstance(listed, dict) else listed
        addresses: set[str] = set()
        for w in wallets if isinstance(wallets, list) else []:
            if not isinstance(w, dict) or w.get("userId") != user_id:
                continue
            # A malformed row of this user is refused, never skipped: skipping it could
            # make another row look like the user's only wallet.
            address = w.get("address")
            if not isinstance(address, str) or not _ACCOUNT_RE.fullmatch(address):
                raise RuntimeError(
                    "the Console's wallet address for this key is no akash1 account"
                )
            addresses.add(address)
        if len(addresses) != 1:
            raise RuntimeError(
                f"the Console listed {len(addresses)} wallets for this key's user, not one"
            )
        (address,) = addresses
        return address

    def create_jwt_with_provider(
        self,
        dseq: str,
        provider: str,
        ttl: int = 3600,
        scope: list[str] | None = None,
        services: list[str] | None = None,
    ) -> str:
        """create_jwt() for a lease whose provider the caller already knows.

        openmix-q2mfu: this used to send a provider-wide ``scoped`` permission that named
        no deployment; the Console refuses it. It is now the same granular grant naming
        ``dseq`` as create_jwt(), with the provider given rather than read."""
        return self.create_jwt(dseq, ttl=ttl, scope=scope, provider=provider, services=services)

    def create_jwt_for_deployment(
        self, dseq: str, provider: str, ttl: int = 3600, scope: list[str] | None = None
    ) -> str:
        """#513's name for a granular token naming one deployment on one provider. Since
        just-akash-1tm.15 every JWT is that shape, so this is create_jwt_with_provider()."""
        return self.create_jwt_with_provider(dseq, provider, ttl=ttl, scope=scope)


class CIConsoleAPI(AkashConsoleAPI):
    """Controller-side client for one-job CI runtime payloads.

    Mediator error messages/bodies and transport exception details are withheld
    because they may echo the SDL/JIT configuration. HTTP status and typed
    timeout metadata remain available; no outcome becomes safe to retry.
    Requests use the fixed Console HTTPS origin and never follow redirects.
    This client is not admission authority, and existing consumers do not use it.
    """

    _protect_runtime_payloads = True

    def __init__(self, api_key: str):
        if (
            not isinstance(api_key, str)
            or not api_key
            or any(not 33 <= ord(char) <= 126 for char in api_key)
        ):
            raise ValueError("Invalid CI Console API key")
        super().__init__(api_key, base_url=CI_CONSOLE_ORIGIN)

    def _open_request(self, request: urllib.request.Request) -> Any:
        # A redirect can copy x-api-key to another origin. Every redirect is an
        # HTTP error requiring reconciliation; never follow or repeat a create.
        return urllib.request.build_opener(_NoConsoleRedirect()).open(
            request, timeout=CONSOLE_HTTP_TIMEOUT
        )


def _iss_of(token: str) -> str:
    """The akash1 account in a Console JWT's ``iss`` claim. Only that public claim is read
    from the unauthenticated base64 payload; the signature is never verified."""
    parts = token.split(".")
    if len(parts) < 2:
        raise RuntimeError(f"malformed JWT (no payload segment): {token[:24]}...")
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)  # restore base64url padding
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")))
    except ValueError as e:
        # binascii.Error, UnicodeDecodeError and json.JSONDecodeError are all ValueError:
        # one RuntimeError, so a malformed token never escapes as a different type.
        raise RuntimeError(f"could not decode JWT payload: {e}") from e
    addr = claims.get("iss") if isinstance(claims, dict) else None
    if not isinstance(addr, str) or not addr.startswith("akash1"):
        raise RuntimeError(f"JWT payload has no akash issuer claim: {claims!r}")
    return addr


def _positive_dseq(dseq: object) -> bool:
    """True for a real deployment number (digits, not 0): the only dseq a
    deployment-naming token may carry. "0" is the identity probe's placeholder."""
    return isinstance(dseq, str) and dseq.isascii() and dseq.isdigit() and int(dseq) > 0


def _lease_provider(deployment: Any) -> str:
    """The provider address of the first lease of a get_deployment() answer that
    names one (leases[].id.provider, or leases[].provider), or ""."""
    leases = deployment.get("leases") if isinstance(deployment, dict) else None
    for lease in leases if isinstance(leases, list) else []:
        if not isinstance(lease, dict):
            continue
        lease_id = lease.get("id")
        provider = lease_id.get("provider") if isinstance(lease_id, dict) else None
        provider = provider or lease.get("provider")
        if isinstance(provider, str) and provider.startswith("akash1"):
            return provider
    return ""


def _extract_dseq(deployment: dict[str, Any]) -> str | None:
    if not isinstance(deployment, dict):
        return None
    if "dseq" in deployment:
        val = deployment["dseq"]
        return str(val) if val is not None else None
    dep = deployment.get("deployment", {})
    if not isinstance(dep, dict):
        return None
    dep_id = dep.get("id", {})
    if not isinstance(dep_id, dict):
        return None
    if "dseq" in dep_id:
        val = dep_id["dseq"]
        return str(val) if val is not None else None
    return None


def _extract_owner(deployment: dict[str, Any]) -> str | None:
    """Owner account of a created deployment. Mirrors _extract_dseq's shapes.

    Needed by the chain cross-check: an LCD `bids/list` filtered by dseq ALONE
    scans, and both public endpoints time out past 30s on it. Adding
    filters.owner makes the same query a selective lookup — measured 2026-08-30
    at ~0.2s against >30s — with identical semantics (any bid, any state).

    ⚠ Console's own create response (POST /v1/deployments) is
    ``{dseq, manifest, signTx}``, so this returns None for it. Use
    ``account_address()`` for the owner of orders this client creates.
    """
    if not isinstance(deployment, dict):
        return None
    if "owner" in deployment:
        val = deployment["owner"]
        return str(val) if val is not None else None
    dep = deployment.get("deployment", {})
    if not isinstance(dep, dict):
        return None
    dep_id = dep.get("id", {})
    if not isinstance(dep_id, dict):
        return None
    val = dep_id.get("owner")
    return str(val) if val is not None else None


def _extract_provider(bid: dict[str, Any]) -> str | None:
    if not isinstance(bid, dict):
        return None
    nested = bid.get("bid", {})
    nested_id = nested.get("id", {}) if isinstance(nested, dict) else {}
    bid_id = bid.get("id", nested_id)
    if isinstance(bid_id, dict) and "provider" in bid_id:
        return bid_id["provider"]
    return bid.get("provider")


def _extract_gseq(bid: dict[str, Any]) -> int | None:
    """The GROUP a bid is for, or None when the shape does not say.

    ⛔ WHY THIS MATTERS MORE THAN IT LOOKS. An order split into groups roughly DOUBLES the
    bid rate — 74.9% of 191 vs 36.6% of 303 measured — because a provider that can satisfy
    SOME of twelve resources cannot bid at all when they are one indivisible group. But a
    winning bid on group 3 is worthless if the lease is created against group 1, which is
    what a hardcoded `gseq=1` does.

    ⚠ Returns None rather than 1 on an unreadable shape. `None` means "the bid did not say",
    and the caller keeps its own default — guessing 1 here would reintroduce the exact bug
    at a lower level, where it is harder to see.
    """
    if not isinstance(bid, dict):
        return None
    nested = bid.get("bid", {})
    nested_id = nested.get("id", {}) if isinstance(nested, dict) else {}
    bid_id = bid.get("id", nested_id)
    raw = bid_id.get("gseq") if isinstance(bid_id, dict) else None
    if raw is None:
        raw = bid.get("gseq")
    if raw is None:
        return None
    # The TypeError catch stays for the shapes an explicit None check cannot cover — a
    # dict or list where a scalar was expected. Narrowing None FIRST is what lets a type
    # checker see that, and an unreadable field must return None, never 1.
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _raw_bid_price(bid: dict[str, Any]) -> Any:
    """Read the selected price before applying display defaults or rounding."""
    if not isinstance(bid, dict):
        return None
    nested = bid.get("bid", {})
    nested_price = nested.get("price", {}) if isinstance(nested, dict) else {}
    return bid.get("price", nested_price)


def _extract_bid_price(bid: dict[str, Any]) -> tuple:
    # Display-only fallback denom for malformed bids that omit `denom`. The
    # real denom comes from the bid response when present. Default to BME-era
    # `uact`; legacy `uakt` is no longer canonical.
    price = _raw_bid_price(bid)
    if isinstance(price, dict):
        raw_amount = price.get("amount", float("inf"))
        try:
            amount = float(raw_amount)
        except (TypeError, ValueError):
            amount = float("inf")
        denom = price.get("denom", "uact")
        return (amount, denom)
    try:
        return (float(price) if price else float("inf"), "uact")
    except (TypeError, ValueError):
        return (float("inf"), "uact")


def _find_ssh_key(explicit_key: str = "") -> str | None:
    if explicit_key:
        return explicit_key if os.path.exists(explicit_key) else None
    for candidate in [
        os.path.expanduser(f"~/.ssh/id_ed25519_akash_node{i}") for i in range(1, 4)
    ] + [
        os.path.expanduser("~/.ssh/id_ed25519"),
        os.path.expanduser("~/.ssh/id_rsa"),
    ]:
        if os.path.exists(candidate):
            return candidate
    return None


def _build_ssh_cmd(ssh_info: dict[str, Any], key_path: str) -> list[str]:
    return [
        "ssh",
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-i",
        key_path,
        "-p",
        str(ssh_info["port"]),
        f"root@{ssh_info['host']}",
    ]


def _extract_ssh_info(deployment: dict[str, Any]) -> dict[str, Any] | None:
    leases = deployment.get("leases")
    for lease in leases if isinstance(leases, list) else []:
        if not isinstance(lease, dict):
            continue
        status = lease.get("status") or {}
        if not isinstance(status, dict):
            continue
        fwd_ports = status.get("forwarded_ports") or {}
        if not isinstance(fwd_ports, dict):
            continue
        for svc_name, ports in fwd_ports.items():
            if not isinstance(ports, list):
                continue
            for p in ports:
                if not isinstance(p, dict):
                    continue
                if p.get("port") == 22:
                    host = p.get("host")
                    external_port = p.get("externalPort")
                    if host is not None and external_port is not None:
                        return {
                            "host": host,
                            "port": external_port,
                            "service": svc_name,
                        }
    return None


def _extract_forwarded_ports(deployment: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every forwarded port a lease exposes.

    Each entry is ``{"internal_port", "host", "port", "service"}`` where ``port``
    is the provider-assigned external port. Used to surface non-SSH endpoints
    (e.g. an LCD/REST server on internal port 1317) that ``_extract_ssh_info``
    deliberately ignores.
    """
    endpoints: list[dict[str, Any]] = []
    leases = deployment.get("leases")
    for lease in leases if isinstance(leases, list) else []:
        if not isinstance(lease, dict):
            continue
        status = lease.get("status") or {}
        if not isinstance(status, dict):
            continue
        fwd_ports = status.get("forwarded_ports") or {}
        if not isinstance(fwd_ports, dict):
            continue
        for svc_name, ports in fwd_ports.items():
            if not isinstance(ports, list):
                continue
            for p in ports:
                if not isinstance(p, dict):
                    continue
                host = p.get("host")
                external_port = p.get("externalPort")
                internal_port = p.get("port")
                if host is not None and external_port is not None and internal_port is not None:
                    endpoints.append(
                        {
                            "internal_port": internal_port,
                            "host": host,
                            "port": external_port,
                            "service": svc_name,
                        }
                    )
    return endpoints


def _extract_lease_provider(deployment: dict[str, Any]) -> str | None:
    leases = deployment.get("leases")
    for lease in leases if isinstance(leases, list) else []:
        if not isinstance(lease, dict):
            continue
        lease_id = lease.get("id", {})
        if isinstance(lease_id, dict) and "provider" in lease_id:
            return lease_id["provider"]
    return None


def format_deployments_table(deployments: list[dict[str, Any]]) -> str:
    if not deployments:
        return "No active deployments."

    tags = _load_tags()
    rows = []
    for d in deployments:
        if not isinstance(d, dict):
            continue
        dseq = _extract_dseq(d) or "?"
        tag = tags.get(dseq, "")
        dep = d.get("deployment", d)
        if not isinstance(dep, dict):
            dep = d
        state = str(dep.get("state", "unknown") if isinstance(dep, dict) else "unknown")
        _provider = _extract_lease_provider(d)
        provider = str(_provider) if _provider is not None else "no lease"
        ssh = _extract_ssh_info(d)
        ssh_col = f"{ssh['host']}:{ssh['port']}" if ssh else "-"
        rows.append((dseq, tag, state, provider[:20], ssh_col))

    headers = ("DSEQ", "Tag", "State", "Provider", "SSH")
    if not rows:
        return "No active deployments."
    widths = [max(len(h), max(len(r[i]) for r in rows)) for i, h in enumerate(headers)]

    lines = ["  ".join(h.ljust(w) for h, w in zip(headers, widths, strict=False))]
    lines.append("-" * len(lines[0]))
    for row in rows:
        lines.append("  ".join(v.ljust(w) for v, w in zip(row, widths, strict=False)))

    return "\n".join(lines)


def format_deployments_json(deployments: list[dict[str, Any]]) -> str:
    tags = _load_tags()
    rows = []
    for d in deployments:
        if not isinstance(d, dict):
            continue
        dseq = _extract_dseq(d) or "?"
        dep = d.get("deployment", d)
        if not isinstance(dep, dict):
            dep = d
        state = dep.get("state", "unknown") if isinstance(dep, dict) else "unknown"
        provider = _extract_lease_provider(d)
        ssh = _extract_ssh_info(d)
        rows.append(
            {
                "dseq": dseq,
                "tag": tags.get(dseq, ""),
                "state": state,
                "provider": provider or "no lease",
                "ssh": f"{ssh['host']}:{ssh['port']}" if ssh else None,
            }
        )
    return _json_output(rows)


def _menu_text(value: object, kind: str, limit: int) -> str:
    """One Console field as plain text for the picker: withheld like any diagnostic when
    withholding is on, and always one printable line of at most ``limit`` characters."""
    from .wallet_pool import _one_line  # wallet_pool imports this module

    text = _one_line(display(value, kind), limit)
    # _one_line removes ANSI and control characters; this covers the rest (bidi overrides).
    return "".join(c if c.isprintable() else "?" for c in text)


def _interactive_pick(deployments: list[dict[str, Any]], client: "AkashConsoleAPI") -> str:
    import termios
    import tty

    if not deployments:
        raise ValueError("No deployments to pick from")

    if not sys.stdin.isatty():
        if not isinstance(deployments[0], dict):
            raise ValueError("Deployment entry is not a dict")
        dseq = _extract_dseq(deployments[0])
        if not dseq:
            raise RuntimeError("Could not extract dseq from deployment")
        if not canonical_dseq(dseq):
            raise RuntimeError(INVALID_LISTED_DSEQ)
        return dseq

    tags = _load_tags()
    items = []
    for d in deployments:
        if not isinstance(d, dict):
            continue
        dseq = _extract_dseq(d) or "?"
        if dseq != "?" and not canonical_dseq(dseq):
            raise RuntimeError(INVALID_LISTED_DSEQ)
        tag = tags.get(dseq, "")
        lease_provider = _extract_lease_provider(d)
        provider = _menu_text(lease_provider, "address", 64)[:24] if lease_provider else "no lease"
        ssh = _extract_ssh_info(d)
        ssh_str = (
            f"{_menu_text(ssh['host'], 'host', 48)}:{_menu_text(ssh['port'], 'number', 8)}"
            if ssh
            else "no SSH"
        )
        label = f"{dseq}  {tag}" if tag else dseq
        items.append((dseq, label, provider, ssh_str))

    if not items:
        raise ValueError("No deployments to pick from")

    selected = 0
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)

    def render():
        out = []
        if render.drawn:
            out.append(f"\033[{len(items) + 1}A")
        out.append(
            "\r\033[K\033[1mSelect deployment:\033[0m  ↑↓ navigate  Enter select  q cancel\r\n"
        )
        for i, (_, label, prov, ssh_str) in enumerate(items):
            marker = "\033[92m▸\033[0m" if i == selected else " "
            highlight = "\033[1m" if i == selected else ""
            reset = "\033[0m"
            out.append(f"\r\033[K  {marker} {highlight}{label}  {prov}  {ssh_str}{reset}\r\n")
        sys.stdout.write("".join(out))
        sys.stdout.flush()
        render.drawn = True

    render.drawn = False

    try:
        tty.setraw(fd)
        render()
        while True:
            ch = sys.stdin.read(1)
            if ch == "\r" or ch == "\n":
                break
            if ch == "\x1b":
                seq = sys.stdin.read(2)
                if seq == "[A":
                    selected = (selected - 1) % len(items)
                elif seq == "[B":
                    selected = (selected + 1) % len(items)
                render()
            elif ch == "q" or ch == "\x03":
                sys.stdout.write("\r\nCancelled.\r\n")
                sys.stdout.flush()
                sys.exit(0)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)

    sys.stdout.write("\r\n")
    dseq = items[selected][0]
    if not canonical_dseq(dseq):
        raise RuntimeError(INVALID_LISTED_DSEQ)
    print(f"Selected: {dseq}")
    return dseq


def _format_hours(hours: float) -> str:
    """Human-readable time-remaining from hours."""
    if hours >= 48:
        return f"~{hours / 24:.0f} days"
    if hours >= 1:
        return f"~{hours:.1f} hours"
    return f"~{hours * 60:.0f} minutes"


def escrow_locked(client: "AkashConsoleAPI") -> dict[str, Any]:
    """How much of the deploy credit is already committed to active deployments.

    The grant (``chain.deploy_credit``) is what Console AUTHORIZED, not what is
    SPENDABLE: every active deployment holds a deposit in escrow against that same
    grant. Measured live — 28 active deployments held 165 of a 170.62 ACT grant, so
    Console returned HTTP 402 "Insufficient balance" on a 5 ACT deploy while the
    grant still read 170.62. Reporting the grant alone therefore says "healthy" at
    the exact moment deploys start failing; free = grant - locked is the actionable
    number.

    Returns ``{"locked_uact", "deployments", "unreadable", "skipped_no_dseq",
    "by_deployment"}``. Best-effort per deployment: one whose detail cannot be read, or
    which carries no extractable dseq, is skipped rather than aborting the whole tally.

    THE SUM IS THEN A LOWER BOUND, and both skip reasons say so. ``unreadable`` counts a
    failed detail fetch; ``skipped_no_dseq`` counts a deployment we could not even name.
    A caller that reports the total without checking both is claiming a completeness it
    does not have -- and because ``free = grant - locked``, understating locked
    OVERSTATES free, which is the number the deploy gate trusts.
    """
    locked = 0
    rows: list[dict[str, Any]] = []
    unreadable = 0
    skipped_no_dseq = 0
    for d in client.list_deployments():
        dseq = _extract_dseq(d)
        if not dseq:
            # A live deployment we cannot NAME still holds escrow. Dropping it silently
            # understates `locked`, which overstates `free` -- and free is what the deploy
            # gate reads, so the tally would say "healthy" at the exact moment it is not.
            # That is the failure this function's own docstring describes. Counted, so the
            # caller can say the total is a lower bound. Raised on #141.
            skipped_no_dseq += 1
            continue
        try:
            detail = client.get_deployment(dseq)
        except RuntimeError:
            unreadable += 1
            continue
        escrow_account = detail.get("escrow_account") or {}
        state = (escrow_account.get("state") or {}) if isinstance(escrow_account, dict) else {}
        funds = state.get("funds") or []
        amount = 0
        for f in funds if isinstance(funds, list) else []:
            if not isinstance(f, dict) or f.get("denom") != "uact":
                continue
            with contextlib.suppress(TypeError, ValueError):
                amount += int(str(f.get("amount", "0")).split(".", 1)[0])
        locked += amount
        rows.append({"dseq": str(dseq), "escrow_uact": amount})
    return {
        "locked_uact": locked,
        "deployments": len(rows),
        "unreadable": unreadable,
        "skipped_no_dseq": skipped_no_dseq,
        "by_deployment": rows,
    }


def _reconcile_lease_row(d: dict[str, Any]) -> dict[str, Any]:
    """Flatten one Console deployment record into a reconciled lease-status row:
    ``deployment.state``, the (active) lease's ``state`` + ``provider``, and the escrow
    balance remaining (uact) — with a ``closeable`` flag.

    Two lease counts, deliberately: ``lease_count`` is every lease on the record and
    ``active_lease_count`` only those in state ``active``. They differ for a deployment
    whose lease closed while the deployment itself stayed open — which holds escrow and
    delivers nothing, i.e. the orphan case. A caller asking "is anything running here?"
    wants the active count; only a caller asking "was there ever a lease?" wants the raw
    one. See ``orphan_detect.classify_deployment``.

    ``closeable`` is True when the deployment or lease is in a terminal state, the escrow
    is closed/overdrawn, or the escrow has drained to zero uact. A healthy active/open
    deployment with funds left is never flagged. The escrow balance comes from
    ``escrow_account.state.funds`` (what's left), not ``transferred`` (already paid out);
    when the record omits funds entirely the balance is left ``None`` (unknown, not zero)
    so a missing field can't masquerade as a drained lease.
    """
    from ._states import TERMINAL_DEPLOYMENT_STATES

    dep = d.get("deployment")
    if not isinstance(dep, dict):
        dep = {}
    dep_state = dep.get("state")
    dseq = _extract_dseq(d)

    escrow_account = d.get("escrow_account")
    if not isinstance(escrow_account, dict):
        escrow_account = {}
    estate = escrow_account.get("state")
    if not isinstance(estate, dict):
        estate = {}
    escrow_state = estate.get("state")
    funds = estate.get("funds")
    if not isinstance(funds, list):
        funds = None
    escrow_uact: int | None = None
    if funds is not None:
        escrow_uact = 0
        for f in funds:
            if isinstance(f, dict) and f.get("denom") == "uact":
                with contextlib.suppress(TypeError, ValueError):
                    escrow_uact += int(str(f.get("amount", "0")).split(".", 1)[0])

    # Prefer an active lease's state; else the first lease present. Provider comes from
    # the existing helper (reads leases[].id.provider).
    leases = d.get("leases")
    if not isinstance(leases, list):
        leases = []
    lease_state = None
    lease_count = 0
    active_lease_count = 0
    for lease in leases:
        if not isinstance(lease, dict):
            continue
        lease_count += 1
        if lease.get("state") == "active":
            active_lease_count += 1
        if lease_state is None or lease.get("state") == "active":
            lease_state = lease.get("state")
    provider = _extract_lease_provider(d)

    closeable = bool(
        dep_state in TERMINAL_DEPLOYMENT_STATES
        or lease_state in TERMINAL_DEPLOYMENT_STATES
        or escrow_state in ("closed", "overdrawn")
        or (escrow_uact is not None and escrow_uact <= 0)
        # Active deployment that no provider ever bid on — the bid window closed
        # (or expired) without a lease, nothing is running, and the escrow is held
        # against nothing. Closing it releases the locked deposit back to the
        # grant (verified on the Console UI). See #123: a deployment with
        # ``lease_count==0`` and ``lease_state is None`` is by definition orphaned
        # at the bid window. NOT flagging active-with-leases — that is the load-
        # bearing negative control, see ``TestReconcileLeaseRow``.
        or (dep_state == "active" and lease_count == 0)
    )
    return {
        "dseq": dseq,
        "deployment_state": dep_state,
        "lease_state": lease_state,
        "lease_count": lease_count,
        "active_lease_count": active_lease_count,
        "provider": provider,
        "escrow_state": escrow_state,
        "escrow_remaining_uact": escrow_uact,
        "closeable": closeable,
    }


def lease_status(client: "AkashConsoleAPI", active_only: bool = True) -> list[dict[str, Any]]:
    """Reconcile, per deployment, the three states a provider's aggregate ``/status``
    inventory can't separate — chain ``deployment_state``, each lease's ``state`` +
    ``provider``, and the escrow balance remaining — with a ``closeable`` flag.

    Sourced from the Console API (which proxies chain state), so it holds regardless of
    what any single provider self-reports, and it needs one round-trip rather than one
    per deployment.

    (The note this once carried — that public LCDs return 501 for akash-module queries —
    was a VERSION mismatch, not a limitation. Every configured endpoint 501s on
    ``v1beta3`` and serves ``v1beta4`` with a 200; see ``chain.deployment_group_names``.)

    ``list_deployments`` already carries the lease + escrow detail, so this is one API
    round-trip. ``active_only=False`` includes closed/terminal deployments too.

    The ``closeable`` set is exactly what to ``destroy`` to stop escrow bleed — the
    authoritative answer to "which of my leases should I close", read from chain state
    rather than guessed from a provider's ambiguous inventory."""
    return [
        _reconcile_lease_row(d)
        for d in client.list_deployments(active_only=active_only)
        if isinstance(d, dict)
    ]


def compute_lease_runway(
    client: "AkashConsoleAPI", dseq: str, block_time_s: float = 6.0
) -> dict[str, Any]:
    """Estimate how long a deployment's escrow will last at the current burn rate.

    Reads the deployment's escrow balance + the winning bid's per-block price, then
    computes: ``time_remaining = escrow_remaining / (price_per_block × blocks_per_hour)``.

    Requires an active lease (to identify the provider) and a matching bid (for the
    price). Raises ``RuntimeError`` if either is missing, or if the denoms don't match
    (escrow in one denom, price in another — can't compute without conversion).

    Returns a dict with escrow, burn_rate, and time_remaining for both ``--json`` and
    human display. Reuses ``chain.format_amount`` / ``chain.usd_estimate`` for display.
    """
    from .chain import format_amount, usd_estimate

    if block_time_s <= 0 or block_time_s != block_time_s or block_time_s == float("inf"):
        raise RuntimeError(f"block_time_s must be positive and finite; got {block_time_s}")

    deployment = client.get_deployment(dseq)

    # ── escrow remaining ──
    escrow_account = deployment.get("escrow_account") or {}
    # Parenthesized so the precedence is unambiguous (Copilot review).
    escrow_state = (escrow_account.get("state") or {}) if isinstance(escrow_account, dict) else {}
    funds_list = escrow_state.get("funds") or []
    if not isinstance(funds_list, list):
        funds_list = []
    escrow_by_denom: dict[str, int] = {}
    for f in funds_list:
        if not isinstance(f, dict):
            continue
        denom = f.get("denom", "")
        raw = f.get("amount", "0")
        with contextlib.suppress(TypeError, ValueError):
            escrow_by_denom[denom] = escrow_by_denom.get(denom, 0) + int(str(raw).split(".", 1)[0])

    # ── lease provider (to match the winning bid) ──
    lease_provider = _extract_lease_provider(deployment)
    if not lease_provider:
        raise RuntimeError(
            "No active lease on this deployment — cannot determine the burn rate. "
            "The deployment may not have been leased yet."
        )

    # ── winning bid's per-block price ──
    bids = client.get_bids(str(dseq))
    price_per_block: float | None = None
    price_denom: str | None = None
    for b in bids:
        if not isinstance(b, dict):
            continue
        if _extract_provider(b) == lease_provider:
            price_per_block, price_denom = _extract_bid_price(b)
            break
    if price_per_block is None or price_per_block == float("inf"):
        raise RuntimeError(
            f"Could not find the bid price for provider {lease_provider} on deployment {dseq}."
        )

    # ── runway (escrow and price must be the same denom) ──
    if price_denom and price_denom not in escrow_by_denom and escrow_by_denom:
        raise RuntimeError(
            f"Denom mismatch: escrow has {list(escrow_by_denom)} but the bid price "
            f"is in {price_denom}. Cannot compute runway without conversion."
        )
    escrow_amount = escrow_by_denom.get(price_denom or "", 0)
    if price_per_block <= 0:
        raise RuntimeError("Bid price is zero — cannot compute runway.")
    blocks_per_hour = 3600.0 / block_time_s
    burn_per_hour = price_per_block * blocks_per_hour
    time_remaining_h = escrow_amount / burn_per_hour if burn_per_hour > 0 else float("inf")

    return {
        "dseq": str(dseq),
        "provider": lease_provider,
        "escrow": {
            "amount": escrow_amount,
            "denom": price_denom,
            "display": format_amount(price_denom or "", escrow_amount),
            "usd_estimate": usd_estimate(price_denom or "", escrow_amount),
        },
        "burn_rate": {
            "per_block": price_per_block,
            "per_hour": round(burn_per_hour, 1),
            "denom": price_denom,
        },
        "time_remaining_hours": round(time_remaining_h, 1),
        "time_remaining_display": _format_hours(time_remaining_h),
        "block_time_s": block_time_s,
    }


def api_main():
    api_key = os.environ.get("AKASH_API_KEY")
    if not api_key:
        print("Error: AKASH_API_KEY environment variable not set.")
        print(
            "Please set your API key: export AKASH_API_KEY='your-key'"  # pragma: allowlist secret
        )
        sys.exit(1)

    client = AkashConsoleAPI(api_key)

    import argparse

    parser = argparse.ArgumentParser(
        description="Akash Console API CLI",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompts")
    parser.add_argument("--json", action="store_true", help="Output in JSON format")
    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    subparsers.add_parser("list", help="List all active deployments")

    status_p = subparsers.add_parser("status", help="Show deployment details")
    status_p.add_argument("--dseq", default="")

    connect_p = subparsers.add_parser("connect", help="SSH into a running deployment")
    connect_p.add_argument("--dseq", default="")
    connect_p.add_argument("--key", default="")

    close_p = subparsers.add_parser("close", help="Close a deployment")
    close_p.add_argument("--dseq", default="")

    close_all_p = subparsers.add_parser(
        "close-all",
        help="Close this run's and/or allowlisted deployments (never unscoped; dry run w/o --yes)",
    )
    _add_bulk_close_scope_args(close_all_p)

    tag_p = subparsers.add_parser("tag", help="Tag a deployment with a name")
    tag_p.add_argument("--dseq", required=True)
    tag_p.add_argument("--name", required=True)

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(0)

    use_json = args.json or not sys.stdout.isatty()

    try:
        if args.command == "list":
            deployments = client.list_deployments()
            if use_json:
                print(format_deployments_json(deployments))
            else:
                print(format_deployments_table(deployments))

        elif args.command == "status":
            dseq = _resolve_dseq(args.dseq)
            if not dseq:
                deployments = client.list_deployments()
                if not deployments:
                    if use_json:
                        print(_json_output({"status": "down"}))
                    else:
                        print("No active deployments.")
                    sys.exit(0)
                if len(deployments) == 1:
                    dseq = _extract_dseq(deployments[0])
                    if not dseq:
                        raise RuntimeError("Could not extract dseq from deployment")
                    if not use_json:
                        print(f"Auto-selected deployment {dseq}\n")
                else:
                    dseq = _interactive_pick(deployments, client)
            deployment = client.get_deployment(dseq)
            dep = deployment.get("deployment", deployment)
            if not isinstance(dep, dict):
                dep = deployment
            state = dep.get("state", "unknown") if isinstance(dep, dict) else "unknown"

            ssh = _extract_ssh_info(deployment)

            if use_json:
                canopy_status = (
                    "ready"
                    if state == "active"
                    else "down"
                    if state in ("closed", "failed")
                    else "unknown"
                )
                result: dict[str, Any] = {
                    "dseq": dseq,
                    "status": canopy_status,
                    "state": state,
                    "provider": _extract_lease_provider(deployment),
                }
                if ssh:
                    result["endpoint"] = f"ssh -p {ssh['port']} root@{ssh['host']}"
                    result["ssh_host"] = ssh["host"]
                    result["ssh_port"] = ssh["port"]
                print(_json_output(result))
            else:
                tag = _get_tag(dseq)
                header = f"Deployment {dseq}"
                if tag:
                    header += f"  ({tag})"
                print(f"{header}:")
                print(f"  State:    {state}")
                print(f"  Provider: {_extract_lease_provider(deployment) or 'no lease'}")

                if ssh:
                    print(f"  SSH:      ssh -p {ssh['port']} root@{ssh['host']}")

                _leases = deployment.get("leases")
                for lease in _leases if isinstance(_leases, list) else []:
                    if not isinstance(lease, dict):
                        continue
                    lease_status = lease.get("status") or {}
                    if not isinstance(lease_status, dict):
                        continue
                    fwd = lease_status.get("forwarded_ports") or {}
                    if not isinstance(fwd, dict):
                        fwd = {}
                    for svc, ports in fwd.items():
                        if not isinstance(ports, list):
                            continue
                        for p in ports:
                            if not isinstance(p, dict):
                                continue
                            p_port = p.get("port")
                            if p_port is not None and p_port != 22:
                                p_host = p.get("host", "?")
                                p_ext = p.get("externalPort", "?")
                                print(
                                    f"  Port:     {p_host}:{p_ext} "
                                    f"→ {p_port}/{p.get('proto', 'TCP')} ({svc})"
                                )

                    services = lease_status.get("services") or {}
                    if not isinstance(services, dict):
                        services = {}
                    for svc, info in services.items():
                        if not isinstance(info, dict):
                            continue
                        ready = info.get("ready_replicas", 0)
                        total = info.get("total", 0)
                        print(f"  Service:  {svc} ({ready}/{total} ready)")

                escrow_account = deployment.get("escrow_account") or {}
                if isinstance(escrow_account, dict):
                    escrow = escrow_account.get("state") or {}
                    if isinstance(escrow, dict):
                        funds = escrow.get("funds") or []
                        if not isinstance(funds, list):
                            funds = []
                        for f in funds:
                            if not isinstance(f, dict):
                                continue
                            print(f"  Escrow:   {f.get('amount', '?')} {f.get('denom', '?')}")

        elif args.command == "connect":
            dseq = _resolve_dseq(args.dseq)
            if not dseq:
                deployments = client.list_deployments()
                if not deployments:
                    print("No active deployments.")
                    sys.exit(1)
                if len(deployments) == 1:
                    dseq = _extract_dseq(deployments[0])
                    if not dseq:
                        raise RuntimeError("Could not extract dseq from deployment")
                    print(f"Auto-selected deployment {dseq}")
                else:
                    dseq = _interactive_pick(deployments, client)

            if not dseq:
                raise RuntimeError("No deployment selected")
            deployment = client.get_deployment(dseq)
            ssh = _extract_ssh_info(deployment)
            if not ssh:
                print(f"No SSH port (22) found on deployment {dseq}.")
                print("Deploy with SSH SDL: just up")
                sys.exit(1)

            key_path = _find_ssh_key(args.key)
            if not key_path:
                print("No SSH key found. Specify with --key")
                sys.exit(1)

            from just_akash.transport.ssh import require_ssh_terminal, warn_ssh_host_unverified

            ssh_cmd = _build_ssh_cmd(ssh, key_path)
            require_ssh_terminal()
            warn_ssh_host_unverified()
            print(f"Connecting to {ssh['host']}:{ssh['port']}...")
            os.execvp("ssh", ssh_cmd)

        elif args.command == "close":
            dseq = _resolve_dseq(args.dseq)
            if not dseq:
                deployments = client.list_deployments()
                if not deployments:
                    print("No active deployments.")
                    sys.exit(0)
                if len(deployments) == 1:
                    dseq = _extract_dseq(deployments[0])
                    if not dseq:
                        raise RuntimeError("Could not extract dseq from deployment")
                    print(f"Auto-selected deployment {dseq}")
                else:
                    dseq = _interactive_pick(deployments, client)

            if not dseq:
                raise RuntimeError("No deployment selected")
            tag = _get_tag(dseq)
            label = f"{dseq} ({tag})" if tag else dseq
            if _confirm(f"Close deployment {label}? (y/N) ", yes=args.yes):
                client.close_deployment(dseq)
                tags = _load_tags()
                tags.pop(dseq, None)
                _save_tags(tags)
                print(f"Deployment {label} closed.")
            else:
                print("Cancelled.")

        elif args.command == "close-all":
            code = _run_scoped_bulk_close(client, args)
            if code:
                sys.exit(code)

        elif args.command == "tag":
            tags = _load_tags()
            tags[args.dseq] = args.name
            _save_tags(tags)
            print(f"Tagged {args.dseq} as '{args.name}'")

    except RuntimeError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
