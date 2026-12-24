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
  leading VAR=value words and launchers such as sudo, env and timeout. A tool
  word anywhere else (a path, a file name, an argument, a quoted string) never
  counts. What a step runs must be literal: an expansion there is NOT CHECKED.
  The rule is a hint and can miss a need (a tool inside a script); the
  in-lease probe is the proof.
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
        "device_open_error": {},
        "socket_connect_error": None,
        "mem": 1073741824,
        "disk": 20 * 1024**3,
    }
    calls: list = []

    def fake_run(cmd, **kw):
        calls.append((list(cmd), kw))
        # unshare is keyed by its flag; the exec-tmp script by its name prefix.
        key = cmd[1] if len(cmd) > 1 and cmd[0] == "unshare" else cmd[0]
        if os.path.basename(key).startswith(rna.EXEC_TMP_SCRIPT):
            key = rna.EXEC_TMP_SCRIPT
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

    # A device that exists but refuses open(O_RDWR), and a docker socket
    # file with no listener: the direct checks must read them as absent.
    real_open = os.open
    real_close = os.close
    fake_fds: set = set()

    def fake_open(path, flags, *a, **k):
        if path in (rna.KVM_DEVICE, rna.FUSE_DEVICE):
            # Read and write: a weaker open succeeds on a device it cannot use.
            assert flags == os.O_RDWR
        if path in state["device_open_error"]:
            raise state["device_open_error"][path]
        if path in (rna.KVM_DEVICE, rna.FUSE_DEVICE):
            fake_fds.add(1000)
            return 1000
        return real_open(path, flags, *a, **k)

    def fake_close(fd):
        if fd in fake_fds:
            return
        real_close(fd)

    class _fake_socket:
        def __init__(self, family, type_):
            assert (family, type_) == (rna.socket.AF_UNIX, rna.socket.SOCK_STREAM)
            self.timeout = None

        def settimeout(self, timeout):
            self.timeout = timeout

        def connect(self, address):
            assert address == rna.DOCKER_SOCKET
            assert self.timeout == rna.PROBE_TIMEOUT_S  # set before the connect
            if state["socket_connect_error"] is not None:
                raise state["socket_connect_error"]

        def close(self):
            pass

    monkeypatch.setattr("subprocess.run", fake_run)
    monkeypatch.setattr("os.access", fake_access)
    monkeypatch.setattr("os.path.exists", fake_exists)
    monkeypatch.setattr(rna.os, "open", fake_open)
    monkeypatch.setattr(rna.os, "close", fake_close)
    if hasattr(rna, "socket"):
        monkeypatch.setattr(rna.socket, "socket", _fake_socket)
    monkeypatch.setattr(rna, "_free_memory_bytes", lambda: state["mem"])
    monkeypatch.setattr(rna, "_workspace_free_bytes", lambda: state["disk"], raising=False)
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    return SimpleNamespace(state=state, calls=calls, tmpdir=str(tmp_path))


