"""Unit tests for the opt-in --volume-proof smoke check.

The check deploys the usual smoke probe with one small persistent volume
(class beta3, 1Gi) mounted at /data, writes a marker file and a 200 MB file to
the volume, then runs an in-place update with a changed marker, an update to a
container that cannot start, and a rollback -- verifying the files survive with
the same sha256 each time and that the close is verified (the deployment's
closed state read back; anything else fails). It is a live script (one real
lease); these pin the parts that can regress without touching the network:

  * the daily smoke is unchanged by default: PROBE_SDL and FEATURES are
    untouched, the non-volume builder reproduces the daily SDL byte for
    byte, and the daily SDL's bytes are pinned by sha256;
  * the SDL variants (volume + mount + ticker from the top of the boot
    script; the bad SDL changes only the start command);
  * the volume readback rules (an empty lease-shell answer is unknown, never a
    pass; a missing file is a failure, never unknown);
  * each phase's verdicts (an unread value is never a pass, anywhere);
  * the full run on fakes: what it prints (no key/token-shaped value, no
    price, no un-redacted failure output) and what the JSON result contains.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import multiprocessing
import os
import shlex
import signal
import subprocess
import sys
import time
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from just_akash import smoke_providers as sp
from just_akash.api import AkashAPIError


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess(
        args=["x"], returncode=returncode, stdout=stdout, stderr=stderr
    )


class _FakeClock:
    """time.monotonic()/time.time() stub that advances a fixed step on each
    call.

    First call returns ``start``, then start+step, 2*step+start, ... so a loop
    bounded on a small cap_s terminates deterministically without real
    sleeping. (``start`` matters for time.time(): the ticks file only keeps
    epoch-seconds tokens, so the clock must run at a real-epoch scale.)
    """

    def __init__(self, step: float, start: float = 0.0):
        self.t = start - step
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t

    def advance(self, seconds):
        self.t += seconds


class TestDailySmokeUnchanged:
    """Default off: the daily smoke's SDL, feature set and CLI are untouched."""

    def test_default_off_leaves_probe_sdl_untouched(self):
        for needle in (
            "vp-baseline",
            "vp-updated",
            "class: beta3",
            "ticks.log",
            "name: data",
            "mount: /data",
        ):
            assert needle not in sp.PROBE_SDL
        assert sp.INGRESS_BASELINE in sp.PROBE_SDL

    def test_default_off_leaves_features_untouched(self):
        assert sp.FEATURES == [
            "deploy",
            "status",
            "exec",
            "inject",
            "logs",
            "events",
            "ssh",
            "connect",
            "ingress",
            "update",
        ]

    def test_non_volume_builder_is_the_daily_sdl(self):
        # The daily SDL is the builder's output, pinned against the historical
        # content so the --volume-proof refactor can't drift the daily probe.
        sdl = sp._probe_sdl(sp.INGRESS_BASELINE)
        assert sdl == sp.PROBE_SDL
        assert sdl.startswith('---\nversion: "2.0"\nservices:\n  probe:\n    image: alpine:3.20\n')
        assert sdl.endswith("      profile: probe\n      count: 1\n")
        # The historical daily probe, in full: env, single ephemeral storage,
        # the instrumentation lines, the HTTP marker.
        assert "      - SMOKE_MARKER=probe-baseline" in sdl
        assert "        storage: [{ size: 5Gi }]" in sdl
        assert "PLACEHOLDER_SSH_PUBKEY_B64" in sdl
        assert "PROBE-HB" in sdl and "PROBE-DYING" in sdl
        assert "busybox-extras httpd -p 80 -h /www" in sdl

    def test_daily_sdl_bytes_are_pinned(self):
        # A sha256 of the daily SDL itself: comparing the builder with its own
        # output (PROBE_SDL is built by it) would not catch a template drift.
        # (Skipped when the operator's beacon URL is set: it is substituted
        # into the SDL and is not part of the pinned bytes.)
        if os.environ.get("SMOKE_BEACON_URL"):
            pytest.skip("the daily SDL carries the operator's beacon URL")
        assert hashlib.sha256(sp.PROBE_SDL.encode()).hexdigest() == (
            # pragma: allowlist nextline secret (the pinned sha256 of the daily probe SDL)
            "e5641eb27f081894e1e7178ff4e31d1a4f44a745c99fc79f341ad4f61ea8e543"
        )

    def test_volume_proof_flag_defaults_off(self):
        p = sp._build_parser()
        assert p.parse_args([]).volume_proof is False
        assert p.parse_args(["--volume-proof"]).volume_proof is True

    def test_main_routes_the_flag_to_the_volume_proof_runner(self, monkeypatch):
        monkeypatch.setattr(
            sys, "argv", ["smoke_providers", "--volume-proof", "--provider", "akash1p"]
        )
        monkeypatch.setenv("AKASH_API_KEY", "test-key")
        with patch.object(sp, "_volume_proof_main", return_value=0) as vp:
            rc = sp.main()
        vp.assert_called_once()
        assert rc == 0


class TestVolumeProofSdl:
    def test_only_volume_proof_lowers_the_probe_price_ceiling(self):
        def price(sdl):
            placement = yaml.safe_load(sdl)["profiles"]["placement"]["just-akash-smoke"]
            return placement["pricing"]["probe"]

        assert price(sp.PROBE_SDL) == {"denom": "uact", "amount": 10000}
        baseline = sp._probe_sdl(sp.VP_BASELINE, volume_proof=True)
        updated = sp._probe_sdl(sp.VP_UPDATED, volume_proof=True)
        for sdl in (baseline, updated, sp._vp_bad_sdl(baseline)):
            assert price(sdl) == {"denom": "uact", "amount": 1000}

    def test_vp_sdl_has_the_persistent_volume_beside_the_ephemeral(self):
        doc = yaml.safe_load(sp._probe_sdl(sp.VP_BASELINE, volume_proof=True))
        storage = doc["profiles"]["compute"]["probe"]["resources"]["storage"]
        assert storage[0] == {"size": "5Gi"}  # the existing ephemeral stays
        assert storage[1] == {
            "name": "data",
            "size": "1Gi",
            "attributes": {"persistent": True, "class": "beta3"},
        }

    def test_vp_sdl_mounts_the_volume_at_data_and_tickers(self):
        doc = yaml.safe_load(sp._probe_sdl(sp.VP_BASELINE, volume_proof=True))
        svc = doc["services"]["probe"]
        assert svc["params"]["storage"]["data"]["mount"] == "/data"
        # The ticker (one epoch-seconds line per second, from the top of the
        # boot script) is what the gap/overlap between old and new is
        # measured from.
        script = svc["args"][2]
        assert "/data/ticks.log" in script
        assert "date +%s" in script

    def test_vp_ticker_starts_at_the_top_of_the_boot_script(self):
        # The ticker starts at the very top of the boot script: BEFORE `set -e`
        # and before the slow installs (openssh). Two reasons:
        #   * it runs in its own backgrounded subshell, so a ticker failure
        #     cannot trip `set -e` and kill the probe (it survives set -e from
        #     either side of it);
        #   * starting before the installs keeps install time out of the
        #     measured cutover gap, and a container that dies mid-install
        #     still leaves ticks behind.
        sdl = sp._probe_sdl(sp.VP_BASELINE, volume_proof=True)
        assert sdl.index("/data/ticks.log") < sdl.index("set -e")
        assert sdl.index("/data/ticks.log") < sdl.index("apk add --no-cache openssh")
        # The ticker is its own backgrounded subshell (so it survives set -e).
        assert "while true" in sdl and ") &" in sdl
        # The daily probe has no /data and no ticker.
        assert "/data/ticks.log" not in sp.PROBE_SDL

    def test_vp_sdl_keeps_the_daily_probe_behaviour(self):
        doc = yaml.safe_load(sp._probe_sdl(sp.VP_BASELINE, volume_proof=True))
        daily = yaml.safe_load(sp.PROBE_SDL)
        assert doc["services"]["probe"]["image"] == daily["services"]["probe"]["image"]
        assert doc["services"]["probe"]["expose"] == daily["services"]["probe"]["expose"]
        assert doc["deployment"] == daily["deployment"]

    def test_vp_bad_sdl_only_changes_the_start_command(self):
        good = sp._probe_sdl(sp.VP_BASELINE, volume_proof=True)
        bad = sp._vp_bad_sdl(good)
        g, b = yaml.safe_load(good), yaml.safe_load(bad)
        assert b["services"]["probe"]["args"] == ["sh", "-c", "exit 1"]
        for section in ("profiles", "deployment"):
            assert b[section] == g[section]
        for key in ("image", "env", "expose", "params"):
            assert b["services"]["probe"][key] == g["services"]["probe"][key]

    def test_vp_bad_sdl_keeps_the_volume(self):
        bad = sp._vp_bad_sdl(sp._probe_sdl(sp.VP_BASELINE, volume_proof=True))
        doc = yaml.safe_load(bad)
        assert doc["services"]["probe"]["params"]["storage"]["data"]["mount"] == "/data"
        assert {
            "name": "data",
            "size": "1Gi",
            "attributes": {"persistent": True, "class": "beta3"},
        } in doc["profiles"]["compute"]["probe"]["resources"]["storage"]


class TestTickGap:
    def test_gap_between_consecutive_ticks(self):
        assert sp._vp_tick_gap([100, 101, 102, 105, 106]) == 3

    def test_one_hz_means_no_gap(self):
        assert sp._vp_tick_gap([100, 101, 102]) == 1

    def test_not_measurable(self):
        assert sp._vp_tick_gap(None) is None
        assert sp._vp_tick_gap([100]) is None
        assert sp._vp_tick_gap([]) is None


class TestBootTickGap:
    """The cutover gap is measured BETWEEN BOOTS, not from the update's send
    time: the old container keeps ticking after the update is sent, so a
    boundary at the send time always reads about 1 s. Each tick carries the
    boot's id; the gap is the old boot's last tick to the next boot's first.
    No new-boot tick is not measurable (the caller must not pass on it)."""

    def test_the_gap_is_the_old_boots_last_tick_to_the_new_boots_first(self):
        # The update is sent at 100. The old container (bootA) keeps ticking
        # until 110, then 60 s of silence, then the new container (bootB)
        # starts at 170. The gap is 170 - 110 = 60: not 170 - 100 (from the
        # send time) and not the boundary-based 101 - 100 = 1.
        ticks = [(100 + i, "bootA") for i in range(11)] + [(170 + i, "bootB") for i in range(5)]
        assert sp._vp_tick_gap_across(ticks, "bootA") == 60

    def test_the_gap_ignores_earlier_boots(self):
        # An earlier boot's ticks are in the file; the gap is from the named
        # old boot to the boot that started after it, not to the file's start.
        ticks = (
            [(10 + i, "boot0") for i in range(3)]
            + [(100 + i, "bootA") for i in range(3)]
            + [(200 + i, "bootB") for i in range(3)]
        )
        assert sp._vp_tick_gap_across(ticks, "bootA") == 98  # 200 - 102

    def test_first_tick_preserves_same_second_and_overlap(self):
        clock = _FakeClock(1, start=100)
        t = int(clock())
        ticks = [(t, "A"), (t, "B"), (int(clock()), "B")]
        assert sp._vp_tick_gap_across(ticks, "A") == 0
        ticks.append((int(clock()), "A"))
        assert sp._vp_tick_gap_across(ticks, "A") == -2
        assert sp._vp_tick_gap_across(ticks, "B") is None

    def test_no_new_boot_ticks_is_not_measurable(self):
        # Only the old boot ticked: the new container never ticked. Not
        # measurable -- the caller must not pass on it (it is a fail).
        ticks = [(100 + i, "bootA") for i in range(5)]
        assert sp._vp_tick_gap_across(ticks, "bootA") is None

    def test_not_measurable_when_the_old_boot_never_ticked(self):
        ticks = [(100 + i, "bootB") for i in range(5)]
        assert sp._vp_tick_gap_across(ticks, "bootA") is None

    def test_not_measurable_when_unread(self):
        assert sp._vp_tick_gap_across(None, "bootA") is None
        assert sp._vp_tick_gap_across([], "bootA") is None


