"""Admit or refuse a pool job at ADMISSION, before any lease exists (#398).

Measured boundary (issue #398, 2026-09-19): the pool's runners sit in the
INITIAL user namespace with no CAP_SYS_ADMIN (capeff bit 21 clear), so
`unshare -U` and `unshare -m` both fail, and no SDL `resources:` stanza —
which grants exactly cpu, memory, storage — can grant the capability.
Anything that creates a namespace therefore cannot run on the pool, and the
failure is silent and expensive: the job provisions a lease (~3 min, real
money), registers a runner, then dies mid-build — or never gets claimed and
sits queued to GitHub's 24-hour maximum, because timeout-minutes only starts
when a job begins executing.

GA ruling D-20261223-099: REFUSE AT ADMISSION, with an error that NAMES the
unsupported need, and no silent fallback to hosted runners.

This module is the pure function half of that ruling. It judges only what it
is shown — the job's step texts — so it can run before any lease, provider
selection or wallet is touched. Nothing calls this module yet: GA ruling
D-20261223-112 has the caller pass only the PATH of its own workflow file,
and a workflow step (a later, separate PR) fetches that file at github.sha
with the job token and hands its TEXT to this module, which parses it with
`yaml.safe_load` as data only — nothing in the file is executed — and scans
only the run steps of the jobs that run on the pool (see
`admit_workflow`). The CLI takes the path and the text from environment
variables or a file argument, never from a shell-interpolated string. This
file changes no provider, wallet or SDL behaviour.

WHAT THIS IS (AND IS NOT)

This is a helper that spots an honest mistake early — a build step that can
never work on the pool, refused before it burns a lease and 24 hours. It is
NOT a security boundary: it judges the text of one file by regex, and a
determined caller will find a form it does not match. The backstop is the
in-lease probe (a later PR), which checks the runner itself; this module
only decides whether the job is worth a lease in the first place.

WHAT IS MATCHED (the named needs, nothing else)

  container image build  docker|podman build, docker|podman buildx build|bake,
                         buildah bud|build — including --isolation=chroot,
                         which avoids the user namespace but still needs the
                         mount namespace. Also the long forms `docker image
                         build`, and options placed before the subcommand
                         (`docker --context x build`, `podman --root /x build`)
  docker/podman run      docker run, podman run — including the long form
                         `docker container run` and options before it
                         (`docker -H h run`)
  compose                docker compose / docker-compose / podman compose /
                         podman-compose with a subcommand that creates a
                         namespace (up|run|start|build), and bare
                         `compose up|run|start`. `docker compose version`
                         and `config` create no namespace and do not match
  testcontainers         the word testcontainers (imports, pip installs) —
                         except in an uninstall (the whole `uninstall ...`
                         through the end of its command is dropped first,
                         options and several packages included)
  unshare                unshare followed by a FLAG argument (-m, -U, --mount);
                         a bare mention of the word in prose does not match

In a `run` block, each step is judged on its own — no quote, comment or
continuation state ever crosses steps: quoted strings and `#` comments are
dropped before matching (a mention inside them is not a command); a
backslash OUTSIDE quotes escapes the next character (so `\"` cannot open a
string), keeping backslash-newline, which is joined first as a
continuation; a `#` starts a comment only at the start of the text or
after whitespace or one of ; & | ( ) — `$#`, `##` and `x#egg` are words,
not comments; and if a quote is still open at the end of a step (an
apostrophe in a heredoc, a truncated string), that step's RAW text
(comments aside) is the match target instead — an unbalanced quote must
not hide the rest of the step, and it must not unbalance the next one.

WHAT IS DELIBERATELY NOT MATCHED (conservative — a false refusal costs a
legitimate job its pool, a missed detection costs a 24-hour hang, and the
ruling names exactly the five needs above)

  docker pull / image pull / login / ps / exec / buildx imagetools — no
  namespace is created; their failure mode, if any, is the absent docker
  daemon, which is a different error with a different remedy
  kind, minikube, k3d, nerdctl, kaniko — they also need namespaces, but the
  ruling did not name them; adding them is a person's call, not a pattern's
  image references (docker.io/...), and lookalikes (mydocker, capitalised
  `Docker` — shell commands are case-sensitive)
  filenames (docker-compose.yml), shell comments, and tool names inside
  quoted echo/printf strings, test labels or an uninstall — data, not
  commands
  `uses`, `with` and `env` values of a step mapping — only the step's own
  `run` command text is a command; a data value or comment that mentions a
  tool name is not one. A job that hides a build inside a third-party
  action's inputs is therefore a deliberate non-match.

WHAT A FILE READ CANNOT SEE (the forms this helper does not see — the
in-lease probe is the backstop for them)

  quoted command substitutions (`echo "$(docker run ...)"`), tools reached
  through a variable (`$DOCKER build`), scripts and composite actions that
  a `uses` step pulls in, commands inside container images (`container:`
  steps), the steps of a nested reusable workflow (such a job is named as
  not read in the NOT CHECKED reason, never scanned as clean), and any
  other file or repository.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass

import yaml

#: Exit code of the CLI when the job is refused at admission.
REFUSAL_EXIT = 3
#: Exit code of the CLI when the steps manifest is unusable (fail closed).
BAD_INPUT_EXIT = 2
#: The failure_reason the workflow writes when this module refuses a job.
FAILURE_REASON = "JOB_REQUIRES_NAMESPACES"

# GA D-20261223-112: the caller passes only the PATH of its own workflow
# file; a workflow step (a later, separate PR) fetches that file at
# github.sha with the job token and hands its TEXT to this module.
#: The only workflow paths the CLI accepts.
WORKFLOW_PATH_PREFIX = ".github/workflows/"
#: Environment variable carrying the workflow path.
WORKFLOW_PATH_ENV = "ADMISSION_WORKFLOW_PATH"
#: Environment variable carrying the workflow's text.
WORKFLOW_TEXT_ENV = "ADMISSION_WORKFLOW_TEXT"
#: Maximum length of one workflow file's text (chars) this scan will parse;
#: beyond it the file is NOT CHECKED (a cap the parse must stay inside).
MAX_WORKFLOW_TEXT_CHARS = 1_000_000
#: Maximum raw bracket nesting ({ and [) the scan will parse; deeper
#: documents risk the parser's own stack, so they are NOT CHECKED.
MAX_YAML_NESTING_DEPTH = 100
#: A YAML merge key anywhere in the text: its alias expansion is
#: unbounded (a merge-key bomb hangs the caller's own admission step),
#: so any file carrying one is NOT CHECKED before it is parsed.
_MERGE_KEY_RE = re.compile(r"<<\s*:")
#: A character this module prints that must be escaped: C0 controls and
#: DEL (a raw newline could open a `::` workflow-command line in the job
#: log), the C1 block, the line/paragraph separators, and lone surrogates
#: (a double-quoted YAML scalar may carry `\ud800`; a real UTF-8 stdout
#: cannot encode one, so printing it unescaped is a crash).
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\x80-\x9f\u2028\u2029\ud800-\udfff]")
#: This repo's reusable pool workflow, by path (any ref).
POOL_WORKFLOW_BASENAMES = (
    ".github/workflows/runner-pool.yml",
    ".github/workflows/runner-pool.yaml",
)
#: The pool job output a consumer's runs-on must reference
#: (runner-pool.yml `on.workflow_call.outputs.runner-targets`).
POOL_OUTPUT = "runner-targets"


def validate_workflow_path(path: str | None) -> str | None:
    """GA D-20261223-112/136: accept only `.github/workflows/<name>.yml|.yaml`.

    An exact ALLOWLIST, not a denylist: one segment under
    `.github/workflows/`, name made only of `[A-Za-z0-9_.-]`, not starting
    with a hyphen, containing no '..', and nothing percent-encoded, quoted
    or non-ASCII (so a later URL-decode or a contents-API query cannot
    change what is read). A ref never lives inside the path — the fetch
    takes it as its own parameter. Returns None when the path is
    acceptable, otherwise a reason that names the shape — never the path
    itself (#568).
    """
    if path is None or not path:
        return "no path given"
    if "\\" in path:
        return "the path contains a backslash"
    if any(ord(char) < 0x20 or ord(char) > 0x7E for char in path):
        return "the path contains a control or non-ASCII character"
    if not path.startswith(WORKFLOW_PATH_PREFIX):
        return "the path is not under .github/workflows/"
    name = path[len(WORKFLOW_PATH_PREFIX) :]
    if ".." in name:
        return "the path contains '..'"
    if "/" in name:
        return "the path is not a single file under .github/workflows/"
    for ext in (".yml", ".yaml"):
        if name.endswith(ext):
            stem = name[: -len(ext)]
            if not stem:
                return "the workflow file name is empty"
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", stem):
                return "the workflow file name contains a character outside [A-Za-z0-9_.-]"
            if stem[0] == "-":
                return "the workflow file name starts with a hyphen"
            return None
    return "the path does not end in .yml or .yaml"


# (need name, pattern). `[ \t]+` — not `\s+` — because a bare newline after
# `docker` starts a NEW command, it does not continue `docker build`
# (a backslash-newline IS a continuation; it is joined before matching).
#: Options whose value is ALWAYS the following word: the value is consumed,
#: so it can never be mistaken for the subcommand.
_VALUE_TAKING_OPTS = (
    r"--project-directory|--project-name|--profile|--file|--env-file|--context"
    r"|--config|--host|--log-level|--builder|--root|-f|-p|-H|-c|-l"
)
#: One option placed before the subcommand: a value-taking option plus its
#: value word, or any other flag (`-x`, `--flag`, optionally `=value`). A
#: value word never contains whitespace or a shell operator.
_OPT_UNIT = (
    rf"(?:(?:{_VALUE_TAKING_OPTS})[ \t]+[^ \t\n;&|]+"
    rf"|(?!(?:{_VALUE_TAKING_OPTS})(?=[ \t]|$))--?[A-Za-z][A-Za-z0-9-]*(?:=[^ \t\n;&|]+)?)"
)
#: Zero or more of those, each followed by the gap before the next token.
_OPTS = rf"(?:{_OPT_UNIT}[ \t]+)*"
#: A subcommand ends at a REAL word end — whitespace, end of line, or a
#: shell operator — never mid-word (`build/` and `run-` are not
#: subcommands). `$` needs MULTILINE.
_SUBCMD_END = r"(?=[ \t]|$|[;&|)])"
#: `uninstall ...` through the end of its command: dropped before matching,
#: so `pip uninstall -y testcontainers` (options, irregular spacing or
#: several packages) is not a need, and a need in a LATER command of the
#: step is still seen.
_UNINSTALL_RE = re.compile(r"\buninstall[ \t]+[^;&|\n]*")
NEED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "container image build",
        re.compile(
            r"\b(?:docker|podman)[ \t]+"
            + _OPTS
            + r"(?:buildx[ \t]+"
            + _OPTS
            + r"(?:build|bake)|image[ \t]+build|build)"
            + _SUBCMD_END,
            re.M,
        ),
    ),
    (
        "container image build",
        re.compile(r"\bbuildah[ \t]+(?:bud|build)" + _SUBCMD_END, re.M),
    ),
    (
        "docker/podman run",
        re.compile(
            r"\b(?:docker|podman)[ \t]+" + _OPTS + r"(?:container[ \t]+run|run)" + _SUBCMD_END,
            re.M,
        ),
    ),
    # Compose only with a subcommand that creates a namespace: `version` and
    # `config` are clean, and a FILENAME (docker-compose.yml) is clean too.
    (
        "compose",
        re.compile(
            r"\b(?:docker|podman)[ \t]+compose[ \t]+"
            + _OPTS
            + r"(?:up|run|start|build)"
            + _SUBCMD_END,
            re.M,
        ),
    ),
    (
        "compose",
        re.compile(
            r"\b(?:docker|podman)-compose[ \t]+" + _OPTS + r"(?:up|run|start|build)" + _SUBCMD_END,
            re.M,
        ),
    ),
    ("compose", re.compile(r"\bcompose[ \t]+(?:up|run|start)" + _SUBCMD_END, re.M)),
    # An uninstall creates no namespace; the `uninstall ...` span is already
    # dropped by _UNINSTALL_RE, so no lookbehind is needed here.
    ("testcontainers", re.compile(r"\btestcontainers\b")),
    ("unshare", re.compile(r"\bunshare[ \t]+(?:-[A-Za-z][A-Za-z0-9]*|--[A-Za-z][\w-]*)")),
)

# Canonical order for the reported needs, whatever order the steps met them.
_NEED_ORDER = [name for name, _ in NEED_PATTERNS]


@dataclass(frozen=True)
class AdmissionDecision:
    """The outcome of admitting one job. `needs` names every need found."""

    admitted: bool
    needs: tuple[str, ...] = ()

    @property
    def refused(self) -> bool:
        return not self.admitted

    def refusal_message(self) -> str:
        needs = ", ".join(f"`{name}`" for name in self.needs)
        return (
            f"REFUSED at admission: this job's steps need Linux namespaces ({needs}), "
            "which the Akash runner pool cannot create — pool runners have no "
            "CAP_SYS_ADMIN and cannot unshare user or mount namespaces, and no SDL "
            "stanza can grant it. No lease will be created and there is no fallback "
            "to hosted runners; run this job off the pool or remove the matching "
            "step."
        )


@dataclass(frozen=True)
class JobNeed:
    """A consumer job, one of its steps, and the named needs found in it."""

    job: str
    needs: tuple[str, ...] = ()
    #: Which step of the job proved the need (e.g. "step 2"); the refusal
    #: names it (the CHANGELOG promises "naming each job and step").
    step: str = ""


@dataclass(frozen=True)
class WorkflowScan:
    """The outcome of scanning one caller workflow file's text.

    When `checked` is false, `not_checked_reason` says why — and the
    file's steps have NOT been checked (never admitted, passed or safe).
    When it is true, `job_needs` names each consumer job and the needs its
    visible run steps require (empty when none was found), and
    `not_visible` notes the action and non-run steps that were not scanned.
    """

    checked: bool
    not_checked_reason: str = ""
    consumers: tuple[str, ...] = ()
    job_needs: tuple[JobNeed, ...] = ()
    not_visible: tuple[str, ...] = ()

    @property
    def refused(self) -> bool:
        return self.checked and bool(self.job_needs)


def _not_checked(reason: str) -> WorkflowScan:
    return WorkflowScan(checked=False, not_checked_reason=reason)


def _escape_log_text(value: str) -> str:
    """Escape control chars so a printed value cannot open a `::` command line."""
    return _CONTROL_CHAR_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", value)


def _not_visible_step(job_id: str, index: int, step: object) -> str:
    """Why a consumer step was not scanned — an action, or no run text."""
    if isinstance(step, dict) and isinstance(step.get("uses"), str):
        uses = _escape_log_text(step["uses"])
        return f"job '{_escape_log_text(job_id)}' step {index} uses {uses}"
    return f"job '{_escape_log_text(job_id)}' step {index}"


def _pool_call_reference(uses: object) -> str | None:
    """If a job's `uses` calls this repo's runner-pool workflow, the reference.

    Accepted forms (any ref, including none): `./<path>`,
    `<owner>/<repo>/<path>` and bare `<path>`, where `<path>` is
    `.github/workflows/runner-pool.yml|.yaml`. Anything else — another
    workflow, a nested reusable call, any other segment count — is not
    recognisable as this pool and is not one.
    """
    if not isinstance(uses, str):
        return None
    ref = uses.strip()
    at = ref.rfind("@")
    if at > 0:
        ref = ref[:at].rstrip()
    for base in POOL_WORKFLOW_BASENAMES:
        if ref == base or ref == "./" + base:
            return ref
        if ref.endswith("/" + base):
            prefix = ref[: -len(base) - 1]
            parts = prefix.split("/")
            if len(parts) == 2 and all(parts) and not prefix.startswith("."):
                return ref
    return None


def _runs_on_class(runs_on: object, pool_ref: str) -> str:
    """'consumer', 'plain' or 'untieable' for one job's `runs-on`.

    A consumer's `runs-on` contains the literal
    `needs.<pooljob>.outputs.runner-targets` reference, directly or wrapped
    in an expression such as `fromJSON(...)`. A plain literal `runs-on`
    names no pool output, so the job is not a consumer and its steps are
    ignored. Anything computed in a way that cannot be tied to the pool job
    — another expression, a matrix, a non-string value — is 'untieable':
    the scan refuses to claim the file is covered.
    """
    if runs_on is None:
        return "plain"
    values = runs_on if isinstance(runs_on, list) else [runs_on]
    if any(isinstance(value, str) and pool_ref in value for value in values):
        return "consumer"
    if any(not isinstance(value, str) for value in values):
        return "untieable"
    if any(isinstance(value, str) and "${{" in value for value in values):
        return "untieable"
    return "plain"


#: `#` starts a shell comment only at the start of the text or after
#: whitespace or one of these (a `$#`, `##` or `x#egg` is a word, not a
#: comment).
_COMMENT_PRECEDERS = " \t\n;&|()"


def _quote_placeholder(text: str, quote_at: int) -> str:
    """What a quoted string leaves in the stripped text.

    Not a word character, so it never glues onto a neighbouring word
    (`testcontainers'>=4'` keeps its word end); a dummy flag when the quoted
    text starts with '-', so a quoted option (`"--file=$F"`) still counts as
    an option before the subcommand. Either way it fills one word's place.
    """
    nxt = text[quote_at + 1] if quote_at + 1 < len(text) else ""
    return "--q" if nxt == "-" else "%"


def _strip_quotes_and_comments(text: str) -> tuple[str, bool]:
    """Quoted strings and comments removed; True when a quote is still open."""
    out: list[str] = []
    in_single = in_double = in_comment = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_comment:
            if ch == "\n":
                in_comment = False
                out.append(ch)
            i += 1
        elif in_single:
            if ch == "'":
                in_single = False
            i += 1
        elif in_double:
            if ch == "\\" and i + 1 < n and text[i + 1] in ('"', "\\"):
                i += 2
            else:
                if ch == '"':
                    in_double = False
                i += 1
        else:
            if ch == "\\" and i + 1 < n:
                nxt = text[i + 1]
                if nxt == "\n" or (nxt == "\r" and i + 2 < n and text[i + 2] == "\n"):
                    # Backslash-newline is a continuation: keep both so the
                    # join below can replace them with a space.
                    out.append(ch)
                    i += 1
                    continue
                # A backslash outside quotes escapes the next character:
                # `\"` cannot open a string.
                i += 2
                continue
            elif ch == "'":
                # One placeholder word per quoted string: a quoted option VALUE
                # must still fill the value's place, or the option would eat the
                # subcommand. What is inside the quotes stays hidden.
                in_single = True
                out.append(_quote_placeholder(text, i))
            elif ch == '"':
                in_double = True
                out.append(_quote_placeholder(text, i))
            elif ch == "#" and (i == 0 or text[i - 1] in _COMMENT_PRECEDERS):
                in_comment = True
            else:
                out.append(ch)
            i += 1
    return "".join(out), in_single or in_double


def _strip_comments_only(text: str) -> str:
    """Comments removed, quotes left alone (the open-quote fallback)."""
    out: list[str] = []
    in_comment = False
    for i, ch in enumerate(text):
        if in_comment:
            if ch == "\n":
                in_comment = False
                out.append(ch)
        elif ch == "#" and (i == 0 or text[i - 1] in _COMMENT_PRECEDERS):
            in_comment = True
        else:
            out.append(ch)
    return "".join(out)


def _shell_visible_text(text: str) -> str:
    """The command text of ONE run step: quoted strings and comments removed.

    A single- or double-quoted string is DATA — an echo argument, a test
    label, a filename — not a command, and a `#` starts a comment only at
    the start of the text or after whitespace or one of ; & | ( ). Both are
    dropped so a mention of a tool inside them is not a match (a false
    refusal costs a legitimate job its pool). Outside quotes a backslash
    escapes the next character (keeping backslash-newline), so `\"` cannot
    open a string. If a quote is still open at the end of the step (an
    apostrophe in a heredoc, a truncated string), the step's RAW text
    (comments aside) is returned instead: an unbalanced quote must not hide
    the rest of the step. State is local to this call — it never crosses
    steps (the caller passes one step at a time). A command substitution
    INSIDE quotes (`echo "$(docker run ...)"`) is a deliberate blind spot —
    see the module docstring; an unquoted `$(docker run ...)` is still
    scanned and still matches.
    """
    kept, quote_open = _strip_quotes_and_comments(text)
    if not quote_open:
        return kept
    return _strip_comments_only(text)


def _max_bracket_depth(text: str) -> int:
    """Peak nesting of `[`/`{` in the raw text (strings over-count; safe)."""
    depth = peak = 0
    for ch in text:
        if ch in "[{":
            depth += 1
            if depth > peak:
                peak = depth
        elif ch in "]}":
            depth -= 1
    return peak


def _hands_runner_targets_to_nested(job: dict[str, object], pool_ref: str) -> bool:
    """True when a job hands the pool's runner-targets to a nested reusable
    workflow via `with:` — the nested file's steps cannot be read here, so
    the job is named as not read rather than silently skipped."""
    uses = job.get("uses")
    if not isinstance(uses, str) or _pool_call_reference(uses) is not None:
        return False
    with_ = job.get("with")
    if not isinstance(with_, dict):
        return False
    return any(isinstance(value, str) and pool_ref in value for value in with_.values())


def detect_namespace_needs(text: str) -> tuple[str, ...]:
    """Names of the named namespace needs found in one unit of step text.

    Deduplicated, in the canonical need order. Empty text finds nothing.
    Called PER STEP, so quote, comment and continuation state never crosses
    steps. Quoted strings and shell comments are dropped first (a mention
    inside them is not a command), a backslash-newline continuation is
    joined before matching — it does not start a new command — and
    `uninstall ...` through the end of its command is dropped (a pip
    uninstall with options or several packages is not a need).
    """
    if not text:
        return ()
    text = _UNINSTALL_RE.sub(" ", re.sub(r"\\\r?\n", " ", _shell_visible_text(text)))
    found = [name for name, pattern in NEED_PATTERNS if pattern.search(text)]
    return tuple(sorted(dict.fromkeys(found), key=_NEED_ORDER.index))


def step_command_texts(step: str | dict[str, object]) -> tuple[str, ...]:
    """The command texts of one step.

    A plain string is its own text. A GitHub-Actions step mapping
    contributes only its `run` value (a string, or a list of strings);
    `uses`, `with` and `env` are deliberately not scanned (see the module
    docstring). Anything else contributes nothing.
    """
    if isinstance(step, str):
        return (step,)
    if isinstance(step, dict):
        run = step.get("run")
        if isinstance(run, str):
            return (run,)
        if isinstance(run, list):
            return tuple(item for item in run if isinstance(item, str))
    return ()


def admit_job(steps: Iterable[str | dict[str, object]] | None) -> AdmissionDecision:
    """Refuse the job if ANY of its step texts names a need the pool cannot host.

    Pure: it judges only the texts it is given and touches nothing else —
    no lease, no provider, no wallet. An empty or absent manifest admits:
    there is nothing to name, and deciding what "the caller declared
    nothing" means is the workflow's policy, not this function's. The CLI
    does not print that as "admitted": with no steps it prints a loud
    NOT CHECKED line (GA D-20261223-110(a)).
    """
    needs: list[str] = []
    for step in steps or ():
        for text in step_command_texts(step):
            for need in detect_namespace_needs(text):
                if need not in needs:
                    needs.append(need)
    if needs:
        needs.sort(key=_NEED_ORDER.index)
        return AdmissionDecision(admitted=False, needs=tuple(needs))
    return AdmissionDecision(admitted=True)


def admit_workflow(text: str | None) -> WorkflowScan:
    """Scan one caller workflow file's text for pool consumers needing namespaces.

    GA D-20261223-112/136: the caller passes only the PATH of its own
    workflow file; a workflow step (a later, separate PR) fetches that file
    at github.sha with the job token and hands its TEXT here. The text is
    data: it is parsed with `yaml.safe_load` and nothing in it is executed.
    The scan finds the one job that calls this repo's runner-pool
    workflow (any ref) and looks only at the jobs whose `runs-on`
    references that pool job's `runner-targets` output.

    GA D-20261223-136 Q1: a need PROVEN in any tied consumer REFUSES, no
    matter what else could not be read. NOT CHECKED — naming exactly what
    was not read (action-only consumers, untieable runs-on jobs, a
    runner-targets hand-off to a nested reusable workflow) — only when no
    need was proven and something could not be read. It never claims more
    than "this file has a job that calls the pool": the called workflow
    cannot know the caller's job names.
    """
    if text is None or not text.strip():
        return _not_checked("no workflow file text was given")
    if len(text) > MAX_WORKFLOW_TEXT_CHARS:
        return _not_checked("the workflow file text is too large to scan")
    if _MERGE_KEY_RE.search(text):
        return _not_checked(
            "the workflow file uses a YAML merge key ('<<'), whose alias expansion "
            "this scan refuses to bound"
        )
    if _max_bracket_depth(text) > MAX_YAML_NESTING_DEPTH:
        return _not_checked("the workflow file is nested too deeply to scan")
    try:
        doc = yaml.safe_load(text)
    except Exception:
        # ANY exception from the parse — a YAMLError, or the ValueError,
        # KeyError or AttributeError the safe constructors raise on a bad
        # tag or value, or a RecursionError from a deep document — is
        # NOT CHECKED, never a traceback.
        return _not_checked("the workflow file is not valid YAML")
    if not isinstance(doc, dict):
        return _not_checked("the workflow file is not a YAML mapping")
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        return _not_checked("no `jobs` mapping in the workflow file")
    if not jobs:
        return _not_checked("the `jobs` mapping is empty")
    for job_id, job in jobs.items():
        if not isinstance(job_id, str) or not isinstance(job, dict):
            return _not_checked(f"job {job_id!r} is not a mapping")
    pool_jobs = [job_id for job_id, job in jobs.items() if _pool_call_reference(job.get("uses"))]
    if not pool_jobs:
        return _not_checked("no job in this file calls runner-pool.yml")
    if len(pool_jobs) > 1:
        return _not_checked("two or more jobs in this file call runner-pool.yml")
    pool_ref = f"needs.{pool_jobs[0]}.outputs.{POOL_OUTPUT}"
    consumers: list[str] = []
    not_read: list[str] = []
    for job_id, job in jobs.items():
        if job_id == pool_jobs[0]:
            continue
        if _hands_runner_targets_to_nested(job, pool_ref):
            not_read.append(
                f"job '{_escape_log_text(job_id)}' hands the pool's runner-targets to a "
                "nested reusable workflow via 'with:'; that file's steps were not read"
            )
            continue
        which = _runs_on_class(job.get("runs-on"), pool_ref)
        if which == "consumer":
            consumers.append(job_id)
        elif which == "untieable":
            not_read.append(
                f"job '{_escape_log_text(job_id)}' runs-on is computed and cannot be tied "
                "to the pool job; its steps were not read"
            )
    return _scan_consumer_jobs(jobs, consumers, not_read)


def _scan_consumer_jobs(
    jobs: dict[str, dict[str, object]], consumers: list[str], not_read: list[str]
) -> WorkflowScan:
    """Scan EVERY tied consumer; a proven need in any of them refuses (Q1).

    `not_read` accumulates what a file read cannot see; it becomes the
    NOT CHECKED reason only when no consumer proved a need.
    """
    if not consumers:
        if not_read:
            reason = "no consumer job tied to the pool was found; not read: " + "; ".join(not_read)
            return _not_checked(reason)
        return _not_checked("no consumer job found (no job's runs-on references the pool output)")
    job_needs: list[JobNeed] = []
    not_visible: list[str] = []
    for job_id in consumers:
        steps = jobs[job_id].get("steps")
        if not isinstance(steps, list) or not steps:
            not_read.append(
                f"consumer job '{_escape_log_text(job_id)}' has no visible run steps to scan; "
                "its commands were not read"
            )
            continue
        visible: list[str] = []
        step_needs: list[JobNeed] = []
        for index, step in enumerate(steps, start=1):
            texts = step_command_texts(step)
            if texts:
                visible.extend(texts)
            else:
                not_visible.append(_not_visible_step(job_id, index, step))
                continue
            # Detect PER STEP and union: quote, comment and continuation
            # state never crosses steps (an open quote in one step must not
            # hide a need in the next).
            found: list[str] = []
            for text in texts:
                for need in detect_namespace_needs(text):
                    if need not in found:
                        found.append(need)
            if found:
                found.sort(key=_NEED_ORDER.index)
                step_needs.append(JobNeed(job=job_id, needs=tuple(found), step=f"step {index}"))
        if not visible:
            not_read.append(
                f"consumer job '{_escape_log_text(job_id)}' has only action or non-run steps; "
                "its commands were not read"
            )
            continue
        job_needs.extend(step_needs)
    if job_needs:
        return WorkflowScan(
            checked=True,
            consumers=tuple(consumers),
            job_needs=tuple(job_needs),
            not_visible=tuple(not_visible),
        )
    if not_read:
        return _not_checked("; ".join(not_read))
    return WorkflowScan(
        checked=True,
        consumers=tuple(consumers),
        job_needs=(),
        not_visible=tuple(not_visible),
    )


def workflow_refusal_message(job_needs: Iterable[JobNeed]) -> str:
    """The refusal for a workflow scan: names every need, job and step."""
    named = "; ".join(
        f"job '{_escape_log_text(job_need.job)}'"
        + (f" {job_need.step}" if job_need.step else "")
        + " needs "
        + ", ".join(f"`{name}`" for name in job_need.needs)
        for job_need in job_needs
    )
    return (
        f"REFUSED at admission: {named}, which the Akash runner pool cannot create — pool "
        "runners have no CAP_SYS_ADMIN and cannot unshare user or mount namespaces, and no "
        "SDL stanza can grant it. No lease will be created and there is no fallback to "
        "hosted runners; run those jobs off the pool or remove the matching steps."
    )


def _load_steps(raw: str) -> list[str | dict[str, object]]:
    """Parse the manifest: a JSON array of strings and/or step mappings."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise ValueError(f"steps manifest is not valid JSON: {e}") from e
    if not isinstance(doc, list):
        raise ValueError("steps manifest must be a JSON array of steps")
    for i, entry in enumerate(doc):
        if not isinstance(entry, (str, dict)):
            raise ValueError(f"steps[{i}] must be a string or a step mapping")
    return doc


def _main_workflow(path: str | None, text_file: str | None, text_env: str | None) -> int:
    """GA D-20261223-112 CLI: the caller's workflow path + text (env or file).

    The text comes from an environment variable or a file argument — never
    from a shell-interpolated string. Anything not checkable exits 0 with a
    loud NOT CHECKED line and a reason; it never says admitted, passed or
    safe.
    """
    if path is None or not path:
        print("NOT CHECKED: no workflow path was given")
        return 0
    bad = validate_workflow_path(path)
    if bad:
        print(f"NOT CHECKED: the workflow path is not usable: {bad}")
        return 0
    if text_env is not None:
        text = text_env
    elif text_file is not None:
        try:
            with open(text_file, encoding="utf-8") as fh:
                text = fh.read()
        except (OSError, UnicodeDecodeError):
            print("NOT CHECKED: the workflow file text could not be read")
            return 0
    else:
        print("NOT CHECKED: no workflow file text was given")
        return 0
    scan = admit_workflow(text)
    if not scan.checked:
        print(f"NOT CHECKED: {scan.not_checked_reason}")
        return 0
    if scan.job_needs:
        message = workflow_refusal_message(scan.job_needs)
        print(f"::error title=Pool admission refused::{message}", file=sys.stderr)
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"failure_reason={FAILURE_REASON}\n")
        return REFUSAL_EXIT
    names = ", ".join(f"'{_escape_log_text(job_id)}'" for job_id in scan.consumers)
    print(
        f"no namespace need found in the visible steps of the pool consumer job(s) {names} "
        "(a file read cannot see inside scripts, composite actions, or images)"
    )
    for item in scan.not_visible:
        print(f"not visible to this scan: {item} (action and non-run steps are never scanned)")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Refuse a pool job whose steps need namespaces, before any lease exists."
    )
    ap.add_argument(
        "--workflow-path",
        default=None,
        help="path of the caller's own workflow file (.github/workflows/<name>.yml|.yaml); "
        f"or environment {WORKFLOW_PATH_ENV}. GA D-20261223-112.",
    )
    ap.add_argument(
        "--workflow-text-file",
        default=None,
        help="file containing the workflow's text; the text may instead come from "
        f"environment {WORKFLOW_TEXT_ENV} — never from a shell-interpolated string",
    )
    source = ap.add_mutually_exclusive_group()
    source.add_argument(
        "--steps", default=None, help="JSON array of steps (strings, or objects with a `run` key)"
    )
    source.add_argument("--steps-file", default=None, help="read the JSON array from this file")
    args = ap.parse_args(argv)

    # GA D-20261223-112: workflow inputs (env var or file argument) select
    # the workflow-file mode; the legacy --steps mode is unchanged.
    path_arg = args.workflow_path
    text_file = args.workflow_text_file
    path_env = os.environ.get(WORKFLOW_PATH_ENV)
    text_env = os.environ.get(WORKFLOW_TEXT_ENV)
    if any(value is not None for value in (path_arg, text_file, path_env, text_env)):
        path = path_arg if path_arg is not None else path_env
        return _main_workflow(path, text_file, text_env)

    try:
        if args.steps_file is not None:
            with open(args.steps_file, encoding="utf-8") as fh:
                steps = _load_steps(fh.read())
        else:
            steps = _load_steps(args.steps if args.steps is not None else sys.stdin.read())
    except (OSError, ValueError) as e:
        # A manifest that cannot be read or parsed is never treated as "no
        # needs": that would let a typo'd manifest admit the expensive job.
        print(f"::error title=Bad job steps manifest::{e}", file=sys.stderr)
        return BAD_INPUT_EXIT

    if not steps:
        # GA D-20261223-110(a): no steps were given, so nothing was checked.
        # Say so loudly; never say admitted/passed/safe. Exit stays 0
        # during migration — the workflow decides what empty means.
        print("NOT CHECKED: no job steps were given, so namespace needs were not checked")
        return 0

    decision = admit_job(steps)
    if decision.admitted:
        # GA D-20261223-110(b): steps were given and none names a need. This
        # is a scan of the visible step texts, not a verdict on the job —
        # never say safe or passed.
        print(
            "no namespace need found in the visible steps "
            "(a file read cannot see inside scripts, composite actions, or images)"
        )
        return 0

    print(f"::error title=Pool admission refused::{decision.refusal_message()}", file=sys.stderr)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"failure_reason={FAILURE_REASON}\n")
    return REFUSAL_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