def _exec_scripts(probe_env) -> list[str]:
    """The exec-tmp scripts the probes ran, in order."""
    return [cmd[0] for cmd, _ in probe_env.calls if cmd[0] != "unshare"]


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

    def test_an_amount_longer_than_twelve_digits_is_malformed(self):
        # Beyond twelve digits the amount cannot be a real lease size; an
        # int() past the digit limit would crash, so this is malformed, not 0.
        assert rna.parse_amount("9" * 13 + "G") is None
        assert rna.parse_amount("1" + "0" * 4999 + "G") is None
        assert rna.parse_amount("9" * 12 + "G") == int("9" * 12) * 1024**3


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
        (script,) = _exec_scripts(probe_env)
        assert os.path.dirname(script) == probe_env.tmpdir
        assert os.listdir(probe_env.tmpdir) == []

    def test_every_need_reported_absent(self, probe_env):
        probe_env.state["returncode"] = {"-m": 1, "-U": 1}
        probe_env.state["device_open_error"] = {
            rna.KVM_DEVICE: PermissionError("device cgroup denies open"),
            rna.FUSE_DEVICE: PermissionError("device cgroup denies open"),
        }
        probe_env.state["socket_connect_error"] = ConnectionRefusedError("no docker daemon")
        probe_env.state["mem"] = 0
        probe_env.state["disk"] = 0
        probe_env.state["raise"][rna.EXEC_TMP_SCRIPT] = PermissionError("noexec mount")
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

    def test_a_kvm_device_that_exists_but_will_not_open_is_absent(self, probe_env):
        # The rule for every probe check: if it could not test, it reports
        # ABSENT (a failure), never present. A device that exists (a stat
        # says so) but refuses open(O_RDWR) is absent.
        probe_env.state["device_open_error"][rna.KVM_DEVICE] = PermissionError("device cgroup")
        result = rna.probe_runner()
        assert result.needs["kvm"] is False
        assert result.needs["docker-socket"] is True  # the other checks still ran

    def test_a_fuse_device_that_exists_but_will_not_open_is_absent(self, probe_env):
        probe_env.state["device_open_error"][rna.FUSE_DEVICE] = PermissionError("mode 000")
        result = rna.probe_runner()
        assert result.needs["fuse"] is False
        assert result.needs["kvm"] is True

    def test_a_docker_socket_file_with_no_listener_is_absent(self, probe_env):
        # The socket file exists (a leftover); the connect must be the test.
        probe_env.state["socket_connect_error"] = ConnectionRefusedError("no docker daemon")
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
        # With a lease size given, so the failed reading alone makes it missing.
        code = rna.main(["probe", "--require", "disk:1M", "--lease-storage", "500G"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:1M" in capsys.readouterr().err

    def test_the_exec_tmp_check_writes_runs_and_deletes_a_script(self, probe_env):
        # A REAL exec test, not an os.access on the directory (that passes
        # on a noexec mount): write a tiny executable shell script into
        # TMPDIR, run it with a short timeout, delete it.
        result = rna.probe_runner()
        assert result.tmpdir_executable is True
        (script,) = _exec_scripts(probe_env)
        assert os.path.dirname(script) == probe_env.tmpdir
        assert os.listdir(probe_env.tmpdir) == []

    def test_each_probe_runs_its_own_script_name(self, probe_env):
        assert rna.probe_runner().tmpdir_executable is True
        assert rna.probe_runner().tmpdir_executable is True
        first, second = _exec_scripts(probe_env)
        assert first != second
        assert os.listdir(probe_env.tmpdir) == []

    def test_the_exec_tmp_script_is_executable_and_says_exit_zero(self, probe_env, monkeypatch):
        # The pinned shape of the real exec test: the script that is run must
        # be the one written, 0700 (never 0600), with a shebang and exit 0.
        seen = {}
        inner = rna.subprocess.run

        def spy_run(cmd, **kw):
            if cmd[0] != "unshare":
                seen["mode"] = os.stat(cmd[0]).st_mode & 0o777
                with open(cmd[0], encoding="ascii") as fh:
                    seen["content"] = fh.read()
            return inner(cmd, **kw)

        monkeypatch.setattr(rna.subprocess, "run", spy_run)
        assert rna.probe_runner().tmpdir_executable is True
        assert seen["mode"] == 0o700
        assert seen["content"] == "#!/bin/sh\nexit 0\n"

    def test_a_missing_tmpdir_is_absent_not_a_crash(self, probe_env, monkeypatch):
        def no_tempdir():
            raise OSError("no usable temp directory")

        monkeypatch.delenv("TMPDIR", raising=False)
        monkeypatch.setattr(rna.tempfile, "gettempdir", no_tempdir)
        result = rna.probe_runner()
        assert result.tmpdir_executable is False

    def test_a_missing_tmpdir_is_absent(self, probe_env, monkeypatch, tmp_path):
        monkeypatch.setenv("TMPDIR", str(tmp_path / "no-such-dir"))
        assert rna.probe_runner().tmpdir_executable is False

    @pytest.mark.parametrize("kind", ["file", "symlink"])
    def test_a_leftover_script_blocks_no_later_probe_and_is_untouched(
        self, probe_env, tmp_path, kind
    ):
        # A killed probe can leave its script in a reused TMPDIR, and a shared
        # one can hold a planted file: neither makes a later probe fail, and
        # neither is written through (a symlink would point the write at
        # another file).
        leftover = tmp_path / rna.EXEC_TMP_SCRIPT
        target = tmp_path / "victim" if kind == "symlink" else leftover
        target.write_text("keep\n")
        if kind == "symlink":
            leftover.symlink_to(target)
        before = sorted(os.listdir(probe_env.tmpdir))
        assert rna.probe_runner().has("exec-tmp") is True
        assert rna.probe_runner().has("exec-tmp") is True
        assert target.read_text() == "keep\n"
        assert leftover.is_symlink() is (kind == "symlink")
        assert sorted(os.listdir(probe_env.tmpdir)) == before

    def test_an_exec_tmp_that_cannot_run_is_absent(self, probe_env):
        # Any error of the real exec test is absent: a noexec-style
        # permission error, a timeout, a non-zero exit. The script is removed
        # each time.
        script = rna.EXEC_TMP_SCRIPT
        for failure in (
            {script: PermissionError("noexec mount")},
            {script: subprocess.TimeoutExpired(script, rna.PROBE_TIMEOUT_S)},
        ):
            probe_env.state["raise"] = dict(failure)
            assert rna.probe_runner().tmpdir_executable is False
            assert os.listdir(probe_env.tmpdir) == []
        probe_env.state["raise"] = {}
        probe_env.state["returncode"] = {script: 1}
        assert rna.probe_runner().tmpdir_executable is False
        assert os.listdir(probe_env.tmpdir) == []


class TestFreeMemoryBytes:
    """The REAL _free_memory_bytes against fake /proc and cgroup files: the
    host's free memory is NOT the lease's memory; the cgroup limit headroom
    (v2 memory.max - memory.current, else v1) bounds it."""

    def _fake_paths(self, monkeypatch, tmp_path, **contents):
        for const in (
            "MEMINFO_PATH",
            "CGROUP_V2_MEMORY_MAX",
            "CGROUP_V2_MEMORY_CURRENT",
            "CGROUP_V1_MEMORY_LIMIT",
            "CGROUP_V1_MEMORY_USAGE",
        ):
            path = tmp_path / const
            if const in contents:
                path.write_text(contents[const])
            monkeypatch.setattr(rna, const, str(path))

    def test_no_visible_cgroup_limit_reads_as_zero(self, monkeypatch, tmp_path):
        # Without a limit file the lease's memory is unknown: 0 (missing),
        # never the host's MemAvailable (200 GiB here).
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemTotal: 268435456 kB\nMemAvailable: 209715200 kB\n",
        )
        assert rna._free_memory_bytes() == 0

    def test_a_cgroup_v2_limit_bounds_the_host_free_memory(self, monkeypatch, tmp_path):
        # The host shows 97 GiB free; the lease cgroup allows 16 GiB and
        # already uses 14 GiB: the probe may report at most 2 GiB.
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemAvailable: 100000000 kB\n",
            CGROUP_V2_MEMORY_MAX="17179869184\n",  # 16 GiB
            CGROUP_V2_MEMORY_CURRENT="15155555328\n",  # 14 GiB used
        )
        assert rna._free_memory_bytes() == 17179869184 - 15155555328

    def test_a_cgroup_max_means_no_limit(self, monkeypatch, tmp_path):
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemAvailable: 12345 kB\n",
            CGROUP_V2_MEMORY_MAX="max\n",
            CGROUP_V2_MEMORY_CURRENT="1 kB\n",
        )
        assert rna._free_memory_bytes() == 12345 * 1024

    def test_a_cgroup_v1_limit_bounds_the_host_free_memory(self, monkeypatch, tmp_path):
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemAvailable: 100000000 kB\n",
            CGROUP_V1_MEMORY_LIMIT="8589934592\n",  # 8 GiB
            CGROUP_V1_MEMORY_USAGE="4294967296\n",  # 4 GiB used
        )
        assert rna._free_memory_bytes() == 8589934592 - 4294967296

    def test_a_visible_but_unparseable_cgroup_limit_reads_as_zero(self, monkeypatch, tmp_path):
        # A cgroup file that exists but cannot be parsed is 0, not unlimited.
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemAvailable: 12345 kB\n",
            CGROUP_V2_MEMORY_MAX="garbage\n",
            CGROUP_V2_MEMORY_CURRENT="1024\n",
        )
        assert rna._free_memory_bytes() == 0

    def test_a_limit_below_current_reads_as_zero(self, monkeypatch, tmp_path):
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemAvailable: 12345 kB\n",
            CGROUP_V2_MEMORY_MAX="1024\n",
            CGROUP_V2_MEMORY_CURRENT="2048\n",
        )
        assert rna._free_memory_bytes() == 0

    def test_a_malformed_meminfo_line_reads_as_zero(self, monkeypatch, tmp_path):
        # 'MemAvailable:' with no number is a malformed line: 0, never a crash.
        # The cgroup headroom is visible, so the 0 comes from meminfo.
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemTotal: 1 kB\nMemAvailable:\n",
            CGROUP_V2_MEMORY_MAX="17179869184\n",
            CGROUP_V2_MEMORY_CURRENT="0\n",
        )
        assert rna._free_memory_bytes() == 0

    def test_a_meminfo_without_mem_available_reads_as_zero(self, monkeypatch, tmp_path):
        self._fake_paths(
            monkeypatch,
            tmp_path,
            MEMINFO_PATH="MemTotal: 1 kB\n",
            CGROUP_V2_MEMORY_MAX="17179869184\n",
            CGROUP_V2_MEMORY_CURRENT="0\n",
        )
        assert rna._free_memory_bytes() == 0


