"""Exercise the upgrade plan fetch and publication boundaries without a remote."""

import contextlib
import io
import json
import os
import re
import runpy
import subprocess
import sys
import tempfile
import unittest
from http.client import HTTPMessage
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from planwatch import planwatch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / ".github/scripts"
FETCH = SCRIPTS / "fetch-upgrade-plans.py"
WORKFLOW = (ROOT / ".github/workflows/upgrade-plan-watch.yml").read_text()
API = "https://api.github.com/repos/akash-network/net"
LIST = f"{API}/contents/mainnet/upgrades"
COMMIT = [{"commit": {"committer": {"date": "2026-12-28T15:25:00Z"}}}]


def lookup(name):
    return f"{API}/commits?path=mainnet/upgrades/{name}/info.json&per_page=1"


def listing(*names):
    return [{"type": "dir", "name": name} for name in names]


class FetchHarness(unittest.TestCase):
    def fetch(self, entries, replies=None, previous=None, token: str | None = "fixture"):
        responses = {LIST: entries, **(replies or {})}
        self.calls = []

        def urlopen(request, timeout):
            self.calls.append(request.full_url)
            if token:
                self.assertEqual(request.get_header("Authorization"), f"Bearer {token}")
            reply = responses[request.full_url]
            if isinstance(reply, Exception):
                raise reply
            return io.BytesIO(reply if isinstance(reply, bytes) else json.dumps(reply).encode())

        env = {"GITHUB_ACTIONS": "true"}
        if token:
            env["GITHUB_TOKEN"] = token
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            args = [str(FETCH)]
            if previous is not None:
                feed = Path(tmp) / "previous.prom"
                feed.write_text(previous)
                args.extend(["--previous", str(feed)])
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "argv", args),
                patch.object(sys, "path", sys.path.copy()),
                patch("urllib.request.urlopen", urlopen),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
                self.assertRaises(SystemExit) as result,
            ):
                runpy.run_path(str(FETCH), run_name="__main__")
        self.rc, self.out, self.err = result.exception.code, out.getvalue(), err.getvalue()


class Fetch(FetchHarness):
    def assert_failed(self):
        self.assertNotEqual(self.rc, 0, self.out)
        self.assertEqual(self.out, "")
        self.assertTrue(self.err)

    def test_actions_requires_token_before_any_request(self):
        self.fetch([], token=None)
        self.assert_failed()
        self.assertIn("GITHUB_TOKEN", self.err)
        self.assertEqual(self.calls, [])

    def test_rate_limit_must_not_publish_the_older_prefix(self):
        older = [f"v0.{minor}.0" for minor in range(24, 31)]
        newer = ["v0.32.0", "v1.0.0", "v2.2.0", "v2.3.0", "v2.4.0", "v2.4.1"]
        replies: dict[str, list | HTTPError] = {lookup(name): COMMIT for name in older}
        for name in newer:
            url = lookup(name)
            replies[url] = HTTPError(url, 403, "rate limit exceeded", HTTPMessage(), None)
        self.fetch(listing(*older, *newer), replies)
        self.assertIn(lookup("v0.32.0"), self.calls)
        self.assert_failed()
        self.assertIn("403", self.err)
        self.assertIn("v0.32.0", self.err)

    def test_only_empty_array_means_unannounced(self):
        for bad in (TimeoutError(), b"{", {}, None, False, [{}], [{"commit": {}}]):
            with self.subTest(reply=bad):
                self.fetch(listing("v2.4.1"), {lookup("v2.4.1"): bad})
                self.assert_failed()
                self.assertIn("v2.4.1", self.err)

    def test_failed_or_non_list_listing(self):
        for bad in (TimeoutError(), b"{", {}, None, "invalid"):
            with self.subTest(reply=bad):
                self.fetch(bad)
                self.assert_failed()
                self.assertIn("mainnet/upgrades", self.err)

    def test_first_run_checks_all_mainnet_versions_and_skips_empty_history(self):
        entries = listing("v2.9.0", "v2.10.0", "v2.11.0")
        entries.append({"type": "file", "name": "README"})
        replies = {lookup("v2.9.0"): COMMIT, lookup("v2.10.0"): COMMIT, lookup("v2.11.0"): []}
        self.fetch(entries, replies)
        self.assertEqual(self.rc, 0, self.err)
        self.assertEqual(self.calls, [LIST, *replies])
        plans = json.loads(self.out)
        self.assertEqual(set(plans), {"v2.9.0", "v2.10.0"})
        self.assertEqual(planwatch.newest_plan(plans), "v2.10.0")

    def test_previous_feed_limits_mainnet_lookups_in_numeric_order(self):
        entries = listing("v0.32.0", "v2.8.0", "v2.9.0", "v2.10.0")
        replies = {lookup(entry["name"]): COMMIT for entry in entries}
        self.fetch(entries, replies, previous=planwatch.render_exposition("v2.9.0", 1, 2))
        self.assertEqual(self.rc, 0, self.err)
        self.assertEqual(self.calls, [LIST, lookup("v2.9.0"), lookup("v2.10.0")])
        self.assertEqual(set(json.loads(self.out)), {"v2.9.0", "v2.10.0"})


