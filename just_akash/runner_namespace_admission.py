"""Refuse pool work that needs what the runner pool cannot give (#398).

The pool's runners sit in the initial user namespace with no CAP_SYS_ADMIN:
`unshare -U`/`unshare -m` fail, and no SDL resources stanza (cpu, memory,
storage) can grant the capability. Three checks: `check_declared` (a, before
any lease, no network), `probe_runner` (b, first in the lease, each need by
a direct check with a short timeout), `scan_workflow` (c, one text rule: a
tool word counts only as the command word of a simple command). The resource
needs memory, disk and exec-tmp are the exception: the job's SDL profile
decides them, so `check_declared` admits them (memory:8G and disk:20G
carry a byte amount) and the in-lease probe verifies — free memory, free
workspace disk, and a real exec test in TMPDIR (an os.access on the
directory would pass on a noexec mount).

The text rule (c) is a hint and can miss a need: a tool inside a script, or
behind a launcher it does not list. What a step runs must be literal: a command
word, or text given to a shell or 'eval', that holds an expansion, and shell
text it cannot read, is not checked, never passed. The probe (b) is the proof, and
the wiring will run it for every job, whatever the scan said. Exits: 0 checked
and nothing found (or every required need present), 2 bad input, 3 refused,
4 not checked, which means 'probe required'.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field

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


#: (c) How deep groups, substitutions, expansions and case bodies may nest
#: before the shell reader gives up (NOT CHECKED).
MAX_SHELL_NESTING = 20
#: Runs of characters with no meaning of their own to the reader, per context.
_PLAIN_RUN = re.compile(r"[^ \t\r\n\\'\"`$<>|&;()]+")
_QUOTED_RUN = re.compile(r"[^\"\\$`]+")
_PARAMETER_RUN = re.compile(r"[^}'\"\\$`]+")
#: '${name/...}', '#', '%', '^' and ',' take a pattern, where quotes are quotes even
#: inside double quotes; in a default ('${name:-it's}') they are plain characters.
_PATTERN_EXPANSION = re.compile(r"\$\{!?[A-Za-z0-9_@*]+(?:\[[^\]}]*\])?[/#%^,]")
_ARITHMETIC_RUN = re.compile(r"[^()'\"\\$`]+")
_ANSI_QUOTED = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.DOTALL)
_BACKTICKS = re.compile(r"`((?:[^`\\]|\\.)*)`", re.DOTALL)
#: A redirection operator with its file descriptor; group 1 is None for '&>'.
_REDIRECT = re.compile(
    r"(?:[0-9]+|\{[A-Za-z_][A-Za-z0-9_]*\})?(<<<|<<-?|<>|>>|>\||[<>]&|[<>](?!\())|&>>?"
)
_OPERATOR = re.compile(r";;&|;;|;&|&&|\|\||\|&|[|&;()]")
_EMPTY_PARENTHESES = re.compile(r"[ \t]*\([ \t]*\)")
_TEST_END = re.compile(r"\]\](?=[ \t\r\n;&|)]|$)")
_ASSIGN_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[^\]]*\])?\+?=")
#: The shell's control words: a command can follow each of them.
_SKIP_WORDS = frozenset(
    {"{", "}", "!", "if", "then", "elif", "else", "fi", "while", "until", "do", "done"}
)
#: Commands that run text given to them. The shells run the text after '-c', a script,
#: or else their input; the others run their arguments. One that is an argument counts
#: too: a command this scan does not know may start it ('ssh host bash -c ...').
_SHELLS = frozenset({"sh", "bash", "dash", "ksh", "zsh", "su"})
_TEXT_COMMANDS = frozenset({"eval", "trap", "coproc"})
_TEXT_RUNNERS = _SHELLS | _TEXT_COMMANDS
#: These run a script: their first argument decides which.
_SOURCE_COMMANDS = frozenset({"source", "."})
#: Shell options whose value is the next word.
_SHELL_LONG_VALUES = frozenset(
    {"--rcfile", "--init-file", "--group", "--supp-group", "--shell", "--whitelist-environment"}
)
#: Commands that only print, test or look up their arguments.
_LOOKUPS = frozenset({"echo", "printf", "test", "[", "which", "type", "hash"})
#: The 'find' arguments that a command follows.
_FIND_COMMANDS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


def _options(names: str) -> frozenset[str]:
    return frozenset(names.split())


#: The launchers: the options that stand alone, and those that take a value (the
#: next word, unless it is attached). Any other option cannot be read: whether the
#: next word is its value or the command is unknown.
_LAUNCHER_OPTIONS: Mapping[str, tuple[frozenset[str], frozenset[str]]] = {
    "sudo": (
        _options(
            "-A -B -E -H -K -N -P -S -V -b -e -i -k -l -n -s -v --askpass --background --bell "
            "--edit --help --list --login --no-update --non-interactive --preserve-env "
            "--preserve-groups --remove-timestamp --reset-timestamp --set-home --shell --stdin "
            "--validate --version"
        ),
        _options(
            "-C -D -R -T -U -a -c -g -h -p -r -t -u --auth-type --chdir --chroot --close-from "
            "--command-timeout --group --host --login-class --other-user --prompt --role --type "
            "--user"
        ),
    ),
    "env": (
        _options(
            "-0 -i -v --block-signal --debug --default-signal --help --ignore-environment "
            "--ignore-signal --list-signal-handling --null --version"
        ),
        _options("-C -a -u --argv0 --chdir --unset"),
    ),
    "exec": (frozenset({"-c", "-l"}), frozenset({"-a"})),
    "command": (frozenset({"-p"}), frozenset()),
    "time": (
        _options("-V -a -p -q -v --append --portability --quiet --verbose --version"),
        _options("-f -o --format --output"),
    ),
    "nohup": (frozenset({"--help", "--version"}), frozenset()),
    "builtin": (frozenset(), frozenset()),
    "doas": (_options("-L -n -s"), _options("-C -a -u")),
    "timeout": (
        _options("-f -p -v --foreground --help --preserve-status --verbose --version"),
        _options("-k -s --kill-after --signal"),
    ),
    "nice": (_options("--help --version"), _options("-n --adjustment")),
    "ionice": (
        _options("-V -h -t --help --ignore --version"),
        _options("-P -c -n -p -u --class --classdata --pgid --pid --uid"),
    ),
    "setsid": (
        _options("-V -c -f -h -w --ctty --fork --help --version --wait"),
        frozenset(),
    ),
    "stdbuf": (_options("--help --version"), _options("-e -i -o --error --input --output")),
    "flock": (
        _options(
            "-F -V -e -h -n -o -s -u -x --close --exclusive --help --nb --no-fork --nonblock "
            "--shared --unlock --verbose --version"
        ),
        _options("-E -w --conflict-exit-code --timeout --wait"),
    ),
    "xargs": (
        _options(
            "-0 -o -p -r -t -x --exit --help --interactive --no-run-if-empty --null --open-tty "
            "--replace --show-limits --verbose --version"
        ),
        _options(
            "-E -I -L -P -a -d -n -s --arg-file --delimiter --max-args --max-chars --max-procs"
        ),
    ),
}
#: The words a launcher takes before the command it starts: a duration, a lock file.
_LAUNCHER_OPERANDS: Mapping[str, int] = {"timeout": 1, "flock": 1}
#: A tool word standing alone in text the reader does not run through itself.
_TOOL_MENTION = re.compile(
    r"(?<![\w.])(?<!\w-)(?:"
    + "|".join(re.escape(tool) for tool in sorted(TOOL_NEEDS, key=len, reverse=True))
    + r")(?![\w./-])"
)
#: What stands for a GitHub expression, which is replaced even inside single quotes.
_EXPRESSION = "${EXPRESSION}"
#: The start of an expansion or a substitution, or a '$'...'' string with an escape.
_EXPANSION = re.compile(r"\$(?:[\w@*#?$!\[({-]|'[^'\\]*\\)")
#: What makes text that a shell reads, or a variable's name, something it replaces.
_REPLACED = re.compile(r"[$`]")
#: An unquoted pattern or brace list, which the shell replaces with file names or words.
_PATTERN = re.compile(r"[*?\[{]")


class _UnreadableShell(Exception):
    """The reader cannot go on: what follows could be a command or text."""


@dataclass
class _Word:
    """One shell word with its quotes removed and its expansions as written."""

    text: str
    bare: int  # how many leading characters of text were neither quoted nor escaped
    literal: bool  # it holds no expansion, substitution or GitHub expression
    pattern: bool  # it holds an unquoted pattern or brace list


@dataclass
class _Command:
    """What is known of the simple command being read."""

    seen: bool = False  # its command word was read: the rest are arguments
    is_for: bool = False
    is_find: bool = False
    lookup: bool = False  # its arguments are never run
    launcher: str = ""
    positional: int = 0  # the launcher's own words still to come
    xargs: bool = False  # words from its input are added at its end
    options: bool = False  # the launcher's or the shell's options may still follow
    value_next: bool = False  # the next word is an option's value
    duplicated: bool = False  # a '2>&1' came before the command word
    runner: str = ""  # the text runner whose arguments these are
    promoted: bool = False  # that runner is itself an argument of another command
    text_next: bool = False  # a shell's '-c' was read: its text is the next operand
    operand: bool = False  # the shell has its text or script: what follows is data
    stdin: bool = False  # a shell's '-s': it runs its input, whatever its operands
    piped: bool = False  # its input is another command's output
    fed: bool = False  # its input is redirected from something that is not literal
    here_strings: list[str] = field(default_factory=list)  # the literal ones


def _expression_end(text: str, pos: int) -> int:
    """Where a GitHub expression ends (its strings may hold '}}'); -1 if never."""
    quoted = False
    while pos < len(text):
        if text[pos] == "'":
            quoted = not quoted
        elif not quoted and text.startswith("}}", pos):
            return pos + 2
        pos += 1
    return -1


def _mask_expressions(text: str) -> tuple[str, str]:
    """The text with each '${{ ... }}', which GitHub replaces before the shell
    runs, as one shell variable; and why that failed, if it did."""
    parts: list[str] = []
    pos = 0
    while (start := text.find("${{", pos)) >= 0:
        end = _expression_end(text, start + 3)
        if end < 0:
            return "".join([*parts, text[pos:]]), "an expression that never closes"
        parts += [text[pos:start], _EXPRESSION]
        pos = end
    return "".join([*parts, text[pos:]]), ""


class _ShellReader:
    """Reads shell text once, left to right, and runs nothing. It collects the
    tools that stand as a command word, those inside a substitution included.
    Quoted text, comments, arguments and here-documents are never commands,
    unless a shell is given them to run: that text is read by the same rule.
    What runs must be literal, since only the shell knows what an expansion holds.
    unread says why something could not be read: such text is never a pass."""

    def __init__(self, text: str, tools: list[str], depth: int = 0) -> None:
        self.text = text
        self.tools = tools
        self.depth = depth
        self.pos = 0
        self.unread = ""
        self.expansions = 0  # how many were read so far
        self.here_documents: list[tuple[str, bool, bool, _Command]] = []

    def read(self) -> None:
        try:
            self._commands("")
        except _UnreadableShell as exc:
            self._note(str(exc))
        if self.here_documents:
            self._note("a here-document that never ends")

    def _note(self, reason: str) -> None:
        self.unread = self.unread or reason

    @contextlib.contextmanager
    def _nested(self) -> Iterator[None]:
        if self.depth >= MAX_SHELL_NESTING:
            raise _UnreadableShell("shell text nested too deeply")
        self.depth += 1
        yield
        self.depth -= 1

    def _at(self, expected: str) -> bool:
        return self.text.startswith(expected, self.pos)

    def _more(self) -> bool:
        return self.pos < len(self.text)

    def _skip_blanks(self) -> None:
        while self._more():
            if self._at("\\\n"):
                self.pos += 2
            elif self.text[self.pos] in " \t\r":
                self.pos += 1
            else:
                return

    def _skip_comment(self) -> None:
        end = self.text.find("\n", self.pos)
        self.pos = len(self.text) if end < 0 else end

    def _skip_lines(self) -> None:
        """Past blanks, newlines and comments."""
        while True:
            self._skip_blanks()
            if self._at("\n"):
                self.pos += 1
            elif self._at("#"):
                self._skip_comment()
            else:
                return

    def _skip_here_documents(self) -> None:
        """Past the bodies that start on this line. A body is data, unless the
        command that reads it is a shell: one that names a tool is unread."""
        for delimiter, tabs, quoted, command in self.here_documents:
            start = body_end = self.pos
            line = None
            while line != delimiter:
                if not self._more():
                    self._note("a here-document that never ends")
                    break
                body_end = self.pos
                end = self.text.find("\n", self.pos)
                end = len(self.text) if end < 0 else end
                line = self.text[self.pos : end].rstrip("\r")
                line = line.lstrip("\t") if tabs else line
                self.pos = min(end + 1, len(self.text))
            if _TOOL_MENTION.search(self.text, start, self.pos):
                self._note("a here-document that names a tool")
            if self._runs_input(command):
                body = self.text[start:body_end]
                if _EXPRESSION in body or (not quoted and _REPLACED.search(body)):
                    self._note("a here-document that a shell runs and that is not literal")
                else:
                    self._run_text(body)
        self.here_documents = []

    # -- words ------------------------------------------------------------

    def _word(self) -> _Word:
        """The word at pos, up to the blank or operator that ends it; an empty
        one, with pos unmoved, when an operator is at pos."""
        parts: list[str] = []
        bare = -1
        start = self.pos
        expansions = self.expansions
        pattern = False
        while self._more():
            if run := _PLAIN_RUN.match(self.text, self.pos):
                parts.append(run.group())
                pattern = pattern or _PATTERN.search(run.group()) is not None
                self.pos = run.end()
                continue
            if self._at("\\\n"):
                self.pos += 2
                continue
            char = self.text[self.pos]
            if char in "\\'\"" and bare < 0:
                bare = sum(len(part) for part in parts)
            if char == "\\":
                parts.append(self.text[self.pos + 1 : self.pos + 2])
                self.pos += 2
            elif char == "'":
                parts.append(self._single_quoted())
            elif char == '"':
                parts.append(self._double_quoted())
            elif char == "$":
                parts.append(self._dollar(quoted=False))
            elif char == "`":
                parts.append(self._backticks(quoted=False))
            elif self._at("<(") or self._at(">("):
                writes = self._at(">(")
                self.pos += 2
                self.expansions += 1
                self._group(")", piped=writes)
                parts.append("<()")
            elif char == "(" and _ASSIGN_WORD.fullmatch("".join(parts)):
                self._array()
                parts.append("()")
            else:
                break
        text = "".join(parts)
        literal = (
            self.expansions == expansions and self.text.find(_EXPRESSION, start, self.pos) < 0
        )
        return _Word(text, len(text) if bare < 0 else bare, literal, pattern)

    def _single_quoted(self) -> str:
        end = self.text.find("'", self.pos + 1)
        if end < 0:
            raise _UnreadableShell("a quote that never closes")
        value = self.text[self.pos + 1 : end]
        self.pos = end + 1
        return value

    def _double_quoted(self) -> str:
        self.pos += 1
        parts: list[str] = []
        while self._more():
            if run := _QUOTED_RUN.match(self.text, self.pos):
                parts.append(run.group())
                self.pos = run.end()
                continue
            char = self.text[self.pos]
            if char == '"':
                self.pos += 1
                return "".join(parts)
            if char == "\\":
                escaped = self.text[self.pos + 1 : self.pos + 2]
                if escaped != "\n":
                    parts.append(escaped if escaped in '"\\$`' else "\\" + escaped)
                self.pos += 2
            elif char == "$":
                parts.append(self._dollar(quoted=True))
            else:
                parts.append(self._backticks(quoted=True))
        raise _UnreadableShell("a quote that never closes")

    def _dollar(self, *, quoted: bool) -> str:
        """An expansion; commands inside a substitution are read as commands."""
        if _EXPANSION.match(self.text, self.pos):
            self.expansions += 1
        if self._at("$(("):
            self.pos += 3
            self._arithmetic()
            return "$(())"
        if self._at("$("):
            self.pos += 2
            self._group(")")
            return "$()"
        if self._at("${"):
            return self._parameter(quoted=quoted)
        if self._at("$'") and not quoted:
            match = _ANSI_QUOTED.match(self.text, self.pos)
            if match is None:
                raise _UnreadableShell("a quote that never closes")
            self.pos = match.end()
            return match.group(1)
        self.pos += 1
        # A translated string is read as the double-quoted string after the dollar.
        return "" if self._at('"') and not quoted else "$"

    def _parameter(self, *, quoted: bool) -> str:
        start = self.pos
        plain_quotes = quoted and _PATTERN_EXPANSION.match(self.text, start) is None
        self.pos += 2
        with self._nested():
            while self._more():
                if run := _PARAMETER_RUN.match(self.text, self.pos):
                    self.pos = run.end()
                    continue
                char = self.text[self.pos]
                if char == "}":
                    self.pos += 1
                    break
                if char == "\\":
                    self.pos += 2
                elif char == '"':
                    self._double_quoted()
                elif char == "'" and plain_quotes:
                    self.pos += 1
                elif char == "'":
                    self._single_quoted()
                elif char == "$":
                    self._dollar(quoted=plain_quotes)
                else:
                    self._backticks(quoted=quoted)
            else:
                raise _UnreadableShell("an expansion that never closes")
        return self.text[start : self.pos]

    def _backticks(self, *, quoted: bool) -> str:
        match = _BACKTICKS.match(self.text, self.pos)
        if match is None:
            raise _UnreadableShell("a substitution that never closes")
        self.pos = match.end()
        self.expansions += 1
        escaped = r'\\([`\\$"])' if quoted else r"\\([`\\$])"
        with self._nested():
            inner = _ShellReader(re.sub(escaped, r"\1", match.group(1)), self.tools, self.depth)
            inner.read()
        self._note(inner.unread)
        return "``"

    def _arithmetic(self) -> None:
        """Past the '))' that ends an arithmetic expression, pos after its '(('.
        '((' can also open two groups, whose commands this does not read."""
        start = self.pos
        still_open = 2
        with self._nested():
            while still_open:
                if not self._more():
                    raise _UnreadableShell("a parenthesis that never closes")
                if run := _ARITHMETIC_RUN.match(self.text, self.pos):
                    self.pos = run.end()
                    continue
                char = self.text[self.pos]
                if char == "'":
                    self._single_quoted()
                elif char == '"':
                    self._double_quoted()
                elif char == "$":
                    self._dollar(quoted=False)
                elif char == "`":
                    self._backticks(quoted=False)
                elif char == "\\":
                    self.pos += 2
                else:
                    self.pos += 1
                    still_open += 1 if char == "(" else -1
                    if still_open == 1 and char == ")" and not self._at(")"):
                        self._note("a '((' that is not arithmetic")
        if _TOOL_MENTION.search(self.text, start, self.pos):
            self._note("a '((' that names a tool")

    def _array(self) -> None:
        """Past the '( ... )' of an array assignment: its words are values."""
        self.pos += 1
        with self._nested():
            while True:
                self._skip_lines()
                if self._at(")"):
                    self.pos += 1
                    return
                self._required_word("an array that cannot be read")

    def _required_word(self, reason: str) -> _Word:
        start = self.pos
        word = self._word()
        if self.pos == start:
            raise _UnreadableShell(reason)
        return word

    # -- commands ---------------------------------------------------------

    def _group(self, closer: str, *, piped: bool = False) -> str:
        with self._nested():
            return self._commands(closer, piped=piped)

    def _commands(self, closer: str, *, piped: bool = False) -> str:
        """Read commands up to closer: '' (the end of the text), ')', or 'case'
        (the end of one case body). Returns what ended them. piped: the first
        command's input is another command's output."""
        command = _Command(piped=piped)
        while True:
            self._skip_blanks()
            if not self._more():
                if closer:
                    raise _UnreadableShell("a group, substitution or case that never closes")
                self._finish(command)
                return ""
            if self._at("\n"):
                self.pos += 1
                self._finish(command)
                self._skip_here_documents()
                # A pipe's reader may stand on the next line.
                waiting = not command.seen and not command.launcher
                command = _Command(piped=command.piped and waiting)
            elif self._at("#"):
                self._skip_comment()
            elif redirect := _REDIRECT.match(self.text, self.pos):
                self.pos = redirect.end()
                self._redirect(redirect.group(1), command)
            elif operator := _OPERATOR.match(self.text, self.pos):
                self.pos = operator.end()
                found = operator.group()
                if found == "(":
                    self._open_parenthesis(command)
                    continue
                self._finish(command)
                if found == closer:
                    return found
                if found in (";;", ";&", ";;&") and closer == "case":
                    return found
                if found in (")", ";;", ";&", ";;&"):
                    self._note(f"a '{found}' that closes nothing")
                command = _Command(piped=found in ("|", "|&"))
            elif self._command_word(command, closer):
                return "esac"

    def _redirect(self, operator: str | None, command: _Command) -> None:
        self._skip_blanks()
        start = self.pos
        word = self._required_word("a redirection with no target")
        if operator in ("<<", "<<-"):
            quoted = any(char in "\\'\"" for char in self.text[start : self.pos])
            self.here_documents.append((word.text, operator == "<<-", quoted, command))
        elif operator == "<<<":
            if _TOOL_MENTION.search(word.text):
                self._note("a here-string that names a tool")
            if word.literal:
                command.here_strings.append(word.text)
            else:
                command.fed = True
        elif operator == "<":
            command.fed = command.fed or not word.literal
        elif operator in ("<&", ">&") and not command.seen:
            command.duplicated = True

    def _open_parenthesis(self, command: _Command) -> None:
        """A '(' where no word is being read: a group, or arithmetic if doubled."""
        arithmetic = self._at("(")
        if command.seen and not (command.is_for and arithmetic):
            raise _UnreadableShell("a parenthesis inside a command")
        command.seen = False
        if arithmetic:
            self.pos += 1
            self._arithmetic()
        else:
            self._group(")", piped=command.piped)

    def _runs_input(self, command: _Command) -> bool:
        """True for a shell with no text and no script of its own."""
        return command.runner in _SHELLS and not command.promoted and not command.operand

    def _finish(self, command: _Command) -> None:
        """Judge what a command runs beyond its words, once they are all read."""
        if self._runs_input(command):
            if command.piped or command.fed or command.xargs:
                self._note("a shell whose input this scan cannot read")
            for text in command.here_strings:
                self._run_text(text)
        elif command.xargs and command.launcher != "xargs" and not command.seen:
            self._note("a command name that 'xargs' reads from its input")

    def _run_text(self, text: str) -> None:
        """Literal text that a shell will run, read as this text is. A tool in
        it is not a finding: how the text is quoted once more can change it."""
        with self._nested():
            inner = _ShellReader(text, [], self.depth)
            inner.read()
        if inner.tools or _TOOL_MENTION.search(text):
            self._note("a tool named in the arguments of a command that may run it")
        self._note(inner.unread)

    def _run_word(self, word: _Word) -> None:
        if word.literal:
            self._run_text(word.text)
        else:
            self._note("text to run that is not literal")

    def _command_word(self, command: _Command, closer: str) -> bool:
        """Read one word of a simple command. True when it is the 'esac' that
        ends the case body being read."""
        word = self._word()
        text = word.text
        base = text.rsplit("/", 1)[-1]
        if command.seen:
            self._argument(word, base, command)
            return False
        if command.value_next:
            command.value_next = False
            return False
        if word.bare == len(text):
            if text == "esac" and closer == "case":
                return True
            if self._control_word(text, command):
                return False
        if not command.launcher and (match := _EMPTY_PARENTHESES.match(self.text, self.pos)):
            self.pos = match.end()  # 'name()': the function's body follows
            return False
        if command.options and text.startswith("-"):
            self._launcher_option(text, command)
            return False
        assignment = _ASSIGN_WORD.match(text)
        if assignment and assignment.end() <= word.bare:
            return False
        # 'VAR=value', unless the '=' is inside an expansion or after one.
        name, equals, _ = text.partition("=")
        named = bool(equals) and (word.literal or not _REPLACED.search(name))
        if named and command.launcher in ("env", "sudo"):
            return False
        if command.positional:
            command.positional -= 1
            return False
        replaced = not word.literal or (word.pattern and text != "[")
        if replaced and base not in TOOL_NEEDS:
            self._note("a command name that is not literal")
        if base in _LAUNCHER_OPTIONS:
            command.launcher = base
            command.options = True
            command.positional = _LAUNCHER_OPERANDS.get(base, 0)
            command.xargs = command.xargs or base == "xargs"
            command.runner = ""
            return False
        command.seen = True
        command.is_for = text == "for"
        command.is_find = command.is_find or base == "find"
        command.lookup = command.is_for or base in _LOOKUPS
        runs = base in _TEXT_RUNNERS or base in _SOURCE_COMMANDS
        self._start_runner(command, base if runs else "", promoted=False)
        if base in TOOL_NEEDS:
            if command.duplicated:
                self._note("a tool after a leading descriptor duplication")
            elif base not in self.tools:
                self.tools.append(base)
            return False
        if _TOOL_MENTION.search(text):
            self._note("a command name that may be a tool")
        return False

    def _start_runner(self, command: _Command, runner: str, *, promoted: bool) -> None:
        """What follows are the arguments of this text runner ('' for none)."""
        command.runner = runner
        command.promoted = promoted
        command.options = bool(runner)
        command.text_next = command.operand = command.stdin = False

    def _argument(self, word: _Word, base: str, command: _Command) -> None:
        """One argument: a plain value, unless a text runner may run it."""
        if command.is_find and word.text in _FIND_COMMANDS:
            self._start_runner(command, "", promoted=False)
            command.seen = False
            return
        if not command.runner:
            starts = base in _TEXT_RUNNERS and not command.lookup
            self._start_runner(command, base if starts else "", promoted=starts)
            return
        if word.literal and _TOOL_MENTION.search(word.text):
            self._note("a tool named in the arguments of a command that may run it")
        if command.runner not in _TEXT_COMMANDS:
            self._shell_argument(word, command)
        elif not command.promoted:
            self._run_word(word)

    def _shell_argument(self, word: _Word, command: _Command) -> None:
        """An argument of a shell or 'source': an option, the text after '-c',
        the script, or data for them. A shell that another command may start
        is judged only by its '-c' text: its name can be a plain value there."""
        if command.value_next:
            command.value_next = False
        elif command.operand:
            return
        elif command.options and word.text in ("-", "--"):
            command.options = command.runner == "su"  # 'su - user -c ...'
        elif command.options and word.text.startswith(("-", "+")):
            if not word.literal:
                self._note("a shell option that is not literal")
            self._shell_option(word.text, command)
        elif command.text_next:
            self._run_word(word)
            command.text_next = False
            command.operand = True
        elif not command.stdin:
            if not word.literal and not command.promoted:
                self._note("a script name that is not literal")
            # For 'su' it is a user: a '-c' can still follow.
            command.operand = command.runner != "su"

    def _shell_option(self, text: str, command: _Command) -> None:
        is_su = command.runner == "su"
        if text.startswith("--"):
            name, equals, value = text.partition("=")
            if is_su and name in ("--command", "--session-command"):
                if equals:
                    self._run_text(value)
                command.operand = bool(equals)
                command.text_next = not equals
            elif name in _SHELL_LONG_VALUES:
                command.value_next = not equals
            return
        for index in range(1, len(text)):
            letter = text[index]
            attached = index < len(text) - 1
            if letter == "c" and not command.text_next:
                if attached:
                    self._run_text(text[index + 1 :])
                # Only 'su' takes the text attached; for a shell these are options.
                command.operand = is_su and attached
                command.text_next = not command.operand
                if is_su:
                    return
            elif is_su and letter in "sgGw":
                command.value_next = not attached
                return
            elif letter in "oO":
                command.value_next = not is_su
            elif letter == "s":
                command.stdin = True

    def _control_word(self, text: str, command: _Command) -> bool:
        """Take an unquoted word that is part of the shell's grammar, not a command."""
        if text in _SKIP_WORDS:
            command.launcher = ""
            command.options = False
        elif text == "case":
            self._case()
        elif text == "[[":
            self._test()
        elif text == "function":
            self._skip_blanks()
            self._required_word("a function with no name")
            if match := _EMPTY_PARENTHESES.match(self.text, self.pos):
                self.pos = match.end()
        else:
            return False
        return True

    def _launcher_option(self, text: str, command: _Command) -> None:
        flags, valued = _LAUNCHER_OPTIONS[command.launcher]
        starts_shell = command.launcher in ("sudo", "doas")
        if text == "--":
            command.options = False
            return
        if text.startswith("--"):
            name, attached, _ = text.partition("=")
            if starts_shell and name in ("--shell", "--login"):
                command.runner = "sh"
            if name in valued:
                command.value_next = not attached
            elif name not in flags:
                self._note("a launcher option this scan does not know")
            return
        if command.launcher == "command" and ("v" in text or "V" in text):
            # 'command -v docker' looks a name up, and runs nothing.
            command.seen = command.lookup = True
            return
        for index in range(1, len(text)):
            option = "-" + text[index]
            if option in valued:
                command.value_next = index == len(text) - 1
                return
            if option not in flags:
                self._note("a launcher option this scan does not know")
                return
            if starts_shell and option in ("-s", "-i"):
                command.runner = "sh"  # until a command follows, it runs its input

    def _case(self) -> None:
        """'case WORD in' and its arms, up to 'esac'; pos after 'case'."""
        self._skip_blanks()
        self._required_word("a case that cannot be read")
        self._skip_lines()
        if self._word().text != "in":
            raise _UnreadableShell("a case that cannot be read")
        while True:
            self._skip_lines()
            if self._at("("):
                self.pos += 1
                self._skip_blanks()
            elif self._word().text == "esac":
                return
            self._skip_blanks()
            while not self._at(")"):
                if self._at("|"):
                    self.pos += 1
                else:
                    self._required_word("a case that cannot be read")
                self._skip_blanks()
            self.pos += 1
            if self._group("case") == "esac":
                return

    def _test(self) -> None:
        """Past the ']]' of a '[[ ... ]]': its operators and patterns are not
        commands."""
        while True:
            self._skip_blanks()
            if not self._more():
                raise _UnreadableShell("a '[[' that never closes")
            if _TEST_END.match(self.text, self.pos):
                self.pos += 2
                return
            start = self.pos
            self._word()
            if self.pos == start:
                self.pos += 1  # a newline, an operator or part of a pattern