class TestWaitNewBoot:
    """The ticks file is append-only: on a rollback it still holds the EARLIER
    boot's ticks (the first boot's) alongside the old boot's. The wait ends
    only when a boot that started AFTER the old one has ticked -- never on an
    earlier boot's ticks (which would end it before the new container ticked,
    and the gap would then read not-measurable)."""

    def test_waits_past_earlier_boots_until_a_later_boot_ticks(self):
        # Three boots in the file: b0 (earliest), b1 (the boot we cut over
        # FROM), b2 (the new boot). The earlier boot's ticks must not end the
        # wait.
        polls = [
            # Polls 1-2: only the earlier boot and the old boot have ticked;
            # the new boot has not ticked yet.
            [(100 + i, "b0") for i in range(3)] + [(200 + i, "b1") for i in range(3)],
            [(100 + i, "b0") for i in range(3)] + [(200 + i, "b1") for i in range(4)],
            # Poll 3: the new boot b2 ticked after b1's last tick: the wait ends.
            [(100 + i, "b0") for i in range(3)]
            + [(200 + i, "b1") for i in range(4)]
            + [(250 + i, "b2") for i in range(2)],
        ]
        with (
            patch.object(sp, "_vp_read_ticks", side_effect=polls),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
            patch.object(sp.time, "sleep"),
        ):
            ticks = sp._vp_wait_new_boot("1", "b1", cap_s=100)
        assert ticks is not None
        assert "b2" in {bid for _, bid in ticks}
        assert sp._vp_tick_gap_across(ticks, "b1") is not None

    def test_times_out_and_hands_back_the_last_read_when_no_later_boot_ticked(
        self,
    ):
        # Only the earlier boot and the old boot ever tick: the wait runs out
        # and returns the last read ticks (the caller fails the phase).
        ticks = [(100 + i, "b0") for i in range(3)] + [(200 + i, "b1") for i in range(3)]
        with (
            patch.object(sp, "_vp_read_ticks", return_value=ticks),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
            patch.object(sp.time, "sleep"),
        ):
            got = sp._vp_wait_new_boot("1", "b1", cap_s=5)
        assert got == ticks


class TestVolumeReadback:
    """The marker + payload sums are read back over the same lease-shell exec
    the smoke already uses. An empty answer is unknown, never a pass."""

    SHA_A, SHA_B = "a" * 64, "b" * 64

    def _sha_out(self, a: str, b: str) -> str:
        return f"{a}  {sp.VP_MARKER_PATH}\n{b}  {sp.VP_PAYLOAD_PATH}\n"

    def test_parses_both_digests(self):
        with patch.object(
            sp, "_run", return_value=_completed(self._sha_out(self.SHA_A, self.SHA_B))
        ):
            assert sp._vp_read_shas("123456") == {
                "marker": self.SHA_A,
                "payload": self.SHA_B,
            }

    def test_parse_rejects_garbage(self):
        assert sp._vp_parse_shas("") is None
        assert sp._vp_parse_shas(f"{self.SHA_A}  /data/vp-marker\n") is None  # payload missing
        bad_line = "not-a-sha  /data/vp-marker\n" + f"{self.SHA_B}  /data/vp-payload.bin\n"
        assert sp._vp_parse_shas(bad_line) is None

    def test_empty_answer_is_unknown_never_pass(self):
        # rc=0 with empty stdout (the cold-stdout race): re-read, then unknown.
        with (
            patch.object(sp, "_run", return_value=_completed("", returncode=0)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._vp_read_shas("123456") is None

    def test_retries_then_reads_the_digests(self):
        good = _completed(self._sha_out(self.SHA_A, self.SHA_B), returncode=0)
        with (
            patch.object(sp, "_run", side_effect=[_completed("", returncode=0), good]),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._vp_read_shas("123456") == {
                "marker": self.SHA_A,
                "payload": self.SHA_B,
            }

    def test_nonzero_rc_is_unknown_after_retries(self):
        with (
            patch.object(sp, "_run", return_value=_completed("boom", returncode=1)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._vp_read_shas("123456") is None

    def test_a_missing_file_reads_as_missing_not_unknown(self):
        # The readback always exits 0 and says MISSING per absent file: a lost
        # file is a definitive answer (the caller FAILs it), not an unknown.
        out = f"MISSING {sp.VP_MARKER_PATH}\n{self.SHA_B}  {sp.VP_PAYLOAD_PATH}\n"
        assert sp._vp_parse_shas(out) == {"marker": "MISSING", "payload": self.SHA_B}

    def test_missing_is_definitive_and_not_re_read(self):
        out = f"MISSING {sp.VP_MARKER_PATH}\n{self.SHA_B}  {sp.VP_PAYLOAD_PATH}\n"
        with patch.object(sp, "_run", return_value=_completed(out)) as run:
            got = sp._vp_read_shas("123456")
        assert got == {"marker": "MISSING", "payload": self.SHA_B}
        assert run.call_count == 1

    def test_ticks_are_read_or_unknown(self):
        # One line per tick: the epoch seconds and the boot's id (the cutover
        # gap is measured between boots, so the id rides with every tick).
        now = int(time.time())
        out = "\n".join(f"{now - 5 + i} boot1" for i in range(5)) + "\n"
        with patch.object(sp, "_run", return_value=_completed(out)):
            assert sp._vp_read_ticks("123456") == [(now - 5 + i, "boot1") for i in range(5)]
        with (
            patch.object(sp, "_run", return_value=_completed("", returncode=0)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._vp_read_ticks("123456") is None

    def test_write_reports_ok_failed_unknown(self):
        with patch.object(sp, "_run", return_value=_completed("", returncode=0)):
            assert sp._vp_write("1", "printf x > /data/vp-marker") == "ok"
        with (
            patch.object(sp, "_run", return_value=_completed("", returncode=1)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._vp_write("1", "printf x > /data/vp-marker") == "failed"
        with (
            patch.object(sp, "_run", side_effect=subprocess.TimeoutExpired("cmd", 10)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._vp_write("1", "printf x > /data/vp-marker") == "unknown"


class TestCommandsSplitCleanly:
    """The lease-shell transport has no shell: it shlex.split()s every command
    into argv before sending it. A command with an unbalanced quote raises
    ValueError in the transport (the readback used to be missing its closing
    single quote). Every command the mode sends must split cleanly, and the
    sh -c readback must split to exactly [sh, -c, <script>]."""

    def _all_exec_commands(self) -> list[str]:
        sent: list[str] = []

        def fake_exec(dseq, command, timeout=60):
            sent.append(command)
            return _completed("ok")

        with patch.object(sp, "_vp_exec", fake_exec):
            sp._vp_write_files("123456")
            sp._vp_read_shas("123456")
            sp._vp_read_ticks("123456")
        return sent

    def test_every_exec_command_shlex_splits(self):
        sent = self._all_exec_commands()
        # marker write, payload write, sync, the readback(s), the ticks read.
        assert len(sent) >= 4, sent
        for cmd in sent:
            try:
                argv = shlex.split(cmd)
            except ValueError as e:
                pytest.fail(f"command does not shlex.split cleanly: {e}: {cmd!r}")
            assert argv, f"empty argv from {cmd!r}"

    def test_readback_splits_to_one_sh_c_script(self):
        # The per-file readback logic is ONE sh -c argument, not loose words
        # the transport would mis-split.
        readbacks = [c for c in self._all_exec_commands() if "sha256sum" in c]
        assert readbacks, "no readback command captured"
        for cmd in readbacks:
            argv = shlex.split(cmd)
            assert len(argv) == 3 and argv[0] == "sh" and argv[1] == "-c", argv
            assert "sha256sum" in argv[2]


class TestWriteFilesKnownSums:
    """The write-files readback is checked against the known sums of the exact
    bytes written (the marker text, 200 MB of zeros): an arbitrary digest is
    not a pass, and an empty file is not a pass."""

    def _known_shas(self) -> dict:
        return {
            "marker": hashlib.sha256(sp.VP_MARKER_CONTENT.encode()).hexdigest(),
            "payload": hashlib.sha256(b"\0" * (sp.VP_PAYLOAD_MB * 1024 * 1024)).hexdigest(),
        }

    def test_passes_when_the_readback_matches_the_known_content(self):
        with (
            patch.object(sp, "_vp_write", return_value="ok"),
            patch.object(sp, "_vp_read_shas", return_value=self._known_shas()),
        ):
            outcome, extra = sp._vp_write_files("123456")
        assert outcome == "PASS"
        assert extra["marker_sha256"] == self._known_shas()["marker"]

    def test_fails_when_the_readback_does_not_match_the_known_content(self):
        # rc=0, both digests well-formed -- but not the bytes we wrote.
        with (
            patch.object(sp, "_vp_write", return_value="ok"),
            patch.object(
                sp, "_vp_read_shas", return_value={"marker": "a" * 64, "payload": "b" * 64}
            ),
        ):
            outcome, _ = sp._vp_write_files("123456")
        assert outcome == "FAIL"

    def test_fails_when_a_file_is_lost_before_the_first_readback(self):
        lost = {"marker": "MISSING", "payload": self._known_shas()["payload"]}
        with (
            patch.object(sp, "_vp_write", return_value="ok"),
            patch.object(sp, "_vp_read_shas", return_value=lost),
        ):
            outcome, extra = sp._vp_write_files("123456")
        assert outcome == "FAIL"
        assert extra["lost_files"] == ["marker"]


class TestGoodUpdate:
    def _shas(self) -> dict:
        return {"marker": "a" * 64, "payload": "b" * 64}

    def test_cutover_excludes_boot_read(self):
        clock = _FakeClock(0)

        def read_boot(*args, **kwargs):
            clock.t += 40
            return "A"

        def update(*args, **kwargs):
            clock.t += 3
            return _completed()

        with (
            patch.object(sp.time, "monotonic", clock),
            patch.object(sp, "_vp_current_boot", read_boot),
            patch.object(sp, "_run", update),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(sp, "_vp_wait_new_boot", return_value=[(1, "A"), (2, "B")]),
        ):
            outcome, extra = sp._vp_good_update("x", "sdl", "uri", self._shas(), cap_s=10)
        assert outcome == "PASS"
        assert extra["cutover_s"] == 3

    def test_passes_when_the_new_marker_serves_and_the_files_survive(self):
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
            patch.object(
                sp,
                "_vp_wait_new_boot",
                return_value=[
                    (999_997, "bootA"),
                    (999_998, "bootA"),
                    (1_000_001, "bootB"),
                    (1_000_002, "bootB"),
                    (1_000_003, "bootA"),
                ],
            ),
            patch.object(sp.time, "time", lambda: 1_000_000),
        ):
            outcome, extra = sp._vp_good_update("123456", "/sdl-updated", "uri", self._shas())
        assert outcome == "PASS"
        assert extra["files_intact"] is True
        assert extra["cutover_s"] is not None and extra["cutover_s"] >= 0
        assert extra["tick_gap_s"] == -2
        # The boot serving now is handed back: the rollback takes its boot id
        # from here (read after this update, before the bad one is sent) and
        # never from a later exec (which cannot run once the bad update has
        # stopped this boot).
        assert extra["serving_boot"] == "bootB"

    def test_fails_when_the_update_command_errors(self):
        with (
            patch.object(sp, "_run", return_value=_completed("nope", returncode=1)),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
        ):
            outcome, _ = sp._vp_good_update("123456", "/sdl", "uri", self._shas())
        assert outcome == "FAIL"

    def test_fails_when_the_new_marker_never_serves(self):
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
            patch.object(sp.time, "monotonic", _FakeClock(60)),
            patch.object(sp.time, "sleep"),
        ):
            outcome, extra = sp._vp_good_update("123456", "/sdl", "uri", self._shas(), cap_s=100)
        assert outcome == "FAIL"
        assert extra["cutover_s"] is None

    def test_unknown_when_the_files_cannot_be_read_back(self):
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=None),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
        ):
            outcome, _ = sp._vp_good_update("123456", "/sdl", "uri", self._shas())
        assert outcome == "UNKNOWN"

    def test_fails_when_the_files_are_lost_after_the_update(self):
        # Files gone is the main failure this mode exists to catch: it is a
        # FAIL, not an unknown.
        lost = {"marker": "MISSING", "payload": "b" * 64}
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=lost),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
        ):
            outcome, extra = sp._vp_good_update("123456", "/sdl", "uri", self._shas())
        assert outcome == "FAIL"
        assert extra["files_intact"] is False

    def test_unknown_when_the_tick_file_was_never_readable(self):
        # The files survived, but the ticks file could not be read at all: the
        # gap is not measurable, and a not-measurable gap is never a pass.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
            patch.object(sp, "_vp_wait_new_boot", return_value=None),
        ):
            outcome, extra = sp._vp_good_update("123456", "/sdl", "uri", self._shas())
        assert outcome == "UNKNOWN"
        assert extra["tick_gap_s"] is None

    def test_unknown_when_the_serving_boot_could_not_be_read(self):
        # Without the old boot's id the gap cannot be anchored: unknown, never a
        # pass.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(sp, "_vp_current_boot", return_value=None),
        ):
            outcome, extra = sp._vp_good_update("123456", "/sdl", "uri", self._shas())
        assert outcome == "UNKNOWN"
        assert extra["tick_gap_s"] is None

    def test_fails_when_the_new_container_never_ticked(self):
        # The ticks file is readable but holds only the old boot's ticks: the
        # new container never ticked. That is a FAIL, not an unknown and never a
        # pass.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
            patch.object(
                sp, "_vp_wait_new_boot", return_value=[(999_997, "bootA"), (999_998, "bootA")]
            ),
        ):
            outcome, extra = sp._vp_good_update("123456", "/sdl", "uri", self._shas())
        assert outcome == "FAIL"
        assert extra["tick_gap_s"] is None

    def test_fails_when_a_sum_changes(self):
        changed = {"marker": "a" * 64, "payload": "c" * 64}
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_read_shas", return_value=changed),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
        ):
            outcome, extra = sp._vp_good_update("123456", "/sdl", "uri", self._shas())
        assert outcome == "FAIL"
        assert extra["files_intact"] is False


class TestBadUpdate:
    """The update to a container that cannot start is an OBSERVATION: status,
    events, and how long the old marker kept serving. Recorded, or unknown."""

    def test_records_status_events_and_how_long_the_old_marker_served(self):
        bodies = iter([sp.VP_BASELINE, sp.VP_BASELINE])

        def fetch(uri):
            try:
                return next(bodies)
            except StopIteration:
                raise OSError("unreachable") from None

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="failed"),
            patch.object(sp, "_vp_events", return_value=["line1", "line2"]),
            patch.object(sp, "_vp_read_ticks", return_value=[(100, "bA"), (101, "bA")]),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "RECORDED"
        assert extra["status"] == "failed"
        assert extra["old_marker"] == sp.VP_BASELINE
        assert extra["events"] == ["line1", "line2"]
        assert extra["old_marker_serving_s"] >= 1
        assert extra["watched_s"] is not None

    def test_watches_the_marker_that_is_live_when_the_bad_update_is_sent(self):
        # After a successful good update the serving container serves the
        # UPDATED marker; the watch reads THAT one (fetched before the update),
        # whatever the good update's outcome was.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_status", return_value="failed"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=10)
        assert outcome == "RECORDED"
        assert extra["old_marker"] == sp.VP_UPDATED
        assert extra["old_marker_serving_s"] >= 5  # it served across the watch window

    def test_transient_fetch_failures_do_not_end_the_watch(self):
        # A 502/timeout on one poll is not the marker going away: only a run
        # of consecutive unreadable polls counts as a stop.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            # The pre-read (call 1) succeeds; the first watch poll (call 2)
            # is a transient 502, not the marker going away.
            if len(fetches) == 2:
                raise OSError("502")
            return sp.VP_UPDATED

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="failed"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=10)
        assert outcome == "RECORDED"
        assert extra["old_marker_serving_s"] >= 1
        assert len(fetches) >= 3  # it kept watching through the failed poll

    def test_unknown_when_the_status_is_unreadable(self):
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_status", return_value="unknown"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "UNKNOWN"
        assert extra["status"] == "unknown"

    def test_unknown_when_the_update_command_fails(self):
        with (
            patch.object(sp, "_run", return_value=_completed("x", returncode=1)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=1)
        assert outcome == "UNKNOWN"
        assert extra["status"] == "unknown"


class TestBadUpdateLiveMarker:
    """The bad-update watch READS the live marker (fetched just before the
    update is sent) instead of inferring it from the good update's outcome, and
    a watch that never read the ingress is unknown, never a recorded 0 s (an
    unread value is never a pass)."""

    def test_the_watch_that_never_read_the_marker_is_unknown(self):
        # Every fetch (the pre-read and the whole watch) is a transport error:
        # the watch never read the live marker, so it is unknown, not a
        # recorded 0 s.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=OSError("unreachable")),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=10)
        assert outcome == "UNKNOWN"
        assert extra["old_marker_serving_s"] is None

    def test_a_successful_pre_read_with_only_failed_watch_reads_is_unknown(self):
        # The pre-read succeeds (the marker is live), then EVERY watch read is
        # a transport error (a timeout / refused connection is not an answer):
        # the watch never read the marker after the update, so it is unknown,
        # never a recorded 0 s.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            if len(fetches) == 1:
                return sp.VP_UPDATED  # the pre-read, before the update is sent
            raise OSError("timeout")  # the whole watch: not an answer

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "UNKNOWN"
        assert extra["old_marker_serving_s"] is None
        assert len(fetches) >= 4  # the pre-read, then the whole failed watch

    def test_the_watch_reads_the_serving_marker_not_the_inferred_one(self):
        # The serving container answers with the UPDATED marker (the good
        # update served it); the watch reads THAT one, whatever the good
        # update's outcome was. Watching the baseline would break on poll 1.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_UPDATED),
            patch.object(sp, "_vp_status", return_value="failed"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=10)
        assert outcome == "RECORDED"
        assert extra["old_marker"] == sp.VP_UPDATED
        assert extra["old_marker_serving_s"] >= 5


class TestBadUpdateHttpAnswers:
    """A 502/503 from the ingress is an ANSWER (it says the marker is not
    served); a timeout or a refused connection is not an answer. Several 5xx
    in a row are an observed stop; a single 5xx is not a stop; transport
    errors alone leave the watch unread (unknown, never a recorded 0 s)."""

    def _http_503(self) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            "http://vp.example.host/", 503, "Service Unavailable", Message(), None
        )

    def test_consecutive_http_errors_are_an_observed_stop(self):
        # The pre-read succeeds (the marker is live); after the update the
        # ingress answers 503 in a row: that is a read of "the marker is not
        # served", an observed stop -- RECORDED, never an unknown.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            if len(fetches) == 1:
                return sp.VP_UPDATED  # the pre-read, before the update is sent
            raise self._http_503()

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "RECORDED"
        assert extra["old_marker_serving_s"] == 0
        assert extra["watched_s"] > 0
        assert len(fetches) == 1 + sp.VP_BAD_FETCH_FAILURES  # pre-read + the run of 5xx

    def test_a_single_http_error_is_not_a_stop(self):
        # One 503 between successful reads is not the marker going away: the
        # watch keeps going and still records the marker serving.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            if len(fetches) == 2:  # the first watch poll: a transient 503
                raise self._http_503()
            return sp.VP_UPDATED

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=10)
        assert outcome == "RECORDED"
        assert extra["old_marker_serving_s"] > 0
        assert len(fetches) >= 4  # it kept watching through the 503


