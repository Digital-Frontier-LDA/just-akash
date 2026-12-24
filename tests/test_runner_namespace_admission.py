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
* (c) `scan_workflow` — an early refusal over the caller's workflow file: a tool
  counts only as a literal word in plain command position, whatever its
  arguments. A tool behind an operator, an assignment, a launcher or a function
  of its name, and a tool word that is only text, is no finding. A scan without
  a finding proves nothing: it exits 0 with one line that says so, and the
  in-lease probe decides.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from types import SimpleNamespace

import pytest
import yaml

from just_akash import runner_namespace_admission as rna
from just_akash import runner_needs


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
        for name in runner_needs.KNOWN_NEEDS:
            assert name in decision.reason

    def test_every_need_the_pool_cannot_give_refuses_today(self):
        # The pool can give none of the namespace and device needs today.
        for name in runner_needs.KNOWN_NEEDS:
            if name in runner_needs.POOL_CAN_GIVE:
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
        monkeypatch.setattr(runner_needs, "POOL_CAN_GIVE", frozenset({"kvm"}))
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

    def test_gi_and_mi_are_the_same_amounts(self):
        assert rna.parse_amount("8Gi") == rna.parse_amount("8G")
        assert rna.parse_amount("256Mi") == rna.parse_amount("256M")

    @pytest.mark.parametrize(
        "bad", ["", "lots", "0G", "0M", "8", "8K", "8k", "-8G", "1.5G", "G", "GB", "8 G", "8GiB"]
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

    @pytest.mark.parametrize(
        "args", [[], ["--require", ""], ["--require", " , "], ["--lease-storage", "30G"]]
    )
    def test_a_probe_with_no_need_given_is_nothing_checked(self, probe_env, capsys, args):
        # Every check works here, but none was asked for: that is not a pass.
        assert rna.main(["probe", *args]) == 5
        out, err = capsys.readouterr()
        assert "free memory:" in out
        assert "nothing checked" in err

    def test_an_unknown_need_is_bad_input(self, probe_env, capsys):
        code = rna.main(["probe", "--require", "kvm,widgets"])
        assert code == rna.BAD_INPUT_EXIT
        err = capsys.readouterr().err
        assert "unknown need 'widgets'" in err
        for name in runner_needs.KNOWN_NEEDS:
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

    def test_the_pools_own_way_to_write_the_size_is_read(self, probe_env, capsys):
        # The pool's storage input is written 30Gi.
        probe_env.state["disk"] = 500 * 1024**3
        code = rna.main(["probe", "--require", "disk:20Gi", "--lease-storage", "30Gi"])
        assert code == 0
        assert "have disk:20Gi" in capsys.readouterr().out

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
# (c) the scan refuses early and proves nothing: a tool counts only as a literal word
# in plain command position, whatever its arguments. The rest is left to the probe.
# --------------------------------------------------------------------------
# The two real jobs that started #398, as caller workflow steps: a
# build-smoke step and a build-and-deploy step. Named for what they are —
# no repository or job names.


_BUILD_SMOKE_STEP = (
    'docker build -t app:smoke .\ndocker run --rm --entrypoint python app:smoke -c "import app"'
)
_BUILD_AND_DEPLOY_STEP = 'docker build -t "$IMAGE" .\ndocker push "$IMAGE"'

# The one line that a scan ends with, unless it refuses or its input is bad.
_NOTHING_PROVEN = (
    "nothing proven: this scan only refuses early and the in-lease probe decides (not read: "
    "uses:, container:, services:, scripts, commands that are not simple and literal)"
)


def _scan_cli(monkeypatch, text: str) -> int:
    """The scan CLI's exit code for one workflow text, nothing declared."""
    monkeypatch.delenv(rna.DECLARES_NEEDS_ENV, raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, text)
    return rna.main(["--workflow-path", ".github/workflows/ci.yml"])


# What may follow it: where reading stopped, as lines of the workflow file.
_STOPPED = re.compile(r"(?:; reading stopped at lines? \d+(?:, \d+)*(?: and \d+ more)?)?")


def _assert_nothing_proven(monkeypatch, capsys, text: str, stop: str | None = None) -> None:
    """The scan ends with 0 and says, in one line, that nothing was proven. `stop` is
    what the line says about where reading stopped: "line 5", or "" for nothing."""
    assert _scan_cli(monkeypatch, text) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert len(out.splitlines()) == 1
    assert out.startswith(_NOTHING_PROVEN)
    said = out.rstrip("\n").removeprefix(_NOTHING_PROVEN)
    assert _STOPPED.fullmatch(said)
    if stop is not None:
        assert said == (f"; reading stopped at {stop}" if stop else "")


def _assert_refused(monkeypatch, text: str, tool: str) -> None:
    """The one tool is found, in a block scalar and in a quoted one (which keeps CRLF)."""
    assert rna.tool_uses(text) == (tool,)
    assert _scan_cli(monkeypatch, _block_wf(text)) == 3
    assert _scan_cli(monkeypatch, _wf(json.dumps(text))) == 3


class TestTheTwoCallerJobsFromTheIncident:
    def _smoke(self) -> str:
        return _block_wf(_BUILD_SMOKE_STEP)

    def _deploy(self) -> str:
        return _block_wf(_BUILD_AND_DEPLOY_STEP)

    def test_a_build_smoke_step_refuses_without_a_declaration_and_names_file_job_step_line(self):
        scan = rna.scan_workflow(self._smoke())
        assert scan.refused
        finding = scan.findings[0]
        assert (finding.job, finding.step, finding.line, finding.tool) == ("work", 1, 5, "docker")
        message = rna.refusal_message(".github/workflows/ci.yml", scan.findings)
        for named in (".github/workflows/ci.yml", "'work'", "step 1", "line 5", "'docker'"):
            assert named in message

    def test_docker_build_with_a_variable_image_name_is_refused(self, monkeypatch, capsys):
        # The original incident, GA D-20261224-143: 'docker build -t "$IMAGE" .'. The
        # refusal names the tool, the line and the remedy.
        assert _scan_cli(monkeypatch, self._deploy()) == 3
        err = capsys.readouterr().err
        for named in ("'work' step 1 line 5: 'docker'", "run it on ubuntu-latest"):
            assert named in err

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
            assert scan.refused
            assert scan.findings[0].tool == "docker"


# Commands whose first word is a literal tool: the only ones refused.
_SIMPLE_LITERAL = [
    ("docker build .", "docker"),
    ("podman run --rm app", "podman"),
    ("buildah bud -t app .", "buildah"),
    ("docker-compose -f prod.yaml up", "docker-compose"),
    ("podman-compose up", "podman-compose"),
    ("unshare -m true", "unshare"),
    # by an absolute path, in quotes
    ("/usr/bin/docker build .", "docker"),
    ('"docker" build .', "docker"),
    # an argument may hold anything
    ("docker run 'a; b' \"c | d\"", "docker"),
]

# "@" is one of those commands. What follows its first word does not matter.
_AFTER = [
    "@ && ls",
    "@ || true",
    "@; ls",
    "@ &",
    "@ | tee log",
    "@ |& cat",
    "@ > log",
    "@ 2>&1",
    "@ < in",
    "@ <<< x",
    "@ <<EOF\nx\nEOF",
    "@ $(cat args)",
    "@ `cat args`",
    "@ $TAG",
    '@ "$TAG"',
    "@ ${TAG:-x}",
    "@ $((1 + 1))",
    "@ $'a'",
    "@ *.txt",
    "@ a?",
    "@ [ab]",
    "@ {a,b}",
    "@ ~/x",
    "@ a\\ b",
    "@ \\\n--x",
    "@ ${{ inputs.x }}",
    "@ '${{ inputs.x }}'",
]

# "@" is one of those commands. Here the scan cannot decide what runs, or does not try.
_IN_FRONT = [
    # an operator, a redirection, a group or a control word in front
    "ls && @",
    "cd x; @",
    "sleep 1 & @",
    "echo hi | @",
    "> log @",
    "2>&1 @",
    "(@)",
    "{ @; }",
    "! @",
    "if @; then ls; fi",
    "if true\nthen @\nfi",
    "if true\nthen\n@\nfi",
    "for x in a b\ndo\n@\ndone",
    "while @; do ls; done",
    "case x in x) @;; esac",
    "f() { @; }",
    # a substitution
    "$(@)",
    "X=$(@)",
    "`@`",
    "diff <(@) old.txt",
    "X=$(date) @",
    "$(echo sudo) @",
    # an expansion or a GitHub expression
    'X="$Y" @',
    "$SUDO @",
    "${{ inputs.sudo }} @",
    # an assignment in front
    "A=1 @",
    "PATH=/x @",
    'BUILD_ARGS="a b" @',
    "A='x y'z B=\"p q\"r @",
    # a launcher
    "sudo @",
    "sudo -u root @",
    "env @",
    "env A=1 @",
    "exec @",
    "command @",
    "builtin @",
    "time @",
    "nohup @",
    "doas @",
    "timeout 60 @",
    "nice -n 5 @",
    "ionice -c 3 @",
    "setsid @",
    "stdbuf -oL @",
    "flock /tmp/lock @",
    "xargs @",
    "ssh host @",
    "chroot /mnt @",
    "eval @",
    "trap '@' EXIT",
    "bash -c '@'",
    "su - runner -c '@'",
    "find . -exec @ {} \\;",
    "find . -exec echo -exec @ \\;",
    # a function of the same name
    "docker() { :; }\n@",
    "docker () { :; }\n@",
    "docker ()\n{ :; }\n@",
    "function docker { :; }\n@",
]

# "@" is one of those commands. Here it is only text, or it never runs.
_ONLY_TEXT = [
    "# @",
    "echo @",
    "printf '%s' @",
    "git commit -m '@'",
    'git commit -m "@"',
    "A='@' ls",
    "command -v @",
    "echo 'a\n@\nb'",
    'echo "a\n@\nb"',
    "cat <<EOF\n@\nEOF",
    "cat <<'EOF'\n@\nEOF",
    "cat <<-EOF\n@\nEOF",
    "# a comment with \"one quote\necho 'a\n@\nb'",
    "# a comment that ends in a backslash \\\necho 'a\n@\nb'",
    "X=(\n@\n)",
    "case $X in\n@) ls;;\nesac",
    ": ${{ x ||\n@\n}}",
    "exit 0\n@",
    "exec ls\n@",
]


class TestTheOneRule:
    """just-akash-0pul, GA D-20261224-104, -128 and -143: exit 3 only for a literal
    tool in plain command position, the first word of a line, whatever its arguments.
    Everything else exits 0 with the line that says nothing was proven."""

    def test_every_tool_is_in_the_table(self):
        assert {tool for _, tool in _SIMPLE_LITERAL} == set(rna.TOOL_NEEDS)

    @pytest.mark.parametrize(("command", "tool"), _SIMPLE_LITERAL)
    def test_a_literal_tool_command_is_refused(self, monkeypatch, capsys, command, tool):
        assert rna.tool_uses(command) == (tool,)
        assert _scan_cli(monkeypatch, _block_wf(command)) == 3
        assert f"'work' step 1 line 5: '{tool}' needs" in capsys.readouterr().err

    @pytest.mark.parametrize("addition", _AFTER)
    @pytest.mark.parametrize(("command", "tool"), _SIMPLE_LITERAL)
    def test_nothing_after_the_tool_stops_the_refusal(self, monkeypatch, command, tool, addition):
        text = addition.replace("@", command)
        assert rna.tool_uses(text) == (tool,)
        assert _scan_cli(monkeypatch, _block_wf(text)) == 3

    @pytest.mark.parametrize("position", _IN_FRONT)
    @pytest.mark.parametrize("command", [command for command, _ in _SIMPLE_LITERAL])
    def test_anything_in_front_goes_to_the_probe(self, monkeypatch, capsys, command, position):
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(position.replace("@", command)))

    @pytest.mark.parametrize("position", _ONLY_TEXT)
    @pytest.mark.parametrize("command", [command for command, _ in _SIMPLE_LITERAL])
    def test_plain_text_is_never_refused(self, monkeypatch, capsys, command, position):
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(position.replace("@", command)))

    @pytest.mark.parametrize(
        "text",
        [
            "set -euo pipefail\ncd app\n\n  # it's the build\nTAG=v1\ndocker build .",
            "echo 'a; b'\ndocker build .\necho \"$X\"",
            "docker build .\necho 'never closed",
        ],
    )
    def test_literal_lines_are_read_from_the_top(self, monkeypatch, text):
        assert rna.tool_uses(text) == ("docker",)
        assert _scan_cli(monkeypatch, _block_wf(text)) == 3

    def test_reading_stops_at_the_first_line_that_is_anything_else(self, monkeypatch, capsys):
        # What follows such a line may be inside a quote, a here-document or a group.
        text = _block_wf('echo "$X"\ndocker build .')
        _assert_nothing_proven(monkeypatch, capsys, text, "line 5")

    def test_reading_stops_after_a_tool_line_that_is_not_literal(self):
        assert rna.tool_uses('docker build "$X"\npodman ps') == ("docker",)

    def test_each_tool_is_named_once(self):
        assert rna.tool_uses("docker build .\npodman ps\ndocker push x") == ("docker", "podman")

    def test_the_line_names_what_is_not_read_and_what_decides(self):
        for named in ("nothing proven", "probe decides", "uses:", "container:", "services:"):
            assert named in rna.NOTHING_PROVEN
        assert rna.NOTHING_PROVEN == _NOTHING_PROVEN