@functools.lru_cache(maxsize=1)
def _read_shell(text: str) -> tuple[tuple[str, ...], str]:
    """The tools one run text uses, and why it could not all be read ('' when
    it was). Cached, so a scan reads each text once for both."""
    masked, unclosed = _mask_expressions(text)
    reader = _ShellReader(masked, [])
    reader.read()
    return tuple(reader.tools), unclosed or reader.unread


def tool_uses(text: str) -> tuple[str, ...]:
    """(c) The tool words that count in one run step's text. A tool word
    counts only as the COMMAND WORD of a simple command: after control words,
    leading redirections and `VAR=value` words, and the launchers (sudo, env,
    timeout, xargs, ...) with their options and values. It counts by its basename,
    quotes removed, in a group, a function or case body and a substitution too.
    A tool word anywhere else (a path, a file name, an argument, a quoted
    string, a comment) never counts. What could not be read is not in this
    list: `scan_workflow` makes such a file NOT CHECKED."""
    return _read_shell(text)[0]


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
    with a value that is not text or with shell text that cannot be read, or a
    scan past its caps is NOT CHECKED, unless a finding refuses the file."""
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
                if not unread and (reason := _read_shell(text_)[1]):
                    unread = f"job '{_escape_log_text(label)}' step {index} has {reason}"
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
        "script). 'probe', run in the lease for every job, is the proof.",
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