class TestProbeCli:
    def test_require_names_every_missing_need(self, probe_env, capsys):
        probe_env.state["returncode"] = {"-m": 0, "-U": 1}
        probe_env.state["device_open_error"] = {
            rna.KVM_DEVICE: PermissionError("device cgroup denies open"),
            rna.FUSE_DEVICE: PermissionError("device cgroup denies open"),
        }
        probe_env.state["socket_connect_error"] = ConnectionRefusedError("no docker daemon")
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
        code = rna.main(["probe", "--require", "disk:20G", "--lease-storage", "500G"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:20G" in capsys.readouterr().err

    def test_require_disk_admits_when_the_workspace_free_space_is_above(self, probe_env, capsys):
        probe_env.state["disk"] = 21 * 1024**3
        code = rna.main(["probe", "--require", "disk:20G", "--lease-storage", "500G"])
        assert code == 0
        out = capsys.readouterr().out
        assert "have disk:20G" in out
        assert "free disk on workspace:" in out


class TestLeaseStorage:
    """The disk probe is the SMALLER of the workspace free space and the
    lease's storage size: the filesystem behind the workspace may be the
    node's, not the lease's. No size given (or unreadable) = disk missing."""

    def test_disk_is_bounded_by_the_lease_storage(self, probe_env, capsys, monkeypatch):
        monkeypatch.delenv(rna.LEASE_STORAGE_ENV, raising=False)
        probe_env.state["disk"] = 500 * 1024**3  # the node shows 500 GB free
        code = rna.main(["probe", "--require", "disk:200G", "--lease-storage", "30G"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:200G" in capsys.readouterr().err

    def test_disk_admits_when_workspace_and_lease_are_above(self, probe_env, capsys, monkeypatch):
        monkeypatch.delenv(rna.LEASE_STORAGE_ENV, raising=False)
        probe_env.state["disk"] = 500 * 1024**3
        code = rna.main(["probe", "--require", "disk:200G", "--lease-storage", "300G"])
        assert code == 0
        assert "have disk:200G" in capsys.readouterr().out

    def test_the_lease_storage_env_var_is_read(self, probe_env, capsys, monkeypatch):
        monkeypatch.setenv(rna.LEASE_STORAGE_ENV, "30G")
        probe_env.state["disk"] = 500 * 1024**3
        code = rna.main(["probe", "--require", "disk:200G"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:200G" in capsys.readouterr().err

    def test_disk_is_missing_without_a_lease_storage(self, probe_env, capsys, monkeypatch):
        monkeypatch.delenv(rna.LEASE_STORAGE_ENV, raising=False)
        probe_env.state["disk"] = 500 * 1024**3
        code = rna.main(["probe", "--require", "disk:1M"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:1M" in capsys.readouterr().err

    def test_a_malformed_lease_storage_reads_as_missing(self, probe_env, capsys, monkeypatch):
        monkeypatch.setenv(rna.LEASE_STORAGE_ENV, "lots")
        probe_env.state["disk"] = 500 * 1024**3
        code = rna.main(["probe", "--require", "disk:1M"])
        assert code == rna.REFUSAL_EXIT
        assert "missing: disk:1M" in capsys.readouterr().err

    def test_require_exec_tmp_when_the_runner_can_run_a_script(self, probe_env, capsys):
        code = rna.main(["probe", "--require", "exec-tmp"])
        assert code == 0
        assert "have exec-tmp" in capsys.readouterr().out

    def test_require_exec_tmp_refuses_when_the_runner_cannot(self, probe_env, capsys):
        probe_env.state["raise"][rna.EXEC_TMP_SCRIPT] = PermissionError("noexec mount")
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

    def test_a_deleted_cwd_reads_as_zero_not_a_crash(self, monkeypatch):
        # The working directory is gone: getcwd raises; the probe reads 0.
        monkeypatch.delenv("GITHUB_WORKSPACE", raising=False)

        def no_cwd():
            raise OSError("the working directory was deleted")

        monkeypatch.setattr(rna.os, "getcwd", no_cwd)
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

    @pytest.mark.parametrize(
        ("text", "tools"),
        [
            # a single '&' (not 2>&1, >&, &>) and '|&' start a new command
            ("./server & docker build .", ("docker",)),
            ("sleep 1 & unshare -m true", ("unshare",)),
            ("echo hi |& docker build .", ("docker",)),
            (">file & docker build .", ("docker",)),
            # a quoted VAR=value may hold spaces; the command follows
            ('BUILD_ARGS="a b" docker build .', ("docker",)),
            ("BUILD_ARGS='a b' podman build .", ("podman",)),
            # shell metachars and control words before the first word
            ("( docker build .", ("docker",)),
            ("{ docker build .", ("docker",)),
            ("! docker build .", ("docker",)),
            ("then docker build .", ("docker",)),
            ("while true; do docker build .; done", ("docker",)),
            # launcher option words (and, for env, VAR=value words) are skipped
            ("sudo -E docker build .", ("docker",)),
            ("env -i docker build .", ("docker",)),
            ("env FOO=1 docker build .", ("docker",)),
            ("env -i FOO=1 podman build .", ("podman",)),
            ("time -p podman build .", ("podman",)),
            ("nohup docker build .", ("docker",)),
            ("exec docker run x", ("docker",)),
            ("command docker run x", ("docker",)),
            # the first word counts by its basename, leading backslash removed
            ("/usr/bin/docker build .", ("docker",)),
            ("/opt/podman/bin/podman build .", ("podman",)),
            ("\\docker build .", ("docker",)),
            # redirect forms containing '&' are not separators
            ("ls >&all docker build .", ()),
            ("echo x &> log && docker build .", ("docker",)),
            ("2>&1 docker build .", ()),
        ],
    )
    def test_command_starting_forms_count_their_tool(self, text, tools):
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
# CLI exit codes (3 refused, 2 bad input, 4 not checked, 0 otherwise).
# --------------------------------------------------------------------------


# A caller of the reusable runner pool: the job that calls it has `uses` and
# no steps; the work job needs it.
_POOL_JOB = "  pool:\n    uses: org/repo/.github/workflows/runner-pool.yml@v1\n"


def _build_job(cmd: str) -> str:
    return (
        "  build:\n"
        "    needs: pool\n"
        "    runs-on: ${{ fromJSON(needs.pool.outputs.runner-targets) }}\n"
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        f"      - run: {cmd}\n"
    )


def _scan_cli(monkeypatch, text: str) -> int:
    """The scan CLI's exit code for one workflow text, nothing declared."""
    monkeypatch.delenv(rna.DECLARES_NEEDS_ENV, raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, text)
    return rna.main(["--workflow-path", ".github/workflows/ci.yml"])


class TestPoolCallers:
    @pytest.mark.parametrize("pool_first", [True, False])
    def test_a_clean_pool_caller_is_checked(self, monkeypatch, capsys, pool_first):
        jobs = [_POOL_JOB, _build_job("pytest -q")]
        text = "jobs:\n" + "".join(jobs if pool_first else reversed(jobs))
        assert rna.scan_workflow(text).checked
        assert _scan_cli(monkeypatch, text) == 0
        assert "NOT CHECKED" not in capsys.readouterr().out

    @pytest.mark.parametrize("pool_first", [True, False])
    def test_a_pool_caller_that_builds_an_image_is_refused(self, monkeypatch, capsys, pool_first):
        jobs = [_POOL_JOB, _build_job("docker build .")]
        text = "jobs:\n" + "".join(jobs if pool_first else reversed(jobs))
        assert _scan_cli(monkeypatch, text) == 3
        assert "'build' step 2" in capsys.readouterr().err


class TestShellShapes:
    """just-akash-0pul: a tool that runs is found, a tool that is only text is
    not, and shell text that cannot be read is NOT CHECKED (exit 4)."""

    @pytest.mark.parametrize(
        ("text", "tool"),
        [
            # quoted and partly quoted assignments before the command
            ('IMAGE="$REPO":latest docker build .', "docker"),
            ('PATH="$HOME/bin":$PATH docker build .', "docker"),
            ('URL="http://h/?a&b" docker run x', "docker"),
            ('PATTERN="a|b" docker run x', "docker"),
            ('OPTS=--x="a b" docker build .', "docker"),
            ('MSG="a \\"b\\" c" docker build .', "docker"),
            ('ARGS=(--pull "a b") docker build .', "docker"),
            ('A[0]="a b" B+=c docker build .', "docker"),
            # launcher options that take a value
            ("sudo -u root docker build .", "docker"),
            ("sudo -Eu root docker build .", "docker"),
            ("sudo --user root -g wheel docker build .", "docker"),
            ("env -u FOO docker build .", "docker"),
            ("env -C /src --unset FOO A=1 docker build .", "docker"),
            ("exec -a name docker run x", "docker"),
            ("time -f %e -o log docker build .", "docker"),
            ("/usr/bin/env docker build .", "docker"),
            ("sudo -u root env -u FOO docker build .", "docker"),
            # subshells and groups
            ("(docker build .)", "docker"),
            ("(cd app; (podman build .))", "podman"),
            ("if (docker info); then echo up; fi", "docker"),
            ("!(docker info)", "docker"),
            ("time (docker build .)", "docker"),
            ('[[ "$a" == b ]] && (docker build .)', "docker"),
            # substitutions and expansions in an assignment, and what they run
            ("TAG=$(git rev-parse HEAD) docker build .", "docker"),
            ("TAG=`git rev-parse HEAD` docker build .", "docker"),
            ('TAG=$(git log -1 --format="%h (%s)") docker build .', "docker"),
            ("N=$((1 + 2)) docker build .", "docker"),
            ("TAG=${REF:-a b} docker build .", "docker"),
            ("TAG=${{ github.ref == 'a b' && 'x' || 'y' }} docker build .", "docker"),
            ("ID=$(docker ps -q)", "docker"),
            ("ID=`docker ps -q`", "docker"),
            ('echo "up: $(docker ps -q)"', "docker"),
            ("diff <(docker ps) old.txt", "docker"),
            # a redirection first
            (">log docker build .", "docker"),
            ("> log 2>err docker build .", "docker"),
            ('>"a b" docker build .', "docker"),
            ("<in docker load", "docker"),
            ("&>log docker build .", "docker"),
            # case arms
            ('case "$X" in a) docker build . ;; esac', "docker"),
            ('case "$X" in\n  a|b) ls ;;\n  (*) docker build . ;;\nesac', "docker"),
            ("a) docker build . ;;", "docker"),
            ("ID=$(case x in x) docker ps;; esac)", "docker"),
            # function bodies, and a loop header with parentheses
            ("f() { docker build .; }", "docker"),
            ("f () { docker build .; }", "docker"),
            ("function f { docker build .; }", "docker"),
            ("f() (docker build .)", "docker"),
            ("for ((i=0;i<3;i++)) do docker build .; done", "docker"),
            # a quoted command word is still the command
            ('"docker" build .', "docker"),
            # an apostrophe in a here-document opens no quote
            ("cat <<'EOF'\nit's text\nEOF\n(docker build .)", "docker"),
        ],
    )
    def test_a_tool_that_runs_is_refused(self, monkeypatch, text, tool):
        assert rna.tool_uses(text) == (tool,)
        assert _scan_cli(monkeypatch, _block_wf(text)) == 3

    @pytest.mark.parametrize(
        "text",
        [
            # separators inside quotes, comments and escapes
            'echo "ok; docker ps"',
            "echo 'a && docker ps'",
            'echo "a | docker b"',
            'echo "one\ndocker two"',
            'git commit -m "fix: x; docker y"',
            "echo ok # then; docker ps",
            "echo a\\; docker ps",
            'ssh host "cd x && docker ps"',
            'echo "${X:-a; docker b}"',
            # a quote is a plain character in a default, and quotes in a pattern
            'echo "${X:-it\'s}; docker ps"',
            "echo \"${X//$'\\n'/; docker }\"",
            "echo ${{ x || docker }}",
            # tests, arrays, option values, and a lookup that runs nothing
            "[[ $a == b || docker == $a ]]",
            "X=(a\ndocker\n) ls",
            "sudo -u docker ls",
            "env -u docker ls",
            "command -v docker",
            "command -v docker >/dev/null && echo yes",
            # a leading descriptor duplication hides nothing
            '>&2 echo "usage"',
        ],
    )
    def test_a_tool_that_is_only_text_is_admitted(self, monkeypatch, text):
        assert rna.tool_uses(text) == ()
        assert _scan_cli(monkeypatch, _block_wf(text)) == 0

    @pytest.mark.parametrize(
        "text",
        [
            # something that never closes, or closes nothing
            "echo 'never closed; docker ps",
            'echo "never closed',
            "(ls",
            "X=$(ls",
            "X=`ls",
            "X=${Y",
            "[[ a == b",
            "case $x in a) ls",
            "cat <<EOF\nnever ends",
            "echo ${{ never closed",
            "a) ls",
            "ls )",
            "ls >",
            # text that a shell may run, and names a tool
            'bash -c "cd x && docker build ."',
            "sh -c 'docker build .'",
            "sudo bash -c 'docker build .'",
            "eval 'docker build .'",
            "trap 'docker rm x' EXIT",
            "bash <<EOF\ndocker build .\nEOF",
            "cat <<EOF\ndocker build .\nEOF",
            "bash <<< 'docker build .'",
            # a command name that a variable decides
            "$SUDO docker build .",
            "${{ inputs.sudo }} docker build .",
            "${TOOL:-docker} build .",
            # a command name that a substitution or a GitHub expression decides
            "$(command -v docker) build .",
            '"$(which podman || which docker)" build .',
            "`which docker` build .",
            "${{ inputs.engine || 'docker' }} build .",
            "\"${{ inputs.engine || 'docker' }}\" build .",
            "sudo $(command -v docker) build .",
            "/usr/bin/$(echo docker) build .",
            # text given to a shell that another command starts
            "timeout 60 bash -c 'cd x && docker build .'",
            "xargs -I{} sh -c 'cd {} && docker build .'",
            "su - runner -c 'cd x && docker build .'",
            "nice -n 5 bash -c 'docker build .'",
            "flock /tmp/lock /bin/sh -c 'docker build .'",
            "find . -name x -exec sh -c 'docker build .' \\;",
            # shapes with two readings, or an option with an unknown value
            "((docker build .) && ls)",
            "X=$((docker ps) | wc -l)",
            "ls @(a|docker) x",
            "2>&1 docker build .",
            ">&2 sudo docker ps",
            ">&2 bash -c 'docker ps'",
            "sudo --frob x ls",
            'env -S "docker run x"',
            # nested past the bound
            "$(" * 1000,
            "${" * 50,
            "((" * 1000,
            "$((" * 500,
            '"$(' * 500,
        ],
    )
    def test_text_that_cannot_be_read_is_not_checked(self, monkeypatch, capsys, text):
        assert _scan_cli(monkeypatch, _block_wf(text)) == 4
        assert "NOT CHECKED: job 'work' step 1 " in capsys.readouterr().out

    def test_a_declared_tool_beside_unreadable_text_is_not_checked(self):
        text = _block_wf("docker build .\necho 'never closed")
        assert rna.scan_workflow(text).refused
        assert not rna.scan_workflow(text, frozenset(rna.TOOL_NEEDS["docker"])).checked


class TestShellShapesAlreadyRead:
    """Shapes the rule read correctly before just-akash-0pul, kept so."""

    @pytest.mark.parametrize(
        "text",
        [
            "A='x y'z B=\"p q\"r docker build .",
            "sudo \\\n  docker build .",
            "docker build .\necho 'never closed",
        ],
    )
    def test_a_tool_that_runs_is_refused(self, monkeypatch, text):
        assert rna.tool_uses(text) == ("docker",)
        assert _scan_cli(monkeypatch, _block_wf(text)) == 3

    @pytest.mark.parametrize(
        "text",
        [
            'URL="http://h/?a&docker" curl x',
            'echo "it is (docker)"',
            "ls > docker",
            "[[ $a =~ ^(x|docker)$ ]] && ls",
            "[[ $v =~ ^v([0-9]+)$ ]] && ls",
            "case docker in docker) ls;; esac",
            "case $x in\n  docker) ls;;\nesac",
            "case $x in a|docker) ls;; esac",
            "docker() { ls; }",
            "f() { ls; }",
            "for t in docker podman; do echo $t; done",
            "for t in bash docker; do echo $t; done",
            "timeout 60 bash x.sh; echo docker",
            "echo $((1 + 2)); [[ -f x ]]",
            "exec >log 2>&1",
            "cat <<EOF\nplain; text (here)\nEOF",
            'echo "${{ github.ref }}"',
        ],
    )
    def test_a_tool_that_is_only_text_is_admitted(self, monkeypatch, text):
        assert rna.tool_uses(text) == ()
        assert _scan_cli(monkeypatch, _block_wf(text)) == 0


# Ways a word can be decided when the step runs. Whether one shows a tool name makes no
# difference to the rule: the next form would hide it. "@" in a position is the form.
_NOT_LITERAL = [
    "$CMD",
    "${CMD}",
    "${CMD:-docker}",
    "${CMD-docker}",
    "${CMD:=docker}",
    "$(cat cmd.txt)",
    "$(command -v docker)",
    "`command -v docker`",
    "${{ inputs.cmd }}",
    "${{ inputs.cmd || 'docker' }}",
]

# Positions whose word, or whose text, is run.
_EXECUTED = [
    # the command word
    "@ build .",
    "A=1 @ build .",
    "if @ info; then ls; fi",
    # what a launcher starts
    "sudo @ build .",
    "sudo -u root @ build .",
    "sudo /usr/bin/@ build .",
    "env A=1 @ build .",
    "exec @ build .",
    "command @ build .",
    "time @ build .",
    "nohup @ build .",
    "timeout 60 @ build .",
    "nice -n 5 @ build .",
    "xargs @ rm",
    "find . -name x -exec @ rm {} \\;",
    # the text, or the script, a text runner is given
    "eval @ build .",
    'eval "@ build ."',
    'trap "@ rm x" EXIT',
    'bash -c "@ build ."',
    'sh -ec "cd x && @ build ."',
    'bash -o pipefail -c "@ build ."',
    'sudo bash -c "@ build ."',
    'timeout 60 bash -c "@ build ."',
    'su - runner -c "@ build ."',
    'bash "@"',
    'source "@"',
    'bash <(echo "@ build .")',
    'source <(echo "@ build .")',
    # literal text that is run, and has the form where a command word stands
    "bash -c '@ build .'",
    "trap '@ rm x' EXIT",
    # what a shell reads as its input
    'bash <<< "@ build ."',
    "bash <<EOF\n@ build .\nEOF",
    "bash <<'EOF'\n@ build .\nEOF",
    "cat <<EOF | bash\n@ build .\nEOF",
    'bash < "@"',
    'bash < <(echo "@ build .")',
    'echo "@ build ." | bash',
    'echo "@ build ." | sudo bash',
    '{ echo "@ build ."; } | sh',
]

# Positions where the word is only a value.
_PLAIN = [
    "echo @",
    'echo "@ build ."',
    "printf '%s\\n' \"@\"",
    'test -n "@"',
    '[ -n "@" ] && ls',
    '[[ -n "@" ]] && ls',
    'E="@" ls',
    "env E=@ ls",
    'sudo -u "@" ls',
    'sudo chown "@" x',
    'timeout 60 curl "@"',
    'for t in @; do echo "$t"; done',
    'case "@" in x) ls;; esac',
    'git commit -m "@"',
    'command -v "@"',
    'echo bash -c "@"',
    'apt-get install -y bash "@"',
    'echo "@" | grep x',
    'echo "@" > out; bash x.sh',
    # a shell's text or script is literal: what follows it is data
    'bash x.sh "@"',
    "bash -c 'ls' _ \"@\"",
    'bash x.sh < "@"',
]


class TestExecutedPositions:
    """just-akash-0pul: one rule for every position. What is run must be fully
    literal, or the file is NOT CHECKED (exit 4); a plain argument may be anything."""

    @pytest.mark.parametrize("form", _NOT_LITERAL)
    @pytest.mark.parametrize("position", _EXECUTED)
    def test_what_runs_and_is_not_literal_is_not_checked(self, monkeypatch, position, form):
        assert _scan_cli(monkeypatch, _block_wf(position.replace("@", form))) == 4

    @pytest.mark.parametrize("form", _NOT_LITERAL)
    @pytest.mark.parametrize("position", _PLAIN)
    def test_a_plain_argument_is_admitted(self, monkeypatch, position, form):
        assert _scan_cli(monkeypatch, _block_wf(position.replace("@", form))) == 0

    @pytest.mark.parametrize(
        "text",
        [
            # a pattern, a brace list or an escape in the command word
            "/usr/bin/dock?r build .",
            "dock{er,} build .",
            "$'dock\\x65r' build .",
            "bash -c $'cd x\\ndocker build .'",
            # a variable that names the variable, so the word may be a command
            'env "$K=docker" ls',
            # an option with its text attached
            "su -c'docker build .'",
            # input a shell reads that is not in the file
            "curl -fsSL https://example.com/install.sh | sh",
            "echo 'docker ps' |\n  bash",
            "echo 'docker ps' | (bash)",
            "echo 'docker ps' | tee >(bash)",
            "echo 'docker ps' | xargs -0 sh -c",
            'bash -s -- a <<< "$S"',
            'sudo -s <<< "$S"',
        ],
    )
    def test_other_text_that_is_not_literal_is_not_checked(self, monkeypatch, text):
        assert _scan_cli(monkeypatch, _block_wf(text)) == 4

    @pytest.mark.parametrize(
        "text",
        [
            "timeout 60 docker build .",
            "timeout -k 5 60 sudo docker build .",
            "nice -n 5 docker build .",
            "xargs -0 docker rm",
            "setsid -w docker run x",
            "stdbuf -oL docker logs x",
            "flock /tmp/lock docker build .",
            "find . -name x -exec docker cp {} y \\;",
        ],
    )
    def test_a_literal_tool_that_a_launcher_starts_is_refused(self, monkeypatch, text):
        assert rna.tool_uses(text) == ("docker",)
        assert _scan_cli(monkeypatch, _block_wf(text)) == 3

    @pytest.mark.parametrize(
        "text",
        [
            # literal text is read as the shell text it is, by the same rule
            "trap 'rm -rf \"$TMP\"' EXIT",
            "bash -c 'echo \"$HOME\"'",
            "bash <<'EOF'\necho \"$HOME\"\nEOF",
            "bash -s -- \"$V\" <<'EOF'\nls\nEOF",
            "su - runner -c 'ls'",
            # a shell with a script or a text does not run its input
            "ls | bash x.sh",
            "ls | bash -c 'cat'",
            "bash -o pipefail x.sh",
            'sudo FOO="$X" ls',
            "find \"$D\" -name '*.py' -exec rm {} \\;",
            "timeout 60 curl x | tee y",
        ],
    )
    def test_literal_text_that_names_no_tool_is_admitted(self, monkeypatch, text):
        assert _scan_cli(monkeypatch, _block_wf(text)) == 0


# Jobs the scan cannot read, and the reason it must give.
_UNREADABLE_JOBS = [
    ("  junk: 42\n", "job 'junk' is not a mapping"),
    ("  junk:\n    steps: pytest -q\n", "job 'junk' has no steps list"),
    ("  junk:\n    runs-on: x\n", "job 'junk' has no steps list"),
    ("  junk:\n    uses: org/repo/x.yml@v1\n    steps: 42\n", "job 'junk' has no steps list"),
]


class TestUnreadableJobs:
    @pytest.mark.parametrize("junk", [junk for junk, _ in _UNREADABLE_JOBS])
    @pytest.mark.parametrize("junk_first", [True, False])
    def test_a_finding_beside_an_unreadable_job_is_refused(
        self, monkeypatch, capsys, junk, junk_first
    ):
        jobs = [junk, _build_job("docker build .")]
        text = "jobs:\n" + "".join(jobs if junk_first else reversed(jobs))
        assert _scan_cli(monkeypatch, text) == 3
        assert "'build' step 2" in capsys.readouterr().err

    @pytest.mark.parametrize(("junk", "reason"), _UNREADABLE_JOBS)
    @pytest.mark.parametrize("clean", ["", _build_job("pytest -q")])
    def test_an_unreadable_job_without_a_finding_exits_four(
        self, monkeypatch, capsys, junk, reason, clean
    ):
        assert _scan_cli(monkeypatch, "jobs:\n" + junk + clean) == 4
        assert f"NOT CHECKED: {reason}" in capsys.readouterr().out


def _steps_job(*steps: str) -> str:
    """One job, 'junk', with each step given in YAML flow style."""
    return "  junk:\n    steps:\n" + "".join(f"      - {step}\n" for step in steps)


# Steps with a value the scan cannot read as text.
_UNREADABLE_STEPS = [
    "{run: 42}",
    "{run: true}",
    "{run: }",
    "{run: {a: b}}",
    "{run: [pytest -q, 42]}",
    "{command: 42}",
    "{command: [pytest -q, 42]}",
    "{uses: org/repo@v1, with: 42}",
    "{uses: org/repo@v1, with: {script: [a, b]}}",
    "{uses: org/repo@v1, with: {script: {a: b}}}",
    "42",
    "[pytest -q]",
]


class TestUnreadableSteps:
    """A step value that is not text was skipped and the file still read as
    checked. It is NOT CHECKED, unless a finding refuses the file."""

    @pytest.mark.parametrize("step", _UNREADABLE_STEPS)
    @pytest.mark.parametrize("clean", ["", _build_job("pytest -q")])
    def test_an_unreadable_step_without_a_finding_exits_four(
        self, monkeypatch, capsys, step, clean
    ):
        assert _scan_cli(monkeypatch, "jobs:\n" + _steps_job("run: ls", step) + clean) == 4
        out = capsys.readouterr().out
        assert "NOT CHECKED: job 'junk' step 2 cannot be read as text" in out

    @pytest.mark.parametrize("step", _UNREADABLE_STEPS)
    @pytest.mark.parametrize("junk_first", [True, False])
    def test_a_finding_beside_an_unreadable_step_is_refused(
        self, monkeypatch, capsys, step, junk_first
    ):
        steps = [step, "run: docker build ."]
        text = "jobs:\n" + _steps_job(*(steps if junk_first else reversed(steps)))
        assert _scan_cli(monkeypatch, text) == 3
        assert f"'junk' step {2 if junk_first else 1}" in capsys.readouterr().err

    def test_a_finding_in_a_list_with_an_unreadable_item_is_refused(self, monkeypatch):
        text = "jobs:\n" + _steps_job("{run: [42, docker build .]}")
        assert _scan_cli(monkeypatch, text) == 3

    @pytest.mark.parametrize(
        "step",
        [
            "{uses: org/repo@v1}",
            # GitHub passes every scalar input to the action as a string.
            "{uses: org/repo@v1, with: {ref: main, fetch-depth: 0, clean: false, token: }}",
            "{run: [pytest -q, ruff check .]}",
        ],
    )
    def test_a_readable_step_is_checked(self, monkeypatch, step):
        assert _scan_cli(monkeypatch, "jobs:\n" + _steps_job(step)) == 0


class TestScanBounds:
    """Alias fan-out makes a small file mean a huge scan: every step visited
    and every character of run text counts, and past a cap the scan stops."""

    @staticmethod
    def _spy(monkeypatch) -> list[int]:
        scanned: list[int] = []

        def spy_tool_uses(text):
            scanned.append(len(text))
            return ()

        monkeypatch.setattr(rna, "tool_uses", spy_tool_uses)
        return scanned

    @staticmethod
    def _fan_out(step: str) -> str:
        """100 aliased steps in each of 1000 jobs: 100,000 step visits."""
        jobs = "".join(f"  j{n:04d}:\n    steps: *st\n" for n in range(1000))
        return "run_steps: &st\n" + f"  - {step}\n" * 100 + "jobs:\n" + jobs

    def test_run_steps_stop_at_the_step_cap(self, monkeypatch):
        scanned = self._spy(monkeypatch)
        scan = rna.scan_workflow(self._fan_out("run: pytest -q"))
        assert not scan.checked
        assert "too large to scan" in scan.not_checked_reason
        assert len(scanned) <= 10_000

    def test_steps_without_a_run_count_too(self):
        scan = rna.scan_workflow(self._fan_out("uses: actions/checkout@v4"))
        assert not scan.checked
        assert "too large to scan" in scan.not_checked_reason

    def test_the_items_of_a_run_list_count_too(self):
        # 20 steps, each with the same 1000 items that are not even text.
        text = "r: &r [" + "0, " * 999 + "0]\njobs:\n  work:\n    steps:\n"
        scan = rna.scan_workflow(text + "      - run: *r\n" * 20)
        assert not scan.checked
        assert "too large to scan" in scan.not_checked_reason

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            ("command", "[" + "ls, " * 999 + "ls]"),
            ("with", "{" + ", ".join(f"k{n}: 0" for n in range(1000)) + "}"),
        ],
    )
    def test_the_items_of_a_command_list_and_of_with_count_too(self, key, value):
        text = f"v: &v {value}\njobs:\n  work:\n    steps:\n" + f"      - {key}: *v\n" * 20
        scan = rna.scan_workflow(text)
        assert not scan.checked
        assert "too large to scan" in scan.not_checked_reason

    def test_a_big_text_stops_at_the_character_cap(self, monkeypatch):
        scanned = self._spy(monkeypatch)
        text = f"t: &t {'x' * 300_000}\njobs:\n  work:\n    steps:\n" + "      - run: *t\n" * 10
        scan = rna.scan_workflow(text)
        assert not scan.checked
        assert "too large to scan" in scan.not_checked_reason
        assert sum(scanned) <= 2_000_000

    def test_a_finding_before_the_cap_is_still_refused(self):
        fan_out = self._fan_out("run: pytest -q")
        text = fan_out.replace("jobs:\n", "jobs:\n" + _build_job("docker build ."))
        assert rna.scan_workflow(text).refused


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

    def test_an_explicit_merge_tag_is_refused_before_any_expansion(self):
        # '!!merge' (and '? <<') carry no '<<' the text could spell out for a
        # regex; the loader itself must refuse the merge key node.
        scan = rna.scan_workflow("a: &x {b: 1}\nm: {!!merge _: [*x, *x]}\n")
        assert not scan.checked
        assert "merge key" in scan.not_checked_reason

    def test_an_explicit_key_merge_key_is_refused(self):
        # The comment keeps the ':' away from the '<<', so the text regex does
        # not see a merge key and only the loader can refuse it.
        text = "a: &x {b: 1}\nm:\n  ? << # key\n  : [*x, *x]\n"
        assert rna._MERGE_KEY_RE.search(text) is None
        scan = rna.scan_workflow(text)
        assert not scan.checked
        assert "merge key" in scan.not_checked_reason

    def test_a_non_string_job_id_is_kept_and_other_findings_survive(self):
        # 4000 hex digits parse as a giant int; the id prints as str() cut to
        # 80 chars (never repr, which would raise), and other jobs' findings
        # are never dropped.
        scan = rna.scan_workflow(
            "jobs:\n"
            # An explicit key: PyYAML refuses implicit keys over 1024 chars.
            f"  ? 0x{'f' * 4000}\n"
            "  : steps:\n"
            "      - run: pytest -q\n"
            "  work:\n"
            "    steps:\n"
            "      - run: docker build .\n"
        )
        assert scan.checked
        assert [finding.job for finding in scan.findings] == ["work"]

    def test_a_boolean_job_id_is_kept_and_other_findings_survive(self):
        # 'no:' parses as the boolean False: the id is kept as 'False'.
        scan = rna.scan_workflow(
            "jobs:\n"
            "  no:\n"
            "    steps:\n"
            "      - run: pytest -q\n"
            "  work:\n"
            "    steps:\n"
            "      - run: docker build .\n"
        )
        assert scan.checked
        assert [finding.job for finding in scan.findings] == ["work"]

    def test_oversized_text_is_not_checked(self):
        scan = rna.scan_workflow("a: 1\n" + "# padding line\n" * 300_000)
        assert not scan.checked
        assert "too large" in scan.not_checked_reason

    def test_deep_nesting_is_not_checked_for_the_named_reason(self):
        # Balanced brackets just over the cap: the depth cap is the reason,
        # never a parse error.
        scan = rna.scan_workflow("x: " + "[" * (rna.MAX_YAML_NESTING_DEPTH + 50) + "]" * 150)
        assert not scan.checked
        assert "nested too deeply" in scan.not_checked_reason

    def test_a_negative_bracket_depth_still_counts_the_later_peak(self):
        # Unmatched closers first: the depth never goes below 0, so the later
        # 2000 openers still breach the cap (peak 0 would bypass it).
        scan = rna.scan_workflow("# " + "]" * 2000 + "\nx: " + "[" * 2000)
        assert not scan.checked
        assert "nested too deeply" in scan.not_checked_reason

    def test_max_bracket_depth_never_goes_below_zero(self):
        assert rna._max_bracket_depth("]]}" * 3 + "]]}") == 0
        assert rna._max_bracket_depth("]][[") == 2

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
        monkeypatch.delenv(rna.DECLARES_NEEDS_ENV, raising=False)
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
        assert out.read_text() == "failure_reason=" + "JOB_REQUIRES_NAMESPACES\n"

    def test_workflow_mode_an_impossible_declaration_refuses(self, tmp_path, capsys, monkeypatch):
        # Declaring a need the pool cannot give must never be the way past
        # the rule: check_declared runs on RUNNER_POOL_DECLARES_NEEDS first.
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        fixture = tmp_path / "ci.yml"
        fixture.write_text(_wf("docker build ."), encoding="utf-8")
        monkeypatch.setenv(rna.DECLARES_NEEDS_ENV, "container-build, container-run, compose")
        code = rna.main(
            ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
        )
        assert code == rna.REFUSAL_EXIT
        err = capsys.readouterr().err
        assert "can't give 'container-build'" in err

    def test_workflow_mode_an_unknown_declared_need_refuses(self, monkeypatch, capsys):
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        monkeypatch.setenv(rna.DECLARES_NEEDS_ENV, "widgets")
        code = rna.main(["--workflow-path", ".github/workflows/ci.yml"])
        assert code == rna.REFUSAL_EXIT
        assert "unknown need 'widgets'" in capsys.readouterr().err

    def test_a_well_formed_declaration_still_scans(self, tmp_path, capsys, monkeypatch):
        # Only what the pool can give admits; the scan then runs on it.
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        fixture = tmp_path / "ci.yml"
        fixture.write_text(_wf("pytest -q"), encoding="utf-8")
        monkeypatch.setenv(rna.DECLARES_NEEDS_ENV, "memory:8G")
        code = rna.main(
            ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
        )
        assert code == 0

    def test_the_text_file_is_read_only_up_to_the_cap(self, tmp_path, monkeypatch, capsys):
        # A huge --workflow-text-file must not be read fully into memory:
        # at most MAX_WORKFLOW_TEXT_CHARS + 1 characters.
        fixture = tmp_path / "big.yml"
        fixture.write_bytes(b"a\n" * (rna.MAX_WORKFLOW_TEXT_CHARS + 10))
        sizes = []
        real_open = open

        def spy_open(path, *a, **k):
            fh = real_open(path, *a, **k)
            if path == str(fixture):
                original_read = fh.read

                def spy_read(size=None):
                    data = original_read(size)
                    sizes.append(len(data))
                    return data

                fh.read = spy_read
            return fh

        monkeypatch.setattr("builtins.open", spy_open)
        code = rna.main(
            ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
        )
        assert code == 4
        assert "NOT CHECKED" in capsys.readouterr().out
        assert sizes == [rna.MAX_WORKFLOW_TEXT_CHARS + 1]

    def test_workflow_mode_text_from_env(self, monkeypatch):
        monkeypatch.delenv(rna.DECLARES_NEEDS_ENV, raising=False)
        monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, _wf("docker build ."))
        assert rna.main(["--workflow-path", ".github/workflows/ci.yaml"]) == rna.REFUSAL_EXIT

    def test_workflow_mode_not_checked_lines_exit_four(self, tmp_path, capsys, monkeypatch):
        monkeypatch.delenv(rna.DECLARES_NEEDS_ENV, raising=False)
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        good = ["--workflow-path", ".github/workflows/ci.yml"]
        assert rna.main([]) == 4
        assert rna.main(["--workflow-path", ".github/workflows/../../etc/passwd"]) == 4
        assert rna.main(good) == 4
        assert rna.main([*good, "--workflow-text-file", str(tmp_path / "no-such-file")]) == 4
        monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, "jobs: [unclosed")
        assert rna.main(good) == 4
        out = capsys.readouterr().out
        lines = [line for line in out.splitlines() if line]
        assert len(lines) == 5, out
        for line in lines:
            assert line.startswith("NOT CHECKED"), line
            assert ".github/workflows/../../etc/passwd" not in line


class TestHostedJobsAreNotPoolJobs:
    """A job on a GitHub-hosted label never runs on the pool: its docker
    lines are not the pool's business. Found in the real callers: a caller
    file with docker in an ubuntu-latest job beside its pool jobs was refused
    as a whole."""

    def test_docker_in_a_hosted_job_beside_a_pool_job_is_checked(self):
        scan = rna.scan_workflow(
            "jobs:\n"
            "  pool:\n"
            "    uses: org/repo/.github/workflows/runner-pool.yml@v1\n"
            "  build:\n"
            "    needs: pool\n"
            "    runs-on: ${{ fromJSON(needs.pool.outputs.runner-targets) }}\n"
            "    steps:\n"
            "      - run: pytest -q\n"
            "  scan:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: docker run -d --name s3 img\n"
        )
        assert scan.checked
        assert scan.findings == ()

    @pytest.mark.parametrize(
        "runs_on",
        [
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
            "[ubuntu-latest]",
        ],
    )
    def test_every_hosted_label_is_skipped(self, runs_on):
        scan = rna.scan_workflow(
            f"jobs:\n  s:\n    runs-on: {runs_on}\n    steps:\n      - run: docker build .\n"
        )
        assert scan.checked and scan.findings == ()

    @pytest.mark.parametrize(
        "runs_on",
        [
            "${{ fromJSON(needs.pool.outputs.runner-targets) }}",
            "self-hosted",
            "[self-hosted, linux]",
            "[ubuntu-latest, self-hosted]",
            "${{ matrix.os }}",
        ],
    )
    def test_a_pool_expression_self_hosted_or_unreadable_label_is_scanned(self, runs_on):
        scan = rna.scan_workflow(
            f"jobs:\n  s:\n    runs-on: {runs_on}\n    steps:\n      - run: docker build .\n"
        )
        assert [use.tool for use in scan.findings] == ["docker"]

    @pytest.mark.parametrize(
        "runs_on",
        [
            "ubuntu-foo",
            "ubuntu-akash",
            "ubuntu-latest-gpu",
            "ubuntu-latest-large",
            "windows-pool",
            "macos-pool",
            "[ubuntu-latest, ubuntu-foo]",
        ],
    )
    def test_a_custom_label_that_looks_hosted_is_scanned(self, runs_on):
        # The pool registers whatever label its caller gives, so an OS prefix
        # does not make a label GitHub's: only the exact hosted names do.
        scan = rna.scan_workflow(
            f"jobs:\n  s:\n    runs-on: {runs_on}\n    steps:\n      - run: docker build .\n"
        )
        assert [use.tool for use in scan.findings] == ["docker"]

    def test_a_job_with_no_runs_on_is_scanned(self):
        scan = rna.scan_workflow("jobs:\n  s:\n    steps:\n      - run: docker build .\n")
        assert [use.tool for use in scan.findings] == ["docker"]


class TestScanBoundsOutsideTheStepLoop:
    """D-20261223-306: the hosted-label check and the line lookup ran outside
    both scan caps (read-398-85d75672-*). A job counts toward the cap before
    it is skipped, a long or many-label runs-on is not 'hosted', and the line
    lookup runs only for a finding, under its own total budget."""

    def test_more_than_twenty_labels_is_not_hosted(self):
        assert rna._runs_on_hosted(["ubuntu-latest"] * 20)
        assert not rna._runs_on_hosted(["ubuntu-latest"] * 21)

    def test_a_long_label_is_not_hosted(self):
        assert not rna._runs_on_hosted("ubuntu-" + "a" * 93)
        assert not rna._runs_on_hosted("ubuntu-" + "a" * 94)

    def test_aliased_hosted_jobs_past_the_cap_are_not_checked(self):
        text = "x-j: &j {runs-on: ubuntu-latest, steps: []}\njobs:\n" + "".join(
            f"  j{i}: *j\n" for i in range(rna.MAX_SCAN_STEPS + 1)
        )
        scan = rna.scan_workflow(text)
        assert not scan.checked
        assert "too large" in scan.not_checked_reason

    def test_a_finding_before_the_job_cap_still_refuses(self):
        text = (
            "x-j: &j {runs-on: ubuntu-latest, steps: []}\njobs:\n"
            "  b:\n    steps:\n      - run: docker build .\n"
            + "".join(f"  j{i}: *j\n" for i in range(rna.MAX_SCAN_STEPS + 1))
        )
        assert [use.tool for use in rna.scan_workflow(text).findings] == ["docker"]

    def test_the_line_is_looked_up_only_for_a_finding(self, monkeypatch):
        calls = []
        real = rna._line_of

        def spy(*args, **kwargs):
            calls.append(args[1])
            return real(*args, **kwargs)

        monkeypatch.setattr(rna, "_line_of", spy)
        scan = rna.scan_workflow(
            "jobs:\n  b:\n    steps:\n      - run: pytest -q\n      - run: docker build .\n"
        )
        assert calls == ["docker build ."]
        assert [use.line for use in scan.findings] == [5]

    def test_the_line_lookup_has_a_total_budget(self, monkeypatch):
        monkeypatch.setattr(rna, "MAX_LINE_LOOKUP_LINES", 10)
        text = "jobs:\n  b:\n    steps:\n" + "    # note\n" * 50 + "      - run: docker build .\n"
        scan = rna.scan_workflow(text)
        assert [(use.tool, use.line) for use in scan.findings] == [("docker", 0)]
