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


def test_mentions_that_are_not_commands_are_not_refused():
    # GA D-20261223-136: a false refusal costs a legitimate job its pool.
    # Filenames, shell comments, quoted echo/printf strings, a deselected
    # test label, an uninstall, and compose subcommands that create no
    # namespace (version, config) must all stay clean.
    for cmd in (
        "yamllint docker-compose.yml",
        "cat docker-compose.yml",
        "ls docker-compose.yaml",
        "# we never docker build here",
        "pytest -q  # docker run would be unsupported",
        "echo 'docker run is unsupported'",
        'echo "testcontainers unavailable"',
        "printf 'docker build %s\\n' app",
        'pytest -m "not testcontainers"',
        "pip uninstall testcontainers",
        "docker compose version",
        "docker compose config",
        "docker-compose version",
    ):
        assert rna.admit_job([cmd]).admitted, cmd


def test_a_real_need_next_to_quoted_or_commented_text_is_still_refused():
    for cmd in (
        "echo 'done' && docker run --rm app",
        'echo "ok"; docker image build .',
        # An unquoted command substitution still runs: it is scanned.
        "echo $(docker run x)",
    ):
        assert not rna.admit_job([cmd]).admitted, cmd


# --------------------------------------------------------------------------
# Each named need is refused, and the refusal names it
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("cmd", "need"),
    [
        ("docker build -t app .", "container image build"),
        ("docker buildx build --load .", "container image build"),
        ("docker buildx bake -f compose.yaml", "container image build"),
        # GA D-20261223-136: the missed spellings — backslash-newline
        # continuations are joined before matching, the long `docker image
        # build` / `docker container run` forms, and options placed before
        # the subcommand.
        ("docker image build -t app .", "container image build"),
        ("docker container run --rm app", "docker/podman run"),
        ("docker --context x build -t app .", "container image build"),
        ("docker -H h run --rm app", "docker/podman run"),
        ("podman --root /x build -t app .", "container image build"),
        ("docker buildx --builder b build .", "container image build"),
        ("docker \\\nbuild -t app .", "container image build"),
        ("podman \\\nrun --rm app", "docker/podman run"),
        ("unshare \\\n-m true", "unshare"),
        # Compose needs a subcommand that creates a namespace; `start` and
        # `build` do, `version` and `config` do not.
        ("docker compose start", "compose"),
        ("docker compose build", "compose"),
        ("docker-compose start", "compose"),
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


# --------------------------------------------------------------------------
# GA D-20261223-112: the caller passes only the PATH of its own workflow
# file; a later workflow step fetches that file at github.sha with the job
# token and hands its TEXT here. Path validation, pool/consumer discovery
# and the CLI. The text is data — parsed with yaml.safe_load, never run.
# --------------------------------------------------------------------------

POOL_JOB = (
    "  pool:\n"
    "    uses: acme/widgets/.github/workflows/runner-pool.yml@main\n"
    "    with:\n"
    "      tag-prefix: acme\n"
)

CONSUMER_PLAIN = (
    "  work:\n"
    "    needs: pool\n"
    '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
    "    steps:\n"
    "      - run: pytest -q\n"
    "      - run: docker pull alpine:3.0\n"
)

CONSUMER_BUILDS = (
    "  work:\n"
    "    needs: pool\n"
    '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
    "    steps:\n"
    "      - run: docker build -t app .\n"
)


def _wf(jobs: str) -> str:
    """A workflow file's text, from an indented `jobs:` body."""
    return f"jobs:\n{jobs}\n"


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".github/workflows/ci.yaml",
        ".github/workflows/e2e-shell.yaml",
        ".github/workflows/a_b-c.d9.yml",
    ],
)
def test_workflow_path_accepts_single_segment_workflow_files(path):
    assert rna.validate_workflow_path(path) is None


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        (None, "no path given"),
        ("", "no path given"),
        ("ci.yml", "not under .github/workflows/"),
        (".github/ci.yml", "not under .github/workflows/"),
        (".github/workflows/ci", "does not end in .yml or .yaml"),
        (".github/workflows/ci.txt", "does not end in .yml or .yaml"),
        (".github/workflows/.yml", "file name is empty"),
        (".github/workflows/sub/ci.yml", "not a single file"),
        (".github/workflows/../ci.yml", "contains '..'"),
        (".github/workflows/ci..yml", "contains '..'"),
        ("/github/workflows/ci.yml", "not under .github/workflows/"),
        (".github\\workflows\\ci.yml", "backslash"),
        # GA D-20261223-136: the path is an exact allowlist.  Nothing encoded,
        # URL-quoted or carrying any other character gets through — a later
        # decode or a contents-API URL must not be able to read anything but
        # the named file (and a ref never lives inside the path).
        (".github/workflows/%2e%2e%2f%2e%2e%2fsecret.yml", "outside [A-Za-z0-9_.-]"),
        (".github/workflows/%2e%2e.yml", "outside [A-Za-z0-9_.-]"),
        (".github/workflows/ci.yml?ref=evil&x=.yml", "outside [A-Za-z0-9_.-]"),
        (".github/workflows/a#.yml", "outside [A-Za-z0-9_.-]"),
        (".github/workflows/ci .yml", "outside [A-Za-z0-9_.-]"),
        (".github/workflows/ci;x.yml", "outside [A-Za-z0-9_.-]"),
        (".github/workflows/ci\tyml", "control or non-ASCII"),
        (".github/workflows/ci\x1b.yml", "control or non-ASCII"),
        (".github/workflows/ci\nyml", "control or non-ASCII"),
        (".github/workflows/ci\r\nyml", "control or non-ASCII"),
        (".github/workflows/ci\0yml", "control or non-ASCII"),
        (".github/workflows/ci\u2028.yml", "control or non-ASCII"),
        (".github/workflows/ci．yml", "control or non-ASCII"),
        (".github/workflows/-ci.yml", "starts with a hyphen"),
    ],
)
def test_workflow_path_rejects_everything_else(path, reason):
    bad = rna.validate_workflow_path(path)
    assert bad is not None
    assert reason in bad
    # #568 discipline: the reason names the shape, never the input value.
    assert (path or "N/A") not in bad


