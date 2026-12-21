"""Docs-only changes skip the paid E2E jobs, and nothing else does (GA D-20261220-210/-211).

Both E2E jobs in ci.yml create paid Akash deployments. .github/scripts/docs_only.py says
whether a change touches only documentation; ci.yml skips the E2E jobs only on its explicit
docs_only=true. Every doubt must read as "not docs only", so the paid jobs still run.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
SCRIPT = ROOT / ".github" / "scripts" / "docs_only.py"

_spec = importlib.util.spec_from_file_location("docs_only", SCRIPT)
assert _spec and _spec.loader
D = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(D)

ZERO = "0" * 40


# ── which paths count as documentation ────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path", ["README.md", "CHANGELOG.md", "docs/PROTOCOL.md", "docs/deep/nested/notes.md"]
)
def test_documentation_paths(path: str) -> None:
    assert D.is_doc(path)


@pytest.mark.parametrize(
    "path",
    [
        "just_akash/deploy.py",
        ".github/workflows/ci.yml",
        "docs/diagram.png",  # not Markdown
        "docs/conf.py",
        "docs.md",  # not under docs/
        "sub/README.md",  # only the top-level README
        "docs/../just_akash/x.md",
        "docs//x.md",
        "readme.md",
        "",
    ],
)
def test_everything_else_is_not_documentation(path: str) -> None:
    assert not D.is_doc(path)


def test_an_empty_change_is_not_docs_only() -> None:
    assert not D.docs_only([])
    assert D.docs_only(["docs/a.md", "README.md"])
    assert not D.docs_only(["docs/a.md", "just_akash/cli.py"])


# ── which comparison each event uses ──────────────────────────────────────────────────


def test_the_range_for_each_event() -> None:
    a, b = "a" * 40, "b" * 40
    assert D.changed_range({"EVENT": "pull_request"}) == ["HEAD^1", "HEAD"]
    assert D.changed_range({"EVENT": "push", "PUSH_BEFORE": a, "PUSH_AFTER": b}) == [a, b]
    for env in (
        {"EVENT": "push", "PUSH_BEFORE": ZERO, "PUSH_AFTER": b},  # a new branch
        {"EVENT": "push", "PUSH_BEFORE": "", "PUSH_AFTER": b},
        {"EVENT": "push", "PUSH_BEFORE": "abc123", "PUSH_AFTER": b},  # not a full id
        {"EVENT": "push", "PUSH_BEFORE": "--output=/tmp/x" + "a" * 25, "PUSH_AFTER": b},
        {"EVENT": "merge_group"},
        {"EVENT": "workflow_dispatch"},
        {},
    ):
        assert D.changed_range(env) is None, env


# ── against a real git history ────────────────────────────────────────────────────────


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("a\n")
    (tmp_path / "README.md").write_text("r\n")
    (tmp_path / "tool.py").write_text("x = 1\n")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _push(repo: Path, before: str, after: str) -> tuple[bool, str]:
    env = {"EVENT": "push", "PUSH_BEFORE": before, "PUSH_AFTER": after}
    return D.decide(env, cwd=str(repo))


def test_a_docs_only_push_skips(repo: Path) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "docs" / "a.md").write_text("b\n")
    (repo / "README.md").write_text("s\n")
    assert _push(repo, before, _commit(repo, "docs"))[0] is True


def test_docs_plus_code_runs(repo: Path) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "docs" / "a.md").write_text("b\n")
    (repo / "tool.py").write_text("x = 2\n")
    only, reason = _push(repo, before, _commit(repo, "mixed"))
    assert only is False and "tool.py" in reason


def test_a_code_file_renamed_into_docs_runs(repo: Path) -> None:
    before = _git(repo, "rev-parse", "HEAD")
    _git(repo, "mv", "tool.py", "docs/tool.md")
    only, reason = _push(repo, before, _commit(repo, "rename"))
    assert only is False and "tool.py" in reason


def test_an_empty_comparison_runs(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    assert _push(repo, head, _commit(repo, "empty"))[0] is False


def test_a_failed_comparison_runs(repo: Path) -> None:
    head = _git(repo, "rev-parse", "HEAD")
    only, reason = _push(repo, "f" * 40, head)  # not in this history
    assert only is False and "no comparison" in reason


def test_a_pull_request_compares_the_merge_commit_with_its_base(repo: Path) -> None:
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "pr")
    (repo / "docs" / "a.md").write_text("pr\n")
    _commit(repo, "pr docs")
    _git(repo, "checkout", "-q", "main")
    (repo / "tool.py").write_text("x = 3\n")  # main moved on with code
    _commit(repo, "main code")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge", "pr")
    assert base != _git(repo, "rev-parse", "HEAD^1")
    assert D.decide({"EVENT": "pull_request"}, cwd=str(repo))[0] is True


def test_main_writes_an_empty_value_when_unsure(tmp_path: Path, monkeypatch) -> None:
    out = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.setenv("EVENT", "merge_group")
    assert D.main() == 0
    assert out.read_text() == "docs_only=\n"


# ── the workflow wiring ───────────────────────────────────────────────────────────────


def _jobs() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]


def _needs(job: dict) -> list[str]:
    needs = job.get("needs", [])
    return [needs] if isinstance(needs, str) else list(needs)


# The full conditions, pinned: an extra or changed conjunct must fail here, not quietly
# disable both paid jobs (Sentinel Codex read of 5c75a2af, D-20261221-051).
_SAME_REPO = (
    "github.event_name == 'push' || (github.event_name == 'pull_request' && "
    "github.event.pull_request.head.repo.full_name == github.repository && "
    "github.event.pull_request.user.login != 'dependabot[bot]')"
)
_SKIP = "(needs.changes.result == 'success' && needs.changes.outputs.docs_only == 'true')"
WANT_IF = {
    "e2e-shell": f"${{{{ !cancelled() && !{_SKIP} && ({_SAME_REPO}) }}}}",
    "e2e-secrets": f"${{{{ always() && !{_SKIP} && ({_SAME_REPO}) }}}}",
}


def test_both_paid_e2e_jobs_skip_only_on_an_explicit_true() -> None:
    jobs = _jobs()
    assert _needs(jobs["e2e-shell"]) == ["changes"]
    assert _needs(jobs["e2e-secrets"]) == ["changes", "e2e-shell"]
    for job_id, want in WANT_IF.items():
        assert jobs[job_id]["if"] == want, job_id


def test_the_docs_only_check_holds_no_secrets_and_runs_the_script() -> None:
    job = _jobs()["changes"]
    text = yaml.safe_dump(job)
    assert "secrets." not in text and "sops" not in text.lower()
    assert job.get("permissions") == {"contents": "read"}
    assert job["outputs"]["docs_only"] == "${{ steps.classify.outputs.docs_only }}"
    run = [s.get("run", "") for s in job["steps"]]
    assert "python3 .github/scripts/docs_only.py" in run
    # Event values reach the script through env, never pasted into the command.
    assert all("${{" not in r for r in run)


def test_required_checks_do_not_depend_on_the_docs_only_check() -> None:
    """THE CONTROL: lint, typecheck and unit tests always run and report."""
    jobs = _jobs()
    for job_id in ("lint", "typecheck", "unit-tests"):
        assert "changes" not in _needs(jobs[job_id]), job_id
        assert "docs_only" not in str(jobs[job_id].get("if", "")), job_id
    document = yaml.safe_load(WORKFLOW.read_text())
    triggers = document.get("on", document.get(True))  # YAML 1.1 reads a bare on as True
    assert isinstance(triggers, dict)
    for event, spec in triggers.items():
        assert not (isinstance(spec, dict) and "paths-ignore" in spec), event
