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

Stdlib only (urllib). Actions must provide GITHUB_TOKEN. The previous telemetry feed
limits commit lookups to the published version and newer versions.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

# Running this script directly puts .github/scripts on the import path.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from planwatch.planwatch import read_previous, version_key

NET_REPO = "akash-network/net"
UPGRADES_PATH = "mainnet/upgrades"
API = "https://api.github.com"


def _get(path: str) -> list:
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
        data = json.load(resp)
    if not isinstance(data, list):
        raise ValueError("Expected a JSON array from GitHub")
    return data


def _last_commit_date(path: str) -> int | None:
    """Return None only for a successful, empty commit history."""
    commits = _get(f"/repos/{NET_REPO}/commits?path={path}&per_page=1")
    if not commits:
        return None
    # calendar.timegm treats the struct as UTC. The committer date is UTC; time.mktime would
    # read it in the host's local zone and be off by hours on any non-UTC runner.
    date = commits[0]["commit"]["committer"]["date"]
    return calendar.timegm(time.strptime(date, "%Y-%m-%dT%H:%M:%SZ"))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, help="Last published telemetry .prom file")
    args = parser.parse_args()
    if os.getenv("GITHUB_ACTIONS") == "true" and not os.getenv("GITHUB_TOKEN", "").strip():
        print("GITHUB_TOKEN is required in Actions", file=sys.stderr)
        return 1

    plans: dict[str, int] = {}
    path = UPGRADES_PATH
    try:
        previous = read_previous(args.previous) if args.previous else None
        floor = version_key(previous) if previous else None
        entries = _get(f"/repos/{NET_REPO}/contents/{UPGRADES_PATH}")
        for entry in entries:
            path = UPGRADES_PATH
            if entry["type"] != "dir":
                continue
            name = entry["name"]
            key = version_key(name)
            if key is None:
                print(f"WARNING: skipping non-version directory {name}", file=sys.stderr)
                continue
            if floor is not None and key < floor:
                continue
            path = f"{UPGRADES_PATH}/{name}/info.json"
            ts = _last_commit_date(path)
            if ts is None:
                print(f"note: {name} has no info.json (not announced)", file=sys.stderr)
            else:
                plans[name] = ts
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Failed to fetch {path}: {exc}", file=sys.stderr)
        return 1

    # Keep stdout empty until the entire set of required lookups has succeeded.
    json.dump(plans, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
