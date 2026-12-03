"""Tests for planwatch.planwatch — the announced side of the archive upgrade alert.

The module is pure, so these drive it directly: no network, no clock, no filesystem
(except the one CLI test, which uses a tempdir). The contract that matters is the
one the df-grafana rule joins on: `newest_plan` returns the plan the node is about
to hit, and `render_exposition` emits exactly one announced series for it (plus the
watch liveness the staleness backstop reads).

Run:  uv run pytest tests/test_planwatch.py -q
"""

import contextlib
import io
import json
import pathlib
import tempfile
import unittest

from planwatch.planwatch import (
    esc,
    main,
    newest_plan,
    render_exposition,
    version_key,
)


class VersionKey(unittest.TestCase):
    def test_plain_semver(self):
        self.assertEqual(version_key("v2.3.0"), (2, 3, 0))
        self.assertEqual(version_key("v10.4.1"), (10, 4, 1))

    def test_tagged_suffix_still_orders_by_numbers(self):
        # The v3.0.0-sunset plan. The tag is kept out of the ordering key.
        self.assertEqual(version_key("v3.0.0-sunset"), (3, 0, 0))

    def test_not_versions_are_refused_not_guessed(self):
        for bad in ("sunset", "v2.3", "V2.3.0", "", "v2.3.0.1", "2.3.0", "v2.3.-1", "mainnet"):
            self.assertIsNone(version_key(bad), bad)


class NewestPlan(unittest.TestCase):
    def test_highest_version_wins_not_lexicographic(self):
        # Lexicographically "v10.0.0" < "v2.3.0"; the numeric key must pick v10.0.0.
        self.assertEqual(newest_plan({"v2.3.0": 1, "v10.0.0": 2}), "v10.0.0")
        self.assertEqual(newest_plan({"v9.0.0": 1, "v10.0.0": 2}), "v10.0.0")

    def test_version_number_beats_announcement_order(self):
        # The commit DATE is not the answer (an old dir can be re-committed late);
        # the highest NUMBER is. v3.0.0-sunset wins over v2.99.99 even though its
        # announced_at is "older" here.
        self.assertEqual(newest_plan({"v3.0.0-sunset": 100, "v2.99.99": 200}), "v3.0.0-sunset")

    def test_non_version_dirs_are_skipped(self):
        self.assertEqual(newest_plan({"v2.3.0": 1, "README": 2}), "v2.3.0")
        self.assertIsNone(newest_plan({"README": 1}))
        self.assertIsNone(newest_plan({}))


class Esc(unittest.TestCase):
    def test_escapes_backslash_quote_newline(self):
        self.assertEqual(esc('a"b\\c\nd'), 'a\\"b\\\\c\\nd')

    def test_passthrough_for_ordinary_names(self):
        self.assertEqual(esc("v2.3.0"), "v2.3.0")


class RenderExposition(unittest.TestCase):
    def test_no_plan_still_publishes_the_liveness_clock(self):
        # The staleness backstop reads published_at; it must survive the no-plan state so
        # "feed stopped" is still detectable even when there is nothing announced.
        text = render_exposition(None, None, 1800000000)
        self.assertIn("akashnet_upgrade_plan_watch_published_at_seconds 1800000000\n", text)
        self.assertIn("akashnet_upgrade_plan_watch_up 0\n", text)

    def test_a_plan_gets_exactly_one_announced_series(self):
        text = render_exposition("v3.0.0-sunset", 1799999999, 1800000000)
        self.assertIn('akashnet_upgrade_plan_announced{plan="v3.0.0-sunset"} 1\n', text)
        self.assertIn(
            'akashnet_upgrade_plan_announced_at_seconds{plan="v3.0.0-sunset"} 1799999999\n',
            text,
        )
        self.assertIn("akashnet_upgrade_plan_watch_up 1\n", text)
        # The announced series is emitted exactly once (the rule's on(plan) join relies
        # on there being a single value to join against).
        self.assertEqual(text.count("akashnet_upgrade_plan_announced{plan="), 1)

    def test_no_plan_means_no_announced_series_and_up_0(self):
        text = render_exposition(None, None, 1800000000)
        self.assertNotIn("akashnet_upgrade_plan_announced{plan=", text)
        self.assertIn("akashnet_upgrade_plan_watch_up 0\n", text)

    def test_missing_announced_at_omits_the_at_series_but_keeps_up_1(self):
        text = render_exposition("v2.3.0", None, 1800000000)
        self.assertIn("akashnet_upgrade_plan_announced_at_seconds", text)  # in the HELP/TYPE
        self.assertNotIn("akashnet_upgrade_plan_announced_at_seconds{plan=", text)
        self.assertIn("akashnet_upgrade_plan_watch_up 1\n", text)

    def test_published_at_is_int_and_present_every_time(self):
        for text in (
            render_exposition("v2.3.0", 1.0, 1800000000.7),
            render_exposition(None, None, 5),
        ):
            self.assertIn("akashnet_upgrade_plan_watch_published_at_seconds ", text)

    def test_label_values_are_escaped(self):
        text = render_exposition('v"2.3.0', 1, 2)
        self.assertIn('plan="v\\"2.3.0"', text)

    def test_canonical_output_is_stable(self):
        # Pin the exact bytes a scrape sees, so a formatting drift (a missing
        # # HELP, a stray space) is caught rather than silently breaking the
        # Prometheus parse.
        text = render_exposition("v2.3.0", 1764501840, 1765000000)
        lines = text.splitlines()
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(
            [line for line in lines if not line.startswith("#")],
            [
                'akashnet_upgrade_plan_announced{plan="v2.3.0"} 1',
                'akashnet_upgrade_plan_announced_at_seconds{plan="v2.3.0"} 1764501840',
                "akashnet_upgrade_plan_watch_up 1",
                "akashnet_upgrade_plan_watch_published_at_seconds 1765000000",
            ],
        )


class Cli(unittest.TestCase):
    def _run(self, plans: dict):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = pathlib.Path(tmp)
            plans_p = tmp_p / "plans.json"
            out_p = tmp_p / "plan.prom"
            plans_p.write_text(json.dumps(plans), encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                rc = main(["--plans", str(plans_p), "--out", str(out_p)])
            return rc, out_p.read_text(encoding="utf-8"), buf.getvalue()

    def test_cli_writes_the_exposition(self):
        rc, text, _ = self._run({"v2.3.0": 1764501840})
        self.assertEqual(rc, 0)
        self.assertIn('akashnet_upgrade_plan_announced{plan="v2.3.0"} 1', text)

    def test_cli_warns_on_a_skipped_non_version_dir(self):
        rc, text, err = self._run({"v2.3.0": 1, "README": 2})
        self.assertEqual(rc, 0)
        self.assertIn("README", err)  # the skip is surfaced, not silent
        self.assertIn('plan="v2.3.0"', text)

    def test_cli_no_version_dirs_pages_not_silent(self):
        rc, text, _ = self._run({"README": 1})
        self.assertEqual(rc, 0)
        self.assertIn("akashnet_upgrade_plan_watch_up 0\n", text)
        self.assertNotIn("akashnet_upgrade_plan_announced{plan=", text)


if __name__ == "__main__":
    unittest.main()
