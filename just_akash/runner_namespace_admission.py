"""Refuse pool work that needs what the runner pool cannot give (#398).

The pool's runners sit in the initial user namespace with no CAP_SYS_ADMIN:
`unshare -U`/`unshare -m` fail, and no SDL resources stanza (cpu, memory,
storage) can grant the capability. Three checks: `check_declared` (a, before
any lease, no network), `probe_runner` (b, first in the lease, each need by
a direct check with a short timeout), `scan_workflow` (c, an early refusal
over the workflow file's text). The resource needs memory, disk and exec-tmp
are the exception: the job's SDL profile decides them, so `check_declared`
admits them (memory:8G and disk:20G carry a byte amount) and the in-lease
probe verifies — free memory, free workspace disk, and a real exec test in
TMPDIR (an os.access on the directory would pass on a noexec mount).

The scan (c) only refuses early: a tool that stands as a literal word in plain
command position, whatever its arguments. It never says a job is clean.
Without a finding it exits 0 and prints one line: nothing was proven, the
probe (b) decides, and the line of the file where reading a run text stopped, if
it did. A workflow past a cap is not read, and ends the same way.
Known limit: a backslash in the tool word (`\\docker`, `d\\ocker`) is not decoded.
Such a command, like every other spelling that is not literal, goes to the probe.
The wiring will run the probe for every job, with the needs it must check.

Exit codes:
  0  scan: nothing proven; probe: every required need is present
  2  bad input, with a short reason: an unknown or malformed need for the probe;
     for the scan an unusable workflow path, no readable text, invalid YAML, or
     no jobs mapping
  3  refused: a finding, a declared need the pool cannot give, or a missing need
  5  probe: nothing checked, since no need was given with --require
"""

from __future__ import annotations

import argparse
import contextlib
import itertools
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

#: CLI exit codes (see the module docstring), the failure_reason the workflow
#: writes on a refusal, and the env var that declares a job's needs.
REFUSAL_EXIT = 3
BAD_INPUT_EXIT = 2
NOTHING_CHECKED_EXIT = 5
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
#: The lines named in the output as those where reading stopped; the rest is a count.
MAX_NAMED_STOPS = 10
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
#: (c) The tools and the needs each stands for; the rule reads no subcommand,
#: so a tool is declared with every need of its set.
TOOL_NEEDS: Mapping[str, tuple[str, ...]] = {
    "docker": ("container-build", "container-run", "compose"),
    "podman": ("container-build", "container-run", "compose"),
    "buildah": ("container-build",),
    "docker-compose": ("compose",),
    "podman-compose": ("compose",),
    "unshare": ("user-namespace", "mount-namespace"),
}
#: (c) What every scan that does not refuse prints.
NOTHING_PROVEN = (
    "nothing proven: this scan only refuses early and the in-lease probe decides (not read: "
    "uses:, container:, services:, scripts, commands that are not simple and literal)"
)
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
        # Owner-only and executable: the probe must run it. Stricter than 0o644.
        # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "w", encoding="ascii") as fh:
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


#: (c) One piece of a literal word: a plain character, or quoted text without an
#: expansion. In these patterns a line continuation, a backslash and a newline, counts
#: as nothing, as in the shell; in single quotes and in comments it is none. The choices
#: differ in their first character, so matching takes linear time.
_PIECE = r"""(?:[A-Za-z0-9_@%+=:,./-]|'[^'\n]*'|"(?:[^"$`\\\n]|\\\n)*")"""
#: The first word of a line when it is literal. A blank, the end of the line or an
#: operator ends it, but `<(` and `>(` are part of a word. A word before a parenthesis
#: is the name of a function.
_COMMAND_WORD = re.compile(
    rf"(?:[\t ]|\\\n)*({_PIECE}(?:{_PIECE}|\\\n)*)"
    r"(?=[\t \n;&|]|[<>](?!\()|\Z)(?!(?:[\t ]|\\\n)*\()"
)
_QUOTED = re.compile(r"""(?:'[^']*'|"[^"]*")""")
#: A line up to its end or to the first thing in it that is not literal: an operator, a
#: redirection (a here-document too), an expansion, a pattern, an escape or an open
#: quote. A comment, alone or after a blank, is part of the line.
_LITERAL_LINE = re.compile(
    rf"(?:\\\n)*(?:\#[^\n]*)?(?:[\t ](?:\\\n)*(?:\#[^\n]*)?|\\\n|{_PIECE})*"
)
#: After these the next line may be no command of its own, or may never run.
_STOP_WORDS = frozenset(
    {"if", "while", "until", "for", "case", "select", "function", "exit", "exec"}
)
#: The shells whose text is read; a step without a shell runs under one of them.
_READ_SHELLS = ("bash", "sh")


