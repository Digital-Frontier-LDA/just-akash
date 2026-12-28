"""Installed capability checks do not authenticate financial effect authority."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "release_wheel_contract",
    Path(__file__).parents[1] / ".github/scripts/verify_release_wheel_contract.py",
)
assert SPEC is not None and SPEC.loader is not None
m = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(m)

_PROJECT_VERSION = re.compile(r'(?m)^version\s*=\s*"([^"]+)"')


def _checkout_sdk_version() -> str:
    """The version the checkout's pyproject.toml declares for just-akash."""
    match = _PROJECT_VERSION.search(
        (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert match is not None, "could not read the project version from pyproject.toml"
    return match.group(1)


@pytest.fixture(autouse=True)
def _sdk_version_falls_back_to_the_checkout(monkeypatch):
    """The test interpreter's environment may hold just-akash's dependencies without
    the project's own distribution (no dist-info), in which case importlib.metadata
    cannot read its version and every verify() call dies before it checks anything.

    The release contract under test is the installed CORE and the execution adapter;
    the SDK's own version is read from the checkout being tested rather than from the
    environment, so these checks stay independent of how (or whether) the
    interpreter's environment installed the project. Where just-akash IS installed
    (local venvs, the release workflow's fresh wheel venv) the real metadata is used
    and this fallback never triggers.
    """
    real_version = m.metadata.version

    def version(package: str) -> str:
        try:
            return real_version(package)
        except m.metadata.PackageNotFoundError:
            if package == "just-akash":
                return _checkout_sdk_version()
            raise

    monkeypatch.setattr(m.metadata, "version", version)


def test_actual_installed_dependency_financial_data_contract():
    m.verify(m.metadata.version("just-akash"))


def test_wrong_sdk_release_metadata_is_refused():
    with pytest.raises(RuntimeError, match="SDK release version mismatch"):
        m.verify("0.0.0-inert-fixture")


@pytest.mark.parametrize("version", ["0.17.0", "0.18.1", "0.18.0-inert-fixture"])
def test_wrong_core_release_metadata_is_refused(monkeypatch, version):
    actual_version = m.metadata.version
    monkeypatch.setattr(
        m.metadata,
        "version",
        lambda package: version if package == "akash-lease-core" else actual_version(package),
    )
    with pytest.raises(RuntimeError, match="core release version mismatch"):
        m.verify(actual_version("just-akash"))


def test_changed_loaded_core_version_is_refused(monkeypatch):
    monkeypatch.setattr(m.core, "__version__", "0.17.0")
    with pytest.raises(RuntimeError, match="core release version mismatch"):
        m.verify(m.metadata.version("just-akash"))


def test_missing_execution_adapter_is_refused(monkeypatch):
    monkeypatch.setattr(m, "observe_execution", None)
    with pytest.raises(RuntimeError, match="execution adapter missing"):
        m.verify(m.metadata.version("just-akash"))


def test_missing_transaction_fee_data_purpose_is_refused(monkeypatch):
    monkeypatch.setattr(m.core, "FinancialEffectPurpose", type("MissingFeePurpose", (), {}))
    with pytest.raises(RuntimeError, match="transaction-fee DATA purpose missing"):
        m.verify(m.metadata.version("just-akash"))


def test_noncanonical_decoder_cannot_pass_release_check(monkeypatch):
    actual_decode = m.core.decode_financial_data

    def weakened_decode(raw, expected):
        if raw.endswith(b" "):
            return actual_decode(raw.rstrip(), expected)
        return actual_decode(raw, expected)

    monkeypatch.setattr(m.core, "decode_financial_data", weakened_decode)
    with pytest.raises(RuntimeError, match="accepted noncanonical data"):
        m.verify(m.metadata.version("just-akash"))


def test_workflow_checks_the_real_installed_wheel_from_outside_checkout():
    workflow = (Path(__file__).parents[1] / ".github/workflows/release.yml").read_text()
    assert (
        '"-I", str(pathlib.Path(".github/scripts/verify_release_wheel_contract.py").resolve())'
        in (workflow)
    )
    assert 'cwd="/", check=True' in workflow
