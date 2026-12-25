"""The canonical SDL form the opt-out will submit (just-akash-at3, GA D-20261222-233,
option b): one parse decides both the GPU count and what the Console deploys. In place
for the opt-out, not yet reachable through deploy(): GA D-20261225-521 keeps the
third-party flag refusing, so these tests exercise _canonical_sdl_text and the
placement-key scanners directly. Documents PyYAML and the Console's js-yaml read
differently (duplicate keys, merge keys, anchors/aliases, tags, a second document,
non-ASCII, tabs, a BOM) reach the canonical form only as that counted ASCII-escaped
JSON (which is valid YAML).
"""

from __future__ import annotations

import json

import pytest
import yaml

from just_akash import deploy as deploy_mod
from just_akash.provenance import placement_keys, stamp_charter, stamp_run
from just_akash.request_profile import derive_resource_profiles

FULL = """\
version: "2.0"
profiles:
  compute:
    worker:
      resources:
        cpu:
          units: 1
        memory:
          size: 512Mi
        gpu:
          units: 2
          attributes:
            vendor:
              nvidia:
  placement:
    just-akash-gpu:
deployment:
  web:
    just-akash-gpu:
      count: 1
      profile: worker
services:
  web:
    image: python:3.13-slim
"""


def _canon(text: str) -> str:
    return deploy_mod._canonical_sdl_text(text)


def test_one_parse_decides_the_count_and_the_submission():
    canonical = _canon(FULL)
    doc = json.loads(canonical)
    assert doc == yaml.safe_load(FULL)  # the very document that was counted
    profiles = derive_resource_profiles(canonical)
    assert profiles.unavailable_reason is None
    assert profiles.profiles[1].gpu_count == 2
    assert all(ord(c) < 128 for c in canonical)  # ASCII-escaped JSON, which is valid YAML
    assert yaml.safe_load(canonical) == doc


@pytest.mark.parametrize(
    ("raw", "want", "gone"),
    [
        ("a: 1\na: 2", {"a": 2}, None),  # duplicate keys: the counted last one, once
        ("m:\n  <<: {x: 1}\n  y: 2", {"m": {"x": 1, "y": 2}}, "<<"),  # merge key resolved
        ("m:\n  p: &s {x: 1}\n  q: *s", {"m": {"p": {"x": 1}, "q": {"x": 1}}}, "&"),  # aliases
        ("v: !!str 2", {"v": "2"}, "!!"),  # a tag: the resolved value, not the tag
        ("v: caf\u00e9", {"v": "caf\u00e9"}, None),  # non-ASCII, carried as escapes
        ('v: "a\tb"', {"v": "a\tb"}, "\t"),  # a tab, escaped
        ("\ufeffv: 1", {"v": 1}, "\ufeff"),  # a BOM: never reaches the submitted text
    ],
    ids=["duplicate", "merge", "anchors", "tag", "unicode", "tab", "bom"],
)
def test_disagreeing_documents_reach_the_console_only_as_the_counted_json(raw, want, gone):
    canonical = _canon(raw)
    assert json.loads(canonical) == want  # what was counted
    assert canonical == json.dumps(want, indent=2, ensure_ascii=True) + "\n"
    if gone is not None:
        assert gone not in canonical


@pytest.mark.parametrize(
    "raw",
    [
        "a: 1\n---\nb: 2",  # a second document
        "- a\n- b",  # not a mapping
        "v: 2020-01-01",  # a timestamp: no JSON carries it
        "v: .nan",  # NaN: no JSON carries it
        "v: !!binary aGVsbG8=",  # binary: no JSON carries it
        "v: 1.0e+20",  # a float the re-serialisation would be re-read as a string
    ],
    ids=["multi", "list", "timestamp", "nan", "binary", "float"],
)
def test_a_document_the_reserialisation_would_change_is_refused(raw):
    with pytest.raises(RuntimeError):
        _canon(raw)


def test_the_scanners_find_their_keys_on_the_canonical_form():
    canonical = _canon(FULL)
    assert placement_keys(canonical) == ["just-akash-gpu"]
    stamped, new_keys = stamp_run(canonical, "a1b2c3d4e5f6")
    assert new_keys == ["just-akash-gpu.a1b2c3d4e5f6"]
    doc = json.loads(stamped)
    assert "just-akash-gpu.a1b2c3d4e5f6" in doc["profiles"]["placement"]
    assert "just-akash-gpu.a1b2c3d4e5f6" in doc["deployment"]["web"]
    chartered, keys = stamp_charter(
        _canon(FULL.replace("just-akash-gpu", "fleet-gpu")), "ch-" + "0" * 10
    )
    assert keys == ["fleet-gpu.ch-" + "0" * 10]
    doc = json.loads(chartered)
    assert keys[0] in doc["profiles"]["placement"] and keys[0] in doc["deployment"]["web"]
    assert placement_keys(FULL) == ["just-akash-gpu"]  # the block-style walk is unchanged