def tool_uses(text: str, stops: list[int] | None = None) -> tuple[str, ...]:
    """(c) The tools in plain command position in one step's text: the literal first
    word of a line, by name or absolute path, quotes removed, whatever its arguments.
    Lines are read from the top, with CRLF as LF and continued lines as one. Reading
    stops after the first line that is not literal to its end, since what follows may
    be inside a quote, a here-document, a group or a function. The 1-based line of the
    text where it stopped, if it did, is added to `stops`. A tool missed here, such as
    one behind an operator, an assignment or a launcher, or one written with a
    backslash, is left to the probe."""
    text = text.replace("\r\n", "\n")
    tools: list[str] = []
    start = 0
    while start < len(text):
        word = _COMMAND_WORD.match(text, start)
        name = ""
        if word:
            joined = word.group(1).replace("\\\n", "")
            name = _QUOTED.sub(lambda quoted: quoted.group()[1:-1], joined)
        tool = name.rsplit("/", 1)[-1] if name.startswith("/") else name
        if tool in TOOL_NEEDS:
            tools.append(tool)
        literal = _LITERAL_LINE.match(text, start)
        end = literal.end() if literal else start
        # GitHub replaces an expression before the shell runs, in a comment too.
        expression = text.find("${{", start, end)
        if word and name in _STOP_WORDS:
            stop = word.start(1)
        elif expression >= 0:
            stop = expression
        elif end < len(text) and text[end] != "\n":
            stop = end
        else:
            start = end + 1
            continue
        if stops is not None:
            stops.append(text.count("\n", 0, stop) + 1)
        break
    return tuple(dict.fromkeys(tools))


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
    """The findings in one workflow file's text. None proves nothing. `bad_input`
    says why the text is not a workflow file, if it is not. `stopped` holds the
    lines of the file where reading a run text stopped, each once."""

    findings: tuple[ToolUse, ...] = ()
    bad_input: str = ""
    stopped: tuple[int, ...] = ()

    @property
    def refused(self) -> bool:
        return bool(self.findings)


def _escape_log_text(value: str) -> str:
    """Escape control chars so a printed value cannot open a `::` command line."""
    return _CONTROL_CHAR_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", value)


class _YamlText(str):
    """A text from the file that knows the line of the file where it starts."""

    first_line = 0
    #: A `|` block, the only style that keeps the lines of the file as they are.
    keeps_lines = False

    def file_line(self, line: int) -> int:
        """The line of the file for a 1-based line of this text; in a style where YAML
        joins or escapes lines, the line where the text starts."""
        return self.first_line + line - 1 if self.keeps_lines else self.first_line


class _NoMergeLoader(yaml.SafeLoader):
    """A SafeLoader that refuses merge key nodes (the tag '<<', '!!merge'
    and '? <<' all become), which a text regex cannot always see — SafeLoader
    otherwise expands them. Its texts know their line."""

    def construct_scalar(self, node):
        value = super().construct_scalar(node)
        if not isinstance(node, yaml.ScalarNode):
            return value
        text = _YamlText(value)
        # A block starts on the line after its `|` or `>`; a mark counts from 0.
        text.first_line = node.start_mark.line + (2 if node.style in ("|", ">") else 1)
        text.keeps_lines = node.style == "|"
        return text

    def flatten_mapping(self, node):
        for key_node, _value in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                raise ValueError("merge key")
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


