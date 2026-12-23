"""Admit or refuse a pool job at ADMISSION, before any lease exists (#398).

Measured boundary (issue #398, 2026-09-19): the pool's runners sit in the
INITIAL user namespace with no CAP_SYS_ADMIN (capeff bit 21 clear), so
`unshare -U` and `unshare -m` both fail, and no SDL `resources:` stanza —
which grants exactly cpu, memory, storage — can grant the capability.
Anything that creates a namespace therefore cannot run on the pool, and the
failure is silent and expensive: the job provisions a lease (~3 min, real
money), registers a runner, then dies mid-build — or never gets claimed and
sits queued to GitHub's 24-hour maximum, because timeout-minutes only starts
when a job begins executing.

GA ruling D-20261223-099: REFUSE AT ADMISSION, with an error that NAMES the
unsupported need, and no silent fallback to hosted runners.

This module is the pure function half of that ruling. It judges only what it
is shown — the job's step texts — so it can run before any lease, provider
selection or wallet is touched. Nothing calls this module yet; the
runner-pool workflow wiring (a person's edit, two readers) is a later,
separate change, and this file changes no provider, wallet or SDL
behaviour.

WHAT IS MATCHED (the named needs, nothing else)

  container image build  docker|podman build, docker|podman buildx build|bake,
                         buildah bud|build — including --isolation=chroot,
                         which avoids the user namespace but still needs the
                         mount namespace
  docker/podman run      docker run, podman run
  compose                docker compose, docker-compose, podman compose,
                         podman-compose, and bare `compose up|run|start`
  testcontainers         the word testcontainers (imports, pip installs)
  unshare                unshare followed by a FLAG argument (-m, -U, --mount);
                         a bare mention of the word in prose does not match

WHAT IS DELIBERATELY NOT MATCHED (conservative — a false refusal costs a
legitimate job its pool, a missed detection costs a 24-hour hang, and the
ruling names exactly the five needs above)

  docker pull / image pull / login / ps / exec / buildx imagetools — no
  namespace is created; their failure mode, if any, is the absent docker
  daemon, which is a different error with a different remedy
  kind, minikube, k3d, nerdctl, kaniko — they also need namespaces, but the
  ruling did not name them; adding them is a person's call, not a pattern's
  image references (docker.io/...), and lookalikes (mydocker, capitalised
  `Docker` — shell commands are case-sensitive)
  `uses`, `with` and `env` values of a step mapping — only the step's own
  `run` command text is a command; a data value or comment that mentions a
  tool name is not one. A job that hides a build inside a third-party
  action's inputs is therefore a deliberate non-match.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass

#: Exit code of the CLI when the job is refused at admission.
REFUSAL_EXIT = 3
#: Exit code of the CLI when the steps manifest is unusable (fail closed).
BAD_INPUT_EXIT = 2
#: The failure_reason the workflow writes when this module refuses a job.
FAILURE_REASON = "JOB_REQUIRES_NAMESPACES"

# (need name, pattern). `[ \t]+` — not `\s+` — because a newline after
# `docker` starts a NEW command, it does not continue `docker build`.
NEED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "container image build",
        re.compile(r"\b(?:docker|podman)[ \t]+(?:buildx[ \t]+(?:build|bake)|build)\b"),
    ),
    ("container image build", re.compile(r"\bbuildah[ \t]+(?:bud|build)\b")),
    ("docker/podman run", re.compile(r"\b(?:docker|podman)[ \t]+run\b")),
    ("compose", re.compile(r"\b(?:docker|podman)[ \t]+compose\b")),
    ("compose", re.compile(r"\b(?:docker|podman)-compose\b")),
    ("compose", re.compile(r"\bcompose[ \t]+(?:up|run|start)\b")),
    ("testcontainers", re.compile(r"\btestcontainers\b")),
    ("unshare", re.compile(r"\bunshare[ \t]+(?:-[A-Za-z][A-Za-z0-9]*|--[A-Za-z][\w-]*)")),
)

# Canonical order for the reported needs, whatever order the steps met them.
_NEED_ORDER = [name for name, _ in NEED_PATTERNS]


@dataclass(frozen=True)
class AdmissionDecision:
    """The outcome of admitting one job. `needs` names every need found."""

    admitted: bool
    needs: tuple[str, ...] = ()

    @property
    def refused(self) -> bool:
        return not self.admitted

    def refusal_message(self) -> str:
        needs = ", ".join(f"`{name}`" for name in self.needs)
        return (
            f"REFUSED at admission: this job's steps need Linux namespaces ({needs}), "
            "which the Akash runner pool cannot create — pool runners have no "
            "CAP_SYS_ADMIN and cannot unshare user or mount namespaces, and no SDL "
            "stanza can grant it. No lease will be created and there is no fallback "
            "to hosted runners; run this job off the pool or remove the matching "
            "step."
        )


def detect_namespace_needs(text: str) -> tuple[str, ...]:
    """Names of the named namespace needs found in one unit of step text.

    Deduplicated, in the canonical need order. Empty text finds nothing.
    """
    if not text:
        return ()
    found = [name for name, pattern in NEED_PATTERNS if pattern.search(text)]
    return tuple(sorted(dict.fromkeys(found), key=_NEED_ORDER.index))


def step_command_texts(step: str | dict[str, object]) -> tuple[str, ...]:
    """The command texts of one step.

    A plain string is its own text. A GitHub-Actions step mapping
    contributes only its `run` value (a string, or a list of strings);
    `uses`, `with` and `env` are deliberately not scanned (see the module
    docstring). Anything else contributes nothing.
    """
    if isinstance(step, str):
        return (step,)
    if isinstance(step, dict):
        run = step.get("run")
        if isinstance(run, str):
            return (run,)
        if isinstance(run, list):
            return tuple(item for item in run if isinstance(item, str))
    return ()


def admit_job(steps: Iterable[str | dict[str, object]] | None) -> AdmissionDecision:
    """Refuse the job if ANY of its step texts names a need the pool cannot host.

    Pure: it judges only the texts it is given and touches nothing else —
    no lease, no provider, no wallet. An empty or absent manifest admits:
    there is nothing to name, and deciding what "the caller declared
    nothing" means is the workflow's policy, not this function's. The CLI
    does not print that as "admitted": with no steps it prints a loud
    NOT CHECKED line (GA D-20261223-110(a)).
    """
    needs: list[str] = []
    for step in steps or ():
        for text in step_command_texts(step):
            for need in detect_namespace_needs(text):
                if need not in needs:
                    needs.append(need)
    if needs:
        needs.sort(key=_NEED_ORDER.index)
        return AdmissionDecision(admitted=False, needs=tuple(needs))
    return AdmissionDecision(admitted=True)


def _load_steps(raw: str) -> list[str | dict[str, object]]:
    """Parse the manifest: a JSON array of strings and/or step mappings."""
    text = (raw or "").strip()
    if not text:
        return []
    try:
        doc = json.loads(text)
    except ValueError as e:
        raise ValueError(f"steps manifest is not valid JSON: {e}") from e
    if not isinstance(doc, list):
        raise ValueError("steps manifest must be a JSON array of steps")
    for i, entry in enumerate(doc):
        if not isinstance(entry, (str, dict)):
            raise ValueError(f"steps[{i}] must be a string or a step mapping")
    return doc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Refuse a pool job whose steps need namespaces, before any lease exists."
    )
    source = ap.add_mutually_exclusive_group()
    source.add_argument(
        "--steps", default=None, help="JSON array of steps (strings, or objects with a `run` key)"
    )
    source.add_argument("--steps-file", default=None, help="read the JSON array from this file")
    args = ap.parse_args(argv)

    try:
        if args.steps_file is not None:
            with open(args.steps_file, encoding="utf-8") as fh:
                steps = _load_steps(fh.read())
        else:
            steps = _load_steps(args.steps if args.steps is not None else sys.stdin.read())
    except (OSError, ValueError) as e:
        # A manifest that cannot be read or parsed is never treated as "no
        # needs": that would let a typo'd manifest admit the expensive job.
        print(f"::error title=Bad job steps manifest::{e}", file=sys.stderr)
        return BAD_INPUT_EXIT

    if not steps:
        # GA D-20261223-110(a): no steps were given, so nothing was checked.
        # Say so loudly; never say admitted/passed/safe. Exit stays 0
        # during migration — the workflow decides what empty means.
        print("NOT CHECKED: no job steps were given, so namespace needs were not checked")
        return 0

    decision = admit_job(steps)
    if decision.admitted:
        # GA D-20261223-110(b): steps were given and none names a need. This
        # is a scan of the visible step texts, not a verdict on the job —
        # never say safe or passed.
        print(
            "no namespace need found in the visible steps "
            "(a file read cannot see inside scripts, composite actions, or images)"
        )
        return 0

    print(f"::error title=Pool admission refused::{decision.refusal_message()}", file=sys.stderr)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"failure_reason={FAILURE_REASON}\n")
    return REFUSAL_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