def test_workflow_scan_admits_a_plain_pool_caller():
    scan = rna.admit_workflow(_wf(POOL_JOB + CONSUMER_PLAIN))
    assert scan.checked
    assert not scan.refused
    assert scan.job_needs == ()
    assert scan.consumers == ("work",)
    assert scan.not_visible == ()


def test_workflow_scan_pool_call_any_ref_relative_and_yaml_variant():
    for uses in (
        "acme/widgets/.github/workflows/runner-pool.yml@v2.1.0",
        "acme/widgets/.github/workflows/runner-pool.yml",  # no ref: default branch
        "./.github/workflows/runner-pool.yml@main",
        "acme/widgets/.github/workflows/runner-pool.yaml@main",
    ):
        jobs = (
            f"  pool:\n    uses: {uses}\n"
            "  work:\n    needs: pool\n"
            '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
            "    steps:\n      - run: pytest -q\n"
        )
        scan = rna.admit_workflow(_wf(jobs))
        assert scan.checked, uses
        assert scan.consumers == ("work",)


@pytest.mark.parametrize(
    "jobs",
    [
        # The pool call lives in a reusable workflow from another
        # repository: this file has no job that calls the pool, and the
        # called workflow cannot know the caller's job names.
        "  caller:\n    uses: acme/tools/.github/workflows/pool-caller.yml@main\n",
        "  work:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest -q\n",
    ],
)
def test_workflow_scan_no_pool_job_is_not_checked(jobs):
    scan = rna.admit_workflow(_wf(jobs))
    assert not scan.checked
    assert "runner-pool" in scan.not_checked_reason


def test_workflow_scan_two_pool_jobs_is_not_checked():
    jobs = (
        "  pool1:\n    uses: acme/widgets/.github/workflows/runner-pool.yml@main\n"
        "  pool2:\n    uses: acme/gadgets/.github/workflows/runner-pool.yaml@dev\n"
    )
    scan = rna.admit_workflow(_wf(jobs))
    assert not scan.checked
    assert "two or more" in scan.not_checked_reason


def test_workflow_scan_refuses_a_consumer_that_builds_and_names_it():
    scan = rna.admit_workflow(_wf(POOL_JOB + CONSUMER_BUILDS))
    assert scan.checked
    assert scan.refused
    assert scan.job_needs == (
        rna.JobNeed(job="work", needs=("container image build",), step="step 1"),
    )
    message = rna.workflow_refusal_message(scan.job_needs)
    assert "work" in message
    assert "container image build" in message
    assert "no lease" in message.lower()
    assert "no fallback" in message.lower()