class TestBadUpdateStopConfirmation:
    """A stop is CONFIRMED only by a run of consecutive 5xx (or a real read
    that the marker is gone). Neither a transient answer nor a non-5xx answer
    proves a stop on its own: a single 503 followed by only timeouts, a
    deadline that arrives before the run is confirmed, or a run of 401/404
    without a real observation must stay UNKNOWN with no fabricated serving
    seconds. A real earlier read of the marker is never overwritten by a
    later failed fetch. A full consecutive run of 5xx still records the stop."""

    def _http(self, code: int) -> urllib.error.HTTPError:
        return urllib.error.HTTPError(
            "http://vp.example.host/", code, f"HTTP {code}", Message(), None
        )

    def test_a_single_503_then_only_timeouts_is_unknown(self):
        # One 503 is not a stop. If only timeouts follow (no run of 5xx is
        # ever confirmed), the watch never read the marker after the update:
        # unknown, never RECORDED with a fabricated serving time.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            if len(fetches) == 1:
                return sp.VP_UPDATED  # the pre-read, before the update is sent
            if len(fetches) == 2:
                raise self._http(503)  # a single 503: not a stop
            raise OSError("timeout")  # then only timeouts

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "UNKNOWN"
        assert extra["old_marker_serving_s"] is None

    def test_the_deadline_before_a_confirmed_run_is_unknown(self):
        # Two 503s (one short of the confirmed run) then the deadline: the
        # stop was never confirmed, so it is unknown, not a recorded stop.
        fetches: list = []
        clock = _FakeClock(0)

        def sleep(seconds):
            clock.t += seconds

        def fetch(uri, timeout=10):
            fetches.append(1)
            if len(fetches) == 1:
                return sp.VP_UPDATED  # the pre-read, before the update is sent
            raise self._http(503)  # 503, 503, ... (the run is never confirmed)

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep", sleep),
            patch.object(sp.time, "monotonic", clock),
        ):
            # The deadline ends the watch after two 503s, one short of the
            # confirmed run (VP_BAD_FETCH_FAILURES == 3).
            outcome, extra = sp._vp_bad_update("x", "sdl", "uri", watch_s=1000, deadline=10.0)
        assert len(fetches) == 3
        assert outcome == "UNKNOWN"
        assert extra["old_marker_serving_s"] is None

    def test_a_run_of_non_5xx_answers_is_unknown(self):
        # A 401/404 is not an answer that the marker stopped serving: a run
        # of them (with no real read) proves nothing -- unknown, never a
        # recorded stop.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            if len(fetches) == 1:
                return sp.VP_UPDATED  # the pre-read, before the update is sent
            raise self._http(401 if len(fetches) % 2 == 0 else 404)

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "UNKNOWN"
        assert extra["old_marker_serving_s"] is None

    def test_a_real_read_is_not_overwritten_by_a_failed_fetch(self):
        # A real read of the serving marker anchors the serving time; a later
        # 503 (a failed fetch) must not overwrite it. The watch still ends
        # RECORDED on the real read, with the real read's serving time.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            if len(fetches) <= 2:
                return sp.VP_UPDATED  # the pre-read, then a real read
            if len(fetches) == 3:
                raise self._http(503)  # a failed fetch: must not overwrite
            raise OSError("timeout")  # then only timeouts

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "RECORDED"
        # The real read (the 2nd fetch) is the anchor: under _FakeClock(1) it
        # is exactly 2 s after t0 -- not the later 503's time.
        assert extra["old_marker_serving_s"] == 2.0

    def test_consecutive_mixed_502_503_are_an_observed_stop(self):
        # A run of 5xx -- 502 and 503 mixed -- is a confirmed observed stop:
        # RECORDED (never a pass), exactly the pre-read plus the run of 5xx.
        fetches: list = []

        def fetch(uri):
            fetches.append(1)
            if len(fetches) == 1:
                return sp.VP_UPDATED  # the pre-read, before the update is sent
            raise self._http(502 if len(fetches) % 2 == 0 else 503)

        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp, "_vp_status", return_value="running"),
            patch.object(sp, "_vp_events", return_value=[]),
            patch.object(sp, "_vp_read_ticks", return_value=None),
            patch.object(sp.time, "sleep"),
            patch.object(sp.time, "monotonic", _FakeClock(1)),
        ):
            outcome, extra = sp._vp_bad_update("123456", "/sdl-bad", "uri", watch_s=100)
        assert outcome == "RECORDED"
        assert extra["old_marker_serving_s"] is not None
        assert len(fetches) == 1 + sp.VP_BAD_FETCH_FAILURES