# "@" is a tool, "%" the same tool split by a line continuation. GA D-20261224-177.
_TOUCHING = [
    # an operator directly after the word ends it
    "@; ls",
    "@;ls",
    "@&",
    "@& ls",
    "@&&ls",
    "@||true",
    "@|cat",
    "@|&cat",
    "@>log",
    "@>>log",
    "@>|log",
    "@&>log",
    "@<in",
    "@<>file",
    "@<&3",
    "@<<<x",
    "@<<EOF\nx\nEOF",
    "'@'; ls",
    '"@"|cat',
    "/usr/bin/@;ls",
    # a line continuation is joined
    "@\\\n build .",
    "@\\\n",
    "@\\\n;ls",
    "\\\n@ build .",
    "\\\n\\\n  @ build .",
    "% build .",
    '"%" build .',
    "/usr/bin/% build .",
    "%;ls",
    "echo a \\\n  b\n@ build .",
    # CRLF line endings
    "@\r\n",
    "echo ok\r\n@ build .\r\n",
    "echo a \\\r\n  b\r\n@ build .\r\n",
    # a comment at the end of a literal line
    "set -e # strict\n@ build .",
    'cd app\t# it\'s the "app"; $X\n@ build .',
    "set -e # strict\r\n@ build .\r\n",
    "echo ok \\\n  # note\n@ build .",
    "echo ok \\\n# note\n@ build .",
    "\\\n# note\n@ build .",
    "set -e # ends in a backslash \\\n@ build .",
]

