#!/usr/bin/env bash
# Publish the announced-plan feed (upgrade-plan-metrics.prom) onto the long-lived `telemetry`
# branch, alongside the smoke + canary data df-grafana already scrapes. main is branch-protected;
# the telemetry branch is data-only and not.
#
# One file lives there for this feed:
#   upgrade-plan-metrics.prom   the .prom df-grafana scrapes. akashnet_upgrade_plan_announced{plan}
#                               names the newest plan announced in the upstream akash-network/net
#                               repo; the rule fires when that plan has no staged series on a tier.
#
# Inputs (env): SRC_PROM
# Requires a checkout with push credentials and `contents: write`.
#
# Mirrors the branch-state discipline in publish-canary.sh: an empty exposition is refused (it
# would blank the feed, which reads as "no upgrade coming" — the wrong conclusion), and an
# UNREACHABLE remote is a hard failure, not a silent "branch missing".
set -euo pipefail

SRC_PROM="${SRC_PROM:?SRC_PROM required}"
BRANCH="telemetry"
DEST="upgrade-plan-metrics.prom"

# Refuse to publish nothing: an empty file would make the announced side vanish, so the rule's
# announced side is empty and the feed's staleness backstop has no series to age out against.
# Leaving the last good file in place is the honest outcome for a failed run.
if [ ! -s "$SRC_PROM" ]; then
  echo "Refusing to publish a missing or empty exposition ($SRC_PROM)." >&2
  exit 1
fi

git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

# Distinguish "branch missing" (legitimate first run) from "remote unreachable" (a hard failure).
# The telemetry branch already exists (smoke + canary publish it), so the orphan path below is
# only belt-and-braces; the important split is the unreachable check.
if ! ls_out=$(git ls-remote --heads origin "$BRANCH" 2>&1); then
  echo "Cannot reach origin to check for '$BRANCH': $ls_out" >&2
  exit 1
fi

tmp=$(mktemp -d)
if [ -n "$ls_out" ]; then
  git fetch --depth=1 origin "$BRANCH"
  git worktree add --detach "$tmp" FETCH_HEAD
  git -C "$tmp" checkout -B "$BRANCH"
else
  echo "Branch '$BRANCH' does not exist yet — creating it."
  git worktree add --detach "$tmp"
  git -C "$tmp" checkout --orphan "$BRANCH"
  git -C "$tmp" rm -rf . >/dev/null 2>&1 || true
fi

# Another run may have advanced telemetry since the fetch job read it.
trap 'git worktree remove --force "$tmp"' EXIT
decision=$(python3 -m planwatch.planwatch --check-publish "$tmp/$DEST" "$SRC_PROM")
case "$decision" in
  unchanged) echo "No announced-plan change to publish."; exit 0 ;;
  publish) ;;
  *) echo "Unexpected publication decision: $decision" >&2; exit 1 ;;
esac

cp "$SRC_PROM" "$tmp/$DEST"
git -C "$tmp" add "$DEST"
if git -C "$tmp" diff --cached --quiet; then
  echo "No announced-plan change to publish."
else
  git -C "$tmp" commit -m "data(upgrade-plan): announced-plan feed from run ${RUN_ID:-manual}"
  git -C "$tmp" push origin "$BRANCH"
  echo "Published the announced-plan feed to '$BRANCH' ($DEST)."
fi
