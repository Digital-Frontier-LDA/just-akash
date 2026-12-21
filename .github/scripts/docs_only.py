"""Is this change documentation only? Decides whether the paid E2E jobs in ci.yml run.

Both E2E jobs create paid Akash deployments on every push to a same-repo pull request and
again after the merge (GA D-20261220-210/-211). A change that touches only documentation
cannot change what they test, so ci.yml skips them when this prints docs_only=true.

It prints docs_only=true only when the comparison worked, found at least one changed path,
and every path is README.md, CHANGELOG.md, or a .md file under docs/. Anything else, or
any doubt (an unknown event, a missing or all-zero commit, a git failure, an empty diff),
prints docs_only= (empty), and the paid jobs run as before. Unknown is never "docs only".

Renames are compared as a delete plus an add (--no-renames), so moving a code file into
docs/ still counts the code path that was removed.

Standard library only: the job that runs this has no secrets and no dependencies.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

_SHA = re.compile(r"[0-9a-f]{40}")
_DOC_FILES = frozenset({"README.md", "CHANGELOG.md"})


def is_doc(path: str) -> bool:
    """README.md, CHANGELOG.md, or a Markdown file somewhere under docs/."""
    if path in _DOC_FILES:
        return True
    parts = path.split("/")
    return (
        len(parts) >= 2
        and parts[0] == "docs"
        and path.endswith(".md")
        and all(p not in ("", ".", "..") for p in parts)
    )


def docs_only(paths: list[str]) -> bool:
    """True only for a non-empty list in which every path is documentation."""
    return bool(paths) and all(is_doc(p) for p in paths)


def _commit(value: str | None) -> str | None:
    """A full commit id, or None for anything else (missing, short, all zeros)."""
    if value and _SHA.fullmatch(value) and set(value) != {"0"}:
        return value
    return None


def changed_range(env: dict[str, str]) -> list[str] | None:
    """The git diff arguments for this event, or None when it can't be told."""
    event = env.get("EVENT", "")
    if event == "pull_request":
        # The checkout is the PR's merge commit: its first parent is the base branch,
        # so HEAD^1..HEAD is exactly what merging this PR changes.
        return ["HEAD^1", "HEAD"]
    if event == "push":
        before, after = _commit(env.get("PUSH_BEFORE")), _commit(env.get("PUSH_AFTER"))
        if before and after:
            return [before, after]
    return None


def changed_paths(range_args: list[str], cwd: str | None = None) -> list[str] | None:
    """Every path the range adds, changes or deletes, or None if git can't say."""
    try:
        out = subprocess.run(
            ["git", "diff", "--no-renames", "--name-only", "-z", *range_args, "--"],
            cwd=cwd,
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"docs-only: the comparison failed ({type(exc).__name__}); running E2E")
        return None
    return [p for p in out.decode("utf-8", "replace").split("\0") if p]


def decide(env: dict[str, str], cwd: str | None = None) -> tuple[bool, str]:
    """(docs only?, the reason, printed in the job log)."""
    range_args = changed_range(env)
    if range_args is None:
        return False, f"can't tell for event {env.get('EVENT', '')!r}; running E2E"
    paths = changed_paths(range_args, cwd)
    if paths is None:
        return False, "no comparison; running E2E"
    if not paths:
        return False, "no changed paths found; running E2E"
    code = [p for p in paths if not is_doc(p)]
    if code:
        return False, f"{len(code)} of {len(paths)} changed paths are not docs, e.g. {code[0]}"
    return True, f"all {len(paths)} changed paths are docs; skipping the paid E2E jobs"


def main() -> int:
    only, reason = decide(dict(os.environ))
    print(f"docs-only: {reason}")
    line = f"docs_only={'true' if only else ''}\n"
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as fh:
            fh.write(line)
    else:
        sys.stdout.write(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
