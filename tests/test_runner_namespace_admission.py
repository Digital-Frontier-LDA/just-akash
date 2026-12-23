"""A pool job whose steps need Linux namespaces must be refused at admission.

Measured boundary (issue #398): the pool's runners sit in the INITIAL user
namespace with no CAP_SYS_ADMIN (capeff bit 21 clear), so `unshare -U` and
`unshare -m` both fail. No SDL stanza can grant the capability. Anything that
creates a namespace — container image builds, `docker`/`podman run`,
testcontainers, compose, `unshare` — does not fail fast: it provisions a
lease (~3 min, real money), registers a runner, then dies mid-build, or never
gets claimed and sits queued to GitHub's 24-hour maximum.

GA ruling D-20261223-099: REFUSE AT ADMISSION, with an error that NAMES the
unsupported need, and no silent fallback to hosted runners. The check is a
pure function over the job's steps, so it runs before any lease exists.

Detection is deliberately conservative: the named needs only. Every pattern
matched is tested below, and so are the patterns deliberately NOT matched
(pulls, logins, exec/ps, kind/minikube/nerdctl/kaniko, image references,
`uses`/`with`/`env` values, prose mentioning a tool name).
"""

from __future__ import annotations

import json

import pytest

from just_akash import runner_namespace_admission as rna

# --------------------------------------------------------------------------
# Plain jobs pass
# --------------------------------------------------------------------------


def test_a_plain_job_passes():
    steps = [
        "uv pip install -e .",
        "pytest -q",
        {"run": "ruff check ."},
        {"uses": "actions/checkout@v4"},
        # A registry reference in an action input: not a named need, and
        # `with` values are not scanned anyway.
        {"uses": "some/org/action@v1", "with": {"image": "docker.io/library/ubuntu:24.04"}},
    ]
    decision = rna.admit_job(steps)
    assert decision.admitted
    assert decision.needs == ()


def test_image_references_and_daemon_commands_are_not_named_needs():
    # Pulling, logging in, inspecting and exec-ing create no namespace. Their
    # failure mode, if any, is the absent docker daemon — a different,
    # different-shaped error, not the one this guard exists for.
    for cmd in (
        "docker pull docker.io/library/ubuntu:22.04",
        "docker image pull alpine:3.20",
        "docker login -u somebody",
        "docker ps",
        "docker exec app ls",
        "docker buildx imagetools ls",
    ):
        assert rna.admit_job([cmd]).admitted, cmd


def test_deliberate_non_matches_do_not_refuse():
    # The ruling names the needs. Tools that ALSO need namespaces but were not
    # named (kind, minikube, k3d, nerdctl, kaniko) are deliberately not
    # matched, as are lookalikes and prose:
    for cmd in (
        "kind cluster create",
        "minikube start",
        "k3d cluster create",
        "nerdctl run alpine",
        "gcr.io/kanikoexecutor/kaniko:latest /builder",
        "mydocker build -t app .",
        "Docker run alpine",
        "echo unshare is not available here",
        "grep -r unshare README.md",
    ):
        assert rna.admit_job([cmd]).admitted, cmd


# --------------------------------------------------------------------------
# Each named need is refused, and the refusal names it
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd", "need"),
    [
        ("docker build -t app .", "container image build"),
        ("docker buildx build --load .", "container image build"),
        ("docker buildx bake -f compose.yaml", "container image build"),
        # --isolation=chroot avoids the USER namespace but still needs the
        # MOUNT namespace (issue #398) — it must be refused too.
        ("docker build --isolation=chroot -t app .", "container image build"),
        ("podman build -t app .", "container image build"),
        ("buildah bud -t app .", "container image build"),
        ("buildah build -t app .", "container image build"),
        ("docker run --rm app", "docker/podman run"),
        ("podman run -it alpine", "docker/podman run"),
        ("docker compose up -d", "compose"),
        ("docker-compose -f prod.yaml up", "compose"),
        ("podman compose up", "compose"),
        ("podman-compose up", "compose"),
        ("compose up -d", "compose"),
        ("compose run worker", "compose"),
        ("from testcontainers.mysql import MySQL", "testcontainers"),
        ("pip install testcontainers[redis]", "testcontainers"),
        ("unshare -m true", "unshare"),
        ("unshare -U id", "unshare"),
        ("unshare --mount sh", "unshare"),
    ],
)
def test_each_named_need_is_refused_and_named(cmd, need):
    decision = rna.admit_job([cmd])
    assert not decision.admitted
    assert need in decision.needs
    assert need in decision.refusal_message()