# A backslash inside or before the word is not decoded: a documented limit.
_BACKSLASH = [
    "\\docker build .",
    "d\\ocker build .",
    "dock\\er build .",
    "docker\\-compose up",
    "/usr/bin/\\docker build .",
    '"\\docker" build .',
    '"dock\\er" build .',
]

# Close to the spellings above, but no literal tool runs here; and where reading stops.
_NO_TOOL_RUNS = [
    # another word: joined, in single quotes, or with a substitution in it
    ("docker\\\nx build .", ""),
    ("'\\docker' build .", ""),
    ("docker#x", "line 5"),
    ("docker<(ls)", "line 5"),
    ("docker>(cat)", "line 5"),
    # a process substitution split by a line continuation: bash removes the continuation
    # first, so the command word is `docker<(ls)` or `docker>(cat)`, not `docker`
    ("docker<\\\n(ls)", "line 5"),
    ("docker>\\\n(cat)", "line 5"),
    # a function of the same name
    ("docker\\\n() { :; }\ndocker build .", "line 6"),
    ("docker \\\n () { :; }\ndocker build .", "line 6"),
    # an argument on a continued line, a comment, a quote
    ("echo \\\ndocker build .", ""),
    ("echo ok # docker build .", ""),
    ("echo ok # note \\\nls", ""),
    ("echo 'a \\\ndocker build .'", "line 5"),
    # a comment on a line that ends the reading all the same
    ("exit 0 # done\ndocker build .", "line 5"),
    ("if false # never\nthen\ndocker build .\nfi", "line 5"),
    ("ls # ${{ inputs.x }}\ndocker build .", "line 5"),
    ("echo a#b 'c\ndocker build .'", "line 5"),
]

# Lines that open a here-document, and the line of the file where reading stops.
_HERE_DOCUMENTS = [
    ("cat <<EOF", 5),
    ("cat <<-EOF", 5),
    ("cat << EOF", 5),
    ("cat <<'EOF'", 5),
    ('cat <<"EOF"', 5),
    ("cat <<\\EOF", 5),
    ("cat<<EOF", 5),
    ("cat 0<<EOF", 5),
    ("cat <<EOF > out", 5),
    ("cat > out <<EOF", 5),
    ("cat <<EOF # note", 5),
    ("cat <<EOF; ls", 5),
    ("set -e # strict\ncat <<EOF", 6),
    ("cat \\\n  <<EOF", 6),
]