def test_workflow_scan_non_consumer_job_steps_are_ignored():
    jobs = (
        POOL_JOB + CONSUMER_PLAIN + "  hosted:\n"
        "    runs-on: ubuntu-latest\n"
        "    steps:\n"
        "      - run: docker build -t app .\n"
    )
    scan = rna.admit_workflow(_wf(jobs))
    assert scan.checked
    assert not scan.refused
    assert scan.consumers == ("work",)


@pytest.mark.parametrize(
    "runs_on",
    [
        '    runs-on: "${{ needs.setup.outputs.labels }}"\n',
        '    runs-on: "${{ matrix.os }}"\n',
        "    runs-on: {os: linux}\n",
        "    runs-on: [ubuntu-latest, 42]\n",
    ],
)
def test_workflow_scan_runs_on_untieable_to_the_pool_is_not_checked(runs_on):
    jobs = POOL_JOB + f"  work:\n    needs: pool\n{runs_on}    steps:\n      - run: pytest -q\n"
    scan = rna.admit_workflow(_wf(jobs))
    assert not scan.checked
    assert "cannot be tied" in scan.not_checked_reason


# GA D-20261223-136 Q1: a need PROVEN in any tied consumer refuses (exit 3),
# whatever else in the file could not be read.  NOT CHECKED is only for
# "no proven need AND something was not read".
def test_workflow_scan_need_in_a_tied_consumer_refuses_despite_an_untieable_job():
    for runs_on in (
        '    runs-on: "${{ matrix.os }}"\n',
        '    runs-on: "${{ needs.setup.outputs.labels }}"\n',
    ):
        jobs = (
            POOL_JOB
            + CONSUMER_BUILDS
            + (f"  matrix:\n    needs: pool\n{runs_on}    steps:\n      - run: pytest -q\n")
        )
        scan = rna.admit_workflow(_wf(jobs))
        assert scan.refused, runs_on
        assert scan.job_needs == (
            rna.JobNeed(job="work", needs=("container image build",), step="step 1"),
        )


def test_workflow_scan_refuses_when_any_tied_consumer_has_a_need_even_if_another_is_action_only():
    # B2: every consumer is scanned before any NOT CHECKED decision.
    other = (
        "  other:\n    needs: pool\n"
        '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
    )
    for first, second in ((CONSUMER_BUILDS, other), (other, CONSUMER_BUILDS)):
        scan = rna.admit_workflow(_wf(POOL_JOB + first + second))
        assert scan.refused
        assert scan.job_needs == (
            rna.JobNeed(job="work", needs=("container image build",), step="step 1"),
        )
    other = (
        "  other:\n    needs: pool\n"
        '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
    )
    scan = rna.admit_workflow(_wf(POOL_JOB + CONSUMER_PLAIN + other))
    assert not scan.checked
    assert "other" in scan.not_checked_reason
    assert "work" not in scan.not_checked_reason


# A job that hands the pool's runner-targets to a nested reusable workflow
# via `with:`: its steps live in another file, so it is listed as not read.
NESTED_HANDOFF = (
    "  nested:\n"
    "    needs: pool\n"
    "    uses: acme/widgets/.github/workflows/nested-build.yml@main\n"
    "    with:\n"
    '      targets: "${{ needs.pool.outputs.runner-targets }}"\n'
)


def test_workflow_scan_runner_targets_handed_to_a_nested_workflow_is_listed_not_read():
    # A clean tied consumer plus the hand-off: NOT CHECKED, naming the hand-off.
    scan = rna.admit_workflow(_wf(POOL_JOB + CONSUMER_PLAIN + NESTED_HANDOFF))
    assert not scan.checked
    assert "nested" in scan.not_checked_reason
    assert "nested reusable workflow" in scan.not_checked_reason
    # A proven need in the tied consumer still refuses.
    scan = rna.admit_workflow(_wf(POOL_JOB + CONSUMER_BUILDS + NESTED_HANDOFF))
    assert scan.refused
    assert scan.job_needs == (
        rna.JobNeed(job="work", needs=("container image build",), step="step 1"),
    )
    # A uses/with job that does not hand off runner-targets is a plain job.
    plain_nested = (
        "  nested2:\n"
        "    uses: acme/widgets/.github/workflows/nested-build.yml@main\n"
        "    with:\n"
        "      image: alpine\n"
    )
    scan = rna.admit_workflow(_wf(POOL_JOB + CONSUMER_PLAIN + plain_nested))
    assert scan.checked
    assert not scan.refused


