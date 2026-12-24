"""Refuse pool work that needs what the runner pool cannot give (#398).

The pool's runners sit in the initial user namespace with no CAP_SYS_ADMIN:
`unshare -U`/`unshare -m` fail, and no SDL resources stanza (cpu, memory,
storage) can grant the capability. Three checks: `check_declared` (a, before
any lease, no network), `probe_runner` (b, first in the lease, each need by
a direct check with a short timeout), `scan_workflow` (c, one text rule: a
tool word counts only as the first word of a simple command). The resource
needs memory, disk and exec-tmp are the exception: the job's SDL profile
decides them, so `check_declared` admits them (memory:8G and disk:20G
carry a byte amount) and the in-lease probe verifies — free memory, free
workspace disk, and a real exec test in TMPDIR (an os.access on the
directory would pass on a noexec mount).

The text rule (c) is a hint and can miss a need: a tool inside a script,
`sh -c`, `eval`, quoting. The in-lease probe (b) is the proof, and the
wiring will run it for every job, whatever the scan said. Exits: 0 checked
and nothing found (or every required need present), 2 bad input, 3 refused,
4 not checked, which means 'probe required'.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import yaml

#: CLI exit codes (refusal, bad input, not checked = probe required — all
#: fail closed), the failure_reason the workflow writes on a refusal, and the
#: env var that declares a job's needs.
REFUSAL_EXIT = 3
BAD_INPUT_EXIT = 2
NOT_CHECKED_EXIT = 4
FAILURE_REASON = "JOB_REQUIRES_NAMESPACES"
DECLARES_NEEDS_ENV = "RUNNER_POOL_DECLARES_NEEDS"
#: The only workflow paths the CLI accepts, and the env var carrying the
#: text (never a shell-interpolated string).
WORKFLOW_PATH_PREFIX = ".github/workflows/"
WORKFLOW_TEXT_ENV = "ADMISSION_WORKFLOW_TEXT"
#: Parse caps: text size and raw bracket nesting; a merge key anywhere.
MAX_WORKFLOW_TEXT_CHARS = 1_000_000
MAX_YAML_NESTING_DEPTH = 100
#: The bounds on the scan itself, since YAML aliases make a small file mean a
#: huge one: steps visited (run or not) and characters of run text scanned.
MAX_SCAN_STEPS = 10_000
MAX_SCAN_CHARS = 2_000_000
#: A runs-on with more labels is not "hosted": it is scanned.
MAX_HOSTED_LABELS = 20
#: Total raw lines the line lookup may read in one scan; past it a finding's line is 0.
MAX_LINE_LOOKUP_LINES = 2_000_000
#: The env var carrying the lease's storage size to the probe, alongside
#: `probe --lease-storage`. Not given or unreadable = disk missing.
LEASE_STORAGE_ENV = "RUNNER_POOL_LEASE_STORAGE"
_MERGE_KEY_RE = re.compile(r"<<\s*:")
#: The files the memory probe reads; /proc/meminfo is the HOST's free
#: memory, the cgroup limit headroom (v2, else v1) is the lease's.
MEMINFO_PATH = "/proc/meminfo"
CGROUP_V2_MEMORY_MAX = "/sys/fs/cgroup/memory.max"
CGROUP_V2_MEMORY_CURRENT = "/sys/fs/cgroup/memory.current"
CGROUP_V1_MEMORY_LIMIT = "/sys/fs/cgroup/memory/memory.limit_in_bytes"
CGROUP_V1_MEMORY_USAGE = "/sys/fs/cgroup/memory/memory.usage_in_bytes"
#: Printed values escape these: C0/DEL (a raw newline could open a `::`
#: workflow-command line), the C1 block, U+2028/U+2029, lone surrogates.
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f\x80-\x9f\u2028\u2029\ud800-\udfff]")

#: (a) The fixed need names. The namespace and device needs are what the
#: pool cannot give; memory, disk and exec-tmp admit before the lease —
#: the job's SDL profile decides, and the in-lease probe verifies.
KNOWN_NEEDS: tuple[str, ...] = (
    "container-build",
    "container-run",
    "compose",
    "user-namespace",
    "mount-namespace",
    "kvm",
    "fuse",
    "docker-socket",
    "memory",
    "disk",
    "exec-tmp",
)
POOL_CAN_GIVE: frozenset[str] = frozenset({"memory", "disk", "exec-tmp"})
#: The needs that carry a byte amount: a non-zero integer plus G or M
#: ('memory:8G', 'disk:20G').
AMOUNTED_NEEDS: frozenset[str] = frozenset({"memory", "disk"})
_AMOUNT_RE = re.compile(r"([1-9][0-9]*)([GM])\Z")
_AMOUNT_MULTIPLIERS = {"G": 1024**3, "M": 1024**2}
#: (c) The tool words and the needs each stands for; the rule reads no
#: subcommand, so a first-word tool is declared with every need of its set.
TOOL_NEEDS: Mapping[str, tuple[str, ...]] = {
    "docker": ("container-build", "container-run", "compose"),
    "podman": ("container-build", "container-run", "compose"),
    "buildah": ("container-build",),
    "docker-compose": ("compose",),
    "podman-compose": ("compose",),
    "unshare": ("user-namespace", "mount-namespace"),
}
#: (b) The direct checks' targets and their short timeout.
KVM_DEVICE = "/dev/kvm"
FUSE_DEVICE = "/dev/fuse"
DOCKER_SOCKET = "/var/run/docker.sock"
PROBE_TIMEOUT_S = 5.0
#: The name prefix of the tiny script the exec-tmp check writes into TMPDIR,
#: runs with a short timeout, and deletes again; each probe adds its own suffix.
EXEC_TMP_SCRIPT = "rna-probe-exec-tmp"


@dataclass(frozen=True)
class Decision:
    """The outcome of checking one declared need list."""

    admitted: bool
    reason: str = ""


def parse_amount(raw: str) -> int | None:
    """The byte count a need amount names: a non-zero integer plus G or M
    ('8G', '256M'). None for anything else — '0G' included, which asks for
    nothing and gets nothing, and amounts over twelve digits, which no
    lease size can be (an int() past the digit limit would crash)."""
    match = _AMOUNT_RE.fullmatch(raw.strip())
    if match is None or len(match.group(1)) > 12:
        return None
    try:
        return int(match.group(1)) * _AMOUNT_MULTIPLIERS[match.group(2)]
    except (ValueError, OverflowError):
        return None


def _split_declared(part: str) -> tuple[str, str | None]:
    """'memory:8G' -> ('memory', '8G'); a bare name -> (name, None)."""
    if ":" in part:
        name, amount = part.split(":", 1)
        return name.strip(), amount.strip()
    return part.strip(), None


def _declared_problem(part: str) -> str | None:
    """None when one declared need string is well formed, else the problem
    (an unknown name or a malformed amount — a typo must not read as a
    declaration)."""
    name, amount = _split_declared(part)
    if name not in KNOWN_NEEDS:
        return f"unknown need '{_escape_log_text(part)}'; known: {', '.join(KNOWN_NEEDS)}"
    if name in AMOUNTED_NEEDS:
        if amount is None or parse_amount(amount) is None:
            return (
                f"malformed need '{_escape_log_text(part)}': {name} takes a non-zero "
                "integer amount in G or M (for example 'memory:8G' or 'disk:20G')"
            )
    elif amount is not None:
        return f"malformed need '{_escape_log_text(part)}': {name} takes no amount"
    return None


def check_declared(names: Iterable[str]) -> Decision:
    """(a) BEFORE any lease: pure, no network. Empty admits; an unknown name
    or a malformed amount refuses; a need the pool cannot give refuses with
    the remedy. memory (with a byte amount), disk and exec-tmp admit here:
    the job's SDL profile decides, and the in-lease probe verifies."""
    for part in names:
        problem = _declared_problem(part)
        if problem is not None:
            return Decision(False, problem)
        name, _ = _split_declared(part)
        if name not in POOL_CAN_GIVE:
            return Decision(
                False,
                f"the runner pool can't give '{name}' (no CAP_SYS_ADMIN, no device access); "
                "run this job on ubuntu-latest",
            )
    return Decision(True)