class TestTheLineReader:
    """just-akash-0pul, GA D-20261224-177: CRLF, a comment at the end of a literal line,
    a line continuation and an operator directly after the tool word do not hide it. No
    other spelling is decoded, and reading still stops at the first line that is not
    literal to its end, here-documents included."""

    @pytest.mark.parametrize("spelling", _TOUCHING)
    @pytest.mark.parametrize("tool", sorted(rna.TOOL_NEEDS))
    def test_what_touches_the_tool_word_does_not_hide_it(self, monkeypatch, tool, spelling):
        split = f"{tool[:3]}\\\n{tool[3:]}"
        _assert_refused(monkeypatch, spelling.replace("%", split).replace("@", tool), tool)

    @pytest.mark.parametrize("text", _BACKSLASH)
    def test_a_backslash_in_the_word_goes_to_the_probe(self, monkeypatch, capsys, text):
        assert rna.tool_uses(text) == ()
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(text), "line 5")

    @pytest.mark.parametrize(("text", "stop"), _NO_TOOL_RUNS)
    def test_where_no_literal_tool_runs_nothing_is_refused(self, monkeypatch, capsys, text, stop):
        assert rna.tool_uses(text) == ()
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(text), stop)

    @pytest.mark.parametrize(("opener", "line"), _HERE_DOCUMENTS)
    @pytest.mark.parametrize("tool", sorted(rna.TOOL_NEEDS))
    def test_text_in_a_here_document_is_never_refused(
        self, monkeypatch, capsys, tool, opener, line
    ):
        text = f"{opener}\n{tool} build .\n{tool}; ls\nEOF\n"
        assert rna.tool_uses(text) == ()
        assert rna.tool_uses(text.replace("\n", "\r\n")) == ()
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(text), f"line {line}")

    @pytest.mark.parametrize("opener", ["docker load <<EOF", "docker<<EOF", "docker <<-EOF"])
    def test_a_tool_that_reads_a_here_document_is_the_only_finding(self, opener):
        assert rna.tool_uses(f"{opener}\npodman ps\nEOF\npodman ps") == ("docker",)

    @pytest.mark.parametrize(
        ("run_text", "stop"),
        [
            ("ls\n", ""),
            ('set -e\n\necho "$X"\nls', "line 7"),
            ('\n\necho "$X"', "line 7"),
            # the line of the file, not the start of the continued command
            ('ls \\\n  -l \\\n  "$X"', "line 7"),
            ("ls\nexit 0\nls", "line 6"),
            ("ls\n# ${{ inputs.x }}\nls", "line 6"),
        ],
    )
    def test_the_line_where_reading_stopped_is_named(self, monkeypatch, capsys, run_text, stop):
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(run_text), stop)

    @pytest.mark.parametrize(
        ("text", "stop"),
        [
            # one per run text, in the order of the file
            (_wf("echo $A", "ls", "echo $B"), "lines 4, 6"),
            (_wf(*["echo $A"] * 12), "lines 4, 5, 6, 7, 8, 9, 10, 11, 12, 13 and 2 more"),
            # the same words on an earlier line of the file
            ("jobs:\n  w:\n    steps:\n      - name: echo $A\n        run: echo $A\n", "line 5"),
            ("jobs:\n  w:\n    steps:\n      - run:\n          - ls\n          - $A\n", "line 6"),
            # an aliased step is one place in the file
            ("x: &s\n  run: echo $A\njobs:\n  w:\n    steps: [*s, *s]\n", "line 2"),
            # YAML joins these lines, so the line where the text starts is named
            ("jobs:\n  w:\n    steps:\n      - run: >\n          ls\n          $A\n", "line 5"),
            ("jobs:\n  w:\n    steps:\n      - run: ls\n          $A\n", "line 4"),
            (_wf(json.dumps("ls\r\n$A\r\n")), "line 4"),
            # a workflow file with CRLF endings
            (_block_wf("ls\n$A").replace("\n", "\r\n"), "line 6"),
        ],
    )
    def test_every_run_text_names_its_own_line(self, monkeypatch, capsys, text, stop):
        _assert_nothing_proven(monkeypatch, capsys, text, stop)

    @pytest.mark.parametrize(
        "text",
        [
            "\\\n" * 150_000 + "$",
            "docker" + "\\\n" * 150_000 + "(",
            "docker" + " " * 300_000 + "(",
            "docker " + "\\\n" * 150_000 + "(",
            "a" * 300_000 + "$",
            "''" * 150_000 + "$",
            '"' + "\\\n" * 150_000,
            " \\\n" * 100_000 + "$",
            "ls # a\n" * 40_000 + "$",
        ],
        ids=lambda text: repr(text[:9]),
    )
    def test_reading_time_grows_with_the_length_only(self, text):
        # A pattern that backtracks over these would need hours, not seconds.
        started = time.process_time()
        assert rna.tool_uses(text) == ()
        assert time.process_time() - started < 20