def test_workflow_scan_pool_call_reference_segment_count_is_checked():
    # Only <owner>/<repo>/<path> names the pool; any other segment count is
    # not a pool call, and the scan must say so rather than scan anything.
    for uses in (
        "acme/widgets/.github/workflows/extra/runner-pool.yml@main",
        "acme/.github/workflows/runner-pool.yml@main",
    ):
        scan = rna.admit_workflow(_wf(f"  pool:\n    uses: {uses}\n" + CONSUMER_PLAIN))
        assert not scan.checked, uses
        assert "runner-pool" in scan.not_checked_reason, uses


def test_workflow_scan_no_consumer_found_is_not_checked():
    jobs = POOL_JOB + "  hosted:\n    runs-on: ubuntu-latest\n    steps:\n      - run: pytest -q\n"
    scan = rna.admit_workflow(_wf(jobs))
    assert not scan.checked
    assert "no consumer job found" in scan.not_checked_reason
    # The pool call alone, with no consumer at all.
    assert not rna.admit_workflow(_wf(POOL_JOB)).checked


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   \n",
        "just a string",
        "- a\n- b\n",
        "jobs: [unclosed",
        "on: {}\nname: ci\n",
        "jobs: {}\n",
        "jobs:\n  work: 42\n",
    ],
)
def test_workflow_scan_unusable_text_is_not_checked(text):
    scan = rna.admit_workflow(text)
    assert not scan.checked
    assert scan.not_checked_reason


# GA D-20261223-136 B1: ANY exception from parsing — not just YAMLError — is
# NOT CHECKED, never a traceback.  B1/S1: merge keys, a text size cap and a
# nesting depth cap keep the parse bounded.
@pytest.mark.parametrize(
    "text",
    [
        "x: 2026-13-45\n",  # untagged bad date: a ValueError, not a YAMLError
        "x: 0b_\n",  # also a ValueError
        "x: !!int abc\n",  # bad tag
        "x: !!bool abc\n",  # a KeyError from the safe constructor
        "x: !!timestamp abc\n",  # an AttributeError from the safe constructor
    ],
)
def test_workflow_scan_unparseable_text_is_not_checked_never_a_crash(text):
    scan = rna.admit_workflow(text)
    assert not scan.checked
    assert "YAML" in scan.not_checked_reason


def test_workflow_scan_deep_nesting_is_not_checked():
    scan = rna.admit_workflow("x: " + "[" * 3000)
    assert not scan.checked


def test_workflow_scan_merge_keys_are_refused_before_any_expansion():
    scan = rna.admit_workflow("a: &x {b: 1, c: 2}\nm: <<: [*x, *x]\n")
    assert not scan.checked
    assert "merge key" in scan.not_checked_reason


def test_workflow_scan_oversized_text_is_not_checked():
    scan = rna.admit_workflow("a: 1\n" + "# padding line\n" * 300_000)
    assert not scan.checked
    assert "too large" in scan.not_checked_reason


def test_workflow_scan_python_tags_are_not_checked_and_execute_nothing(tmp_path):
    # Pins yaml.safe_load: under an unsafe loader this tag would call
    # os.system and create the marker file, and the test fails.
    marker = tmp_path / "pwned"
    scan = rna.admit_workflow(f'x: !!python/object/apply:os.system ["touch {marker}"]\n')
    assert not scan.checked
    assert not marker.exists()


def test_workflow_scan_consumer_with_only_action_steps_is_not_checked():
    jobs = (
        POOL_JOB + "  work:\n    needs: pool\n"
        '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
    )
    scan = rna.admit_workflow(_wf(jobs))
    assert not scan.checked
    assert "work" in scan.not_checked_reason


