#!/usr/bin/env python3
"""Fetch the announced akashnet-2 upgrade plans from the upstream akash-network/net repo.

Prints a JSON mapping of upgrade dir name -> announced_at (unix seconds) to stdout, for
planwatch.planwatch to turn into the .prom the workflow publishes. `announced_at` is the
commit date of each mainnet/upgrades/<name>/info.json — the moment the plan's binaries
were published, which is the upstream "this plan is coming" signal (v2.3.0's landed 16h
before its height).

This is the I/O boundary of the plan watch: it touches the network and the GitHub API
only. The pure decisions (which plan is the newest, what to render) live in
planwatch.planwatch and are unit-tested; this file just assembles the input.

Stdlib only (urllib). Uses GITHUB_TOKEN when present for API rate headroom; an unauthenticated
runner IP is shared, and 25 calls/hour would crowd the 60/h anonymous limit.
"""

from __future__ import annotations

import calendar
import json
import os
import sys
import time
import urllib.request

NET_REPO = "akash-network/net"
UPGRADES_PATH = "mainnet/upgrades"
API = "https://api.github.com"


def _get(path: str) -> dict | list:
    # S310 is satisfied by construction: the base is the constant API (https), and `path`
    # is always a /repos/... API route built in this file, never caller-controlled. The
    # noqa marks both the Request and the urlopen that consume it.
    req = urllib.request.Request(  # noqa: S310 - base URL is the constant https API
        API + path,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "just-akash-upgrade-plan-watch",
            **(
                {"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}"}
                if os.environ.get("GITHUB_TOKEN")
                else {}
            ),
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - see above
        return json.load(resp)


def _last_commit_date(path: str) -> int | None:
    """Unix time of the newest commit touching `path`, or None if it does not exist."""
    try:
        commits = _get(f"/repos/{NET_REPO}/commits?path={path}&per_page=1")
    except Exception as exc:  # noqa: BLE001 - any API error means "not announced", reported below
        print(f"warning: no commit date for {path}: {exc}", file=sys.stderr)
        return None
    if not commits:
        return None
    # calendar.timegm treats the struct as UTC. The committer date is UTC; time.mktime would
    # read it in the host's local zone and be off by hours on any non-UTC runner.
    date = commits[0]["commit"]["committer"]["date"]
    return calendar.timegm(time.strptime(date, "%Y-%m-%dT%H:%M:%SZ"))


def main() -> int:
    entries = _get(f"/repos/{NET_REPO}/contents/{UPGRADES_PATH}")
    plans: dict[str, int] = {}
    for entry in entries:
        if entry.get("type") != "dir":
            continue
        name = entry["name"]
        ts = _last_commit_date(f"{UPGRADES_PATH}/{name}/info.json")
        if ts is not None:
            plans[name] = ts
        else:
            print(f"note: {name} has no info.json (not announced); skipping", file=sys.stderr)
    json.dump(plans, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