@dataclass(frozen=True)
class ProbeResult:
    """What one runner really has; needs without a direct check are absent."""

    needs: Mapping[str, bool]
    free_memory_bytes: int
    workspace_free_bytes: int
    tmpdir_executable: bool

    def has(self, name: str) -> bool:
        return self.needs.get(name, False)


def _unshare_ok(flag: str) -> bool:
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv, flag from a fixed set
            ["unshare", flag, "true"],  # noqa: S607 - resolved on the runner's PATH
            timeout=PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def _meminfo_available_bytes() -> int:
    """MemAvailable in bytes from /proc/meminfo; 0 when the line is missing
    or malformed — the host's number, which the cgroup headroom bounds."""
    try:
        with open(MEMINFO_PATH, encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) < 2:
                        return 0
                    return int(parts[1]) * 1024
    except (OSError, ValueError, UnicodeDecodeError):
        return 0
    return 0


def _cgroup_file_value(path: str) -> int | str | None:
    """The int or the word 'max' in one cgroup file; None when the file is
    absent or cannot be parsed."""
    try:
        with open(path, encoding="ascii") as fh:
            raw = fh.read().strip()
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if raw == "max":
        return "max"
    try:
        return int(raw)
    except ValueError:
        return None


def _cgroup_memory_headroom() -> int | None:
    """The headroom under the cgroup memory limit: None when the limit file
    says 'max' (no limit bounds the host number), 0 when no limit file is
    visible or one cannot be parsed — fail closed."""
    try:
        if os.path.exists(CGROUP_V2_MEMORY_MAX):
            limit = _cgroup_file_value(CGROUP_V2_MEMORY_MAX)
            current = _cgroup_file_value(CGROUP_V2_MEMORY_CURRENT)
            if limit == "max":
                return None
            if not isinstance(limit, int) or not isinstance(current, int):
                return 0
            return max(0, limit - current)
        if os.path.exists(CGROUP_V1_MEMORY_LIMIT):
            limit = _cgroup_file_value(CGROUP_V1_MEMORY_LIMIT)
            current = _cgroup_file_value(CGROUP_V1_MEMORY_USAGE)
            if not isinstance(limit, int) or not isinstance(current, int):
                return 0
            return max(0, limit - current)
    except (OSError, ValueError):
        return 0
    return 0