def test_workflow_scan_action_steps_are_noted_not_visible_never_a_pass():
    jobs = (
        POOL_JOB + "  work:\n    needs: pool\n"
        '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n"
        "      - uses: actions/checkout@v4\n"
        "      - run: pytest -q\n"
        "      - uses: acme/build@v1\n"
    )
    scan = rna.admit_workflow(_wf(jobs))
    assert scan.checked
    assert not scan.refused
    assert scan.not_visible == (
        "job 'work' step 1 uses actions/checkout@v4",
        "job 'work' step 3 uses acme/build@v1",
    )


# GA D-20261223-136: every job id and uses value that is printed is escaped:
# a raw newline in one must not be able to open a `::` workflow-command line.
def test_workflow_scan_printed_job_ids_and_uses_values_escape_control_chars():
    consumer = (
        '  "work\\n2":\n'
        "    needs: pool\n"
        '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n"
        '      - uses: "act\\n::error::INJ"\n'
    )
    scan = rna.admit_workflow(_wf(POOL_JOB + consumer + "      - run: docker build -t app .\n"))
    assert scan.refused
    message = rna.workflow_refusal_message(scan.job_needs)
    assert "\n" not in message
    assert "\\x0a" in message
    # The not-visible note for the action step escapes its uses value too.
    scan = rna.admit_workflow(_wf(POOL_JOB + consumer + "      - run: pytest -q\n"))
    assert scan.checked
    assert not scan.refused
    assert len(scan.not_visible) == 1
    note = scan.not_visible[0]
    assert "\n" not in note
    assert "\\x0a" in note
    assert "::error::INJ" in note


def test_workflow_scan_names_every_need_and_every_job():
    jobs = (
        POOL_JOB + "  work:\n    needs: pool\n"
        '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n      - run: docker build -t app .\n" + "  other:\n    needs: pool\n"
        "    runs-on:\n"
        '      - "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n"
        "      - run: unshare -m make-ns.sh\n"
        "      - run: podman run --rm app\n"
    )
    scan = rna.admit_workflow(_wf(jobs))
    assert scan.refused
    assert scan.job_needs == (
        rna.JobNeed(job="work", needs=("container image build",), step="step 1"),
        rna.JobNeed(job="other", needs=("unshare",), step="step 1"),
        rna.JobNeed(job="other", needs=("docker/podman run",), step="step 2"),
    )
    message = rna.workflow_refusal_message(scan.job_needs)
    tokens = (
        "work",
        "other",
        "step 1",
        "step 2",
        "container image build",
        "docker/podman run",
        "unshare",
        "no lease",
        "no fallback",
    )
    for token in tokens:
        assert token in message.lower(), token


def test_cli_workflow_mode_refuses_with_the_reason(tmp_path, capsys, monkeypatch):
    for env in (rna.WORKFLOW_PATH_ENV, rna.WORKFLOW_TEXT_ENV):
        monkeypatch.delenv(env, raising=False)
    fixture = tmp_path / "ci.yml"
    fixture.write_text(_wf(POOL_JOB + CONSUMER_BUILDS), encoding="utf-8")
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    code = rna.main(
        ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
    )
    assert code == rna.REFUSAL_EXIT
    err = capsys.readouterr().err
    assert "REFUSED at admission" in err
    assert "container image build" in err
    assert "'work'" in err
    assert out.read_text() == "failure_reason=JOB_REQUIRES_NAMESPACES\n"


def test_cli_workflow_mode_text_from_env_and_clean_scan(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv(rna.WORKFLOW_PATH_ENV, raising=False)
    monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, _wf(POOL_JOB + CONSUMER_PLAIN))
    assert rna.main(["--workflow-path", ".github/workflows/ci.yaml"]) == 0
    out = capsys.readouterr().out
    assert "no namespace need found in the visible steps" in out
    assert "'work'" in out
    lowered = out.lower()
    for word in ("admitted", "passed", "safe"):
        assert word not in lowered, word


def test_cli_workflow_mode_path_from_env(capsys, monkeypatch):
    monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
    monkeypatch.setenv(rna.WORKFLOW_PATH_ENV, ".github/workflows/ci.yml")
    assert rna.main([]) == 0
    out = capsys.readouterr().out
    assert out.startswith("NOT CHECKED: no workflow file text was given")