# Every input of the read rounds, and of the tables written for them, that is not a
# literal tool in plain command position.
_READ_INPUTS = [
    # literal assignments before the command
    "FOO=1 podman build .",
    "BUILD_ARGS='a b' podman build .",
    "A='x y'z B=\"p q\"r docker build .",
    # quoted and partly quoted assignments before the command
    'IMAGE="$REPO":latest docker build .',
    'PATH="$HOME/bin":$PATH docker build .',
    'URL="http://h/?a&b" docker run x',
    'PATTERN="a|b" docker run x',
    'OPTS=--x="a b" docker build .',
    'MSG="a \\"b\\" c" docker build .',
    'ARGS=(--pull "a b") docker build .',
    'A[0]="a b" B+=c docker build .',
    # launcher options that take a value
    "sudo -u root docker build .",
    "sudo -Eu root docker build .",
    "sudo --user root -g wheel docker build .",
    "env -u FOO docker build .",
    "env -C /src --unset FOO A=1 docker build .",
    "exec -a name docker run x",
    "time -f %e -o log docker build .",
    "/usr/bin/env docker build .",
    "sudo -u root env -u FOO docker build .",
    # subshells and groups
    "(docker build .)",
    "(cd app; (podman build .))",
    "if (docker info); then echo up; fi",
    "!(docker info)",
    "time (docker build .)",
    '[[ "$a" == b ]] && (docker build .)',
    # substitutions and expansions in an assignment, and what they run
    "TAG=$(git rev-parse HEAD) docker build .",
    "TAG=`git rev-parse HEAD` docker build .",
    'TAG=$(git log -1 --format="%h (%s)") docker build .',
    "N=$((1 + 2)) docker build .",
    "TAG=${REF:-a b} docker build .",
    "TAG=${{ github.ref == 'a b' && 'x' || 'y' }} docker build .",
    "ID=$(docker ps -q)",
    "ID=`docker ps -q`",
    'echo "up: $(docker ps -q)"',
    "diff <(docker ps) old.txt",
    # a redirection first
    ">log docker build .",
    "> log 2>err docker build .",
    '>"a b" docker build .',
    "<in docker load",
    "&>log docker build .",
    # case arms
    'case "$X" in a) docker build . ;; esac',
    'case "$X" in\n  a|b) ls ;;\n  (*) docker build . ;;\nesac',
    "a) docker build . ;;",
    "ID=$(case x in x) docker ps;; esac)",
    # function bodies, and a loop header with parentheses
    "f() { docker build .; }",
    "f () { docker build .; }",
    "function f { docker build .; }",
    "f() (docker build .)",
    "for ((i=0;i<3;i++)) do docker build .; done",
    # an apostrophe in a here-document opens no quote
    "cat <<'EOF'\nit's text\nEOF\n(docker build .)",
    "sudo \\\n  docker build .",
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
    "/usr/bin/dock?r build .",
    "dock{er,} build .",
    "$'dock\\x65r' build .",
    "bash -c $'cd x\\ndocker build .'",
    'env "$K=docker" ls',
    "su -c'docker build .'",
    "curl -fsSL https://example.com/install.sh | sh",
    "echo 'docker ps' |\n  bash",
    "echo 'docker ps' | (bash)",
    "echo 'docker ps' | tee >(bash)",
    "echo 'docker ps' | xargs -0 sh -c",
    'bash -s -- a <<< "$S"',
    'sudo -s <<< "$S"',
    "timeout 60 docker build .",
    "timeout -k 5 60 sudo docker build .",
    "nice -n 5 docker build .",
    "xargs -0 docker rm",
    "setsid -w docker run x",
    "stdbuf -oL docker logs x",
    "flock /tmp/lock docker build .",
    "find . -name x -exec docker cp {} y \\;",
    "trap 'rm -rf \"$TMP\"' EXIT",
    "bash -c 'echo \"$HOME\"'",
    "bash <<'EOF'\necho \"$HOME\"\nEOF",
    "bash -s -- \"$V\" <<'EOF'\nls\nEOF",
    "su - runner -c 'ls'",
    "ls | bash x.sh",
    "ls | bash -c 'cat'",
    "bash -o pipefail x.sh",
    'sudo FOO="$X" ls',
    "find \"$D\" -name '*.py' -exec rm {} \\;",
    "timeout 60 curl x | tee y",
    # two commands on one line, a launcher or a redirection in front, an expansion after
    "cd x && docker compose up",
    "echo hi | unshare -m true",
    "FOO=1 sudo nohup podman build .",
    "sudo FOO=1 docker run x",
    "time podman-compose up",
    "sudo docker  build -t x .",
    "echo 'done' && docker run --rm app",
    'echo "ok"; docker image build .',
    "TAG=${GITHUB_REF##*/} && docker build -t app .",
    "pip install git+https://host/x.git#egg=x && docker run app",
    "./server & docker build .",
    "echo hi |& docker build .",
    "ls >&all docker build .",
    "echo x &> log && docker build .",
    "then docker build .",
    "while true; do docker build .; done",
    # a tool that is only a name in other text
    "pytest -q",
    "python3 scripts/podman_x.py",
    "tar -cf podman-guest.tar x",
    'echo "docker run"',
    '--dir "$RUNNER_TEMP/podman-x"',
    "# docker build",
    "SHA=$(git rev-parse HEAD)",
    "scripts/docker build .",
    "./docker build .",
    '"A=1" docker build .',
    # the inputs of the read rounds
    'A["k"]=x docker build .',
    'echo "docker build ." | bash',
    'case x in "esac") ls;; esac',
    "bash -c \"${{ inputs.cmd || 'docker build .' }}\"",
    "$SUDO ${{ inputs.engine || 'docker' }} build .",
    'bash -c "$(command -v docker) build ."',
    'eval "$(which docker) build ."',
    'bash -c "`which docker` build ."',
    "$SUDO $(command -v docker) build .",
    "bash -c'docker build .'",
    "bash <<EOF\n${{ inputs.cmd || 'docker build .' }}\nEOF",
    "bash <<< \"${{ inputs.cmd || 'docker build .' }}\"",
    'bash <<< "$(command -v docker) build ."',
    'bash <<< "$(which docker) ps"',
    "sudo ${TOOL:=docker} build .",
    "which bash docker",
    "command -v bash docker",
    "apt-get install -y bash podman",
    "timeout 60 $SHELL -c 'cd x && docker build .'",
    'echo "$CMD" | (cd /tmp && bash)',
    "echo 'docker build .' | (cd /tmp && bash)",
    'echo "$CMD" | { cd /tmp; bash; }',
    'echo "$CMD" | if true; then bash; fi',
    'echo "$CMD" | tee >(cd /tmp && bash)',
    '(bash) <<< "$CMD"',
    '{ bash; } <<< "$CMD"',
    '(bash) < "$SCRIPT"',
    '{ bash; } < "$SCRIPT"',
    "(bash) <<EOF\n$CMD build .\nEOF",
    "{ bash; } <<EOF\n$CMD\nEOF",
    'bash <> "$SCRIPT"',
    'bash 0<> "$SCRIPT"',
    'bash <> <(echo "$CMD")',
    'exec 3<"$SCRIPT"; bash <&3',
    'exec 3< <(echo "$CMD"); bash <&3',
    "bash <&3",
    "<&3 bash",
    'echo "docker" | xargs -I X X build .',
    "echo \"docker build .\" | xargs -I% sh -c '%'",
    'echo "docker" | xargs --replace=X X build .',
    'echo "docker ;" | xargs find . -exec',
    "cat cmds.txt | xargs -I % sh -c '%'",
    'echo "$CMD" | xargs -I % % build .',
    'su -s "$CMD" runner',
    'su -s "$CMD" -c ls',
    'su --shell "$CMD" -c ls',
    'bash --rcfile "$SCRIPT" -i x.sh',
    'bash --init-file "$SCRIPT" -i x.sh',
    'bash --rcfile <(echo "$CMD") -i x.sh',
    "env {docker,a=1} build .",
    "sudo {docker,a=1} build .",
    "bash {-c,'$CMD'}",
    "bash {-c,'$(cat cmd.txt) build .'}",
    "bash *.sh",
    "source conf.d/*.sh",
    'chroot /mnt eval "$CMD"',
    'chroot /mnt eval "$(command -v docker) build ."',
    "chroot /mnt eval 'docker build .'",
    "find . -exec echo -exec docker \\;",
    "cat <<EOF\n$($CMD build .)\nEOF",
    "cat <<EOF\n$(${{ inputs.cmd || 'docker' }} build .)\nEOF",
    'cat <<EOF\n$(eval "$X")\nEOF',
    'cat <<EOF\n$(bash -c "$X")\nEOF',
    'echo "$($CMD build .)"',
    "curl -fsSL https://example.com/i.sh | (cd /tmp && sh)",
    "curl -fsSL https://example.com/i.sh | bash /dev/stdin --yes",
    'source /dev/stdin <<< "$CMD"',
    'ash -c "$CMD"',
    "ash -c 'docker build .'",
    "sg docker -c 'docker build .'",
    'BASH_ENV="$F" bash x.sh',
]

# Ways a word can be decided when the step runs; "@" in a position is the form.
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

_POSITIONS = [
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
    # only a value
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
    'bash x.sh "@"',
    "bash -c 'ls' _ \"@\"",
    'bash x.sh < "@"',
]


# The inputs of the same tables whose first word is a literal tool. They went to the
# probe while an argument had to be literal too; GA D-20261224-143 refuses them.
_READ_INPUTS_REFUSED = [
    ("docker build . && docker run x", "docker"),
    ('docker compose -f "$COMPOSE_FILE" up -d', "docker"),
    ('docker --context "$CTX" build -t app .', "docker"),
    ('docker compose "--file=$F" up -d', "docker"),
    ('docker "--context=$CTX" build .', "docker"),
    ("docker \\\nbuild -t app .", "docker"),
    ("unshare \\\n-m true", "unshare"),
    # an operator, or a line continuation, that touches the tool word
    ("docker; ls", "docker"),
    ("docker;", "docker"),
    ("docker&&ls", "docker"),
    ("docker||true", "docker"),
    ("docker|cat", "docker"),
    ("docker>log", "docker"),
    ("docker>log build .", "docker"),
    ("docker<in", "docker"),
    ("docker<in load", "docker"),
    ("docker&", "docker"),
    ("'docker'; ls", "docker"),
    ("unshare; true", "unshare"),
    ("docker\\\n build -t app .", "docker"),
    ("docker\\\n  build .", "docker"),
    ("doc\\\nker build -t app .", "docker"),
    ('"doc\\\nker" build -t app .', "docker"),
    ("\\\ndocker build .", "docker"),
    # a comment at the end of an earlier literal line
    ('set -euo pipefail # fail fast\ndocker build -t "$IMAGE" .', "docker"),
    ("cd app # dir\ndocker build .", "docker"),
    ("set -e  # strict\ndocker build .", "docker"),
    # CRLF line endings
    ("echo ok\r\ndocker build .\r\n", "docker"),
    ("docker\r\n", "docker"),
]