def _free_memory_bytes() -> int:
    """The memory the runner really has: the smaller of /proc/meminfo
    MemAvailable (the host's) and the cgroup limit headroom (the lease's:
    v2 memory.max - memory.current, else v1). Every reading that could not
    be made, no visible limit file included, reads as 0, never as the
    host's number."""
    available = _meminfo_available_bytes()
    headroom = _cgroup_memory_headroom()
    if headroom is None:
        return available
    return min(available, headroom)


def _device_openable(path: str) -> bool:
    """A direct check: the device counts only if it can be opened for read
    and write. os.access reads the permission bits, which a device cgroup
    (or a mode-000 node) can deny on a real open; any error is absent."""
    try:
        fd = os.open(path, os.O_RDWR)
    except (OSError, ValueError):
        return False
    with contextlib.suppress(OSError):
        os.close(fd)
    return True


def _docker_socket_connectible() -> bool:
    """A direct check: the socket counts only if an AF_UNIX connect to it
    succeeds within the short timeout. A leftover file with no daemon is
    absent; any error is absent."""
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except (OSError, ValueError):
        return False
    try:
        sock.settimeout(PROBE_TIMEOUT_S)
        sock.connect(DOCKER_SOCKET)
    except (OSError, ValueError):
        return False
    finally:
        with contextlib.suppress(OSError):
            sock.close()
    return True