def test_cli_workflow_mode_not_checked_lines(capsys, monkeypatch):
    monkeypatch.delenv(rna.WORKFLOW_PATH_ENV, raising=False)
    monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV, raising=False)
    # No path: the text env alone still selects workflow mode.
    monkeypatch.setenv(rna.WORKFLOW_TEXT_ENV, _wf(POOL_JOB + CONSUMER_PLAIN))
    assert rna.main([]) == 0
    # Bad path: the reason, never the value.
    assert rna.main(["--workflow-path", ".github/workflows/../../etc/passwd"]) == 0
    # No text at all.
    monkeypatch.delenv(rna.WORKFLOW_TEXT_ENV)
    assert rna.main(["--workflow-path", ".github/workflows/ci.yml"]) == 0
    # Unreadable text file.
    assert (
        rna.main(
            [
                "--workflow-path",
                ".github/workflows/ci.yml",
                "--workflow-text-file",
                "/no/such/file",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line]
    assert len(lines) == 4, out
    for line in lines:
        assert line.startswith("NOT CHECKED"), line
        lowered = line.lower()
        for word in ("admitted", "passed", "safe"):
            assert word not in lowered, (word, line)
    assert ".github/workflows/../../etc/passwd" not in out


# GA D-20261223-136 Q1, at the CLI: a proven need in a tied consumer is a
# refusal (exit 3) even when another job's runs-on cannot be tied.
def test_cli_workflow_mode_refuses_a_tied_need_despite_an_untieable_job(
    tmp_path, capsys, monkeypatch
):
    for env in (rna.WORKFLOW_PATH_ENV, rna.WORKFLOW_TEXT_ENV):
        monkeypatch.delenv(env, raising=False)
    fixture = tmp_path / "ci.yml"
    fixture.write_text(
        _wf(
            POOL_JOB
            + CONSUMER_BUILDS
            + '  matrix:\n    needs: pool\n    runs-on: "${{ matrix.os }}"\n'
            "    steps:\n      - run: pytest -q\n"
        ),
        encoding="utf-8",
    )
    out = tmp_path / "gh_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    args = ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
    code = rna.main(args)
    assert code == rna.REFUSAL_EXIT
    err = capsys.readouterr().err
    assert "REFUSED at admission" in err
    assert "'work'" in err
    assert out.read_text() == "failure_reason=JOB_REQUIRES_NAMESPACES\n"


def test_cli_workflow_mode_output_never_opens_a_workflow_command_line(
    tmp_path, capsys, monkeypatch
):
    for env in (rna.WORKFLOW_PATH_ENV, rna.WORKFLOW_TEXT_ENV):
        monkeypatch.delenv(env, raising=False)
    fixture = tmp_path / "ci.yml"
    fixture.write_text(
        _wf(
            POOL_JOB + '  "work\\n2":\n    needs: pool\n'
            '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
            "    steps:\n"
            '      - uses: "act\\n::error::INJ"\n'
            "      - run: pytest -q\n"
        ),
        encoding="utf-8",
    )
    args = ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
    assert rna.main(args) == 0
    out = capsys.readouterr().out
    assert not any(line.startswith("::") for line in out.splitlines())
    assert "\n::error" not in out
    assert "\\x0a" in out


def test_cli_workflow_mode_prints_the_not_visible_lines(tmp_path, capsys, monkeypatch):
    for env in (rna.WORKFLOW_PATH_ENV, rna.WORKFLOW_TEXT_ENV):
        monkeypatch.delenv(env, raising=False)
    fixture = tmp_path / "ci.yml"
    fixture.write_text(
        _wf(
            POOL_JOB + "  work:\n    needs: pool\n"
            '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - run: pytest -q\n"
        ),
        encoding="utf-8",
    )
    args = ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
    assert rna.main(args) == 0
    out = capsys.readouterr().out
    assert any(line.startswith("not visible to this scan:") for line in out.splitlines())
    assert "actions/checkout@v4" in out


# --------------------------------------------------------------------------
# GA D-20261223-136 round 5 (N1-N4): per-step quote state, uninstall
# options, option values, and characters a UTF-8 stdout cannot carry.
# --------------------------------------------------------------------------


def _consumer(steps_yaml: str) -> str:
    """A pool consumer job with the given step lines."""
    return (
        "  work:\n    needs: pool\n"
        '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
        "    steps:\n" + steps_yaml
    )


def test_quote_state_never_crosses_steps_a_later_build_is_seen():
    # N1: `\"` outside quotes escapes the quote — the old scanner opened a
    # string in step 1 and dropped step 2's plain `docker build`.
    scan = rna.admit_workflow(
        _wf(
            POOL_JOB
            + _consumer(
                '      - run: V=$(jq .version package.json | tr -d ")\n'
                "      - run: docker build -t app .\n"
            )
        )
    )
    assert scan.refused
    assert scan.job_needs == (
        rna.JobNeed(job="work", needs=("container image build",), step="step 2"),
    )


def test_an_unbalanced_quote_does_not_expose_the_next_steps_strings():
    # N1, the false-refusal side: the old scanner's inverted state exposed
    # `docker run` inside step 2's quoted string.
    scan = rna.admit_workflow(
        _wf(
            POOL_JOB
            + _consumer(
                '      - run: V=$(jq .version package.json | tr -d ")\n'
                '      - run: echo "docker run is unsupported"\n'
            )
        )
    )
    assert scan.checked
    assert not scan.refused


def test_a_heredoc_apostrophe_does_not_hide_a_later_build():
    # N1: an apostrophe in a heredoc left a quote open; that must not hide
    # the rest of the step or the next step.
    scan = rna.admit_workflow(
        _wf(
            POOL_JOB
            + _consumer(
                "      - run: |\n"
                "          cat > notes.txt <<EOF\n"
                "          don't forget\n"
                "          EOF\n"
                "      - run: docker build -t app .\n"
            )
        )
    )
    assert scan.refused
    assert scan.job_needs == (
        rna.JobNeed(job="work", needs=("container image build",), step="step 2"),
    )


@pytest.mark.parametrize(
    "cmd",
    [
        # N1: `#` inside a word ($#, ##, x#egg) is data, not a comment start.
        "if [ $# -gt 0 ]; then docker build . ; fi",
        "TAG=${GITHUB_REF##*/} && docker build -t app .",
        "pip install git+https://host/x.git#egg=x && docker run app",
    ],
)
def test_hash_inside_a_word_is_not_a_comment(cmd):
    assert not rna.admit_job([cmd]).admitted, cmd


def test_a_plain_build_after_a_clean_step_is_still_refused():
    # Control: per-step scanning must not hide an ordinary later need.
    decision = rna.admit_job(["echo 'starting'", "docker build -t app ."])
    assert not decision.admitted
    assert "container image build" in decision.needs


@pytest.mark.parametrize(
    "cmd",
    [
        # N2: options between `uninstall` and the packages, several packages,
        # irregular spacing — an uninstall creates no namespace.
        "pip uninstall -y testcontainers",
        "pip uninstall --yes testcontainers",
        "pip uninstall -y testcontainers mysqlclient",
        "pip  uninstall   testcontainers",
        "pip uninstall testcontainers -y",
    ],
)
def test_pip_uninstall_with_flags_and_several_packages_is_not_refused(cmd):
    assert rna.admit_job([cmd]).admitted, cmd


def test_the_uninstall_drop_stops_at_the_command_boundary():
    # Control: a real need in a LATER command of the same step is refused.
    assert not rna.admit_job(
        ["pip uninstall -y testcontainers && pip install testcontainers"]
    ).admitted
    assert rna.admit_job(["pip install testcontainers"]).needs == ("testcontainers",)


@pytest.mark.parametrize(
    "cmd",
    [
        # N3: an option's VALUE must never be read as the subcommand.
        "docker compose -f build/docker-compose.yml config",
        "docker compose --profile build config",
        "docker --config build/.docker pull alpine",
        "docker --context build ps",
        "docker --version && build/check.sh",
        "docker --version && run-tests.sh",
    ],
)
def test_an_option_value_is_never_read_as_the_subcommand(cmd):
    assert rna.admit_job([cmd]).admitted, cmd


def test_a_real_need_with_options_before_it_is_still_refused():
    # Control: consuming option values must not swallow the real subcommand.
    for cmd, need in (
        ("docker compose -f x.yml up", "compose"),
        ("docker -f Dockerfile build .", "container image build"),
        ("docker --context build build -t app .", "container image build"),
        ("podman --root /x run --rm app", "docker/podman run"),
    ):
        decision = rna.admit_job([cmd])
        assert not decision.admitted, cmd
        assert need in decision.needs, cmd


def test_workflow_refusal_names_the_job_and_the_step():
    # The CHANGELOG promises "naming each job and step": each step that
    # proves a need is its own entry, named in the refusal.
    scan = rna.admit_workflow(
        _wf(
            POOL_JOB
            + _consumer(
                "      - run: pytest -q\n"
                "      - run: docker build -t app .\n"
                "      - run: podman run --rm app\n"
            )
        )
    )
    assert scan.refused
    assert scan.job_needs == (
        rna.JobNeed(job="work", needs=("container image build",), step="step 2"),
        rna.JobNeed(job="work", needs=("docker/podman run",), step="step 3"),
    )
    message = rna.workflow_refusal_message(scan.job_needs)
    assert "work" in message
    assert "step 2" in message
    assert "step 3" in message


def test_escape_log_text_escapes_chars_a_utf8_stdout_cannot_carry():
    # N4: beyond C0/DEL, also C1, line/paragraph separators and lone
    # surrogates — each must come out as an escape a UTF-8 stdout carries.
    for ch in ("\x00", "\x1f", "\x7f", "\x80", "\x9f", "\u2028", "\u2029", "\ud800", "\udfff"):
        escaped = rna._escape_log_text(ch)
        assert ch not in escaped, repr(ch)
        escaped.encode("utf-8")  # must survive a real UTF-8 stdout


def test_cli_workflow_mode_prints_a_lone_surrogate_in_uses_without_a_traceback(
    tmp_path, capsys, monkeypatch
):
    # N4, at the CLI: a double-quoted YAML scalar may carry \ud800 (PyYAML
    # turns it into a lone surrogate); printing it must not raise.
    for env in (rna.WORKFLOW_PATH_ENV, rna.WORKFLOW_TEXT_ENV):
        monkeypatch.delenv(env, raising=False)
    fixture = tmp_path / "ci.yml"
    fixture.write_text(
        _wf(
            POOL_JOB + "  work:\n    needs: pool\n"
            '    runs-on: "${{ fromJSON(needs.pool.outputs.runner-targets) }}"\n'
            "    steps:\n"
            '      - uses: "x\\ud800"\n'
            "      - run: pytest -q\n"
        ),
        encoding="utf-8",
    )
    args = ["--workflow-path", ".github/workflows/ci.yml", "--workflow-text-file", str(fixture)]
    assert rna.main(args) == 0
    out = capsys.readouterr().out
    assert "not visible to this scan:" in out
    assert "\ud800" not in out
    assert "\\xd800" in out


@pytest.mark.parametrize(
    "cmd",
    [
        'docker compose -f "docker-compose.ci.yml" up -d',
        'docker compose -f "$COMPOSE_FILE" up -d',
        'docker compose --profile "ci" up',
        'docker --context "$CTX" build -t app .',
        "podman --root '$R' build .",
        'docker compose --profile="ci" up',
    ],
)
def test_a_quoted_option_value_does_not_hide_the_subcommand(cmd):
    # Read at de9d1698, R1: the stripper deleted a quoted value outright, so a
    # value-taking option consumed the subcommand and the need was hidden.
    assert not rna.admit_job([cmd]).admitted, cmd


def test_a_quoted_option_value_does_not_turn_a_later_option_into_the_value():
    # Same cause, the other direction: -f "$F" must not swallow --profile and
    # leave its value to be read as the subcommand.
    assert rna.admit_job(['docker compose -f "$F" --profile build config']).admitted


def test_a_mention_inside_quotes_stays_hidden():
    assert rna.admit_job(['echo "docker run is unsupported"']).admitted


@pytest.mark.parametrize(
    "cmd",
    [
        'docker compose "--file=$F" up -d',
        'docker compose "--profile=ci" up',
        'docker "--context=$CTX" build .',
        "pip install testcontainers'>=4'",
        'pip install testcontainers"[postgres]"',
    ],
)
def test_the_quote_placeholder_hides_no_need(cmd):
    # Read at 7b446c01, B1: a word-character placeholder glued onto a package
    # name broke its word end, and a quoted literal option stopped the option run.
    assert not rna.admit_job([cmd]).admitted, cmd


@pytest.mark.parametrize(
    "cmd",
    [
        'docker "$CMD"',
        'docker compose "$X"',
        'docker compose -f "$F" config',
        'docker pull "build"',
    ],
)
def test_the_quote_placeholder_refuses_nothing_new(cmd):
    assert rna.admit_job([cmd]).admitted, cmd