class TestReadRounds:
    @pytest.mark.parametrize(("text", "tool"), _READ_INPUTS_REFUSED)
    def test_a_read_input_that_starts_with_a_tool_is_refused(self, monkeypatch, text, tool):
        assert rna.tool_uses(text) == (tool,)
        assert _scan_cli(monkeypatch, _block_wf(text)) == 3

    @pytest.mark.parametrize("text", _READ_INPUTS)
    def test_a_read_input_is_not_refused(self, monkeypatch, capsys, text):
        assert rna.tool_uses(text) == ()
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(text))

    @pytest.mark.parametrize("form", _NOT_LITERAL)
    @pytest.mark.parametrize("position", _POSITIONS)
    def test_a_word_decided_at_run_time_is_not_refused(self, monkeypatch, capsys, position, form):
        _assert_nothing_proven(monkeypatch, capsys, _block_wf(position.replace("@", form)))


def _shell_wf(step: str = "", job: str = "", top: str = "") -> str:
    """A docker step, with a shell set on the step, the job or the workflow."""
    return (
        (f"defaults: {{run: {{shell: {top}}}}}\n" if top else "")
        + "jobs:\n  work:\n"
        + (f"    defaults: {{run: {{shell: {job}}}}}\n" if job else "")
        + "    steps:\n      - run: docker build .\n"
        + (f"        shell: {step}\n" if step else "")
    )


class TestShellKey:
    """A run text is shell text only under bash or sh; under anything else
    'docker = 3' may be a line of Python."""

    @pytest.mark.parametrize(
        "text",
        [
            _shell_wf(step="python"),
            _shell_wf(step="pwsh"),
            _shell_wf(step="bash -n {0}"),
            _shell_wf(step="${{ matrix.shell }}"),
            _shell_wf(step="[bash]"),
            _shell_wf(job="python"),
            _shell_wf(top="python"),
            _shell_wf(step="python", job="bash", top="bash"),
            _shell_wf(job="python", top="bash"),
        ],
    )
    def test_a_step_under_another_shell_is_not_read(self, monkeypatch, capsys, text):
        _assert_nothing_proven(monkeypatch, capsys, text)

    @pytest.mark.parametrize(
        "text",
        [
            _shell_wf(step="bash"),
            _shell_wf(step="sh"),
            _shell_wf(job="bash"),
            _shell_wf(top="sh"),
            _shell_wf(step="bash", job="python", top="python"),
            _shell_wf(job="sh", top="python"),
            "defaults: 42\n" + _shell_wf(),
        ],
    )
    def test_a_step_under_bash_or_sh_is_read(self, monkeypatch, text):
        assert _scan_cli(monkeypatch, text) == 3


class TestScanWorkflow:
    @pytest.mark.parametrize("cmd", ["docker build .", "podman build .", "buildah bud -t app ."])
    def test_a_first_word_tool_refuses_without_a_declaration_and_admits_with_it(self, cmd):
        text = _wf(cmd)
        scan = rna.scan_workflow(text)
        assert scan.refused
        finding = scan.findings[0]
        assert finding.job == "work"
        assert finding.step == 1
        assert finding.line == 4
        # Declaring every need of the tool admits.
        assert rna.scan_workflow(text, frozenset(finding.needs)).findings == ()

    def test_a_declaration_must_cover_every_need_of_the_tool(self):
        build = _wf("docker build .")
        assert rna.scan_workflow(build, frozenset({"container-build"})).findings
        assert (
            rna.scan_workflow(
                build, frozenset({"container-build", "container-run", "compose"})
            ).findings
            == ()
        )
        ns = _wf("unshare -m true")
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
        assert "run it on ubuntu-latest" in message
        # Declaring the need is refused as well, so it is never offered as a remedy.
        assert "declaring the need does not change that" in message
        assert "declare it" not in message

    def test_printed_job_ids_escape_control_chars(self):
        text = 'jobs:\n  "work\\n2":\n    steps:\n      - run: docker build -t app .\n'
        scan = rna.scan_workflow(text)
        assert scan.refused
        message = rna.refusal_message("ci.yml", scan.findings)
        assert "\n" not in message
        assert "\\x0a" in message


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
        ("docker compose -f x.yml up", "docker"),
        ("docker -f Dockerfile build .", "docker"),
        ("docker --context build build -t app .", "docker"),
        ("podman --root /x run --rm app", "podman"),
        ('docker compose -f "docker-compose.ci.yml" up -d', "docker"),
        ('docker compose --profile "ci" up', "docker"),
        ("podman --root '$R' build .", "podman"),
        ('docker compose --profile="ci" up', "docker"),
        ('docker compose "--profile=ci" up', "docker"),
    ],
)
def test_kept_from_the_old_suite_a_first_word_tool_is_still_refused(cmd, tool):
    scan = rna.scan_workflow(_wf(cmd))
    assert scan.refused
    assert scan.findings[0].tool == tool


# --------------------------------------------------------------------------
# Kept from today: the path check, the parse caps, the escaping, and the
# CLI exit codes (0 nothing proven, 2 bad input, 3 refused).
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


class TestPoolCallers:
    @pytest.mark.parametrize("pool_first", [True, False])
    def test_a_clean_pool_caller_proves_nothing(self, monkeypatch, capsys, pool_first):
        jobs = [_POOL_JOB, _build_job("pytest -q")]
        text = "jobs:\n" + "".join(jobs if pool_first else reversed(jobs))
        _assert_nothing_proven(monkeypatch, capsys, text)

    @pytest.mark.parametrize("pool_first", [True, False])
    def test_a_pool_caller_that_builds_an_image_is_refused(self, monkeypatch, capsys, pool_first):
        jobs = [_POOL_JOB, _build_job("docker build .")]
        text = "jobs:\n" + "".join(jobs if pool_first else reversed(jobs))
        assert _scan_cli(monkeypatch, text) == 3
        assert "'build' step 2" in capsys.readouterr().err


