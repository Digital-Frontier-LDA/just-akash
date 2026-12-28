"""Keep the recorded lease-intent ids when a run's targets lost them (round 7).

A run whose fetch of the prior canary state FAILED starts from an empty target set,
so its targets.json has no recorded intent_id / intent_max_hours. Publishing it as
canary-targets.json would drop the ids the branch still has, and every later renew
would then fail (NO_INTENT_ID) until someone restored them by hand. This is the
publish-side half of that fix: for every provider the branch's canary-targets.json
still records, the branch's intent state wins over a LOST one -- but only for the
SAME dseq, so a replaced lease (a new dseq) never gets its old id resurrected.

The run's file is authoritative for everything else: membership, uris, dseqs, and
any id or hours it still has are never overwritten. When nothing was lost this
touches nothing. Usage: keep_intent_state.py RUN_TARGETS BRANCH_TARGETS.
"""

from __future__ import annotations

import json
import sys

#: The recorded intent state carried next to the dseq.
INTENT_KEYS = ("intent_id", "intent_max_hours")


def merge_intent_state(incoming_path: str, branch_path: str) -> list[str]:
    """Restore lost intent state from the branch copy; the kept (provider, key) pairs."""
    try:
        with open(incoming_path) as f:
            incoming = json.load(f)
        with open(branch_path) as f:
            branch = json.load(f)
    except (OSError, ValueError):
        return []
    if not isinstance(incoming, dict) or not isinstance(branch, dict):
        return []
    kept: list[str] = []
    if not incoming and branch:
        # The run's targets are empty (the fetch failed and nothing was written):
        # publishing {} would overwrite every recorded id, so keep the branch whole.
        incoming = {p: dict(v) for p, v in branch.items() if isinstance(v, dict)}
        kept = [f"{p} (whole entry)" for p in incoming]
    for provider, old in branch.items():
        if not isinstance(old, dict):
            continue
        new = incoming.get(provider)
        if not isinstance(new, dict):
            continue  # no such entry: nothing to keep
        if not new.get("dseq") and old.get("dseq"):
            # An empty dseq means the run could not observe this canary, not that
            # the lease was replaced: bring its dseq back so the next run matches it.
            new["dseq"] = old["dseq"]
            kept.append(f"{provider} (dseq)")
        elif new.get("dseq") != old.get("dseq"):
            continue  # a replaced lease (a different dseq): nothing to keep
        for key in INTENT_KEYS:
            if old.get(key) and not new.get(key):
                new[key] = old[key]
                kept.append(f"{provider} ({key})")
    if kept:
        with open(incoming_path, "w") as f:
            json.dump(incoming, f, indent=2, sort_keys=True)
            f.write("\n")
    return kept


def main() -> int:
    if len(sys.argv) != 3:
        print(f"usage: {sys.argv[0]} RUN_TARGETS BRANCH_TARGETS", file=sys.stderr)
        return 2
    kept = merge_intent_state(sys.argv[1], sys.argv[2])
    if kept:
        print(
            "Preserved recorded intent state the run's targets lost "
            f"({', '.join(kept)}) - the run's prior-state fetch failed, so renew "
            "measured nothing for them this run"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