def _workspace_free_bytes() -> int:
    """Free bytes on the job's workspace (GITHUB_WORKSPACE, else cwd).
    0 when the probe could not measure — fail closed."""
    path = os.environ.get("GITHUB_WORKSPACE")
    if not path:
        try:
            path = os.getcwd()
        except (OSError, ValueError):
            return 0
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def _tmpdir_executable(tmpdir: str) -> bool:
    """A REAL exec test, not an os.access on the directory (that passes on
    a noexec mount): a tiny executable shell script is written into TMPDIR,
    run with a short timeout, and deleted. Any error — a noexec mount, a
    missing interpreter, a non-zero exit, a timeout — reads as absent."""
    script = None
    try:
        # mkstemp: a new name per probe, so a leftover script blocks no later
        # one, created exclusively, so a file or symlink that is already there
        # (a shared TMPDIR) is never written through.
        fd, script = tempfile.mkstemp(prefix=f"{EXEC_TMP_SCRIPT}-", dir=tmpdir)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            # Owner-only and executable: the probe must run it. Stricter than 0o644.
            # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
            os.fchmod(fh.fileno(), 0o700)
            fh.write("#!/bin/sh\nexit 0\n")
        proc = subprocess.run(  # noqa: S603 - a fixed script, no shell
            [script],  # noqa: S607 - the runner's own TMPDIR
            timeout=PROBE_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        if script is not None:
            with contextlib.suppress(OSError):
                os.unlink(script)
    return proc.returncode == 0


def probe_runner() -> ProbeResult:
    """(b) FIRST in the lease; each need by a direct check with a short
    timeout (`unshare -m true`, `unshare -U true`, /dev/kvm, /dev/fuse, the
    docker socket, and a real exec test in TMPDIR), plus free memory and
    free workspace disk. Every check that could not test reads as absent,
    never as present, and never as a crash. Never changes privileges, never
    installs anything. container-build, container-run and compose need a
    working container daemon, not just a socket: no direct check, reported
    absent."""
    tmpdir = os.environ.get("TMPDIR")
    if not tmpdir:
        try:
            tmpdir = tempfile.gettempdir()
        except (OSError, ValueError):
            tmpdir = ""
    exec_tmp = bool(tmpdir) and _tmpdir_executable(tmpdir)
    return ProbeResult(
        needs={
            "mount-namespace": _unshare_ok("-m"),
            "user-namespace": _unshare_ok("-U"),
            "kvm": _device_openable(KVM_DEVICE),
            "fuse": _device_openable(FUSE_DEVICE),
            "docker-socket": _docker_socket_connectible(),
            "exec-tmp": exec_tmp,
        },
        free_memory_bytes=_free_memory_bytes(),
        workspace_free_bytes=_workspace_free_bytes(),
        tmpdir_executable=exec_tmp,
    )


#: (c) The simple-command separators: newlines, `;`, `&&`, `||`, `|`, `|&`,
#: and a single '&' — but never the '&' inside 2>&1, >& or &> (a '>' on
#: either side makes it a redirect, not a separator).
_SIMPLE_COMMAND_SPLIT = re.compile(r"&&|\|\||\|&|\||(?<!>)&(?![>])|[;\n]")
_ASSIGN_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_LAUNCHERS = frozenset({"sudo", "env", "exec", "command", "time", "nohup"})
#: Words that can sit before the first word of a simple command without
#: being that word: shell metachars and the shell's control words.
_SKIP_WORDS = frozenset({"(", "{", "!", "then", "do", "else", "elif", "if", "while", "until"})


def _skip_assignment(words: list[str], i: int) -> int:
    """Past one leading VAR=value word. A quoted value may hold spaces
    ('FOO="a b"'), so the words up to and including the closing quote are
    part of the value, not command words."""
    word = words[i]
    value = word.split("=", 1)[1]
    i += 1
    quote = None
    if value.startswith('"'):
        quote = '"'
        if len(value) > 1 and value.endswith('"') and not value.endswith('\\"'):
            return i
    elif value.startswith("'"):
        quote = "'"
        if len(value) > 1 and value.endswith("'"):
            return i
    if quote is None:
        return i
    while i < len(words) and quote not in words[i]:
        i += 1
    return i + 1


def _first_command_word(words: list[str]) -> str | None:
    """The first word of the simple command, or None. Skips '(' '{' '!' and
    the control words, leading VAR=value words (a quoted value may hold
    spaces), the launchers and their option words, and, for env,
    VAR=value words."""
    i = 0
    after_launcher = False
    while i < len(words):
        word = words[i]
        if word in _SKIP_WORDS:
            after_launcher = False
            i += 1
            continue
        if word in _LAUNCHERS:
            after_launcher = True
            i += 1
            continue
        # A VAR=value word is never the tool: the leading ones, and the
        # ones a launcher (env) may carry; a quoted value may hold spaces.
        if _ASSIGN_WORD.match(word):
            i = _skip_assignment(words, i)
            continue
        if word.startswith("-") and after_launcher:
            i += 1
            continue
        break
    if i >= len(words):
        return None
    return words[i]


def tool_uses(text: str) -> tuple[str, ...]:
    """(c) The tool words that count in one run step's text. A tool word
    counts only as the FIRST word of a simple command, after leading
    `VAR=value` words, '(' '{' '!', the control words, and sudo/env/
    exec/command/time/nohup (with their option words; for env, VAR=value
    words too). The first word counts by its basename with a leading
    backslash removed. No tokenizer, no subcommand list, no quote
    stripping: a tool word anywhere else (a path, a file name, an argument,
    a quoted string) never counts."""
    found: list[str] = []
    for part in _SIMPLE_COMMAND_SPLIT.split(text):
        word = _first_command_word(part.split())
        if word is None:
            continue
        base = word[1:] if word.startswith("\\") else word
        if "/" in base:
            base = base.rsplit("/", 1)[-1]
        if base in TOOL_NEEDS and base not in found:
            found.append(base)
    return tuple(found)


@dataclass(frozen=True)
class ToolUse:
    """One undeclared tool word: where it is and what it needs."""

    job: str
    step: int
    line: int
    tool: str
    needs: tuple[str, ...]


@dataclass(frozen=True)
class WorkflowScan:
    """The outcome over one workflow file's text; `checked` false means no
    finding and something NOT checked (never admitted, passed or safe)."""

    checked: bool
    not_checked_reason: str = ""
    findings: tuple[ToolUse, ...] = ()

    @property
    def refused(self) -> bool:
        return self.checked and bool(self.findings)


def _not_checked(reason: str) -> WorkflowScan:
    return WorkflowScan(checked=False, not_checked_reason=reason)


def _scan_result(findings: list[ToolUse], unread: str) -> WorkflowScan:
    """A finding refuses whatever could not be read beside it; without one,
    anything unread makes the file NOT CHECKED."""
    if findings or not unread:
        return WorkflowScan(checked=True, findings=tuple(findings))
    return _not_checked(unread)


def _escape_log_text(value: str) -> str:
    """Escape control chars so a printed value cannot open a `::` command line."""
    return _CONTROL_CHAR_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", value)


class _MergeKeyError(ValueError):
    """A YAML merge key anywhere: the loader refuses it before any alias
    expansion, which a text regex could not see ('!!merge', '? <<')."""


class _NoMergeLoader(yaml.SafeLoader):
    """A SafeLoader that refuses merge key nodes (the tag '<<', '!!merge'
    and '? <<' all become) — SafeLoader otherwise expands them."""

    def flatten_mapping(self, node):
        for key_node, _value in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise _MergeKeyError("merge key")
        super().flatten_mapping(node)


def _max_bracket_depth(text: str) -> int:
    depth = peak = 0
    for ch in text:
        if ch in "[{":
            depth += 1
            if depth > peak:
                peak = depth
        elif ch in "]}":
            # Never below 0: unmatched closers must not cancel a later peak.
            depth = max(0, depth - 1)
    return peak


def _step_texts(step: object) -> tuple[str, ...]:
    """The command texts of one step: a string, or a mapping's `run` value."""
    if isinstance(step, str):
        return (step,)
    if isinstance(step, dict):
        run = step.get("run")
        if isinstance(run, str):
            return (run,)
        if isinstance(run, list):
            return tuple(item for item in run if isinstance(item, str))
    return ()


def _step_items(step: object) -> int:
    """What one step adds to the step cap: the entries of a `run` or
    `command` list and of `with`, and at least 1."""
    if not isinstance(step, dict):
        return 1
    values = (step.get("run"), step.get("command"), step.get("with"))
    return max(1, sum(len(value) for value in values if isinstance(value, (list, dict))))


def _step_unreadable(step: object) -> bool:
    """True when a step holds something this scan cannot read as text: a step
    that is neither a string nor a mapping, a `run` or `command` that is not
    a string or a list of strings, or a `with` that is not a mapping of plain
    scalars (GitHub passes a number or a boolean input as a string)."""
    if isinstance(step, str):
        return False
    if not isinstance(step, dict):
        return True
    for key in ("run", "command"):
        if key in step:
            value = step[key]
            items = value if isinstance(value, list) else [value]
            if not all(isinstance(item, str) for item in items):
                return True
    if "with" not in step:
        return False
    inputs = step["with"]
    return not isinstance(inputs, dict) or not all(
        value is None or isinstance(value, (str, int, float)) for value in inputs.values()
    )


def _line_of(raw_lines: list[str], text: str, after: int, budget: list[int]) -> int:
    """The 1-based line where this run text starts (0 when not found, or when
    the scan's total lookup budget, budget[0] lines, is spent)."""
    head = next((part.strip() for part in text.splitlines() if part.strip()), "")
    if not head:
        return 0
    for i in range(after, len(raw_lines)):
        if budget[0] <= 0:
            return 0
        budget[0] -= 1
        if head in raw_lines[i]:
            return i + 1
    return 0


def _job_label(job_id: object) -> str:
    """The job id as printed text: strings as they are, anything else as
    str() truncated to 80 chars — never repr (a huge int's repr can raise
    past the digit limit)."""
    if isinstance(job_id, str):
        return job_id[:80]
    try:
        text = str(job_id)
    except ValueError:
        text = f"<{type(job_id).__name__}>"
    return text[:80]


#: GitHub's exact hosted label names: a job only on these never runs on the
#: pool. Any other label is scanned, since the pool registers whatever label
#: its caller gives ('ubuntu-foo' included); so is a hosted name not listed yet.
GITHUB_HOSTED_LABELS: frozenset[str] = frozenset(
    {
        "ubuntu-latest",
        "ubuntu-24.04",
        "ubuntu-22.04",
        "ubuntu-24.04-arm",
        "ubuntu-22.04-arm",
        "windows-latest",
        "windows-2025",
        "windows-2022",
        "macos-latest",
        "macos-latest-large",
        "macos-latest-xlarge",
        "macos-15",
        "macos-15-large",
        "macos-15-xlarge",
        "macos-14",
        "macos-13",
    }
)


def _runs_on_hosted(runs_on: object) -> bool:
    """True only for a literal label, or list of labels, that are all in
    GITHUB_HOSTED_LABELS. An expression, self-hosted, a custom label, a
    missing runs-on or any other shape is scanned (it may be the pool)."""
    labels = [runs_on] if isinstance(runs_on, str) else runs_on
    if not isinstance(labels, list) or not labels or len(labels) > MAX_HOSTED_LABELS:
        return False
    return all(isinstance(label, str) and label in GITHUB_HOSTED_LABELS for label in labels)


def scan_workflow(text: str | None, declared: frozenset[str] = frozenset()) -> WorkflowScan:
    """(c) ONE text rule over one caller workflow file's text: every run step
    of every job is judged by `tool_uses`; a tool word whose needs are not
    all in `declared` (the job's RUNNER_POOL_DECLARES_NEEDS) is a finding.
    The text is data: parsed under the caps by a SafeLoader subclass that
    refuses merge keys; nothing is executed. Job ids that are not strings
    (a YAML boolean, a giant int) are kept and printed as str() cut to 80
    chars. A job with `uses` and no `steps` calls a reusable workflow and is
    skipped. A job that cannot be read (not a mapping, no steps list), a step
    with a value that is not text, or a scan past its caps is NOT CHECKED,
    unless a finding refuses the file."""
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
        doc = yaml.load(text, Loader=_NoMergeLoader)  # noqa: S506 - a SafeLoader subclass
    except _MergeKeyError:
        return _not_checked(
            "the workflow file uses a YAML merge key, whose alias expansion "
            "this scan refuses to bound"
        )
    except Exception:
        return _not_checked("the workflow file is not valid YAML")
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        return _not_checked("no `jobs` mapping in the workflow file")
    raw = text.splitlines()
    findings: list[ToolUse] = []
    unread = ""
    cursor = steps_seen = chars_seen = jobs_seen = 0
    budget = [MAX_LINE_LOOKUP_LINES]
    for job_id, job in doc["jobs"].items():
        # Every job counts, skipped or not, so aliased jobs cannot run unbounded.
        jobs_seen += 1
        if jobs_seen > MAX_SCAN_STEPS:
            return _scan_result(findings, "the workflow file is too large to scan")
        label = _job_label(job_id)
        if not isinstance(job, dict):
            unread = unread or f"job '{_escape_log_text(label)}' is not a mapping"
            continue
        if ("uses" in job and "steps" not in job) or _runs_on_hosted(job.get("runs-on")):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            unread = unread or f"job '{_escape_log_text(label)}' has no steps list"
            continue
        for index, step in enumerate(steps, start=1):
            # Every step counts, run or not; a list or `with` counts per item.
            steps_seen += _step_items(step)
            if steps_seen > MAX_SCAN_STEPS:
                return _scan_result(findings, "the workflow file is too large to scan")
            if not unread and _step_unreadable(step):
                unread = f"job '{_escape_log_text(label)}' step {index} cannot be read as text"
            for text_ in _step_texts(step):
                chars_seen += len(text_)
                if chars_seen > MAX_SCAN_CHARS:
                    return _scan_result(findings, "the workflow file is too large to scan")
                missing = [
                    tool for tool in tool_uses(text_) if not set(TOOL_NEEDS[tool]) <= declared
                ]
                if not missing:
                    continue
                line = _line_of(raw, text_, cursor, budget)
                cursor = max(cursor, line)
                findings.extend(
                    ToolUse(label, index, line, tool, TOOL_NEEDS[tool]) for tool in missing
                )
    return _scan_result(findings, unread)


def refusal_message(file: str, findings: Iterable[ToolUse]) -> str:
    """The refusal: names file, job, step, line, tool and its needs."""
    named = "; ".join(
        f"{_escape_log_text(file)} job '{_escape_log_text(use.job)}' step {use.step} "
        f"line {use.line}: '{use.tool}' needs " + ", ".join(f"`{need}`" for need in use.needs)
        for use in findings
    )
    return (
        f"REFUSED at admission: {named} — declare it (RUNNER_POOL_DECLARES_NEEDS) or run it "
        "on ubuntu-latest: the runner pool has no CAP_SYS_ADMIN and no device access, and no "
        "SDL stanza grants either"
    )


def validate_workflow_path(path: str | None) -> str | None:
    """An exact allowlist: `.github/workflows/<name>.yml|.yaml`, one segment,
    name `[A-Za-z0-9_.-]+`, not starting with a hyphen, no `..`, nothing
    percent-encoded, quoted or non-ASCII. None when acceptable, otherwise the
    shape — never the path itself."""
    if not path:
        return "no path given"
    if "\\" in path:
        return "the path contains a backslash"
    if any(ord(c) < 0x20 or ord(c) > 0x7E for c in path):
        return "the path contains a control or non-ASCII character"
    if not path.startswith(WORKFLOW_PATH_PREFIX):
        return "the path is not under .github/workflows/"
    name = path[len(WORKFLOW_PATH_PREFIX) :]
    if ".." in name:
        return "the path contains '..'"
    if "/" in name:
        return "the path is not a single file under .github/workflows/"
    if name.endswith(".yml"):
        stem = name[:-4]
    elif name.endswith(".yaml"):
        stem = name[:-5]
    else:
        return "the path does not end in .yml or .yaml"
    if not stem:
        return "the workflow file name is empty"
    if stem[0] == "-":
        return "the workflow file name starts with a hyphen"
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", stem):
        return "the workflow file name contains a character outside [A-Za-z0-9_.-]"
    return None


def _declared_from_env() -> frozenset[str]:
    raw = os.environ.get(DECLARES_NEEDS_ENV) or ""
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _print_not_checked(reason: str) -> int:
    print(f"NOT CHECKED: {reason}")
    return NOT_CHECKED_EXIT


def _main_scan(path: str | None, text_file: str | None, text_env: str | None) -> int:
    # (a) first: a declared need the pool cannot give is not the way past
    # the rule — an unknown or impossible need refuses before anything else.
    declared = _declared_from_env()
    # In the order written, so the refusal names the first impossible need.
    raw_declared = os.environ.get(DECLARES_NEEDS_ENV) or ""
    decision = check_declared(
        dict.fromkeys(part.strip() for part in raw_declared.split(",") if part.strip())
    )
    if not decision.admitted:
        print(f"REFUSED at admission: {decision.reason}", file=sys.stderr)
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"failure_reason={FAILURE_REASON}\n")
        return REFUSAL_EXIT
    if not path:
        return _print_not_checked("no workflow path was given")
    bad = validate_workflow_path(path)
    if bad:
        return _print_not_checked(f"the workflow path is not usable: {bad}")
    if text_env is not None:
        text = text_env
    elif text_file is not None:
        try:
            # Bounded read: at most the cap plus one, never the whole file.
            with open(text_file, encoding="utf-8") as fh:
                text = fh.read(MAX_WORKFLOW_TEXT_CHARS + 1)
        except (OSError, UnicodeDecodeError):
            return _print_not_checked("the workflow file text could not be read")
    else:
        return _print_not_checked("no workflow file text was given")
    scan = scan_workflow(text, declared)
    if not scan.checked:
        return _print_not_checked(scan.not_checked_reason)
    if scan.findings:
        print(
            f"::error title=Pool admission refused::{refusal_message(path, scan.findings)}",
            file=sys.stderr,
        )
        out = os.environ.get("GITHUB_OUTPUT")
        if out:
            with open(out, "a", encoding="utf-8") as fh:
                fh.write(f"failure_reason={FAILURE_REASON}\n")
        return REFUSAL_EXIT
    print(
        "no undeclared tool use found in the run steps (a hint that can miss a need, for "
        f"example inside a script: declare it in {DECLARES_NEEDS_ENV}; the in-lease probe is "
        "the proof)"
    )
    return 0


