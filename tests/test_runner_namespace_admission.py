"""A pool job that needs what the pool cannot give is refused before any lease (#398).

The measured boundary: the pool's runners sit in the initial user namespace
with no CAP_SYS_ADMIN, so `unshare -U` and `unshare -m` fail, and no SDL
resources stanza (cpu, memory, storage) can grant the capability. The
module holds three checks:

* (a) `check_declared` — BEFORE any lease: a declared need list against the
  fixed need names and against what the pool can give. The namespace and
  device needs: none of them today. The resource needs — memory:8G,
  disk:20G (a byte amount) and exec-tmp — admit here: the job's SDL
  profile decides, and the in-lease probe verifies.
* (b) `probe_runner` — FIRST in the lease: which needs THIS runner really
  has, each by a direct check with a short timeout.
* (c) `scan_workflow` — one text rule over the caller's workflow file: a
  tool word counts only as the first word of a simple command, after
  leading VAR=value words and sudo/env/exec/command/time/nohup. A tool word
  anywhere else (a path, a file name, an argument, a quoted string) never
  counts. A step that calls a script hides its needs from any reader:
  declare them; the probe is the backstop.
"""

from __future__ import annotations

import os
import subprocess
from types import SimpleNamespace

import pytest

from just_akash import runner_namespace_admission as rna


def _wf(*run_lines: str) -> str:
    """A workflow file with one job, one run step per given line."""
    return "jobs:\n  work:\n    steps:\n" + "".join(f"      - run: {line}\n" for line in run_lines)


def _block_wf(cmd: str) -> str:
    """A workflow file with one job and a block-scalar run step."""
    return (
        "jobs:\n  work:\n    steps:\n      - run: |\n          "
        + cmd.replace("\n", "\n          ")
        + "\n"
    )