class TestRollback:
    def _shas(self) -> dict:
        return {"marker": "a" * 64, "payload": "b" * 64}

    def test_passes_when_the_baseline_serves_again_and_the_files_survive(self):
        # The boot id is passed in (read after the good update, before the bad
        # one was sent): the ticks file still holds the EARLIER boot's ticks,
        # and the gap is from bootA's last tick to bootB's first, not to the
        # earlier boot's.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(
                sp,
                "_vp_wait_new_boot",
                return_value=[
                    (999_990, "boot0"),
                    (999_997, "bootA"),
                    (999_998, "bootA"),
                    (1_000_001, "bootB"),
                    (1_000_002, "bootB"),
                ],
            ),
            patch.object(sp.time, "time", lambda: 1_000_000),
        ):
            outcome, extra = sp._vp_rollback(
                "123456", "/sdl-baseline", "uri", self._shas(), "bootA"
            )
        assert outcome == "PASS"
        assert extra["files_intact"] is True
        assert extra["rollback_s"] is not None
        assert extra["tick_gap_s"] == 3

    def test_the_boot_id_is_passed_in_not_read_from_a_later_exec(self):
        # The bad update may have stopped this boot (and then no exec runs on
        # it): the rollback takes the boot id read BEFORE the bad update was
        # sent and never execs for one.
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(sp, "_vp_current_boot") as current_boot,
            patch.object(
                sp,
                "_vp_wait_new_boot",
                return_value=[
                    (999_990, "boot0"),
                    (999_997, "bootA"),
                    (999_998, "bootA"),
                    (1_000_001, "bootB"),
                ],
            ),
        ):
            outcome, extra = sp._vp_rollback("123456", "/sdl", "uri", self._shas(), "bootA")
        current_boot.assert_not_called()
        assert outcome == "PASS"
        assert extra["tick_gap_s"] == 3

    def test_fails_when_the_baseline_never_serves(self):
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", side_effect=OSError("down")),
            patch.object(sp.time, "monotonic", _FakeClock(60)),
            patch.object(sp.time, "sleep"),
        ):
            outcome, extra = sp._vp_rollback(
                "123456", "/sdl", "uri", self._shas(), "bootA", cap_s=100
            )
        assert outcome == "FAIL"
        assert extra["rollback_s"] is None

    def test_unknown_when_the_files_cannot_be_read_back(self):
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_read_shas", return_value=None),
        ):
            outcome, _ = sp._vp_rollback("123456", "/sdl", "uri", self._shas(), "bootA")
        assert outcome == "UNKNOWN"

    def test_fails_when_the_files_are_lost_after_the_rollback(self):
        lost = {"marker": "a" * 64, "payload": "MISSING"}
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_read_shas", return_value=lost),
        ):
            outcome, extra = sp._vp_rollback("123456", "/sdl", "uri", self._shas(), "bootA")
        assert outcome == "FAIL"
        assert extra["files_intact"] is False

    def test_unknown_when_the_tick_file_was_never_readable(self):
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_read_shas", return_value=self._shas()),
            patch.object(sp, "_vp_wait_new_boot", return_value=None),
        ):
            outcome, extra = sp._vp_rollback("123456", "/sdl", "uri", self._shas(), "bootA")
        assert outcome == "UNKNOWN"
        assert extra["tick_gap_s"] is None

    def test_fails_when_a_sum_changes(self):
        changed = {"marker": "e" * 64, "payload": "b" * 64}
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_read_shas", return_value=changed),
        ):
            outcome, extra = sp._vp_rollback("123456", "/sdl", "uri", self._shas(), "bootA")
        assert outcome == "FAIL"
        assert extra["files_intact"] is False


class TestCloseOnChain:
    """The hard end: the close is verified by reading the deployment's state
    back; only a read-confirmed CLOSED deployment passes. Any other state --
    or an unread state -- fails loudly (never a pass)."""

    def _api_with(self, detail):
        api = MagicMock()
        api.get_deployment.return_value = detail
        return patch.object(sp, "_api", return_value=api)

    def test_closed_when_the_chain_says_closed(self):
        with self._api_with({"deployment": {"state": "closed"}, "leases": []}):
            assert sp._vp_close_on_chain("1") == "closed"

    def test_not_closed_when_still_live(self):
        with self._api_with(
            {"deployment": {"state": "running"}, "leases": [{"state": "running"}]}
        ):
            assert sp._vp_close_on_chain("1") == "not-closed"

    def test_not_closed_when_failed(self):
        with self._api_with({"deployment": {"state": "failed"}, "leases": []}):
            assert sp._vp_close_on_chain("1") == "not-closed"

    def test_an_active_deployment_with_a_closed_lease_is_not_closed(self):
        # A closed lease can coexist with an active deployment (retained
        # escrow): the close is decided by the deployment state alone.
        detail = {"deployment": {"state": "active"}, "leases": [{"state": "closed"}]}
        with self._api_with(detail):
            assert sp._vp_close_on_chain("1") == "not-closed"

    def test_unknown_when_unreadable(self):
        api = MagicMock()
        api.get_deployment.side_effect = AkashAPIError("API Error (500): boom", status=500)
        with patch.object(sp, "_api", return_value=api):
            assert sp._vp_close_on_chain("1") == "unknown"

    def test_unknown_on_404(self):
        api = MagicMock()
        api.get_deployment.side_effect = AkashAPIError("API Error (404): not found", status=404)
        with patch.object(sp, "_api", return_value=api):
            assert sp._vp_close_on_chain("1") == "unknown"


class TestBudgetAndVerdict:
    @staticmethod
    def _verdict(results, *, cleanup_verified: bool | None = True, written=True, run_s=1.0):
        return sp._vp_verdict(
            results,
            run_s=run_s,
            cleanup_verified=cleanup_verified,
            crashed=False,
            write_verified=written,
        )

    def test_the_runtime_limit_is_two_hours(self):
        assert sp.VP_RUNTIME_LIMIT_S == 2 * 3600

    def test_within_budget(self):
        assert sp._vp_within_budget(run_start=0.0, now=7199.0) is True
        assert sp._vp_within_budget(run_start=0.0, now=7201.0) is False

    def test_verdict_failed_on_a_phase_failure(self):
        res = {**sp._VP_PASS_RESULTS, "write-files": "FAIL", "rollback": "-"}
        assert self._verdict(res) == "FAILED"

    def test_verdict_failed_on_unverified_result(self):
        assert self._verdict(sp._VP_PASS_RESULTS, written=False) == "FAILED"

    @pytest.mark.parametrize("close", ["UNKNOWN", "-", "SKIPPED"])
    def test_verdict_failed_without_verified_close(self, close):
        res = {**sp._VP_PASS_RESULTS, "close": close, "rollback": "-"}
        assert self._verdict(res) == "FAILED"
        assert self._verdict(sp._VP_PASS_RESULTS, cleanup_verified=False) == "FAILED"
        assert self._verdict(sp._VP_PASS_RESULTS, cleanup_verified=None) == "FAILED"

    def test_verdict_failed_over_budget_even_with_skip(self):
        res = {**sp._VP_PASS_RESULTS, "rollback": "SKIPPED"}
        assert self._verdict(res, run_s=7200.01) == "FAILED"

    @pytest.mark.parametrize("outcome", ["SKIPPED", "-", "UNKNOWN"])
    def test_verdict_inconclusive_on_incomplete_proof(self, outcome):
        res = {**sp._VP_PASS_RESULTS, "rollback": outcome}
        assert self._verdict(res) == "INCONCLUSIVE"

    def test_verdict_passed_at_budget_with_all_evidence(self):
        res = dict.fromkeys(sp.VP_PHASES, "PASS")
        res["bad-update"] = "RECORDED"
        assert self._verdict(res, run_s=7200) == "PASSED"

    def test_verdict_requires_the_exact_expected_outcomes(self):
        # PASSED is a whitelist, not a blacklist: an all-PASS mix whose
        # bad-update is not RECORDED is not the expected proof.
        ok = {p: "PASS" for p in sp.VP_PHASES}
        ok["bad-update"] = "PASS"
        assert self._verdict(ok) == "INCONCLUSIVE"