def _main_probe(require: str | None, lease_storage: str | None = None) -> int:
    # The lease's storage size bounds the disk answer: the filesystem behind
    # the workspace may be the node's, not the lease's. Not given or
    # unreadable = disk missing.
    lease_raw = lease_storage or os.environ.get(LEASE_STORAGE_ENV) or ""
    lease_bytes = parse_amount(lease_raw) if lease_raw else None
    required: list[tuple[str, str | None, str]] = []
    if require is not None:
        for part in dict.fromkeys(p.strip() for p in require.split(",") if p.strip()):
            problem = _declared_problem(part)
            if problem is not None:
                print(problem, file=sys.stderr)
                return BAD_INPUT_EXIT
            name, amount = _split_declared(part)
            required.append((name, amount, part))
    result = probe_runner()
    print(f"free memory: {result.free_memory_bytes} bytes")
    print(f"free disk on workspace: {result.workspace_free_bytes} bytes")
    if lease_bytes is None:
        print("lease storage: not given")
    else:
        print(f"lease storage: {lease_bytes} bytes")
    print(f"tmpdir executable: {'yes' if result.tmpdir_executable else 'no'}")
    missing: list[str] = []
    for name, amount, part in required:
        if name in ("memory", "disk"):
            # An amount that can't be read never reads as "asks for 0":
            # could not test -> missing. The disk answer is the smaller of
            # the workspace free space and the lease's storage size.
            wanted = parse_amount(amount) if amount is not None else None
            if name == "memory":
                have = result.free_memory_bytes
            elif lease_bytes is None:
                have = 0
            else:
                have = min(result.workspace_free_bytes, lease_bytes)
            present = wanted is not None and have >= wanted
        else:
            present = result.has(name)
        if present:
            print(f"have {part}")
        else:
            print(f"missing: {part} (the runner is not shown to have it)", file=sys.stderr)
            missing.append(part)
    if missing:
        return REFUSAL_EXIT
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Refuse pool work that needs what the runner pool cannot give. Without a "
        "command, scan one workflow file's text: a hint that can miss a need (a tool inside a "
        "script, sh -c, eval, quoting). 'probe', run in the lease for every job, is the proof.",
        epilog="Exit codes: 0 nothing found, or every required need present; 2 bad input; "
        "3 refused; 4 not checked = probe required.",
    )
    ap.add_argument("command", nargs="?", choices=["probe"], default=None)
    ap.add_argument("--workflow-path", default=None)
    ap.add_argument("--workflow-text-file", default=None)
    ap.add_argument("--require", default=None)
    ap.add_argument("--lease-storage", default=None)
    args = ap.parse_args(argv)
    if args.command == "probe":
        return _main_probe(args.require, args.lease_storage)
    return _main_scan(
        args.workflow_path, args.workflow_text_file, os.environ.get(WORKFLOW_TEXT_ENV)
    )


if __name__ == "__main__":
    raise SystemExit(main())
