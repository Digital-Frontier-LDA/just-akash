"""planwatch — the ANNOUNCED side of the archive upgrade alert.

Both akash archives (Lisbon prod + Porto) halted on the 2026-11-06 (v2.2.0) and
2026-11-30 (v2.3.0) mainnet upgrades because the staged-binary ladder on the node
had no entry for the plan, and BOTH halts went unnoticed for hours. The alert that
catches a repeat is split in two, because the on-chain trigger — "a plan is pending
right now" — is not publicly knowable: a halted node's own :26657 RPC is dead in the
exact state to detect, and the public akashnet-2 RPCs answer /status but 404 on
/cosmos/upgrade/v1beta1/current_plan (verified 2026-12-02). So the trigger is
reconstructed from the one place the plan IS published early: the upstream
akash-network/net repo, where the core team lands mainnet/upgrades/<version>/info.json
hours to days before its height (v2.3.0's landed 16h before the height).

This module is the announced side. A GitHub workflow (upgrade-plan-watch.yml) reads
the net repo, hands us {plan_name: announced_at_seconds} here, and we render the
single .prom that df-grafana's Prometheus scrapes from raw.githubusercontent.com —
the same sanctioned pattern the just-akash-smoke and -canary jobs already use. The
OTHER half lives on the nodes: roles/monitoring/files/ceph_metrics.py in akash-archive
enumerates <AKASH_HOME>/cosmovisor/upgrades/<plan>/bin/akash and publishes
akash_upgrade_staged{tier,plan} for whatever is actually staged. df-grafana's rule
fires when the announced plan has no staged series for a tier.

The module is PURE and stdlib-only (the same floor as the collector and canary):
every function takes its inputs as arguments and returns text, so the tests can drive
it with no network, no clock and no filesystem. The CLI in main() is the thin
I/O wrapper the workflow runs.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
import time

# A plain akashnet-2 upgrade dir name: v1.2.3, optionally with a "-<tag>" suffix (the
# v3.0.0-sunset plan). We parse the three numeric components for ORDERING and keep the
# whole string as the label. Anything that does not start "v<maj>.<min>.<patch>" is not
# a version we can order, so version_key() refuses it (returns None) rather than guess
# a position — a wrong guess would page for the wrong plan, which is the whole failure
# this exists to prevent.
_VERSION_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-[0-9A-Za-z._-]+)?$")


def version_key(name: str) -> tuple[int, int, int] | None:
    """(major, minor, patch) for a parseable upgrade dir name, else None. Pure."""
    m = _VERSION_RE.match(name)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def newest_plan(plans: dict[str, float]) -> str | None:
    """The plan df-grafana's rule should treat as THE announced one: the highest
    version number among `plans` (a {name: announced_at} mapping; the value is
    informational here, not used for the choice). Returns the name, or None when no
    dir parses as a version. Pure.

    WHY THE VERSION NUMBER, NOT THE COMMIT DATE. The upstream net repo keeps every
    past upgrade dir forever, and an OLD dir can be re-committed (a fixed binary
    link, an added platform) AFTER a newer one has landed. The date of the most
    recent commit is therefore NOT the identity of the pending plan. The version
    number is: akashnet-2 upgrades have always run in strictly increasing version
    order, so the highest announced version is the plan the node is about to hit.
    A dir whose name is not a version cannot be ordered and is skipped; the workflow
    warns loudly when it skips one, so a future non-semver plan is not missed
    silently.
    """
    best: str | None = None
    best_key: tuple[int, int, int] | None = None
    for name in plans:
        key = version_key(name)
        if key is None:
            continue
        if best_key is None or key > best_key:
            best, best_key = name, key
    return best


def feed_plan(text: str) -> str:
    """Read the single announced series emitted by render_exposition."""
    names = re.findall(r'^akashnet_upgrade_plan_announced\{plan="([^"\n]+)"\} 1$', text, re.M)
    if len(names) != 1 or version_key(names[0]) is None:
        raise ValueError("Expected one versioned announced plan in the feed")
    return names[0]


def should_publish(previous: str | None, candidate: str) -> bool:
    """Allow equal versions so each successful run refreshes the publication time."""
    new = version_key(candidate)
    if new is None:
        raise ValueError(f"Invalid candidate plan: {candidate}")
    if previous is None:
        return True
    old = version_key(previous)
    if old is None:
        raise ValueError(f"Invalid published plan: {previous}")
    return new >= old


def esc(value: object) -> str:
    """Escape a Prometheus label value (backslash, quote, newline)."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def render_exposition(
    plan: str | None,
    announced_at: float | None,
    published_at: float,
    scrape_path: str = "/Digital-Frontier-LDA/just-akash/telemetry/upgrade-plan-metrics.prom",
) -> str:
    """Render the Prometheus textfile df-grafana scrapes. Pure.

    Two facts, kept distinct on purpose:
      * akashnet_upgrade_plan_announced{plan} 1   — WHICH plan the node is about to hit.
        One series, the newest announced. The rule's `on(plan)` join keys on this.
      * akashnet_upgrade_plan_announced_at_seconds{plan} — WHEN upstream announced it
        (the commit date of its info.json). Stable and meaningful; not a liveness clock.

    Plus the section's own liveness, which the df-grafana staleness backstop reads:
      * akashnet_upgrade_plan_watch_published_at_seconds — when THIS feed last ran
        (advances every successful run, even for the same plan).
      * akashnet_upgrade_plan_watch_up — 1 when we determined a plan, 0 when the
        newest dir did not parse as a version (the death state). On 0 there is NO
        announced series, so the rule's announced side is empty AND watch_up==0 pages:
        the feed failing reads as a page, not as "no upgrade coming".
    """
    out = [
        "# Akash mainnet upgrade plan watch — the ANNOUNCED side of the archive upgrade alert.",
        "# Generated by planwatch/planwatch.py from the upstream akash-network/net repo.",
        "# Do not hand-edit.",
        "# HELP akashnet_upgrade_plan_announced 1 for the newest upgrade plan announced in the",
        "# upstream akash-network/net repo (the plan an archive node is about to hit).",
        "# TYPE akashnet_upgrade_plan_announced gauge",
        "# HELP akashnet_upgrade_plan_announced_at_seconds Unix time the plan was announced",
        "# (commit date of its mainnet/upgrades/<plan>/info.json in akash-network/net).",
        "# TYPE akashnet_upgrade_plan_announced_at_seconds gauge",
        "# HELP akashnet_upgrade_plan_watch_published_at_seconds Unix time this feed last ran.",
        "# TYPE akashnet_upgrade_plan_watch_published_at_seconds gauge",
        "# HELP akashnet_upgrade_plan_watch_up 1 when a plan was determined, 0 when the newest",
        "# dir did not parse as a version (the announced side is then empty on purpose).",
        "# TYPE akashnet_upgrade_plan_watch_up gauge",
    ]
    if plan is None:
        out.append("akashnet_upgrade_plan_watch_up 0")
    else:
        out.append(f'akashnet_upgrade_plan_announced{{plan="{esc(plan)}"}} 1')
        if announced_at is not None:
            at_label = f'plan="{esc(plan)}"'
            out.append(
                f"akashnet_upgrade_plan_announced_at_seconds{{{at_label}}} {int(announced_at)}"
            )
        out.append("akashnet_upgrade_plan_watch_up 1")
    out.append(f"akashnet_upgrade_plan_watch_published_at_seconds {int(published_at)}")
    out.append(f"# Scrape path (for the df-grafana job): {scrape_path}")
    return "\n".join(out) + "\n"