# Jobs the scan cannot read.
_UNREADABLE_JOBS = [
    "  junk: 42\n",
    "  junk:\n    steps: pytest -q\n",
    "  junk:\n    runs-on: x\n",
    "  junk:\n    uses: org/repo/x.yml@v1\n    steps: 42\n",
]


class TestUnreadableJobs:
    @pytest.mark.parametrize("junk", _UNREADABLE_JOBS)
    @pytest.mark.parametrize("junk_first", [True, False])
    def test_a_finding_beside_an_unreadable_job_is_refused(
        self, monkeypatch, capsys, junk, junk_first
    ):
        jobs = [junk, _build_job("docker build .")]
        text = "jobs:\n" + "".join(jobs if junk_first else reversed(jobs))
        assert _scan_cli(monkeypatch, text) == 3
        assert "'build' step 2" in capsys.readouterr().err

    @pytest.mark.parametrize("junk", _UNREADABLE_JOBS)
    @pytest.mark.parametrize("clean", ["", _build_job("pytest -q")])
    def test_an_unreadable_job_proves_nothing(self, monkeypatch, capsys, junk, clean):
        _assert_nothing_proven(monkeypatch, capsys, "jobs:\n" + junk + clean)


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
    """A step value that is not text is skipped: it neither refuses the file nor
    hides a finding beside it."""

    @pytest.mark.parametrize("step", _UNREADABLE_STEPS)
    @pytest.mark.parametrize("clean", ["", _build_job("pytest -q")])
    def test_an_unreadable_step_proves_nothing(self, monkeypatch, capsys, step, clean):
        text = "jobs:\n" + _steps_job("run: ls", step) + clean
        _assert_nothing_proven(monkeypatch, capsys, text)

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
    def test_a_readable_step_proves_nothing_either(self, monkeypatch, capsys, step):
        _assert_nothing_proven(monkeypatch, capsys, "jobs:\n" + _steps_job(step))


class TestScanBounds:
    """Alias fan-out makes a small file mean a huge scan: every step visited
    and every character of run text counts, and past a cap the scan stops."""

    @staticmethod
    def _spy(monkeypatch) -> list[int]:
        scanned: list[int] = []

        def spy_tool_uses(text, stops=None):
            scanned.append(len(text))
            return ()

        monkeypatch.setattr(rna, "tool_uses", spy_tool_uses)
        return scanned

    @staticmethod
    def _fan_out(step: str, jobs: int = 1000) -> str:
        """100 aliased steps in each job, 100,000 step visits by default, and
        then a job that a scan without a cap would refuse."""
        callers = "".join(f"  j{n:04d}:\n    steps: *st\n" for n in range(jobs))
        steps = "run_steps: &st\n" + f"  - {step}\n" * 100
        return steps + "jobs:\n" + callers + _build_job("docker build .")

    def test_run_steps_stop_at_the_step_cap(self, monkeypatch):
        scanned = self._spy(monkeypatch)
        rna.scan_workflow(self._fan_out("run: pytest -q"))
        assert 0 < len(scanned) <= 10_000

    @pytest.mark.parametrize("step", ["run: pytest -q", "uses: actions/checkout@v4"])
    @pytest.mark.parametrize(("jobs", "tools"), [(10, ["docker"]), (1000, [])])
    def test_what_follows_the_step_cap_is_not_read(self, step, jobs, tools):
        scan = rna.scan_workflow(self._fan_out(step, jobs))
        assert [use.tool for use in scan.findings] == tools

    @pytest.mark.parametrize(
        ("key", "value"),
        [
            # 1000 items that are not even text
            ("run", "[" + "0, " * 999 + "0]"),
            ("command", "[" + "ls, " * 999 + "ls]"),
            ("with", "{" + ", ".join(f"k{n}: 0" for n in range(1000)) + "}"),
        ],
    )
    @pytest.mark.parametrize(("steps", "tools"), [(9, ["docker"]), (20, [])])
    def test_the_items_of_a_list_and_of_with_count_too(self, key, value, steps, tools):
        text = f"v: &v {value}\njobs:\n  work:\n    steps:\n" + f"      - {key}: *v\n" * steps
        scan = rna.scan_workflow(text + "      - run: docker build .\n")
        assert [use.tool for use in scan.findings] == tools

    def test_a_big_text_stops_at_the_character_cap(self, monkeypatch):
        scanned = self._spy(monkeypatch)
        text = f"t: &t {'x' * 300_000}\njobs:\n  work:\n    steps:\n" + "      - run: *t\n" * 10
        rna.scan_workflow(text)
        assert 0 < sum(scanned) <= 2_000_000

    def test_a_finding_before_the_cap_is_still_refused(self):
        fan_out = self._fan_out("run: pytest -q")
        first = "jobs:\n  first:\n    steps:\n      - run: docker build .\n"
        scan = rna.scan_workflow(fan_out.replace("jobs:\n", first))
        assert [use.job for use in scan.findings] == ["first"]


_DOCKER_JOB = _wf("docker build .")
# Every way to write a merge key.
_MERGE_KEYS = (
    "a: &x {b: 1}\nm: {<<: [*x, *x]}\n",
    "a: &x {b: 1}\nm: {!!merge _: [*x, *x]}\n",
    "a: &x {b: 1}\nm:\n  ? << # key\n  : [*x, *x]\n",
)