def _step_texts(step: object) -> tuple[_YamlText, ...]:
    """The command texts of one step: a string, or a mapping's `run` value."""
    if isinstance(step, _YamlText):
        return (step,)
    if isinstance(step, dict):
        run = step.get("run")
        if isinstance(run, _YamlText):
            return (run,)
        if isinstance(run, list):
            return tuple(item for item in run if isinstance(item, _YamlText))
    return ()


def _step_items(step: object) -> int:
    """What one step adds to the step cap: the entries of a `run` or
    `command` list and of `with`, and at least 1."""
    if not isinstance(step, dict):
        return 1
    values = (step.get("run"), step.get("command"), step.get("with"))
    return max(1, sum(len(value) for value in values if isinstance(value, (list, dict))))


def _default_shell(node: object) -> object:
    """The `defaults.run.shell` of a workflow or a job; None without one."""
    for key in ("defaults", "run", "shell"):
        node = node.get(key) if isinstance(node, dict) else None
    return node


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
    """(c) An early refusal over one caller workflow file's text: a tool that
    `tool_uses` finds in a run step, with needs not all in `declared` (the job's
    RUNNER_POOL_DECLARES_NEEDS), is a finding. The text is data: parsed under
    the caps by a SafeLoader subclass that refuses merge keys; nothing is
    executed. Job ids that are not strings (a YAML boolean, a giant int) are
    kept and printed as str() cut to 80 chars. Not read: a job on hosted
    labels or without a steps list, a step under a shell other than bash or
    sh, a value that is not text, and whatever is past a cap. No text, invalid
    YAML and a text without a jobs mapping are bad input."""
    if text is None:
        return WorkflowScan(bad_input="no readable workflow file text was given")
    if (
        len(text) > MAX_WORKFLOW_TEXT_CHARS
        or _MERGE_KEY_RE.search(text)
        or _max_bracket_depth(text) > MAX_YAML_NESTING_DEPTH
    ):
        return WorkflowScan()
    try:
        doc = yaml.load(text, Loader=_NoMergeLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError:
        return WorkflowScan(bad_input="the workflow file is not valid YAML")
    except Exception:  # valid YAML that the loader refuses (a merge key) or cannot build
        return WorkflowScan()
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict):
        return WorkflowScan(bad_input="no 'jobs' mapping in the workflow file")
    raw = text.splitlines()
    findings: list[ToolUse] = []
    stopped: dict[int, None] = {}  # in the order read, each line once
    cursor = steps_seen = chars_seen = 0
    budget = [MAX_LINE_LOOKUP_LINES]
    # Every job counts, skipped or not, so aliased jobs cannot run unbounded.
    for job_id, job in itertools.islice(jobs.items(), MAX_SCAN_STEPS):
        if not isinstance(job, dict) or _runs_on_hosted(job.get("runs-on")):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        shell = _default_shell(job) or _default_shell(doc) or "bash"
        for index, step in enumerate(steps, start=1):
            # Every step counts, run or not; a list or `with` counts per item.
            steps_seen += _step_items(step)
            if steps_seen > MAX_SCAN_STEPS:
                return WorkflowScan(tuple(findings), stopped=tuple(stopped))
            if ((isinstance(step, dict) and step.get("shell")) or shell) not in _READ_SHELLS:
                continue
            for text_ in _step_texts(step):
                chars_seen += len(text_)
                if chars_seen > MAX_SCAN_CHARS:
                    return WorkflowScan(tuple(findings), stopped=tuple(stopped))
                stops: list[int] = []
                tools = tool_uses(text_, stops)
                stopped.update((text_.file_line(line), None) for line in stops)
                missing = [tool for tool in tools if not set(TOOL_NEEDS[tool]) <= declared]
                if not missing:
                    continue
                line = _line_of(raw, text_, cursor, budget)
                cursor = max(cursor, line)
                label = _job_label(job_id)
                findings.extend(
                    ToolUse(label, index, line, tool, TOOL_NEEDS[tool]) for tool in missing
                )
    return WorkflowScan(tuple(findings), stopped=tuple(stopped))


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