def read_previous(path: pathlib.Path) -> str | None:
    """An absent file or a previous no-plan exposition sets no version floor."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None

    # Older runs could publish just the two liveness samples. A truncated feed
    # or a conflicting announcement must not silently clear the version floor.
    samples = [line for line in text.splitlines() if line and not line.startswith("#")]
    if "akashnet_upgrade_plan_watch_up 0" in samples:
        if len(samples) != 2 or not re.fullmatch(
            r"akashnet_upgrade_plan_watch_published_at_seconds [0-9]+", samples[1]
        ):
            raise ValueError("Invalid no-plan feed")
        return None
    return feed_plan(text)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--plans",
        help="JSON mapping of upgrade dir name -> announced_at seconds, e.g. "
        '{"v2.3.0": 1764501840}. The workflow builds this from the net repo listing.',
    )
    mode.add_argument(
        "--check-publish",
        nargs=2,
        type=pathlib.Path,
        metavar=("CURRENT", "CANDIDATE"),
        help="Compare feeds before publication. Only CURRENT may be absent.",
    )
    ap.add_argument("--out", help="Exposition .prom file to write")
    a = ap.parse_args(argv)

    if a.check_publish:
        current, candidate = a.check_publish
        try:
            previous = read_previous(current)
            proposed = feed_plan(candidate.read_text(encoding="utf-8"))
            if not should_publish(previous, proposed):
                raise ValueError(f"Refusing to replace plan {previous} with older {proposed}")
        except (OSError, ValueError) as exc:
            print(f"Cannot publish upgrade plan: {exc}", file=sys.stderr)
            return 1
        return 0

    if not a.out:
        ap.error("--plans requires --out")
    plans = json.loads(pathlib.Path(a.plans).read_text(encoding="utf-8"))
    # Surface a skipped non-version dir loudly: it is the one input that would otherwise
    # make the feed report the wrong plan (or none) without complaint.
    skipped = [n for n in plans if version_key(n) is None]
    if skipped:
        print(
            f"WARNING: skipping dir(s) that are not a version: {', '.join(sorted(skipped))} — "
            "if the pending plan is named without vM.m.p, the feed will not report it.",
            file=sys.stderr,
        )
    name = newest_plan(plans)
    announced_at = plans.get(name) if name is not None else None
    text = render_exposition(name, announced_at, time.time())
    # Write bytes, not text: a text-mode write translates \n to \r\n on Windows, and
    # Prometheus (the Linux consumer of this file) rejects "\r" — the same class of bug
    # that killed the 2026-09-03 CRLF-shebang collector. CI is Linux, but this keeps a
    # hand-run on any OS producing a parseable file.
    pathlib.Path(a.out).write_bytes(text.encode("utf-8"))
    print(f"plan={name} announced_at={announced_at} -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