class Workflow(unittest.TestCase):
    def test_token_on_fetch_step(self):
        steps = WORKFLOW.split("\n      - ")
        step = next(s for s in steps if "fetch-upgrade-plans.py" in s)
        self.assertRegex(
            step,
            r"\n        env:\n          GITHUB_TOKEN: \$\{\{ "
            r"(secrets\.GITHUB_TOKEN|github\.token) \}\}",
        )

    def test_telemetry_file_supplied_to_fetch(self):
        fetch = WORKFLOW.split("\n  publish:")[0]
        self.assertIn("git fetch --depth=1 origin telemetry", fetch)
        self.assertIn("FETCH_HEAD:upgrade-plan-metrics.prom", fetch)
        self.assertRegex(fetch, r"fetch-upgrade-plans\.py --previous \S+")

    def test_publish_requires_successful_fetch_and_download(self):
        publish = WORKFLOW.split("\n  publish:")[1]
        self.assertIn("needs: fetch", publish)
        self.assertNotIn("always()", publish)
        self.assertIn("actions/download-artifact@", publish)
        self.assertNotIn("continue-on-error: true", WORKFLOW)
        self.assertIn("if-no-files-found: error", WORKFLOW)


class Publish(FetchHarness):
    def setUp(self):
        self.current = planwatch.render_exposition("v2.10.0", 1, 2)

    def test_pure_numeric_comparison(self):
        self.assertTrue(planwatch.should_publish(None, "v2.9.0"))
        self.assertTrue(planwatch.should_publish("v2.9.0", "v2.10.0"))
        self.assertTrue(planwatch.should_publish("v2.10.0", "v2.10.0"))
        self.assertFalse(planwatch.should_publish("v2.10.0", "v2.9.0"))

    def publish(self, candidate):
        # Supply the current branch at worktree creation and intercept every Git command.
        harness = """
        git() {
          echo "$*" >> "$TMPDIR/calls"
          case "$1 $2" in
            "ls-remote --heads") echo telemetry ;;
            "worktree add") cp "$TMPDIR/current" "$4/upgrade-plan-metrics.prom" ;;
            "-C "*)
              case "$3" in
                diff) cmp -s "$TMPDIR/current" "$2/upgrade-plan-metrics.prom" ;;
                push) cp "$2/upgrade-plan-metrics.prom" "$TMPDIR/current" ;;
              esac ;;
          esac
        }
        source "$1"
        """
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "candidate"
            if candidate is not None:
                src.write_text(candidate)
            current = Path(tmp) / "current"
            current.write_text(self.current)
            log = Path(tmp) / "calls"
            log.touch()
            result = subprocess.run(
                ["bash", "-c", harness, "bash", SCRIPTS / "publish-upgrade-plan.sh"],
                cwd=ROOT,
                env={"PATH": os.environ["PATH"], "SRC_PROM": str(src), "TMPDIR": tmp},
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.writes = re.findall(r"^-C \S+ (add|commit|push) ", log.read_text(), re.M)
            self.current = current.read_text()
            return result

    def test_previous_no_plan_feed_recovers_after_a_good_fetch(self):
        self.current = planwatch.render_exposition(None, None, 2)
        replies = {lookup("v2.9.0"): COMMIT, lookup("v2.10.0"): COMMIT}
        self.fetch(listing("v2.9.0", "v2.10.0"), replies, previous=self.current)
        self.assertEqual(self.rc, 0, self.err)
        self.assertEqual(self.calls, [LIST, *replies])

        plans = json.loads(self.out)
        name = planwatch.newest_plan(plans)
        self.assertEqual(name, "v2.10.0")
        candidate = planwatch.render_exposition(name, plans[name], 3)
        result = self.publish(candidate)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.writes, ["add", "commit", "push"])
        self.assertEqual(self.current, candidate)

    def test_malformed_previous_feed_blocks_publication(self):
        candidate = self.current
        no_plan = planwatch.render_exposition(None, None, 2)
        for broken in ("", "akashnet_upgrade_plan_watch_up 0\n", no_plan + "garbage\n"):
            with self.subTest(previous=broken):
                self.current = broken
                self.assertNotEqual(self.publish(candidate).returncode, 0)
                self.assertEqual(self.writes, [])

    def test_missing_or_empty_is_a_failure(self):
        for candidate in (None, ""):
            with self.subTest(candidate=candidate):
                self.assertNotEqual(self.publish(candidate).returncode, 0)
                self.assertEqual(self.writes, [])

    def test_refuse_rollback_or_missing_plan_before_staging(self):
        for plan in ("v2.9.0", None):
            with self.subTest(plan=plan):
                result = self.publish(planwatch.render_exposition(plan, 1, 3))
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.writes, [])

    def test_two_successful_runs_publish_fresh_timestamps_for_the_same_plan(self):
        published = []
        for now in (1800000000, 1800001800):
            candidate = planwatch.render_exposition("v2.11.0", 1, now)
            result = self.publish(candidate)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(self.writes, ["add", "commit", "push"])
            self.assertEqual(self.current, candidate)
            metric = "akashnet_upgrade_plan_watch_published_at_seconds "
            line = next(s for s in self.current.splitlines() if s.startswith(metric))
            published.append(int(line.removeprefix(metric)))
        self.assertGreater(published[1], published[0])

    def test_newer_plan_reaches_publication(self):
        result = self.publish(planwatch.render_exposition("v2.11.0", 1, 3))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.writes, ["add", "commit", "push"])