def nothing_proven_message(stopped: tuple[int, ...]) -> str:
    """The one line of a scan without a finding: nothing was proven, and the lines of
    the file where reading stopped, if any."""
    if not stopped:
        return NOTHING_PROVEN
    lines = "line " if len(stopped) == 1 else "lines "
    lines += ", ".join(str(line) for line in stopped[:MAX_NAMED_STOPS])
    if len(stopped) > MAX_NAMED_STOPS:
        lines += f" and {len(stopped) - MAX_NAMED_STOPS} more"
    return f"{NOTHING_PROVEN}; reading stopped at {lines}"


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


def _refused(message: str) -> int:
    """Print the refusal and give the workflow its failure_reason."""
    print(message, file=sys.stderr)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"failure_reason={FAILURE_REASON}\n")
    return REFUSAL_EXIT


def _bad_input(reason: str) -> int:
    print(f"bad input: {reason}", file=sys.stderr)
    return BAD_INPUT_EXIT


def _workflow_text(text_file: str | None) -> str | None:
    """The workflow text from the env var, else from the file; None without one."""
    text = os.environ.get(WORKFLOW_TEXT_ENV)
    if text is not None or text_file is None:
        return text
    try:
        # Bounded read: at most the cap plus one, never the whole file.
        with open(text_file, encoding="utf-8") as fh:
            return fh.read(MAX_WORKFLOW_TEXT_CHARS + 1)
    except (OSError, UnicodeDecodeError):
        return None


def _main_scan(path: str | None, text_file: str | None) -> int:
    # (a) first: a declared need the pool cannot give is not the way past
    # the rule — an unknown or impossible need refuses before anything else.
    raw = os.environ.get(DECLARES_NEEDS_ENV) or ""
    # In the order written, so the refusal names the first impossible need.
    needs = dict.fromkeys(part.strip() for part in raw.split(",") if part.strip())
    decision = check_declared(needs)
    if not decision.admitted:
        return _refused(f"REFUSED at admission: {decision.reason}")
    problem = validate_workflow_path(path)
    if path is None or problem:
        return _bad_input(f"workflow path: {problem}")
    scan = scan_workflow(_workflow_text(text_file), frozenset(needs))
    if scan.bad_input:
        return _bad_input(scan.bad_input)
    if scan.refused:
        message = refusal_message(path, scan.findings)
        return _refused(f"::error title=Pool admission refused::{message}")
    print(nothing_proven_message(scan.stopped))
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
    if not required:
        print("nothing checked: no need was given with --require", file=sys.stderr)
        return NOTHING_CHECKED_EXIT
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
        "command, scan one workflow file's text: this only refuses early and proves nothing. "
        "'probe', run in the lease for every job, checks each need given with --require.",
        epilog="Exit codes: 0 nothing proven (scan), or every required need present (probe); "
        "2 bad input; 3 refused; 5 nothing checked (probe without a need in --require).",
    )
    ap.add_argument("command", nargs="?", choices=["probe"], default=None)
    ap.add_argument("--workflow-path", default=None)
    ap.add_argument("--workflow-text-file", default=None)
    ap.add_argument("--require", default=None)
    ap.add_argument("--lease-storage", default=None)
    args = ap.parse_args(argv)
    if args.command == "probe":
        return _main_probe(args.require, args.lease_storage)
    return _main_scan(args.workflow_path, args.workflow_text_file)


if __name__ == "__main__":
    raise SystemExit(main())