@pytest.fixture
def probe_env(monkeypatch, tmp_path):
    """A deterministic probe: fake unshare outcomes, devices, memory, disk,
    tmpdir. Every knob can also make a check fail, so the fail-closed rule
    (could not test -> absent) is testable per check."""
    state = {
        "returncode": {},
        "raise": {},
        "access": True,
        "access_error": None,
        "exists": True,
        "exists_error": None,
        "mem": 1073741824,
        "disk": 20 * 1024**3,
    }
    calls: list = []

    def fake_run(cmd, **kw):
        calls.append((list(cmd), kw))
        # unshare is keyed by its flag; the exec-tmp script by its path.
        key = cmd[1] if len(cmd) > 1 and cmd[0] == "unshare" else cmd[0]
        if key in state["raise"]:
            raise state["raise"][key]
        return subprocess.CompletedProcess(cmd, state["returncode"].get(key, 0))

    def fake_access(*a, **k):
        if state["access_error"] is not None:
            raise state["access_error"]
        return state["access"]

    def fake_exists(p):
        if state["exists_error"] is not None:
            raise state["exists_error"]
        return state["exists"]

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("os.access", fake_access)
    monkeypatch.setattr("os.path.exists", fake_exists)
    monkeypatch.setattr(rna, "_free_memory_bytes", lambda: state["mem"])
    monkeypatch.setattr(rna, "_workspace_free_bytes", lambda: state["disk"], raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    return SimpleNamespace(state=state, calls=calls, tmpdir=str(tmp_path))


# --------------------------------------------------------------------------
# (a) check_declared: the fixed need names and what the pool can give
# --------------------------------------------------------------------------


class TestCheckDeclared:
    def test_an_empty_list_admits(self):
        decision = rna.check_declared([])
        assert decision.admitted
        assert decision.reason == ""

    def test_an_unknown_name_refuses_and_names_the_known_set(self):
        decision = rna.check_declared(["widgets"])
        assert not decision.admitted
        assert "unknown need 'widgets'" in decision.reason
        for name in rna.KNOWN_NEEDS:
            assert name in decision.reason

    def test_every_need_the_pool_cannot_give_refuses_today(self):
        # The pool can give none of the namespace and device needs today.
        for name in rna.KNOWN_NEEDS:
            if name in rna.POOL_CAN_GIVE:
                continue
            decision = rna.check_declared([name])
            assert not decision.admitted, name
            assert f"the runner pool can't give '{name}'" in decision.reason
            assert "CAP_SYS_ADMIN" in decision.reason
            assert "ubuntu-latest" in decision.reason

    def test_memory_disk_and_exec_tmp_admit_before_the_lease(self):
        # These three are what the job's SDL profile (and the in-lease
        # probe) decides: they admit BEFORE any lease.
        assert rna.check_declared(["memory:8G", "disk:20G", "exec-tmp"]).admitted
        assert rna.check_declared(["exec-tmp"]).admitted
        assert rna.check_declared(["memory:1M", "disk:256M"]).admitted

    @pytest.mark.parametrize(
        "bad",
        [
            "memory",
            "disk",
            "memory:lots",
            "memory:0G",
            "disk:0M",
            "memory:8K",
            "memory:8 GB",
            "exec-tmp:8G",
            "kvm:8G",
        ],
    )
    def test_a_malformed_amount_refuses(self, bad):
        decision = rna.check_declared([bad])
        assert not decision.admitted, bad
        assert "malformed need" in decision.reason
        assert bad in decision.reason

    def test_a_need_the_pool_can_give_admits(self, monkeypatch):
        monkeypatch.setattr(rna, "POOL_CAN_GIVE", frozenset({"kvm"}))
        assert rna.check_declared(["kvm"]).admitted
        decision = rna.check_declared(["kvm", "fuse"])
        assert not decision.admitted
        assert "can't give 'fuse'" in decision.reason


class TestParseAmount:
    def test_an_integer_gigabyte_or_megabyte(self):
        assert rna.parse_amount("8G") == 8 * 1024**3
        assert rna.parse_amount("20G") == 20 * 1024**3
        assert rna.parse_amount("256M") == 256 * 1024**2
        assert rna.parse_amount("1M") == 1024**2

    @pytest.mark.parametrize(
        "bad", ["", "lots", "0G", "0M", "8", "8K", "8k", "-8G", "1.5G", "G", "GB", "8 G"]
    )
    def test_everything_else_is_none(self, bad):
        assert rna.parse_amount(bad) is None


# --------------------------------------------------------------------------
# (b) probe_runner: which needs this runner really has
# --------------------------------------------------------------------------


class TestProbe:
    def test_every_need_reported_present(self, probe_env):
        result = rna.probe_runner()
        assert result.needs == {
            "mount-namespace": True,
            "user-namespace": True,
            "kvm": True,
            "fuse": True,
            "docker-socket": True,
            "exec-tmp": True,
        }
        assert result.free_memory_bytes == 1073741824
        assert result.workspace_free_bytes == 20 * 1024**3
        assert result.tmpdir_executable is True
        # Each namespace need by its own direct check, with a short timeout.
        assert [cmd for cmd, _ in probe_env.calls if cmd[0] == "unshare"] == [
            ["unshare", "-m", "true"],
            ["unshare", "-U", "true"],
        ]
        for _, kw in probe_env.calls:
            assert kw["timeout"] == rna.PROBE_TIMEOUT_S
        # exec-tmp is a real exec test: one script, written into TMPDIR,
        # run, and deleted again.
        script = os.path.join(probe_env.tmpdir, rna.EXEC_TMP_SCRIPT)
        assert [cmd for cmd, _ in probe_env.calls if cmd[0] != "unshare"] == [[script]]
        with pytest.raises(FileNotFoundError):
            os.stat(script)

    def test_every_need_reported_absent(self, probe_env):
        probe_env.state["returncode"] = {"-m": 1, "-U": 1}
        probe_env.state["access"] = False
        probe_env.state["exists"] = False
        probe_env.state["mem"] = 0
        probe_env.state["disk"] = 0
        probe_env.state["raise"][os.path.join(probe_env.tmpdir, rna.EXEC_TMP_SCRIPT)] = (
            PermissionError("noexec mount")
        )
        result = rna.probe_runner()
        assert set(result.needs) == {
            "mount-namespace",
            "user-namespace",
            "kvm",
            "fuse",
            "docker-socket",
            "exec-tmp",
        }
        assert all(present is False for present in result.needs.values())
        assert result.free_memory_bytes == 0
        assert result.workspace_free_bytes == 0
        assert result.tmpdir_executable is False

    def test_a_need_without_a_direct_check_is_absent(self, probe_env):
        # container-build, container-run and compose need a working container
        # daemon, not just a socket: the probe does not claim them.
        result = rna.probe_runner()
        for name in ("container-build", "container-run", "compose"):
            assert result.has(name) is False

    def test_a_timed_out_unshare_is_absent_not_a_crash(self, probe_env):
        probe_env.state["raise"]["-m"] = subprocess.TimeoutExpired("unshare", rna.PROBE_TIMEOUT_S)
        result = rna.probe_runner()
        assert result.needs["mount-namespace"] is False
        assert result.needs["user-namespace"] is True

    def test_a_missing_unshare_binary_is_absent_not_a_crash(self, probe_env):
        probe_env.state["raise"]["-m"] = FileNotFoundError("unshare")
        probe_env.state["raise"]["-U"] = FileNotFoundError("unshare")
        result = rna.probe_runner()
        assert result.needs["mount-namespace"] is False
        assert result.needs["user-namespace"] is False
        assert result.needs["kvm"] is True  # the device checks still ran

    def test_a_kvm_check_that_cannot_test_is_absent(self, probe_env):
        # The rule for every probe check: if it could not test, it reports
        # ABSENT (a failure), never present.
        probe_env.state["access_error"] = OSError("cannot stat /dev/kvm")
        result = rna.probe_runner()
        assert result.needs["kvm"] is False
        assert result.needs["docker-socket"] is True  # the other checks still ran

    def test_a_fuse_check_that_cannot_test_is_absent(self, probe_env):
        probe_env.state["exists_error"] = OSError("cannot stat /dev/fuse")
        result = rna.probe_runner()
        assert result.needs["fuse"] is False
        assert result.needs["kvm"] is True

    def test_a_docker_socket_check_that_cannot_test_is_absent(self, probe_env):
        probe_env.state["exists_error"] = OSError("cannot stat the socket")
        result = rna.probe_runner()
        assert result.needs["docker-socket"] is False
        assert result.needs["kvm"] is True

    def test_a_memory_reading_that_cannot_be_made_is_missing(self, probe_env, capsys):
        probe_env.state["mem"] = 0
        code = rna.main(["probe", "--require", "memory:1M"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: memory:1M" in capsys.readouterr().err

    def test_a_disk_reading_that_cannot_be_made_is_missing(self, probe_env, capsys):
        probe_env.state["disk"] = 0
        code = rna.main(["probe", "--require", "disk:1M"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:1M" in capsys.readouterr().err

    def test_the_exec_tmp_check_writes_runs_and_deletes_a_script(self, probe_env):
        # A REAL exec test, not an os.access on the directory (that passes
        # on a noexec mount): write a tiny executable shell script into
        # TMPDIR, run it with a short timeout, delete it.
        result = rna.probe_runner()
        assert result.tmpdir_executable is True
        script = os.path.join(probe_env.tmpdir, rna.EXEC_TMP_SCRIPT)
        assert [cmd for cmd, _ in probe_env.calls if cmd[0] != "unshare"] == [[script]]
        with pytest.raises(FileNotFoundError):
            os.stat(script)

    def test_a_planted_file_or_symlink_at_the_script_path_is_absent_and_untouched(
        self, probe_env, tmp_path
    ):
        # A shared TMPDIR: whatever already sits at the probe's path must not be
        # written through (a symlink would point the write at another file).
        target = tmp_path / "victim"
        target.write_text("keep\n")
        os.symlink(target, os.path.join(probe_env.tmpdir, rna.EXEC_TMP_SCRIPT))
        assert rna.probe_runner().has("exec-tmp") is False
        assert target.read_text() == "keep\n"

    def test_an_exec_tmp_that_cannot_run_is_absent(self, probe_env):
        # Any error of the real exec test is absent: a noexec-style
        # permission error, a timeout, a non-zero exit.
        script = os.path.join(probe_env.tmpdir, rna.EXEC_TMP_SCRIPT)
        for failure in (
            {script: PermissionError("noexec mount")},
            {script: subprocess.TimeoutExpired(script, rna.PROBE_TIMEOUT_S)},
        ):
            probe_env.state["raise"] = dict(failure)
            assert rna.probe_runner().tmpdir_executable is False
        probe_env.state["raise"] = {}
        probe_env.state["returncode"] = {script: 1}
        assert rna.probe_runner().tmpdir_executable is False

    def test_a_missing_tmpdir_is_absent(self, probe_env, monkeypatch, tmp_path):
        monkeypatch.setenv("TMPDIR", str(tmp_path / "no-such-dir"))
        assert rna.probe_runner().tmpdir_executable is False


class TestProbeCli:
    def test_require_names_every_missing_need(self, probe_env, capsys):
        probe_env.state["returncode"] = {"-m": 0, "-U": 1}
        probe_env.state["access"] = False
        probe_env.state["exists"] = False
        code = rna.main(["probe", "--require", "kvm,mount-namespace,fuse"])
        assert code == rna.REFUSAL_EXIT
        err = capsys.readouterr().err
        assert "missing: kvm" in err
        assert "missing: fuse" in err
        assert "missing: mount-namespace" not in err

    def test_require_all_present_exits_zero(self, probe_env, capsys):
        code = rna.main(
            ["probe", "--require", "kvm,fuse,docker-socket,mount-namespace,user-namespace"]
        )
        assert code == 0
        out = capsys.readouterr().out
        assert "have kvm" in out
        assert "free memory:" in out
        assert "tmpdir executable: yes" in out

    def test_an_unknown_need_is_bad_input(self, probe_env, capsys):
        code = rna.main(["probe", "--require", "kvm,widgets"])
        assert code == rna.BAD_INPUT_EXIT
        err = capsys.readouterr().err
        assert "unknown need 'widgets'" in err
        for name in rna.KNOWN_NEEDS:
            assert name in err

    def test_a_need_without_a_direct_check_is_missing(self, probe_env, capsys):
        code = rna.main(["probe", "--require", "container-build"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: container-build" in capsys.readouterr().err

    def test_require_memory_refuses_when_free_memory_is_below(self, probe_env, capsys):
        probe_env.state["mem"] = 1024**3  # 1G free is below 8G
        code = rna.main(["probe", "--require", "memory:8G"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: memory:8G" in capsys.readouterr().err

    def test_require_memory_admits_when_free_memory_is_above(self, probe_env, capsys):
        probe_env.state["mem"] = 9 * 1024**3
        code = rna.main(["probe", "--require", "memory:8G"])
        assert code == 0
        out = capsys.readouterr().out
        assert "have memory:8G" in out
        assert "free memory:" in out

    def test_require_disk_refuses_when_the_workspace_free_space_is_below(self, probe_env, capsys):
        probe_env.state["disk"] = 1024**3  # 1G free is below 20G
        code = rna.main(["probe", "--require", "disk:20G"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:20G" in capsys.readouterr().err

    def test_require_disk_admits_when_the_workspace_free_space_is_above(self, probe_env, capsys):
        probe_env.state["disk"] = 21 * 1024**3
        code = rna.main(["probe", "--require", "disk:20G"])
        assert code == 0
        out = capsys.readouterr().out
        assert "have disk:20G" in out
        assert "free disk on workspace:" in out

    def test_require_exec_tmp_when_the_runner_can_run_a_script(self, probe_env, capsys):
        code = rna.main(["probe", "--require", "exec-tmp"])
        assert code == 0
        assert "have exec-tmp" in capsys.readouterr().out

    def test_require_exec_tmp_refuses_when_the_runner_cannot(self, probe_env, capsys):
        probe_env.state["raise"][os.path.join(probe_env.tmpdir, rna.EXEC_TMP_SCRIPT)] = (
            PermissionError("noexec mount")
        )
        code = rna.main(["probe", "--require", "exec-tmp"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: exec-tmp" in capsys.readouterr().err

    def test_a_malformed_amount_is_bad_input(self, probe_env, capsys):
        for bad in ("memory", "memory:lots", "memory:0G", "disk", "disk:0M", "exec-tmp:8G"):
            code = rna.main(["probe", "--require", bad])
            assert code == rna.BAD_INPUT_EXIT, bad
            assert "malformed need" in capsys.readouterr().err


class TestWorkspaceDisk:
    def test_the_disk_check_measures_github_workspace_else_cwd(self, monkeypatch, tmp_path):
        seen = []

        def fake_disk_usage(path):
            seen.append(path)
            return SimpleNamespace(total=1, used=0, free=1234)

        monkeypatch.setattr(rna.shutil, "disk_usage", fake_disk_usage)
        monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
        assert rna._workspace_free_bytes() == 1234
        assert seen == [str(tmp_path)]
        monkeypatch.delenv("GITHUB_WORKSPACE")
        monkeypatch.setattr(rna.os, "getcwd", lambda: "/a/cwd")
        assert rna._workspace_free_bytes() == 1234
        assert seen == [str(tmp_path), "/a/cwd"]

    def test_a_workspace_that_cannot_be_measured_reads_as_zero(self, monkeypatch, tmp_path):
        # Fail closed: an unmeasurable workspace is 0 free bytes, never more.
        monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path / "no-such-dir"))
        assert rna._workspace_free_bytes() == 0


# --------------------------------------------------------------------------
# (c) the one text rule: a tool word counts only as the first word of a
# simple command
# --------------------------------------------------------------------------
# The two real jobs that started #398, as caller workflow steps: a
# build-smoke step and a build-and-deploy step. Named for what they are —
# no repository or job names.


_BUILD_SMOKE_STEP = (
    'docker build -t app:smoke .\ndocker run --rm --entrypoint python app:smoke -c "import app"'
)
_BUILD_AND_DEPLOY_STEP = 'docker build -t "$IMAGE" .\ndocker push "$IMAGE"'


class TestTheTwoCallerJobsFromTheIncident:
    def _smoke(self) -> str:
        return _block_wf(_BUILD_SMOKE_STEP)

    def _deploy(self) -> str:
        return _block_wf(_BUILD_AND_DEPLOY_STEP)

    def test_a_build_smoke_step_refuses_without_a_declaration_and_names_file_job_step_line(self):
        scan = rna.scan_workflow(self._smoke())
        assert scan.checked
        assert scan.refused
        finding = scan.findings[0]
        assert (finding.job, finding.step, finding.line, finding.tool) == ("work", 1, 5, "docker")
        message = rna.refusal_message(".github/workflows/ci.yml", scan.findings)
        for named in (".github/workflows/ci.yml", "'work'", "step 1", "line 5", "'docker'"):
            assert named in message

    def test_a_build_and_deploy_step_refuses_without_a_declaration_and_names_file_job_step_line(
        self,
    ):
        scan = rna.scan_workflow(self._deploy())
        assert scan.checked
        assert scan.refused
        finding = scan.findings[0]
        assert (finding.job, finding.step, finding.line, finding.tool) == ("work", 1, 5, "docker")
        message = rna.refusal_message(".github/workflows/ci.yml", scan.findings)
        for named in (".github/workflows/ci.yml", "'work'", "step 1", "line 5", "'docker'"):
            assert named in message

    def test_the_needs_the_pool_cannot_give_refuse_at_check_declared_and_the_scan(self):
        # RUNNER_POOL_DECLARES_NEEDS=container-build,container-run: both
        # layers refuse. The declaration itself is a need the pool can't
        # give (check_declared, before any lease), and the scan still finds
        # the tool's third need undeclared.
        declared = ("container-build", "container-run")
        decision = rna.check_declared(declared)
        assert not decision.admitted
        assert "the runner pool can't give 'container-build'" in decision.reason
        for text in (self._smoke(), self._deploy()):
            scan = rna.scan_workflow(text, frozenset(declared))
            assert scan.checked
            assert scan.refused
            assert scan.findings[0].tool == "docker"


class TestToolUses:
    @pytest.mark.parametrize(
        ("text", "tools"),
        [
            ("docker build .", ("docker",)),
            ("sudo docker run x", ("docker",)),
            ("FOO=1 podman build .", ("podman",)),
            ("FOO=1 sudo nohup podman build .", ("podman",)),
            ("sudo FOO=1 docker run x", ("docker",)),
            ("cd x && docker compose up", ("docker",)),
            ("echo hi | unshare -m true", ("unshare",)),
            ("buildah bud -t app .", ("buildah",)),
            ("docker-compose -f prod.yaml up", ("docker-compose",)),
            ("time podman-compose up", ("podman-compose",)),
            ("docker build . && docker run x", ("docker",)),
            ("pytest -q", ()),
            ("python3 scripts/podman_x.py", ()),
            ("tar -cf podman-guest.tar x", ()),
            ('echo "docker run"', ()),
            ('--dir "$RUNNER_TEMP/podman-x"', ()),
            ("# docker build", ()),
            ("SHA=$(git rev-parse HEAD)", ()),
        ],
    )
    def test_only_a_first_word_tool_counts(self, text, tools):
        assert rna.tool_uses(text) == tools


class TestScanWorkflow:
    @pytest.mark.parametrize(
        "cmd",
        [
            "docker build .",
            "sudo docker run x",
            "FOO=1 podman build .",
            "cd x && docker compose up",
            "echo hi | unshare -m true",
        ],
    )
    def test_a_first_word_tool_refuses_without_a_declaration_and_admits_with_it(self, cmd):
        text = _wf(cmd)
        scan = rna.scan_workflow(text)
        assert scan.checked
        assert scan.refused
        finding = scan.findings[0]
        assert finding.job == "work"
        assert finding.step == 1
        assert finding.line == 4
        # Declaring every need of the tool admits.
        assert rna.scan_workflow(text, frozenset(finding.needs)).findings == ()

    @pytest.mark.parametrize(
        "cmd",
        [
            "python3 scripts/podman_x.py",
            "tar -cf podman-guest.tar x",
            'echo "docker run"',
            '--dir "$RUNNER_TEMP/podman-x"',
            "SHA=$(git rev-parse HEAD)",
        ],
    )
    def test_a_tool_word_that_is_not_a_first_word_admits(self, cmd):
        scan = rna.scan_workflow(_wf(cmd))
        assert scan.checked
        assert scan.findings == ()

    def test_a_shell_comment_line_admits(self):
        scan = rna.scan_workflow('jobs:\n  work:\n    steps:\n      - run: "# docker build"\n')
        assert scan.checked
        assert scan.findings == ()

    def test_a_declaration_must_cover_every_need_of_the_tool(self):
        build = _wf("docker build .")
        assert rna.scan_workflow(build, frozenset({"container-build"})).findings
        assert (
            rna.scan_workflow(
                build, frozenset({"container-build", "container-run", "compose"})
            ).findings
            == ()
        )
        ns = _wf("echo hi | unshare -m true")
        assert rna.scan_workflow(ns, frozenset({"mount-namespace"})).findings
        assert (
            rna.scan_workflow(ns, frozenset({"mount-namespace", "user-namespace"})).findings == ()
        )

    def test_every_job_step_and_line_is_named(self):
        text = (
            "jobs:\n"
            "  build:\n"
            "    steps:\n"
            "      - run: pytest -q\n"
            "      - run: docker build -t app .\n"
            "      - run: podman run --rm app\n"
            "  ns:\n"
            "    steps:\n"
            "      - run: unshare -m make-ns.sh\n"
        )
        scan = rna.scan_workflow(text)
        assert scan.refused
        assert scan.findings == (
            rna.ToolUse(
                job="build", step=2, line=5, tool="docker", needs=rna.TOOL_NEEDS["docker"]
            ),
            rna.ToolUse(
                job="build", step=3, line=6, tool="podman", needs=rna.TOOL_NEEDS["podman"]
            ),
            rna.ToolUse(job="ns", step=1, line=9, tool="unshare", needs=rna.TOOL_NEEDS["unshare"]),
        )

    def test_a_run_list_scans_each_command(self):
        text = (
            "jobs:\n  work:\n    steps:\n"
            "      - run:\n"
            "          - pytest -q\n"
            "          - docker run x\n"
        )
        scan = rna.scan_workflow(text)
        assert scan.findings == (
            rna.ToolUse(job="work", step=1, line=6, tool="docker", needs=rna.TOOL_NEEDS["docker"]),
        )

    def test_the_refusal_names_file_job_step_line_and_the_remedy(self):
        scan = rna.scan_workflow(_wf("docker build ."))
        message = rna.refusal_message(".github/workflows/ci.yml", scan.findings)
        assert ".github/workflows/ci.yml" in message
        assert "'work'" in message
        assert "step 1" in message
        assert "line 4" in message
        assert "declare it (RUNNER_POOL_DECLARES_NEEDS) or run it on ubuntu-latest" in message

    def test_printed_job_ids_escape_control_chars(self):
        text = 'jobs:\n  "work\\n2":\n    steps:\n      - run: docker build -t app .\n'
        scan = rna.scan_workflow(text)
        assert scan.refused
        message = rna.refusal_message("ci.yml", scan.findings)
        assert "\n" not in message
        assert "\\x0a" in message

    def test_a_backslash_newline_continuation_still_refuses(self):
        for cmd, tool in (
            ("docker \\\nbuild -t app .", "docker"),
            ("podman \\\nrun --rm app", "podman"),
            ("unshare \\\n-m true", "unshare"),
        ):
            scan = rna.scan_workflow(_block_wf(cmd))
            assert scan.checked, cmd
            assert scan.refused, cmd
            assert scan.findings[0].tool == tool, cmd


# Kept from the old suite: its BLOCK cases where a tool word IS the first
# word of a simple command (the old need names collapsed into the tool;
# the deleted old BLOCK cases are listed in the commit message).
@pytest.mark.parametrize(
    ("cmd", "tool"),
    [
        ("docker build -t app .", "docker"),
        ("docker buildx build --load .", "docker"),
        ("docker buildx bake -f compose.yaml", "docker"),
        ("docker image build -t app .", "docker"),
        ("docker container run --rm app", "docker"),
        ("docker --context x build -t app .", "docker"),
        ("docker -H h run --rm app", "docker"),
        ("podman --root /x build -t app .", "podman"),
        ("docker buildx --builder b build .", "docker"),
        ("docker compose start", "docker"),
        ("docker compose build", "docker"),
        ("docker-compose start", "docker-compose"),
        ("docker build --isolation=chroot -t app .", "docker"),
        ("podman build -t app .", "podman"),
        ("buildah bud -t app .", "buildah"),
        ("buildah build -t app .", "buildah"),
        ("docker run --rm app", "docker"),
        ("podman run -it alpine", "podman"),
        ("docker compose up -d", "docker"),
        ("docker-compose -f prod.yaml up", "docker-compose"),
        ("podman compose up", "podman"),
        ("podman-compose up", "podman-compose"),
        ("unshare -m true", "unshare"),
        ("unshare -U id", "unshare"),
        ("unshare --mount sh", "unshare"),
        ("sudo docker  build -t x .", "docker"),
        ("echo 'done' && docker run --rm app", "docker"),
        ('echo "ok"; docker image build .', "docker"),
        ("TAG=${GITHUB_REF##*/} && docker build -t app .", "docker"),
        ("pip install git+https://host/x.git#egg=x && docker run app", "docker"),
        ("docker compose -f x.yml up", "docker"),
        ("docker -f Dockerfile build .", "docker"),
        ("docker --context build build -t app .", "docker"),
        ("podman --root /x run --rm app", "podman"),
        ('docker compose -f "docker-compose.ci.yml" up -d', "docker"),
        ('docker compose -f "$COMPOSE_FILE" up -d', "docker"),
        ('docker compose --profile "ci" up', "docker"),
        ('docker --context "$CTX" build -t app .', "docker"),
        ("podman --root '$R' build .", "podman"),
        ('docker compose --profile="ci" up', "docker"),
        ('docker compose "--file=$F" up -d', "docker"),
        ('docker compose "--profile=ci" up', "docker"),
        ('docker "--context=$CTX" build .', "docker"),
    ],
)
def test_kept_from_the_old_suite_a_first_word_tool_is_still_refused(cmd, tool):
    scan = rna.scan_workflow(_wf(cmd))
    assert scan.checked
    assert scan.refused
    assert scan.findings[0].tool == tool


# --------------------------------------------------------------------------
# Kept from today: the path check, the parse caps, the escaping, and the
# CLI with the same exit codes (3 refused, 2 bad input, 0 otherwise).
# --------------------------------------------------------------------------


class TestNotChecked:
    @pytest.mark.parametrize(
        "text",
        [
            "",
            "   \n",
            "just a string",
            "- a\n- b\n",
            "on: {}\n",
            "jobs: [unclosed",
            "jobs:\n  work: 42\n",
            "x: 2026-13-45\n",
        ],
    )
    def test_unusable_text_is_not_checked(self, text):
        scan = rna.scan_workflow(text)
        assert not scan.checked
        assert scan.not_checked_reason

    def test_merge_keys_are_refused_before_any_expansion(self):
        scan = rna.scan_workflow("a: &x {b: 1, c: 2}\nm: <<: [*x, *x]\n")
        assert not scan.checked
        assert "merge key" in scan.not_checked_reason

    def test_oversized_text_is_not_checked(self):
        scan = rna.scan_workflow("a: 1\n" + "# padding line\n" * 300_000)
        assert not scan.checked
        assert "too large" in scan.not_checked_reason

    def test_deep_nesting_is_not_checked(self):
        scan = rna.scan_workflow("x: " + "[" * 3000)
        assert not scan.checked

    def test_python_tags_are_not_checked_and_execute_nothing(self, tmp_path):
        # Pins yaml.safe_load: under an unsafe loader this tag would create
        # the marker file, and the test fails.
        marker = tmp_path / "pwned"
        scan = rna.scan_workflow(f'x: !!python/object/apply:os.system ["touch {marker}"]\n')
        assert not scan.checked
        assert not marker.exists()


class TestWorkflowPath:
    @pytest.mark.parametrize(
        "path",
        [
            ".github/workflows/ci.yml",
            ".github/workflows/ci.yaml",
            ".github/workflows/a_b-c.d9.yml",
        ],
    )
    def test_accepts_single_segment_workflow_files(self, path):
        assert rna.validate_workflow_path(path) is None

    @pytest.mark.parametrize(
        ("path", "reason"),
        [
            (None, "no path given"),
            ("ci.yml", "not under .github/workflows/"),
            (".github/workflows/ci", "does not end in .yml or .yaml"),
            (".github/workflows/sub/ci.yml", "not a single file"),
            (".github/workflows/../ci.yml", "contains '..'"),
            (".github\\workflows\\ci.yml", "backslash"),
            (".github/workflows/%2e%2e.yml", "outside [A-Za-z0-9_.-]"),
            (".github/workflows/ci\x1b.yml", "control or non-ASCII"),
            (".github/workflows/-ci.yml", "starts with a hyphen"),
        ],
    )
    def test_rejects_everything_else(self, path, reason):
        bad = rna.validate_workflow_path(path)
        assert bad is not None
        assert reason in bad
        # The reason names the shape, never the input value.
        assert (path or "N/A") not in bad


class TestCli:
    def test_workflow_mode_refuses_with_the_reason(self, tmp_path, capsys, monkeypatch):
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        fixture = tmp_path / "ci.yml"
        fixture.write_text(_wf("docker build ."), encoding="utf-8")
        out = tmp_path / "gh_output"
        monkeypatch.setenv("GITHUB_OUTPUT", str(out))
        code = rna.main(
            ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
        )
        assert code == rna.REFUSAL_EXIT
        err = capsys.readouterr().err
        assert "REFUSED at admission" in err
        assert "'work'" in err
        assert "declare it (RUNNER_POOL_DECLARES_NEEDS) or run it on ubuntu-latest" in err
        assert out.read_text() == "failure_reason=JOB_REQUIRES_NAMESPACES\n"

    def test_workflow_mode_a_declared_need_admits(self, tmp_path, capsys, monkeypatch):
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        fixture = tmp_path / "ci.yml"
        fixture.write_text(_wf("docker build ."), encoding="utf-8")
        monkeypatch.setenv(rna.DECLARES_NEEDS_ENV, "container-build, container-run, compose")
        code = rna.main(
            ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
        )
        assert code == 0
        lowered = capsys.readouterr().out.lower()
        for word in ("admitted", "passed", "safe"):
            assert word not in lowered

    def test_workflow_mode_text_from_env(self, monkeypatch):
        monkeypatch.delenv(rna.WORKFLOW_PATH_ENV, raising=False)
        monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, _wf("docker build ."))
        assert rna.main(["--workflow-path", ".github/workflows/ci.yaml"]) == rna.REFUSAL_EXIT

    def test_workflow_mode_not_checked_lines(self, capsys, monkeypatch):
        monkeypatch.delenv(rna.WORKFLOW_PATH_ENV, raising=False)
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        assert rna.main([]) == 0
        assert rna.main(["--workflow-path", ".github/workflows/../../etc/passwd"]) == 0
        out = capsys.readouterr().out
        lines = [line for line in out.splitlines() if line]
        assert len(lines) == 2, out
        for line in lines:
            assert line.startswith("NOT CHECKED"), line
            assert ".github/workflows/../../etc/passwd" not in line