class TestUnusableText:
    """A text that is not a workflow, or that the loader cannot build, is bad input,
    exit 2. A workflow past a bound is not read: the docker job in it, refused on its
    own, is not found."""

    def test_the_docker_job_alone_is_refused(self):
        assert rna.scan_workflow(_DOCKER_JOB).refused

    @pytest.mark.parametrize(
        ("text", "reason"),
        [
            ("", "no 'jobs' mapping"),
            ("   \n", "no 'jobs' mapping"),
            ("just a string", "no 'jobs' mapping"),
            ("- a\n- b\n", "no 'jobs' mapping"),
            ("on: {}\n", "no 'jobs' mapping"),
            ("jobs: [unclosed", "not valid YAML"),
            # valid YAML that the loader refuses or cannot build
            ("x: 2026-13-45\n" + _DOCKER_JOB, "could not be loaded (ValueError)"),
            *((merge + _DOCKER_JOB, "has a YAML merge key") for merge in _MERGE_KEYS),
            (
                "x: &base\n  timeout-minutes: 5\n"
                + _DOCKER_JOB.replace("  work:\n", "  work:\n    <<: *base\n"),
                "has a YAML merge key",
            ),
        ],
    )
    def test_a_text_that_is_no_workflow_is_bad_input(self, monkeypatch, capsys, text, reason):
        assert _scan_cli(monkeypatch, text) == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert err.startswith("bad input: ")
        assert reason in err
        assert len(err.splitlines()) == 1

    def test_no_text_is_bad_input(self):
        scan = rna.scan_workflow(None)
        assert not scan.refused
        assert scan.bad_input == "no readable workflow file text was given"

    @pytest.mark.parametrize(
        "text",
        [
            "jobs:\n  work: 42\n",
            # past a bound
            _DOCKER_JOB + "x: " + "[" * 150 + "]" * 150 + "\n",
        ],
    )
    def test_a_valid_text_that_is_not_read_proves_nothing(self, monkeypatch, capsys, text):
        _assert_nothing_proven(monkeypatch, capsys, text)

    @pytest.mark.parametrize("merge", _MERGE_KEYS)
    def test_a_merge_key_is_refused_before_any_expansion(self, monkeypatch, merge):
        # SafeLoader's own flatten_mapping does the expansion: no merge key may reach it.
        reached: list[str] = []
        expand = yaml.SafeLoader.flatten_mapping

        def spy(loader, node):
            reached.extend(key.tag for key, _value in node.value)
            return expand(loader, node)

        monkeypatch.setattr(yaml.SafeLoader, "flatten_mapping", spy)
        assert rna.scan_workflow(merge + _DOCKER_JOB).findings == ()
        assert reached
        assert "tag:yaml.org,2002:merge" not in reached

    @pytest.mark.parametrize(
        "text",
        ["# <<: in a comment\n" + _DOCKER_JOB, _block_wf("docker build .\necho '<<: x'")],
    )
    def test_a_text_that_only_looks_like_a_merge_key_is_read(self, monkeypatch, text):
        assert _scan_cli(monkeypatch, text) == 3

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
        assert [finding.job for finding in scan.findings] == ["work"]

    def test_oversized_text_is_not_read(self):
        text = _DOCKER_JOB + "# padding line\n" * 300_000
        assert rna.scan_workflow(text).findings == ()

    def test_deep_nesting_is_not_read(self):
        # Balanced brackets just over the cap, which YAML itself would parse.
        text = _DOCKER_JOB + "x: " + "[" * (rna.MAX_YAML_NESTING_DEPTH + 50) + "]" * 150 + "\n"
        assert rna.scan_workflow(text).findings == ()

    def test_a_negative_bracket_depth_still_counts_the_later_peak(self):
        # Unmatched closers first: the depth never goes below 0, so the later
        # 150 openers still breach the cap (peak 0 would bypass it).
        text = "# " + "]" * 2000 + "\n" + _DOCKER_JOB + "x: " + "[" * 150 + "]" * 150 + "\n"
        assert rna.scan_workflow(text).findings == ()

    def test_max_bracket_depth_never_goes_below_zero(self):
        assert rna._max_bracket_depth("]]}" * 3 + "]]}") == 0
        assert rna._max_bracket_depth("]][[") == 2

    def test_python_tags_are_not_read_and_execute_nothing(self, tmp_path):
        # Pins yaml.safe_load: under an unsafe loader this tag would create
        # the marker file, and the test fails.
        marker = tmp_path / "pwned"
        text = f'x: !!python/object/apply:os.system ["touch {marker}"]\n'
        scan = rna.scan_workflow(text + _DOCKER_JOB)
        assert scan.findings == ()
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
        assert "run it on ubuntu-latest" in err
        assert "declare it" not in err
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
        assert code == 0
        assert capsys.readouterr().out.splitlines() == [_NOTHING_PROVEN]
        assert sizes == [rna.MAX_WORKFLOW_TEXT_CHARS + 1]

    def test_workflow_mode_text_from_env(self, monkeypatch):
        monkeypatch.delenv(rna.DECLARES_NEEDS_ENV, raising=False)
        monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, _wf("docker build ."))
        assert rna.main(["--workflow-path", ".github/workflows/ci.yaml"]) == rna.REFUSAL_EXIT

    @pytest.mark.parametrize(
        ("path", "text_file", "reason"),
        [
            (None, "good.yml", "workflow path: no path given"),
            (".github/workflows/../../etc/passwd", "good.yml", "workflow path: the path contains"),
            (".github/workflows/ci.yml", None, "no readable workflow file text was given"),
            (".github/workflows/ci.yml", "missing.yml", "no readable workflow file text"),
            (".github/workflows/ci.yml", "latin1.yml", "no readable workflow file text"),
        ],
    )
    def test_workflow_mode_with_an_unusable_path_or_file_is_bad_input(
        self, tmp_path, capsys, monkeypatch, path, text_file, reason
    ):
        monkeypatch.delenv(rna.DECLARES_NEEDS_ENV, raising=False)
        monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
        (tmp_path / "good.yml").write_text(_wf("docker build ."), encoding="utf-8")
        (tmp_path / "latin1.yml").write_bytes(b"# caf\xe9\n" + _wf("docker build .").encode())
        args = ["--workflow-path", path] if path else []
        if text_file:
            args += ["--workflow-text-file", str(tmp_path / text_file)]
        assert rna.main(args) == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert err.startswith(f"bad input: {reason}")
        assert len(err.splitlines()) == 1
        # The reason names the shape, never the path itself.
        assert "passwd" not in err

    def test_the_exit_codes_are_distinct(self):
        codes = [0, rna.BAD_INPUT_EXIT, rna.REFUSAL_EXIT, rna.NOTHING_CHECKED_EXIT]
        assert codes == [0, 2, 3, 5]


class TestHostedJobsAreNotPoolJobs:
    """A job on a GitHub-hosted label never runs on the pool: its docker
    lines are not the pool's business. Found in the real callers: a caller
    file with docker in an ubuntu-latest job beside its pool jobs was refused
    as a whole."""

    def test_docker_in_a_hosted_job_beside_a_pool_job_is_not_a_finding(self):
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
        assert scan.findings == ()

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

    @pytest.mark.parametrize(("extra", "tools"), [(-1, ["docker"]), (0, [])])
    def test_a_job_past_the_cap_of_aliased_hosted_jobs_is_not_read(self, extra, tools):
        text = "x-j: &j {runs-on: ubuntu-latest, steps: []}\njobs:\n" + "".join(
            f"  j{i}: *j\n" for i in range(rna.MAX_SCAN_STEPS + extra)
        )
        scan = rna.scan_workflow(text + _build_job("docker build ."))
        assert [use.tool for use in scan.findings] == tools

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
