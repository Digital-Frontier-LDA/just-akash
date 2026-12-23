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
directory would pass on a noexec mount). A step that calls a script hides
its needs from any reader: declare them in RUNNER_POOL_DECLARES_NEEDS; the
in-lease probe is the backstop.
"""

from __future__ import annotations

import argparse
import contextlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

import yaml

#: CLI exit codes (refusal, bad input — fail closed), the failure_reason the
#: workflow writes on a refusal, and the env var that declares a job's needs.
REFUSAL_EXIT = 3
BAD_INPUT_EXIT = 2
FAILURE_REASON = "JOB_REQUIRES_NAMESPACES"
DECLARES_NEEDS_ENV = "RUNNER_POOL_DECLARES_NEEDS"
#: The only workflow paths the CLI accepts, and the env vars carrying the
#: path and the text (never a shell-interpolated string).
WORKFLOW_PATH_PREFIX = ".github/workflows/"
WORKFLOW_PATH_ENV = "ADMISSION_WORKFLOW_PATH"
WORKFLOW_TEXT_ENV = "ADMISSION_WORKFLOW_TEXT"
#: Parse caps: text size and raw bracket nesting; a merge key anywhere.
MAX_WORKFLOW_TEXT_CHARS = 1_000_000
MAX_YAML_NESTING_DEPTH = 100
_MERGE_KEY_RE = re.compile(r"<<\s*:")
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
#: The fixed name of the tiny script the exec-tmp check writes into TMPDIR,
#: runs with a short timeout, and deletes again.
EXEC_TMP_SCRIPT = "rna-probe-exec-tmp"


@dataclass(frozen=True)
class Decision:
    """The outcome of checking one declared need list."""

    admitted: bool
    reason: str = ""


def parse_amount(raw: str) -> int | None:
    """The byte count a need amount names: a non-zero integer plus G or M
    ('8G', '256M'). None for anything else — '0G' included, which asks for
    nothing and gets nothing."""
    match = _AMOUNT_RE.fullmatch(raw.strip())
    if match is None:
        return None
    return int(match.group(1)) * _AMOUNT_MULTIPLIERS[match.group(2)]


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


def _free_memory_bytes() -> int:
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        return 0
    return 0


def _device_readable(path: str) -> bool:
    """A direct check that reads as absent when it could not test."""
    try:
        return os.access(path, os.R_OK)
    except (OSError, ValueError):
        return False


def _path_exists(path: str) -> bool:
    """A direct check that reads as absent when it could not test."""
    try:
        return os.path.exists(path)
    except (OSError, ValueError):
        return False


def _workspace_free_bytes() -> int:
    """Free bytes on the job's workspace (GITHUB_WORKSPACE, else cwd).
    0 when the probe could not measure — fail closed."""
    path = os.environ.get("GITHUB_WORKSPACE") or os.getcwd()
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def _tmpdir_executable(tmpdir: str) -> bool:
    """A REAL exec test, not an os.access on the directory (that passes on
    a noexec mount): a tiny executable shell script is written into TMPDIR,
    run with a short timeout, and deleted. Any error — a noexec mount, a
    missing interpreter, a non-zero exit, a timeout — reads as absent."""
    script = os.path.join(tmpdir, EXEC_TMP_SCRIPT)
    created = False
    try:
        # O_EXCL + O_NOFOLLOW: never write through a file or symlink that is
        # already there (a shared TMPDIR); it reads as absent instead.
        fd = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o700)
        created = True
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
        if created:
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
    tmpdir = os.environ.get("TMPDIR") or tempfile.gettempdir()
    exec_tmp = bool(tmpdir) and _tmpdir_executable(tmpdir)
    return ProbeResult(
        needs={
            "mount-namespace": _unshare_ok("-m"),
            "user-namespace": _unshare_ok("-U"),
            "kvm": _device_readable(KVM_DEVICE),
            "fuse": _path_exists(FUSE_DEVICE),
            "docker-socket": _path_exists(DOCKER_SOCKET),
            "exec-tmp": exec_tmp,
        },
        free_memory_bytes=_free_memory_bytes(),
        workspace_free_bytes=_workspace_free_bytes(),
        tmpdir_executable=exec_tmp,
    )


#: (c) The simple-command separators: newlines, `;`, `&&`, `||`, `|`; a
#: leading VAR=value word; the launcher words a tool may sit behind.
_SIMPLE_COMMAND_SPLIT = re.compile(r"&&|\|\||[;|\n]")
_ASSIGN_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_LAUNCHERS = frozenset({"sudo", "env", "exec", "command", "time", "nohup"})


def tool_uses(text: str) -> tuple[str, ...]:
    """(c) The tool words that count in one run step's text. A tool word
    counts only as the FIRST word of a simple command, after leading
    `VAR=value` words and sudo/env/exec/command/time/nohup. No tokenizer, no
    subcommand list, no quote stripping: a tool word anywhere else (a path,
    a file name, an argument, a quoted string) never counts."""
    found: list[str] = []
    for part in _SIMPLE_COMMAND_SPLIT.split(text):
        words = part.split()
        i = 0
        while i < len(words) and (_ASSIGN_WORD.match(words[i]) or words[i] in _LAUNCHERS):
            i += 1
        if i < len(words) and words[i] in TOOL_NEEDS and words[i] not in found:
            found.append(words[i])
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
    """The outcome over one workflow file's text; `checked` false means the
    steps were NOT checked (never admitted, passed or safe)."""

    checked: bool
    not_checked_reason: str = ""
    findings: tuple[ToolUse, ...] = ()

    @property
    def refused(self) -> bool:
        return self.checked and bool(self.findings)


def _not_checked(reason: str) -> WorkflowScan:
    return WorkflowScan(checked=False, not_checked_reason=reason)


def _escape_log_text(value: str) -> str:
    """Escape control chars so a printed value cannot open a `::` command line."""
    return _CONTROL_CHAR_RE.sub(lambda m: f"\\x{ord(m.group(0)):02x}", value)


def _max_bracket_depth(text: str) -> int:
    depth = peak = 0
    for ch in text:
        if ch in "[{":
            depth += 1
            if depth > peak:
                peak = depth
        elif ch in "]}":
            depth -= 1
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


def _line_of(raw_lines: list[str], text: str, after: int) -> int:
    """The 1-based line where this run text starts (0 when not found)."""
    head = next((part.strip() for part in text.splitlines() if part.strip()), "")
    for i in range(after, len(raw_lines)):
        if head and head in raw_lines[i]:
            return i + 1
    return 0


def scan_workflow(text: str | None, declared: frozenset[str] = frozenset()) -> WorkflowScan:
    """(c) ONE text rule over one caller workflow file's text: every run step
    of every job is judged by `tool_uses`; a tool word whose needs are not
    all in `declared` (the job's RUNNER_POOL_DECLARES_NEEDS) is a finding.
    The text is data: `yaml.safe_load` under the caps; nothing is executed."""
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
        return _not_checked("the workflow file is not valid YAML")
    if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
        return _not_checked("no `jobs` mapping in the workflow file")
    raw = text.splitlines()
    findings: list[ToolUse] = []
    cursor = 0
    for job_id, job in doc["jobs"].items():
        if not isinstance(job_id, str) or not isinstance(job, dict):
            return _not_checked(f"job {job_id!r} is not a mapping")
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        for index, step in enumerate(steps, start=1):
            for text_ in _step_texts(step):
                line = _line_of(raw, text_, cursor)
                cursor = max(cursor, line)
                for tool in tool_uses(text_):
                    needs = TOOL_NEEDS[tool]
                    if not set(needs) <= declared:
                        findings.append(ToolUse(job_id, index, line, tool, needs))
    return WorkflowScan(checked=True, findings=tuple(findings))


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


def _main_scan(path: str | None, text_file: str | None, text_env: str | None) -> int:
    if not path:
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
    scan = scan_workflow(text, _declared_from_env())
    if not scan.checked:
        print(f"NOT CHECKED: {scan.not_checked_reason}")
        return 0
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
        f"no undeclared tool use found in the run steps (a file read cannot see inside "
        f"scripts: declare hidden needs in {DECLARES_NEEDS_ENV}; the in-lease probe is the "
        "backstop)"
    )
    return 0


def _main_probe(require: str | None) -> int:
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
    print(f"tmpdir executable: {'yes' if result.tmpdir_executable else 'no'}")
    missing: list[str] = []
    for name, amount, part in required:
        if name in ("memory", "disk"):
            # An amount that can't be read never reads as "asks for 0":
            # could not test -> missing.
            wanted = parse_amount(amount) if amount is not None else None
            have = result.free_memory_bytes if name == "memory" else result.workspace_free_bytes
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
        description="Refuse pool work that needs what the runner pool cannot give."
    )
    ap.add_argument("command", nargs="?", choices=["probe"], default=None)
    ap.add_argument("--workflow-path", default=None)
    ap.add_argument("--workflow-text-file", default=None)
    ap.add_argument("--require", default=None)
    args = ap.parse_args(argv)
    if args.command == "probe":
        return _main_probe(args.require)
    return _main_scan(
        args.workflow_path, args.workflow_text_file, os.environ.get(WORKFLOW_TEXT_ENV)
    )


if __name__ == "__main__":
    raise SystemExit(main())