def test_every_need_found_is_named_in_stable_order():
    decision = rna.admit_job(["unshare -m make-ns.sh", "docker build ."])
    assert decision.needs == ("container image build", "unshare")


def test_run_mappings_are_scanned_but_uses_with_env_are_not():
    admitted = rna.admit_job(
        [
            {"uses": "actions/setup-python@v5"},
            # The env value WOULD match if env values were scanned; they are
            # not, on purpose — a comment or a data value is not a command.
            {"run": "python -m pytest", "env": {"NOTE": "docker run is not supported here"}},
        ]
    )
    assert admitted.admitted
    refused = rna.admit_job([{"run": "podman run --rm app"}])
    assert refused.needs == ("docker/podman run",)


def test_detect_runs_on_raw_text():
    assert rna.detect_namespace_needs("sudo docker  build -t x .") == ("container image build",)
    assert rna.detect_namespace_needs("nothing to see") == ()


def test_refusal_message_names_the_need_and_promises_no_lease_no_fallback():
    decision = rna.admit_job(["docker build ."])
    message = decision.refusal_message()
    assert "container image build" in message
    assert "no lease" in message.lower()
    assert "no fallback" in message.lower()


# --------------------------------------------------------------------------
# CLI: the workflow step calls this before any lease exists
# --------------------------------------------------------------------------


def test_cli_then_refuses_with_the_reason(tmp_path, capsys, monkeypatch):
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    assert rna.main(["--steps", json.dumps(["pytest -q"])]) == 0
    capsys.readouterr()  # the clean wording is tested below
    assert not out.exists()

    assert rna.main(["--steps", json.dumps(["docker build ."])]) == rna.REFUSAL_EXIT
    err = capsys.readouterr().err
    assert "container image build" in err
    assert out.read_text() == "failure_reason=JOB_REQUIRES_NAMESPACES\n"


def test_cli_no_steps_says_not_checked_and_never_admitted_passed_safe(capsys):
    # GA D-20261223-110(a): no steps given (empty or absent) means nothing was
    # checked. The line must START with 'NOT CHECKED', and the output must
    # never say admitted, passed or safe — exit stays 0 during migration.
    for manifest in ("", "[]"):
        assert rna.main(["--steps", manifest]) == 0, manifest
        out = capsys.readouterr().out
        assert out, manifest
        first = out.splitlines()[0]
        assert first.startswith("NOT CHECKED"), (manifest, first)
        lowered = out.lower()
        for word in ("admitted", "passed", "safe"):
            assert word not in lowered, (manifest, word, out)


def test_cli_steps_without_needs_says_no_need_found_in_visible_steps(capsys):
    # GA D-20261223-110(b): steps were given and none names a need. Say the
    # visible-steps wording — a file read cannot see inside scripts,
    # composite actions or images — and never say safe or passed.
    assert rna.main(["--steps", json.dumps(["pytest -q", "docker pull alpine:3.20"])]) == 0
    out = capsys.readouterr().out
    assert "no namespace need found in the visible steps" in out
    lowered = out.lower()
    for word in ("safe", "passed", "admitted"):
        assert word not in lowered, (word, out)


def test_cli_bad_manifest_fails_closed(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "gh_output"))
    assert rna.main(["--steps", "not json"]) == 2
    assert rna.main(["--steps", json.dumps({"run": "x"})]) == 2  # not a list
    assert rna.main(["--steps", json.dumps(["ok", 5])]) == 2  # bad entry
    assert "Bad job steps manifest" in capsys.readouterr().err