class TestVolumeProofRunOnFakes:
    """The whole mode on fakes: everything it prints is captured (the repo and
    its CI logs are public), and the order is pinned: files and the good update
    first, then the bad update, then the rollback, then the on-chain close."""

    DSEQ = "1784300000001"

    def _run_mode(
        self,
        monkeypatch,
        tmp_path,
        *,
        closed_after_destroy: bool = True,
        sha_stdout: str | None = None,
        bad_stops: bool = True,
        force_chain_state: str | None = None,
        deploy_error: str | None = None,
        cleanup=None,
        case="success",
        clock=None,
    ):
        state: dict = {
            "serving": sp.VP_BASELINE,
            "cmds": [],
            "sdls": [],
            "closed": False,
            "cleanups": [],
            "timeouts": [],
            "sweep": MagicMock(),
            "deploys": [],
            # The boots that have started, each [id, first tick epoch, last
            # tick epoch or None while it is the one serving]. The ticks file
            # is append-only: an earlier boot's ticks stay in it (a rollback
            # must not mistake them for the new boot).
            "boots": [],
            # True once the bad update has stopped the old container: exec and
            # the ticks file fail until the rollback starts a new boot.
            "stopped": False,
        }
        result_file = tmp_path / "vp-result.json"
        if sha_stdout is None:
            # The readback must match the known sums of the exact bytes written.
            marker_sha = hashlib.sha256(sp.VP_MARKER_CONTENT.encode()).hexdigest()
            zeros_sha = hashlib.sha256(b"\0" * (sp.VP_PAYLOAD_MB * 1024 * 1024)).hexdigest()
            sha_stdout = f"{marker_sha}  {sp.VP_MARKER_PATH}\n{zeros_sha}  {sp.VP_PAYLOAD_PATH}\n"

        def fake_deploy(sdl_path, provider, dseq_ref, *, max_bid_uact):
            assert max_bid_uact == 1000
            state["deploys"].append(provider)
            if case == "kill-deploy":
                os.kill(os.getpid(), signal.SIGKILL)
            dseq_ref.update(dseq=self.DSEQ, owner="owner", groups=["g"])
            if case == "deadline":
                assert clock is not None
                clock.advance(sp.VP_RUNTIME_LIMIT_S + 1)
            if deploy_error:
                raise RuntimeError(deploy_error)
            # The first boot starts ticking at deploy (one epoch-seconds line
            # per second, tagged with the boot's id).
            state["boots"] = [["b1", int(time.time()), None]]
            return self.DSEQ, "ok"

        def fake_verified_cleanup(ref):
            state["cleanups"].append(ref["dseq"])
            if case == "late-close":
                assert clock is not None
                clock.advance(7)
            if cleanup:
                cleanup()
            state["closed"] = closed_after_destroy
            return closed_after_destroy

        def record_timeout(word, timeout):
            if clock:
                state["timeouts"].append((word, timeout, sp.VP_RUNTIME_LIMIT_S - clock.t))
                clock.advance(0.25)

        def fake_run(cmd, **kw):
            state["cmds"].append(cmd)
            word = cmd[3]
            record_timeout(word, kw["timeout"])
            if word == "exec":
                if state["stopped"]:
                    # A stopped container cannot be exec'd into: every read is
                    # unknown until the rollback starts a new boot.
                    return _completed("container is stopped", returncode=1)
                # The command reaches the transport as ONE string; the real
                # lease-shell transport shlex.split()s it into argv (no shell),
                # so shell syntax must ride inside an explicit `sh -c '<script>'`
                # argument. Emulate that split here (match what the code sends).
                argv = shlex.split(cmd[4])
                script = argv[2] if len(argv) > 2 and argv[0] == "sh" and argv[1] == "-c" else ""
                if "sha256sum" in script:
                    return _completed(sha_stdout)
                if "ticks.log" in " ".join(argv):
                    if case in ("stale", "fresh", "ambiguous", "seen-during-watch"):
                        boots = "A"
                        if state["sdls"]:
                            boots = "AB" if case == "seen-during-watch" else "ABC"
                            if case == "ambiguous":
                                boots += "B"
                        if len(state["sdls"]) >= 2 and case == "seen-during-watch":
                            boots += "C"
                        if len(state["sdls"]) == 3 and case in ("fresh", "ambiguous"):
                            boots += "D"
                        lines = [f"{1_700_000_000 + i} {b}" for i, b in enumerate(boots)]
                        return _completed("\n".join(lines))
                    # Every boot that has started ticks into the same file. A
                    # boot that is still serving ticks to the previous second;
                    # a replaced/stopped one stopped where it was closed. An
                    # earlier boot's ticks stay in the file (append-only).
                    now = int(time.time())
                    lines = []
                    for bid, first, last in state["boots"]:
                        end = now - 1 if last is None else min(last, now - 1)
                        for e in range(first, end + 1):
                            lines.append(f"{e} {bid}")
                    if case == "over-budget" and len(state["boots"]) == 3:
                        assert clock is not None
                        clock.t = sp.VP_RUNTIME_LIMIT_S + 1
                    return _completed("\n".join(lines) + "\n")
                if argv[:1] == ["echo"]:
                    return _completed("exec-ready-probe\n")
                return _completed("")
            if word == "update":
                i = cmd.index("--sdl")
                sdl = Path(cmd[i + 1]).read_text(encoding="utf-8")
                state["sdls"].append(sdl)  # captured before the run cleans its temp dir
                now = int(time.time())
                if "exit 1" in sdl:
                    if bad_stops:
                        # The bad update stops the old container: it stops
                        # ticking, cannot be exec'd into, and the ingress has
                        # no backend for it (a 503, an answer) until the
                        # rollback.
                        last_boot = state["boots"][-1]
                        if last_boot[2] is None:
                            last_boot[2] = now - 1
                        state["stopped"] = True
                        state["serving"] = None
                else:
                    # A container that starts gets a fresh boot id; the boot
                    # it replaces stops ticking where it is closed.
                    last_boot = state["boots"][-1]
                    if last_boot[2] is None:
                        last_boot[2] = now - 1
                    state["stopped"] = False
                    state["boots"].append([f"b{len(state['boots']) + 1}", now, None])
                    state["serving"] = sp.VP_UPDATED if sp.VP_UPDATED in sdl else sp.VP_BASELINE
                return _completed("updated\n")
            if word == "status":
                return _completed('{"status": "running", "provider": "p"}')
            if word == "events":
                return _completed(
                    "2m30s  Normal  Started  pod  started container\n"
                    "5s  Warning  BackOff  pod  back-off\n"
                )
            return _completed("")

        def fake_fetch(uri, timeout=10):
            record_timeout("fetch", timeout)
            if state["stopped"]:
                # The ingress still answers, but with no backend: a 503 (an
                # ANSWER that the marker is not served), not a transport error.
                raise urllib.error.HTTPError(
                    "http://vp.example.host/", 503, "Service Unavailable", Message(), None
                )
            return state["serving"]

        api = MagicMock()

        def fake_get_deployment(dseq):
            if state["closed"] and case == "late-close":
                assert clock is not None
                clock.advance(2)
            if state["closed"] or force_chain_state:
                return {"deployment": {"state": force_chain_state or "closed"}, "leases": []}
            return {
                "deployment": {"state": "running"},
                "leases": [
                    {
                        "state": "running",
                        "status": {
                            "services": {"probe": {"available": 1, "uris": ["vp.example.host"]}}
                        },
                    }
                ],
            }

        api.get_deployment.side_effect = fake_get_deployment

        monkeypatch.setenv("AKASH_API_KEY", "test-key")
        monkeypatch.setattr(sp, "sweep_orphan_probes", state["sweep"])
        monkeypatch.setattr(sp, "_deploy", fake_deploy)
        monkeypatch.setattr(sp, "verified_cleanup", fake_verified_cleanup)
        monkeypatch.setattr(sp, "_run", fake_run)
        monkeypatch.setattr(sp, "_fetch", fake_fetch)
        monkeypatch.setattr(sp, "_api", lambda: api)
        monkeypatch.setattr(sp, "_generate_keypair", lambda: "/fake/key")
        if case == "late-close":

            def finish_rollback(*args, **kwargs):
                assert clock is not None
                clock.t = sp.VP_RUNTIME_LIMIT_S - 1
                return "PASS", {}

            monkeypatch.setattr(sp, "_vp_rollback", finish_rollback)
        monkeypatch.setattr(sp.time, "sleep", clock.advance if clock else lambda s: None)
        # A deterministic epoch clock (real-epoch scale, so the ticks are
        # epoch-seconds tokens): the update boundaries and the fake ticks come
        # from the same source, so a tick newer than the boundary always
        # appears (the real clock could lag by a second).
        monkeypatch.setattr(sp.time, "time", _FakeClock(1, start=1_700_000_000))
        if clock:
            monkeypatch.setattr(sp.time, "monotonic", clock)
        elif not bad_stops:
            # The old container keeps serving through the whole watch window,
            # so the watch runs to its cap: a stepped monotonic clock keeps the
            # run deterministic and fast.
            monkeypatch.setattr(sp.time, "monotonic", _FakeClock(1))

        argv = ["smoke_providers", "--volume-proof", "--provider", "prov1"]
        monkeypatch.delenv("SMOKE_VP_RESULT_FILE", raising=False)
        if case == "env":
            monkeypatch.setenv("SMOKE_VP_RESULT_FILE", str(result_file))
        elif case != "no-path":
            argv.extend(["--vp-result-file", str(result_file)])
        if case == "sweep-only":
            argv.append("--sweep-only")
        elif case != "no-path":
            argv.append("--no-sweep")
        monkeypatch.setattr(sys, "argv", argv)
        rc = sp.main()
        return rc, result_file, state

    def test_all_timeouts_fit_the_remaining_budget(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sp, "VP_RUNTIME_LIMIT_S", sp.VP_CLOSE_RESERVE_S + 30)
        rc, _, state = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert rc == 0
        assert {word for word, _, _ in state["timeouts"]} == {
            "exec",
            "fetch",
            "update",
            "status",
            "events",
        }
        assert all(0 < t <= left - sp.VP_CLOSE_RESERVE_S for _, t, left in state["timeouts"])

    @pytest.mark.parametrize("phase", ["write-files", "good-update"])
    def test_deadline_skip_is_recorded(self, monkeypatch, tmp_path, phase):
        clock = _FakeClock(0)
        monkeypatch.setattr(sp.time, "monotonic", clock)

        def finish_previous(*args, **kwargs):
            clock.t = sp.VP_RUNTIME_LIMIT_S - sp.VP_CLOSE_RESERVE_S + 1
            if phase == "write-files":
                return 1.0
            return "PASS", {"marker_sha256": "a", "payload_sha256": "b"}

        previous = "_vp_wait_serving" if phase == "write-files" else "_vp_write_files"
        monkeypatch.setattr(sp, previous, finish_previous)
        rc, path, _ = self._run_mode(monkeypatch, tmp_path)
        result = json.loads(path.read_text())
        by = {p["feature"]: p for p in result["phases"]}
        assert rc == 1
        assert result["verdict"] == "FAILED"
        assert by[phase]["outcome"] == "SKIPPED"
        assert by[phase]["latency_s"] is None
        assert by["close"]["outcome"] == "PASS"

    def test_expired_exec_skips_ingress_and_later_phases(self, monkeypatch, tmp_path):
        clock = _FakeClock(0)
        ingress = MagicMock(return_value="example.org")
        monkeypatch.setattr(sp, "_ingress_uri", ingress)
        monkeypatch.setattr(sp, "VP_RUNTIME_LIMIT_S", sp.VP_CLOSE_RESERVE_S + 7)
        monkeypatch.setattr(sp, "_wait_exec_ready", lambda *a, **kw: clock.advance(1))
        rc, path, state = self._run_mode(monkeypatch, tmp_path, clock=clock)
        ingress.assert_not_called()
        assert rc == 1
        assert state["cleanups"] == [self.DSEQ]
        phases = json.loads(path.read_text())["phases"]
        assert all(p["outcome"] == "SKIPPED" for p in phases[2:-1])
        assert all(p["latency_s"] is None for p in phases[2:-1])

    def test_ingress_lookup_has_only_the_remaining_time(self, monkeypatch, tmp_path):
        clock = _FakeClock(0)
        limits = []

        def ingress(dseq):
            limits.append(timer.call_args.args[1] if timer.called else None)
            clock.advance(1.75)
            return "example.org"

        monkeypatch.setattr(sp, "_ingress_uri", ingress)
        monkeypatch.setattr(sp, "VP_RUNTIME_LIMIT_S", sp.VP_CLOSE_RESERVE_S + 8)
        with patch.object(signal, "setitimer") as timer:
            rc, _, state = self._run_mode(monkeypatch, tmp_path, clock=clock)
        assert limits == [1.75]
        assert rc == 1
        assert [word for word, _, _ in state["timeouts"]] == ["exec"]
        assert state["cleanups"] == [self.DSEQ]

    def test_over_budget_after_last_phase_fails_before_cleanup(self, monkeypatch, tmp_path):
        clock = _FakeClock(0)

        def finish_late(*args, **kwargs):
            clock.t = sp.VP_RUNTIME_LIMIT_S + 0.01
            return "PASS", {}

        monkeypatch.setattr(sp, "_vp_rollback", finish_late)
        rc, path, state = self._run_mode(monkeypatch, tmp_path, clock=clock)
        assert rc == 1
        assert json.loads(path.read_text())["verdict"] == "FAILED"
        assert state["cleanups"] == [self.DSEQ]

    def test_cleanup_exception_still_records_close(self, monkeypatch, tmp_path):
        cleanup = MagicMock(side_effect=RuntimeError("cleanup failed"))
        read_close = MagicMock(return_value="closed")
        monkeypatch.setattr(sp, "_vp_close_on_chain", read_close)
        rc, path, _ = self._run_mode(monkeypatch, tmp_path, cleanup=cleanup)
        read_close.assert_called_once_with(self.DSEQ)
        result = json.loads(path.read_text())
        close = result["phases"][-1]
        assert rc == 1
        assert result["verdict"] == "FAILED"
        assert close["outcome"] == "FAIL"
        assert close["on_chain"] == "closed"
        assert close["cleanup_verified"] is False

    def test_close_latency_includes_destroy_and_verification(self, monkeypatch, tmp_path):
        clock = _FakeClock(0)
        monkeypatch.setattr(sp.time, "monotonic", clock)

        def destroy():
            clock.t += 7

        def verify(dseq):
            clock.t += 2
            return "closed"

        monkeypatch.setattr(sp, "_vp_close_on_chain", verify)
        rc, path, _ = self._run_mode(monkeypatch, tmp_path, cleanup=destroy)
        assert rc == 0
        assert json.loads(path.read_text())["phases"][-1]["latency_s"] == 9

    def test_unexpected_close_error_writes_failed_result(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sp, "_vp_close_on_chain", MagicMock(side_effect=LookupError))
        rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        result = json.loads(path.read_text())
        assert rc == 1
        assert result["verdict"] == "FAILED"
        assert result["phases"][-1]["on_chain"] == "unknown"
        assert result["phases"][-1]["outcome"] == "FAIL"

    def test_interrupted_destroy_still_recovers(self, monkeypatch, tmp_path):
        clock = _FakeClock(0)

        def destroy():
            if clock.t < sp.VP_RUNTIME_LIMIT_S:
                clock.t = sp.VP_RUNTIME_LIMIT_S
                raise sp._VPReadExpired
            clock.advance(1)

        with patch.object(signal, "setitimer"):
            rc, path, state = self._run_mode(monkeypatch, tmp_path, clock=clock, cleanup=destroy)
        assert rc == 1
        assert state["cleanups"] == [self.DSEQ, self.DSEQ]
        assert json.loads(path.read_text())["phases"][-1]["outcome"] == "PASS"

    def test_broken_cleanup_announcement_cannot_skip_destroy(self, monkeypatch, tmp_path, capsys):
        def announce(message, **kwargs):
            if "cleanup: destroying" in message:
                raise BrokenPipeError

        monkeypatch.setattr("builtins.print", announce)
        rc, path, state = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert state["cleanups"] == [self.DSEQ]
        assert json.loads(path.read_text())["phases"][-1]["on_chain"] == "closed"
        assert rc == 0

    @pytest.mark.parametrize(
        ("remaining", "answer", "limits"),
        [
            (1, "alarm", [1]),
            (0, "none", []),
            (-1, "alarm", [120]),
            (-1, "not-closed", [120]),
            (-1, "closed", [120]),
        ],
    )
    def test_close_read_has_one_bounded_attempt(
        self, monkeypatch, tmp_path, remaining, answer, limits
    ):
        clock = _FakeClock(0)
        attempts = []

        def destroy():
            clock.t = sp.VP_RUNTIME_LIMIT_S - remaining

        def verify(dseq):
            attempts.append(timer.call_args.args[1])
            if answer == "alarm" and len(attempts) == 1:
                clock.advance(attempts[0])
                raise sp._VPReadExpired
            return answer

        monkeypatch.setattr(sp, "_vp_close_on_chain", verify)
        with patch.object(signal, "setitimer") as timer:
            rc, path, state = self._run_mode(monkeypatch, tmp_path, clock=clock, cleanup=destroy)
        result = json.loads(path.read_text())
        assert state["cleanups"] == [self.DSEQ]
        assert attempts == limits
        assert rc == 1
        assert result["verdict"] == "FAILED"
        close = result["phases"][-1]
        assert close["on_chain"] == ("unknown" if answer in ("alarm", "none") else answer)
        if answer != "closed":
            assert close["dseq"] == self.DSEQ

    def test_successful_close_past_budget_fails(self, monkeypatch, tmp_path):
        rc, path, state = self._run_mode(
            monkeypatch, tmp_path, clock=_FakeClock(0), case="late-close"
        )
        result = json.loads(path.read_text())
        assert state["cleanups"] == [self.DSEQ]
        assert result["phases"][-1]["outcome"] == "PASS"
        assert result["phases"][-1]["latency_s"] == 9
        assert result["run_s"] == result["budget_s"] + 8
        assert result["verdict"] == "FAILED"
        assert rc == 1

    def test_stalled_late_report_exits_red(self, monkeypatch, tmp_path):
        dump = json.dump
        limits = []

        def stall(result, stream, **kwargs):
            if result["verdict"] == "FAILED":
                limits.append(timer.call_args.args[1])
                raise sp._VPReadExpired
            dump(result, stream, **kwargs)

        monkeypatch.setattr(sp.json, "dump", stall)
        with patch.object(signal, "setitimer") as timer:
            rc, path, _ = self._run_mode(
                monkeypatch, tmp_path, clock=_FakeClock(0), case="late-close"
            )
        assert limits == [60]
        assert rc == 1
        assert json.loads(path.read_text())["verdict"] == "UNFINISHED"

    @pytest.mark.parametrize("offset", [-0.01, 0.01])
    def test_unrounded_close_time_decides_verdict(self, monkeypatch, tmp_path, offset):
        clock = _FakeClock(0)
        limits = []

        def finish_rollback(*args, deadline, **kwargs):
            clock.t = deadline - 1
            return "PASS", {}

        def destroy():
            limits.append(timer.call_args.args[1])
            clock.t = sp.VP_RUNTIME_LIMIT_S - 1

        def verify(dseq):
            limits.append(timer.call_args.args[1])
            clock.advance(1 + offset)
            return "closed"

        monkeypatch.setattr(sp, "_vp_rollback", finish_rollback)
        monkeypatch.setattr(sp, "_vp_close_on_chain", verify)
        with patch.object(signal, "setitimer") as timer:
            rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=clock, cleanup=destroy)
        result = json.loads(path.read_text())
        assert limits == [sp.VP_CLOSE_RESERVE_S + 1, 1]
        assert result["run_s"] == sp.VP_RUNTIME_LIMIT_S + offset
        assert result["phases"][-1]["on_chain"] == ("closed" if offset < 0 else "unknown")
        assert result["verdict"] == ("PASSED" if offset < 0 else "FAILED")
        assert rc == (0 if offset < 0 else 1)

    @pytest.mark.parametrize(
        ("case", "outcome"),
        [("stale", "FAIL"), ("fresh", "PASS"), ("ambiguous", "UNKNOWN")],
    )
    def test_rollback_requires_a_fresh_boot(self, monkeypatch, tmp_path, case, outcome):
        rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0), case=case)
        by = {p["feature"]: p for p in json.loads(path.read_text())["phases"]}
        assert by["good-update"]["serving_boot"] == (None if case == "ambiguous" else "C")
        assert by["rollback"]["outcome"] == outcome
        assert by["rollback"]["tick_gap_s"] == (1 if case == "fresh" else None)
        assert rc == (0 if case == "fresh" else 1)

    def test_boot_seen_during_watch_cannot_prove_rollback(self, monkeypatch, tmp_path):
        rc, path, _ = self._run_mode(
            monkeypatch, tmp_path, clock=_FakeClock(0), case="seen-during-watch", bad_stops=False
        )
        rollback = json.loads(path.read_text())["phases"][-2]
        assert rollback["outcome"] != "PASS"
        assert rollback["tick_gap_s"] is None
        assert rc == 1

    @pytest.mark.parametrize("case", ["success", "env"])
    def test_only_final_verdict_can_pass(self, monkeypatch, tmp_path, case):
        clock = _FakeClock(0)
        decide = sp._vp_verdict
        load = json.load
        events = []

        def readback(stream):
            result = load(stream)
            events.append(result["verdict"])
            return result

        monkeypatch.setattr(sp.json, "load", readback)

        def final_verdict(results, **facts):
            assert results == sp._VP_PASS_RESULTS
            assert facts["cleanup_verified"] is True
            assert facts["run_s"] == clock.t
            events.append("decision")
            return decide(results, **facts)

        monkeypatch.setattr(sp, "_vp_verdict", final_verdict)
        rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=clock, case=case)
        assert rc == 0
        assert events == ["UNFINISHED", "UNFINISHED", "decision", "PASSED"]
        assert json.loads(path.read_text())["verdict"] == "PASSED"
        monkeypatch.setattr(sp, "_vp_verdict", MagicMock(return_value="FAILED"))
        rc, _, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0), case=case)
        assert rc == 1

    @pytest.mark.parametrize("case", ["success", "kill-deploy"])
    def test_kill_before_decision_leaves_unfinished_result(self, monkeypatch, tmp_path, case):
        def kill_before_decision(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGKILL)

        monkeypatch.setattr(sp, "_vp_verdict", kill_before_decision)
        monkeypatch.setattr(sp.tempfile, "tempdir", str(tmp_path))
        child = multiprocessing.get_context("fork").Process(
            target=self._run_mode,
            args=(monkeypatch, tmp_path),
            kwargs={"clock": _FakeClock(0), "case": case},
        )
        child.start()
        child.join()
        assert child.exitcode == -signal.SIGKILL
        result = json.loads((tmp_path / "vp-result.json").read_text())
        assert result["verdict"] == "UNFINISHED"

    def test_old_pass_is_reset_and_read_before_sweep(self, monkeypatch, tmp_path):
        path = tmp_path / "vp-result.json"
        path.write_text('{"verdict": "PASSED"}')
        with (
            patch.object(sp.json, "load", wraps=json.load) as read,
            patch.object(sp, "_startup_sweep", return_value=True) as sweep,
        ):
            rc, _, state = self._run_mode(monkeypatch, tmp_path)
        sweep.assert_called_once()
        read.assert_called_once()
        assert json.loads(path.read_text())["verdict"] == "UNFINISHED"
        assert rc == 1
        assert not state["deploys"]

    @pytest.mark.parametrize("case", ["missing", "directory", "unwritable"])
    def test_unusable_result_stops_before_sweep_and_create(self, monkeypatch, tmp_path, case):
        if case == "missing":
            tmp_path = tmp_path / "missing"
        elif case == "directory":
            (tmp_path / "vp-result.json").mkdir()
        else:
            monkeypatch.setattr(sp.os, "replace", MagicMock(side_effect=PermissionError))
        with patch.object(sp, "_startup_sweep", return_value=False) as sweep:
            rc, _, state = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert rc == 1
        sweep.assert_not_called()
        assert not state["deploys"]

    @pytest.mark.parametrize("offset", [-0.01, 0, 0.01])
    def test_budget_includes_unfinished_readback(self, monkeypatch, tmp_path, offset):
        clock = _FakeClock(0)
        load = json.load
        replace = os.replace
        published = []
        limits = []

        def destroy():
            clock.t = sp.VP_RUNTIME_LIMIT_S - 0.02

        def publish(src, dst):
            replace(src, dst)
            published.append(json.loads(Path(dst).read_text())["verdict"])

        def readback(stream):
            result = load(stream)
            if result["verdict"] == "UNFINISHED" and "phases" in result:
                limits.append(timer.call_args.args[1])
                clock.t = sp.VP_RUNTIME_LIMIT_S + offset
            return result

        monkeypatch.setattr(sp.os, "replace", publish)
        monkeypatch.setattr(sp.json, "load", readback)
        with patch.object(signal, "setitimer") as timer:
            rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=clock, cleanup=destroy)
        result = json.loads(path.read_text())
        assert limits == pytest.approx([0.02])
        assert result["run_s"] == sp.VP_RUNTIME_LIMIT_S + offset
        assert published == ["UNFINISHED", "UNFINISHED", "FAILED" if offset > 0 else "PASSED"]
        assert result["verdict"] == published[-1]
        assert rc == int(offset > 0)

    def test_result_write_failure_prevents_pass(self, monkeypatch, tmp_path, capsys):
        (tmp_path / "vp-result.json").mkdir()
        rc, _, _ = self._run_mode(monkeypatch, tmp_path)
        out = capsys.readouterr().out
        assert "result write failed" in out
        assert "PASSED" not in out
        assert rc == 1

    def test_result_readback_must_match_before_pass(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(sp.json, "dump", lambda result, f, **kw: f.write("{}"))
        rc, _, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert rc == 1
        assert "PASSED" not in capsys.readouterr().out

    def test_interrupted_final_replace_leaves_unfinished_result(self, monkeypatch, tmp_path):
        replace = os.replace

        def publish(src, dst):
            if json.loads(Path(src).read_text())["verdict"] == "PASSED":
                raise OSError("interrupted")
            replace(src, dst)

        monkeypatch.setattr(sp.os, "replace", publish)
        rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert rc == 1
        assert json.loads(path.read_text())["verdict"] == "UNFINISHED"

    def test_final_replace_commits_pass_and_exit(self, monkeypatch, tmp_path, capsys):
        replace = os.replace
        read = MagicMock(side_effect=OSError)
        clock = MagicMock(side_effect=OSError)
        output = MagicMock(side_effect=BrokenPipeError)
        limits = []

        def publish(src, dst):
            passing = json.loads(Path(src).read_text())["verdict"] == "PASSED"
            replace(src, dst)
            if passing:
                limits.append(timer.call_args.args[1])
                faults.setattr(sp.json, "load", read)
                faults.setattr(sp.time, "monotonic", clock)
                faults.setattr("builtins.print", output)

        monkeypatch.setattr(sp.os, "replace", publish)
        with monkeypatch.context() as faults, patch.object(signal, "setitimer") as timer:
            rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert rc == 0
        assert limits == [0]
        assert json.loads(path.read_text())["verdict"] == "PASSED"
        read.assert_not_called()
        clock.assert_not_called()

    def test_bad_staged_pass_leaves_unfinished_result(self, monkeypatch, tmp_path):
        dump = json.dump

        def corrupt(result, stream, **kwargs):
            dump({} if result["verdict"] == "PASSED" else result, stream, **kwargs)

        monkeypatch.setattr(sp.json, "dump", corrupt)
        rc, path, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert rc == 1
        assert json.loads(path.read_text())["verdict"] == "UNFINISHED"

    def test_interrupted_result_write_preserves_previous_file(self, monkeypatch, tmp_path):
        path = tmp_path / "vp-result.json"
        path.write_text("{}\n")

        def interrupted(result, stream, **kwargs):
            stream.write("{")
            raise OSError("write interrupted")

        monkeypatch.setattr(sp.json, "dump", interrupted)
        rc, _, _ = self._run_mode(monkeypatch, tmp_path, clock=_FakeClock(0))
        assert rc == 1
        assert path.read_text() == "{}\n"
        assert list(tmp_path.iterdir()) == [path]

    @pytest.mark.parametrize(
        ("case", "verdict"),
        [
            ("success", "PASSED"),
            ("env", "PASSED"),
            ("no-path", None),
            ("sweep-only", None),
            ("over-budget", "FAILED"),
            ("late-close", "FAILED"),
            ("stale", "FAILED"),
            ("fresh", "PASSED"),
            ("ambiguous", "INCONCLUSIVE"),
            ("skip", "INCONCLUSIVE"),
            ("exception", "FAILED"),
            ("deadline", "FAILED"),
            ("cleanup", "FAILED"),
            ("cleanup-exception", "FAILED"),
            ("result-file", None),
        ],
    )
    def test_every_exit_writes_a_verdict_or_fails(self, monkeypatch, tmp_path, case, verdict):
        if case == "skip":
            monkeypatch.setattr(sp, "_vp_write_files", MagicMock(return_value=("UNKNOWN", {})))
        elif case == "result-file":
            (tmp_path / "vp-result.json").mkdir()
        rc, path, state = self._run_mode(
            monkeypatch,
            tmp_path,
            case=case,
            clock=_FakeClock(0),
            deploy_error="interrupted" if case == "exception" else None,
            closed_after_destroy=case != "cleanup",
            cleanup=MagicMock(side_effect=RuntimeError) if case == "cleanup-exception" else None,
        )
        refused = case in ("no-path", "sweep-only", "result-file")
        state["sweep"].assert_not_called()
        assert state["deploys"] == ([] if refused else ["prov1"])
        assert state["cleanups"] == ([] if refused else [self.DSEQ])
        assert rc == (0 if verdict == "PASSED" else 1)
        if verdict is None:
            assert not path.is_file()
        else:
            result = json.loads(path.read_text())
            assert result["verdict"] == verdict
            by = {p["feature"]: p for p in result["phases"]}
            if case == "deadline":
                assert all(by[name]["outcome"] == "SKIPPED" for name in sp.VP_PHASES[1:-1])
            if case == "skip":
                assert by["write-files"]["outcome"] == "UNKNOWN"
                assert by["good-update"]["outcome"] == by["rollback"]["outcome"] == "-"
            if case == "over-budget":
                assert result["run_s"] > result["budget_s"]
                assert by["rollback"]["outcome"] != "PASS"
                assert by["rollback"].get("tick_gap_s") is None
                assert by["close"]["outcome"] == "PASS"

    def test_the_run_passes_in_order_and_prints_no_key_or_token_shaped_value(
        self, monkeypatch, tmp_path, capsys
    ):
        rc, result_file, state = self._run_mode(monkeypatch, tmp_path)
        out = capsys.readouterr().out
        assert rc == 0
        # What stays out of the public log: key/token-shaped values and prices.
        assert not sp._SECRETISH.search(out)
        assert "uact" not in out
        assert "price=" not in out
        # The verdict line; the dseq is allowed to appear (it is on the public chain).
        assert "VOLUME-PROOF PASSED" in out
        assert self.DSEQ in out

        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "PASSED"
        assert [p["feature"] for p in result["phases"]] == sp.VP_PHASES
        by = {p["feature"]: p for p in result["phases"]}
        assert by["write-files"]["outcome"] == "PASS"
        assert (
            by["write-files"]["marker_sha256"]
            == hashlib.sha256(sp.VP_MARKER_CONTENT.encode()).hexdigest()
        )
        assert by["good-update"]["outcome"] == "PASS"
        assert by["good-update"]["files_intact"] is True
        assert by["good-update"]["cutover_s"] is not None
        assert by["good-update"]["tick_gap_s"] is not None
        # The boot serving after the good update is captured (and handed to
        # the rollback, which must not exec for it): the bad update stopped
        # that container, so only this earlier read works.
        assert by["good-update"]["serving_boot"] == "b2"
        assert by["bad-update"]["outcome"] == "RECORDED"
        assert by["bad-update"]["status"] == "running"
        # The stopped container answers 503 (an answer, not a transport
        # error): the stop is observed and recorded, never an unknown.
        assert by["bad-update"]["old_marker_serving_s"] is not None
        assert by["rollback"]["outcome"] == "PASS"
        assert by["rollback"]["files_intact"] is True
        # The gap is measured across the cut the rollback made, from the boot
        # id read BEFORE the bad update was sent.
        assert by["rollback"]["tick_gap_s"] is not None
        assert by["close"]["outcome"] == "PASS"
        assert by["close"]["on_chain"] == "closed"
        assert by["close"]["cleanup_verified"] is True

        # Order: files written before the first update; good update, then the
        # bad update, then the rollback (captured from the fake update calls).
        updates = [c for c in state["cmds"] if c[3] == "update"]
        assert len(updates) == 3
        assert len(state["sdls"]) == 3
        assert sp.VP_UPDATED in state["sdls"][0]
        assert "exit 1" in state["sdls"][1]
        assert sp.VP_BASELINE in state["sdls"][2]
        first_update_i = state["cmds"].index(updates[0])
        execs_before = [" ".join(c) for c in state["cmds"][:first_update_i] if c[3] == "exec"]
        # The readback and the marker write are shell syntax, so they must ride
        # inside an explicit `sh -c` script (the lease-shell argv has no shell).
        assert any("sha256sum" in c and "sh -c" in c for c in execs_before)
        write_cmd = next(c for c in execs_before if sp.VP_MARKER_PATH in c and "printf" in c)
        argv = write_cmd.split()
        assert "exec" in argv and "sh" in argv and "-c" in argv

        # The result is redacted: no provider identity, no lease number, no
        # price, no key-shaped value in the identity fields.
        text = result_file.read_text(encoding="utf-8")
        assert "provider" not in json.dumps(result)
        assert self.DSEQ not in text
        assert "uact" not in text and "price" not in text

    def test_fails_loudly_when_the_close_is_not_verified_on_chain(
        self, monkeypatch, tmp_path, capsys
    ):
        rc, result_file, _ = self._run_mode(monkeypatch, tmp_path, closed_after_destroy=False)
        out = capsys.readouterr().out
        assert rc == 1
        assert "VOLUME-PROOF FAILED" in out
        assert "close" in out
        # No un-terminated colour: every reset is an f-string interpolation.
        assert "{RESET}" not in out
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "FAILED"
        by = {p["feature"]: p for p in result["phases"]}
        assert by["close"]["outcome"] == "FAIL"
        assert by["close"]["on_chain"] == "not-closed"
        assert by["close"]["cleanup_verified"] is False

    def test_unknown_is_never_a_pass(self, monkeypatch, tmp_path, capsys):
        # Every sha readback comes back empty (rc=0, no output): the files are
        # unknown, and the run may not pass on an unknown.
        rc, result_file, _ = self._run_mode(monkeypatch, tmp_path, sha_stdout="")
        out = capsys.readouterr().out
        assert rc == 1
        assert "VOLUME-PROOF INCONCLUSIVE" in out
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "INCONCLUSIVE"
        by = {p["feature"]: p for p in result["phases"]}
        assert by["write-files"]["outcome"] == "UNKNOWN"

    def test_the_run_stops_itself_at_the_two_hour_budget(self, monkeypatch, tmp_path, capsys):
        # A clock that burns the whole budget inside the first phase: past the
        # deadline the run goes straight to the close + state readback and
        # exits non-zero.
        rc, result_file, state = self._run_mode(
            monkeypatch, tmp_path, case="deadline", clock=_FakeClock(0)
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "VOLUME-PROOF FAILED" in out
        assert state["cleanups"] == [self.DSEQ]
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "FAILED"
        by = {p["feature"]: p for p in result["phases"]}
        assert by["deploy"]["outcome"] == "FAIL"
        assert by["close"]["on_chain"] == "closed"
        assert by["close"]["outcome"] == "PASS"

    def test_the_run_passes_when_the_old_container_still_serves_through_the_bad_update(
        self, monkeypatch, tmp_path, capsys
    ):
        # The bad update is sent but the old container keeps running and
        # serving the old (UPDATED) marker through the whole watch window:
        # the watch records it serving, the rollback cuts over, the run passes.
        rc, result_file, _ = self._run_mode(monkeypatch, tmp_path, bad_stops=False)
        out = capsys.readouterr().out
        assert rc == 0
        assert "VOLUME-PROOF PASSED" in out
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "PASSED"
        by = {p["feature"]: p for p in result["phases"]}
        assert by["bad-update"]["outcome"] == "RECORDED"
        assert by["bad-update"]["old_marker"] == sp.VP_UPDATED
        assert by["bad-update"]["old_marker_serving_s"] > 0
        assert by["rollback"]["outcome"] == "PASS"
        assert by["rollback"]["tick_gap_s"] is not None

    def test_a_lost_file_fails_the_run(self, monkeypatch, tmp_path, capsys):
        # The readback says one file is MISSING (a definitive answer, not an
        # unknown): the run fails loudly, never a pass on a lost file.
        zeros_sha = hashlib.sha256(b"\0" * (sp.VP_PAYLOAD_MB * 1024 * 1024)).hexdigest()
        rc, result_file, _ = self._run_mode(
            monkeypatch,
            tmp_path,
            sha_stdout=f"MISSING {sp.VP_MARKER_PATH}\n{zeros_sha}  {sp.VP_PAYLOAD_PATH}\n",
        )
        out = capsys.readouterr().out
        assert rc == 1
        assert "VOLUME-PROOF FAILED" in out
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "FAILED"
        by = {p["feature"]: p for p in result["phases"]}
        assert by["write-files"]["outcome"] == "FAIL"
        assert by["write-files"]["lost_files"] == ["marker"]

    def test_an_unverified_destroy_fails_the_close_even_if_the_state_reads_closed(
        self, monkeypatch, tmp_path, capsys
    ):
        # The deployment state reads back closed, but OUR destroy was not
        # verified: the close may not pass (it may still hold escrow).
        rc, result_file, _ = self._run_mode(
            monkeypatch, tmp_path, closed_after_destroy=False, force_chain_state="closed"
        )
        assert rc == 1
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "FAILED"
        by = {p["feature"]: p for p in result["phases"]}
        assert by["close"]["outcome"] == "FAIL"
        assert by["close"]["on_chain"] == "closed"
        assert by["close"]["cleanup_verified"] is False

    def test_cleanup_still_runs_when_deploy_raises_after_the_dseq_exists(
        self, monkeypatch, tmp_path, capsys
    ):
        # _deploy records the dseq in the ref, then blows up: the lease must
        # still be destroyed (the run fails loudly, but does not leak the lease).
        rc, result_file, state = self._run_mode(monkeypatch, tmp_path, deploy_error="boom")
        assert rc == 1
        assert state["cleanups"] == [self.DSEQ]
        result = json.loads(result_file.read_text(encoding="utf-8"))
        assert result["verdict"] == "FAILED"

    def test_each_provider_gets_its_own_result_file(self, monkeypatch, tmp_path):
        # With several providers, a later PASSED run must not overwrite an
        # earlier FAILED result file.
        calls = []

        def fake_volume_proof(provider, paths, key_path, result_path=None, **kwargs):
            calls.append(result_path)
            return "PASSED"

        monkeypatch.setattr(sp, "volume_proof", fake_volume_proof)
        monkeypatch.setattr(sp, "_generate_keypair", lambda: "/fake/key")
        monkeypatch.setattr(sp, "_startup_sweep", lambda args: False)
        monkeypatch.setenv("AKASH_API_KEY", "k")
        args = argparse.Namespace(
            volume_proof=True,
            vp_result_file=str(tmp_path / "vp.json"),
            providers=["p1", "p2"],
            no_sweep=True,
            sweep_only=False,
            dry_run=False,
            min_age=3600,
        )
        rc = sp._volume_proof_main(args)
        assert rc == 0
        assert len(calls) == 2
        assert len(set(calls)) == 2  # one file per provider
        assert all(p.startswith(str(tmp_path / "vp.json")) for p in calls)


class TestRuntimeBudget:
    """The run stops itself at the 2 h budget — the deadline is checked between
    steps AND inside every wait; past it the run goes straight to the close +
    state readback and exits non-zero."""

    def test_exec_retries_and_backoff_share_the_deadline(self):
        clock = _FakeClock(0)
        timeouts = []

        def execute(cmd, timeout):
            timeouts.append(timeout)
            clock.advance(1)
            return _completed(returncode=1)

        with (
            patch.object(sp.time, "monotonic", clock),
            patch.object(sp.time, "sleep", clock.advance),
            patch.object(sp, "_run", execute),
        ):
            assert not sp._wait_exec_ready("1", deadline=12)
        assert timeouts == [12, 3]
        assert clock.t == 12

    def test_ready_bounds_api_probe_and_sleeps(self):
        clock = _FakeClock(0, start=100)
        api = MagicMock()
        limits = []

        def read(dseq):
            limits.append(timer.call_args.args[1] if timer.called else None)
            clock.advance(1)
            return {"leases": []}

        api.get_deployment.side_effect = read
        with (
            patch.object(sp.time, "monotonic", clock),
            patch.object(sp.time, "sleep", clock.advance),
            patch.object(signal, "setitimer") as timer,
            patch.object(sp, "_api", return_value=api),
            patch.object(sp, "_run", return_value=_completed(returncode=1)) as probe,
            patch.object(sp, "_record_ready_timeout") as diagnose,
        ):
            assert not sp._wait_ready("1", cap_s=10, deadline=111)
        assert limits == [4, 3]
        probe.assert_called_once()
        assert probe.call_args.kwargs["timeout"] == 2
        assert clock.t == 110
        diagnose.assert_not_called()

    def test_fetch_timer_covers_url_checks_through_body_read(self):
        clock = _FakeClock(0)
        limits = []

        def check(value):
            limits.append(timer.call_args.args[1] if timer.called else None)
            clock.advance(1)
            return value

        def read():
            check(None)
            if limits[-1]:
                handler = signal.getsignal(signal.SIGALRM)
                assert callable(handler)
                handler(signal.SIGALRM, None)
            return b"marker"

        previous = signal.getsignal(signal.SIGALRM)
        with (
            patch.object(sp.time, "monotonic", clock),
            patch.object(sp.time, "sleep", clock.advance),
            patch.object(signal, "setitimer") as timer,
            patch.object(sp.provider_capacity, "_require_safe_url", check),
            patch.object(sp.provider_capacity, "_require_safe_request", check),
            patch.object(sp, "_SMOKE_OPENER") as opener,
        ):
            opener.open.return_value.__enter__.return_value.read.side_effect = read
            assert sp._vp_wait_serving("example.org", "marker", 0, 60, deadline=3) is None
        assert limits == [3, 3, 3]
        assert timer.call_args.args[1] == 0
        assert signal.getsignal(signal.SIGALRM) == previous

    def test_late_marker_and_tick_are_discarded(self):
        clock = _FakeClock(0)

        def fetch(uri, timeout):
            clock.advance(4)
            return sp.VP_UPDATED

        def ticks(dseq, deadline):
            clock.advance(4)
            return [(1, "old"), (2, "new")]

        with (
            patch.object(sp.time, "monotonic", clock),
            patch.object(sp.time, "sleep", clock.advance),
            patch.object(sp, "_fetch", fetch),
            patch.object(sp, "_vp_read_ticks", ticks),
        ):
            assert sp._vp_wait_serving("uri", sp.VP_UPDATED, 0, 60, deadline=3) is None
            assert sp._vp_wait_new_boot("1", "old", cap_s=3, deadline=60) is None

    def test_late_write_and_shas_are_discarded(self):
        clock = _FakeClock(0)

        def execute(*args, **kwargs):
            clock.advance(1)
            return _completed(f"MISSING {sp.VP_MARKER_PATH}\nMISSING {sp.VP_PAYLOAD_PATH}")

        with patch.object(sp.time, "monotonic", clock), patch.object(sp, "_vp_exec", execute):
            assert sp._vp_write("1", "sync", deadline=1) == "unknown"
            assert sp._vp_read_shas("1", deadline=2) is None

    def test_alarm_during_timer_cancellation_expires_read(self):
        previous = signal.getsignal(signal.SIGALRM)
        with (
            patch.object(sp.time, "monotonic", _FakeClock(0)),
            patch.object(signal, "setitimer", side_effect=[None, sp._VPReadExpired, None]),
        ):
            assert sp._vp_read_until(1, lambda: "late") is None
        assert signal.getsignal(signal.SIGALRM) == previous

    @pytest.mark.parametrize("operation", ["write", "shas", "ticks"])
    def test_retry_backoff_stops_at_deadline(self, operation):
        clock = _FakeClock(0)

        def sleep(seconds):
            clock.t += seconds

        with (
            patch.object(sp.time, "monotonic", clock),
            patch.object(sp.time, "sleep", sleep),
            patch.object(sp, "_vp_exec", return_value=None) as execute,
        ):
            if operation == "write":
                sp._vp_write("x", "sync", deadline=1)
            elif operation == "shas":
                sp._vp_read_shas("x", deadline=1)
            else:
                sp._vp_read_ticks("x", deadline=1)
        assert clock.t <= 1
        execute.assert_called_once()
        assert execute.call_args.kwargs["timeout"] == 1

    def test_no_capture_after_watch_exhausts_deadline(self):
        clock = _FakeClock(0)

        def fetch(uri, timeout=10):
            clock.t += 1
            return sp.VP_UPDATED

        with (
            patch.object(sp.time, "monotonic", clock),
            patch.object(sp.time, "sleep") as sleep,
            patch.object(sp, "_fetch", fetch),
            patch.object(sp, "_run", return_value=_completed()) as run,
        ):
            outcome, _ = sp._vp_bad_update("x", "sdl", "uri", deadline=2)
        assert outcome == "UNKNOWN"
        run.assert_called_once()
        assert run.call_args.args[0][3] == "update"
        sleep.assert_not_called()

    def test_wait_serving_stops_at_the_deadline_before_the_cap(self):
        calls: list = []

        def fetch(uri, timeout=10):
            calls.append(1)
            return "not-serving"

        with (
            patch.object(sp, "_fetch", side_effect=fetch),
            patch.object(sp.time, "monotonic", _FakeClock(10)),
            patch.object(sp.time, "sleep"),
        ):
            got = sp._vp_wait_serving("uri", "m", t0=0.0, cap_s=10_000, deadline=100.0)
        assert got is None
        assert len(calls) <= 12  # bounded by the deadline, not the 10000 s cap

    def test_wait_ready_stops_at_the_deadline_without_post_cap_classification(self):
        # The deadline ends the wait WITHOUT the post-cap slow-vs-stuck
        # classification (90 s of polling + a 25 s exec probe would run past
        # the budget).
        api = MagicMock()
        api.get_deployment.return_value = {"deployment": {"state": "running"}, "leases": []}
        record = MagicMock()
        with (
            patch.object(sp, "_api", return_value=api),
            patch.object(sp, "_dead_state", return_value=None),
            patch.object(sp, "_exec_works", return_value=False),
            patch.object(sp, "_record_ready_timeout", record),
            patch.object(sp.time, "monotonic", _FakeClock(60)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._wait_ready("1", cap_s=10_000, deadline=120.0) is False
        record.assert_not_called()
        assert api.get_deployment.call_count <= 4  # bounded by the deadline, not the cap

    def test_wait_ready_still_classifies_when_the_cap_expires_inside_the_deadline(self):
        api = MagicMock()
        api.get_deployment.return_value = {"deployment": {"state": "running"}, "leases": []}
        record = MagicMock()
        with (
            patch.object(sp, "_api", return_value=api),
            patch.object(sp, "_dead_state", return_value=None),
            patch.object(sp, "_exec_works", return_value=False),
            patch.object(sp, "_record_ready_timeout", record),
            patch.object(sp.time, "monotonic", _FakeClock(60)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._wait_ready("1", cap_s=60, deadline=10_000) is False
        record.assert_called_once()  # a normal cap expiry keeps its diagnostics

    def test_wait_exec_ready_stops_at_the_deadline(self):
        runs: list = []

        def fake_run(cmd, **kw):
            runs.append(cmd)
            return _completed("", returncode=1)

        with (
            patch.object(sp, "_run", side_effect=fake_run),
            patch.object(sp.time, "monotonic", _FakeClock(10)),
            patch.object(sp.time, "sleep"),
        ):
            assert sp._wait_exec_ready("1", attempts=100, deadline=50.0) is False
        assert len(runs) <= 6

    def test_bad_update_watch_stops_at_the_deadline(self):
        # The old marker keeps serving; the deadline ends the watch, not the
        # 300 s watch window.
        clock = _FakeClock(0)
        with (
            patch.object(sp, "_run", return_value=_completed("updated", returncode=0)),
            patch.object(sp, "_fetch", return_value=sp.VP_BASELINE),
            patch.object(sp, "_vp_status") as status,
            patch.object(sp, "_vp_events") as events,
            patch.object(sp, "_vp_read_ticks") as ticks,
            patch.object(sp.time, "sleep", clock.advance),
            patch.object(sp.time, "monotonic", clock),
        ):
            outcome, extra = sp._vp_bad_update("1", "/sdl", "uri", watch_s=10_000, deadline=100.0)
        assert outcome == "UNKNOWN"
        assert extra["watched_s"] == 100
        status.assert_not_called()
        ticks.assert_not_called()
        events.assert_not_called()


class TestFailureRedaction:
    """Failure paths print redacted text: raw subprocess output and raw
    exceptions can carry tokens and prices, so they go out redacted."""

    TOKEN = "QUJD" * 10  # 40 chars: key/token-shaped (matches _SECRETISH)

    def test_bid_refusal_fails_volume_proof_without_printing_the_bid(self, tmp_path, capsys):
        result = tmp_path / "result.json"
        refusal = "Selected bid outside price ceiling"
        failed = _completed("provider=akash1example price=1001 uact\n", f"Error: {refusal}\n", 1)
        with (
            patch.object(sp, "_run", return_value=failed) as run,
            patch.object(sp, "install_signal_cleanup"),
        ):
            verdict = sp.volume_proof("akash1example", {"baseline": "probe"}, "", str(result))
        assert verdict == "FAILED"
        assert json.loads(result.read_text())["phases"][0]["outcome"] == "FAIL"
        command = run.call_args.args[0]
        assert command[command.index("--max-bid-uact") + 1] == "1000"
        out = capsys.readouterr().out
        assert refusal in out
        assert "1001" not in out
        assert "akash1example" not in out

    def test_daily_deploy_does_not_pass_a_bid_ceiling(self):
        with patch.object(sp, "_run", return_value=_completed(returncode=1)) as run:
            sp._deploy("probe", "akash1example", {})
        assert "--max-bid-uact" not in run.call_args.args[0]

    def test_update_failure_output_is_redacted(self, capsys):
        with (
            patch.object(sp, "_run", return_value=_completed("boom " + self.TOKEN, returncode=1)),
            patch.object(sp, "_vp_current_boot", return_value="bootA"),
        ):
            sp._vp_good_update("123456", "/sdl", "uri", {"marker": "a" * 64, "payload": "b" * 64})
        out = capsys.readouterr().out
        assert self.TOKEN not in out
        assert "<redacted>" in out

    def test_rollback_failure_output_is_redacted(self, capsys):
        with patch.object(sp, "_run", return_value=_completed(self.TOKEN, returncode=1)):
            sp._vp_rollback(
                "123456", "/sdl", "uri", {"marker": "a" * 64, "payload": "b" * 64}, "bootA"
            )
        out = capsys.readouterr().out
        assert self.TOKEN not in out
        assert "<redacted>" in out

    def test_a_raising_phase_is_failed_not_fatal_and_redacted(self, monkeypatch, tmp_path, capsys):
        # A phase that raises is recorded FAIL, the run continues to the close,
        # and the exception text is redacted.
        # pragma: allowlist nextline secret (a made-up value for the scrub test)
        secret = "TOKEN" + "x" * 30
        cleaned: list = []

        def fake_deploy(sdl_path, provider, dseq_ref, *, max_bid_uact):
            dseq_ref.update(dseq="123456", owner="o", groups=["g"])
            return "123456", "ok"

        def fake_verified_cleanup(ref):
            cleaned.append(ref["dseq"])
            return True

        api = MagicMock()
        api.get_deployment.return_value = {"deployment": {"state": "closed"}, "leases": []}
        monkeypatch.setattr(sp, "_deploy", fake_deploy)
        monkeypatch.setattr(sp, "verified_cleanup", fake_verified_cleanup)
        monkeypatch.setattr(sp, "_api", lambda: api)
        monkeypatch.setattr(sp, "_wait_ready", lambda *a, **kw: True)
        monkeypatch.setattr(sp, "_wait_exec_ready", lambda *a, **kw: True)
        monkeypatch.setattr(sp, "_ingress_uri", lambda *a: "u")
        monkeypatch.setattr(sp, "_vp_wait_serving", lambda *a, **kw: 1.0)
        monkeypatch.setattr(sp, "_vp_bad_update", lambda *a, **kw: ("RECORDED", {}))

        def boom(dseq, deadline=None):
            raise RuntimeError(secret)

        monkeypatch.setattr(sp, "_vp_write_files", boom)
        monkeypatch.setattr(sp.time, "sleep", lambda s: None)

        verdict = sp.volume_proof(
            "p", {"baseline": "/b", "updated": "/u", "bad": "/x"}, "/k", str(tmp_path / "r.json")
        )
        out = capsys.readouterr().out
        assert verdict == "FAILED"
        assert secret not in out
        assert cleaned == ["123456"]


class TestNoInternalWording:
    """The public repo must read only as a volume smoke check: no internal
    process wording (review/dispatch vocabulary) in the module or its tests.
    (The words are split so this test file itself does not trip the scan.)"""

    FORBIDDEN = (
        "GA " + "condition",
        "set at " + "dispatch",
        "dispatch " + "passes",
        "condition " + "3",
    )

    def test_the_module_carries_no_internal_process_wording(self):
        src = Path(sp.__file__).read_text(encoding="utf-8")
        found = [w for w in self.FORBIDDEN if w in src]
        assert not found, found

    def test_the_tests_carry_no_internal_process_wording(self):
        src = Path(__file__).read_text(encoding="utf-8")
        found = [w for w in self.FORBIDDEN if w in src]
        assert not found, found


def test_volume_proof_events_keep_reasons_never_text():
    # Event text can name a node host; the result keeps only known reason words.
    out = (
        "Normal Scheduled Successfully assigned ns/probe to node.example.invalid\n"
        "raw fallback line from node.example.invalid\n"
        "Warning BackOff Back-off restarting failed container\n"
    )
    done = subprocess.CompletedProcess(args=[], returncode=0, stdout=out, stderr="")
    with patch.object(sp, "_run", return_value=done):
        events = sp._vp_events("1", deadline=None)
    assert events == ["BackOff", "Scheduled"]
    assert "example.invalid" not in json.dumps(events)


def test_volume_proof_help_says_workflow_only():
    assert "volume-proof workflow" in (sp.__doc__ or "")
