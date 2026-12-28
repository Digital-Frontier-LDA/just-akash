"""The canonical SDL form the opt-out will submit (just-akash-at3, GA D-20261222-233,
option b): one parse decides both the GPU count and what the Console deploys. In place
for the opt-out, not reachable through deploy(): GA D-20261225-521 keeps the
third-party flag refusing and the canonical form must not be reachable through deploy(),
so these tests exercise _canonical_sdl_text and the placement-key scanners directly, and
pin the deploy path's JSON-SDL behaviour to main's: the line-walk scanners see no key in
a JSON document, so it goes out unstamped, and a chartered one is refused before create.
Documents PyYAML and the Console's js-yaml read differently (duplicate keys, merge keys,
anchors/aliases, tags, a second document, non-ASCII, tabs, a BOM) reach the canonical
form only as that counted ASCII-escaped JSON (which is valid YAML).

Boundary refusals (CodeRabbit on #583; GA ruling D-757): EVERY malformed input — deep
nesting, a deep alias chain, alias expansion (the anchor bomb), bad explicit scalars,
unclosed brackets, bad indentation, an undefined alias, a tab, a NUL byte, text that is
not UTF-8 encodable, or text over the byte/depth limits — is refused as the ONE fixed
typed refusal (SDL_ERROR + RuntimeError, the existing parse message), never a raw
RecursionError/ValueError/TypeError, never a multi-megabyte serialisation. The size and
depth limits are checked on the RAW TEXT, before yaml.safe_load is called.
"""

from __future__ import annotations

import json
import time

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


# A valid SDL written as a JSON file (JSON is YAML). On main the line-walk scanners see
# no key in it, so it goes out exactly as written, and the charter gate only ever learns
# of its keys from the YAML reader.
JSON_SDL_DOC = {
    "version": "2.0",
    "profiles": {
        "compute": {
            "worker": {
                "resources": {
                    "cpu": {"units": 1},
                    "memory": {"size": "512Mi"},
                    "gpu": {"units": 2, "attributes": {"vendor": {"nvidia": None}}},
                }
            }
        },
        "placement": {"just-akash-gpu": None},
    },
    "deployment": {"web": {"just-akash-gpu": {"count": 1, "profile": "worker"}}},
    "services": {"web": {"image": "python:3.13-slim"}},
}
JSON_SDL = json.dumps(JSON_SDL_DOC, indent=2) + "\n"
FLEET_JSON_SDL = json.dumps(JSON_SDL_DOC, indent=2).replace("just-akash-gpu", "fleet-gpu") + "\n"


def test_a_json_sdl_with_our_keys_is_submitted_unstamped_as_on_main(tmp_path):
    # GA D-20261225-521: the canonical form is not reachable through deploy(). On main
    # the line walk sees no key in a JSON document, so the file's own text is submitted,
    # unstamped and unreserialised — not a canonical re-serialisation of it.
    path = tmp_path / "run.json"
    path.write_text(JSON_SDL, encoding="utf-8")
    rendered = deploy_mod._prepare_sdl_content(str(path), run_id="a1b2c3d4e5f6")
    assert rendered == JSON_SDL
    assert ".a1b2c3d4e5f6" not in rendered


def test_a_json_sdl_with_a_fleet_key_is_unstampable_for_the_charter_gate(tmp_path):
    # On main the key is visible to the YAML reader but not to the line walk, so the
    # charter gate hands it back as unscanned and deploy() refuses the chartered deploy
    # before create ("an SDL layout the charter stamp cannot rewrite").
    path = tmp_path / "fleet.json"
    path.write_text(FLEET_JSON_SDL, encoding="utf-8")
    keys, unscanned = deploy_mod._sdl_placement_keys(str(path), False)
    # Exactly main's answer (checked on the test machine at main c5f23b8b): the key is
    # reported, and reported as unscanned, so the charter gate refuses before create.
    assert keys == ["fleet-gpu"]
    assert unscanned == ["fleet-gpu"]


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


@pytest.mark.parametrize(
    "raw",
    [
        "__proto__: {x: 1}",  # top level
        'm:\n  n:\n    "__proto__": {gpu: {units: 1}}',  # nested: the GPU-count case
        'm:\n  - {a: 1}\n  - {"__proto__": 1}',  # inside a list
    ],
    ids=["top-level", "nested", "in-list"],
)
def test_a_proto_key_at_any_depth_is_refused(raw):
    # D-20261222-233 names the __proto__ key among what the strict subset forbids: a YAML
    # reader that assigns keys plainly (the Console's js-yaml) would set the containing
    # object's prototype instead of a value, and the GPUs would not be counted as
    # submitted. PyYAML reads it as an ordinary key, so the read-back cannot see it:
    # the refusal has to walk the document itself.
    with pytest.raises(RuntimeError, match="__proto__"):
        _canon(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "a: &a [*a]",  # a self-referencing list
        "m: &m {n: *m}",  # a self-referencing mapping
        "m:\n  a: &a [*a, 1]",  # a cycle inside a list value
    ],
    ids=["self-list", "self-dict", "cycle-in-list"],
)
def test_a_cyclic_document_is_the_typed_refusal(raw):
    # PyYAML builds a container that contains itself from `a: &a [*a]`: the walk
    # meets the same container twice on its CURRENT path and must refuse it as a
    # cycle. (match= also keeps this honest: a RecursionError, which IS a
    # RuntimeError, does not carry the word "cyclic" in its message.)
    with pytest.raises(RuntimeError, match="cyclic"):
        _canon(raw)


def test_a_repeated_alias_is_not_a_cycle():
    # `p: &s {x: 1}` with `q: *s` meets the anchored dict twice, but in SIBLING
    # branches: it is not on the walk's current path the second time, so an ordinary
    # repeated alias stays allowed (the "anchors" case above pins the same document
    # end to end, including its re-serialisation).
    canonical = _canon("m:\n  p: &s {x: 1}\n  q: *s")
    assert json.loads(canonical) == {"m": {"p": {"x": 1}, "q": {"x": 1}}}


def test_a_read_back_parse_failure_is_the_typed_refusal(monkeypatch):
    # The read-back yaml.safe_load can itself raise (a text the first parse accepted but
    # the re-serialisation does not): that must fail closed as the typed SDL_ERROR
    # refusal, not as a raw YAMLError.
    real = yaml.safe_load
    seen: list[str] = []

    def flaky(text: str):
        seen.append(text)
        if len(seen) > 1:  # the read-back
            raise yaml.YAMLError("synthetic read-back failure")
        return real(text)

    monkeypatch.setattr(yaml, "safe_load", flaky)
    with pytest.raises(RuntimeError, match="read back"):
        _canon(FULL)


# An SDL whose GPU count cannot be read: gpu units that are not a whole number. The
# reason derive_resource_profiles records for it quotes the SDL's own value.
UNCOUNTABLE = """\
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
          units: canaryXYZ987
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


def test_an_uncountable_sdl_is_returned_and_logged_without_an_sdl_value(monkeypatch):
    # An SDL whose GPU count cannot be read (unavailable_reason set) is only logged here;
    # whoever wires the opt-out must refuse on it. The reason can quote SDL values, so
    # the log must not carry it.
    lines: list[str] = []
    monkeypatch.setattr(deploy_mod, "_log", lambda level, msg: lines.append(msg))
    canonical = _canon(UNCOUNTABLE)
    assert "canaryXYZ987" in canonical  # the counted document is still what is submitted
    assert any("unavailable" in line for line in lines)
    assert all("canaryXYZ987" not in line for line in lines)
    # The docstring says who must refuse.
    docstring = deploy_mod._canonical_sdl_text.__doc__
    assert docstring is not None
    assert "unavailable_reason" in docstring
    assert "refuse" in docstring


def test_the_line_walk_is_blind_to_the_canonical_form():
    # GA D-20261225-521: the canonical form is not reachable through deploy(), so the
    # placement-key scanners do not special-case it either: a JSON document — canonical
    # or otherwise — is read by the line walk like any other text, and the walk sees no
    # key in it, exactly as on main.
    canonical = _canon(FULL)
    assert placement_keys(canonical) == []
    stamped, new_keys = stamp_run(canonical, "a1b2c3d4e5f6")
    assert stamped == canonical and new_keys == []
    chartered, keys = stamp_charter(canonical, "ch-" + "0" * 10)
    assert chartered == canonical and keys == []
    assert placement_keys(FULL) == ["just-akash-gpu"]  # the block-style walk is unchanged


# ── Boundary refusals (CodeRabbit #583; GA D-757) ────────────────────────────


def _deep_block_yaml(levels: int) -> str:
    """`levels`-deep block mapping (`a:` nested, leaf `v: 1`): acyclic, legal YAML.
    The raw-text depth walk measures it as `2 * levels` spaces of max indent."""
    lines = ["  " * i + "a:" for i in range(levels)]
    lines.append("  " * levels + "v: 1")
    return "\n".join(lines)


def _alias_chain_yaml(levels: int) -> str:
    """Shallow YAML, deep LOGICAL chain: `a{i}: &a{i} [*a{i-1}]` — each level wraps the
    previous level's anchored list by alias. The text is flat; the document is
    `levels`-deep, so any recursive consumer of it (json.dumps, the read-back parse)
    overflows the interpreter's recursion."""
    lines = ["a0: &a0 [0]"]
    lines += [f"a{i}: &a{i} [*a{i - 1}]" for i in range(1, levels + 1)]
    return "\n".join(lines)


def _alias_bomb_yaml(levels: int) -> str:
    """The CodeRabbit bomb: `a0: &a0 [0]`, then each level an anchored list holding the
    previous alias TWICE — the logical tree is 2^n, the text stays ~340 bytes. Its
    canonical JSON is megabytes; it must be refused before serialisation materialises
    any of it."""
    lines = ["a0: &a0 [0]"]
    lines += [f"a{i}: &a{i} [*a{i - 1}, *a{i - 1}]" for i in range(1, levels + 1)]
    return "\n".join(lines)


# GA D-757(a): ONE table, EVERY row the same single kind of refusal — the existing
# fixed-message SDL_ERROR + RuntimeError, nothing else. match= keeps it honest:
# a leaked RecursionError (which IS a RuntimeError) does not carry that message.
BAD_INPUTS = {
    # 51 levels = 102 spaces of max indent: just over the 100 depth limit, far under
    # the byte limit — this row proves the depth limit, measured on raw text.
    "deep-nesting-over-depth-limit": _deep_block_yaml(51),
    # 12000 levels: deeper than the walk's node budget, so the refusal cannot depend
    # on the test machine's recursion limit.
    "deep-alias-chain": _alias_chain_yaml(12000),
    # ~24.5K logical nodes at 12 levels; 21MB of JSON at 16 (CodeRabbit's numbers).
    "alias-bomb-12": _alias_bomb_yaml(12),
    "alias-bomb-16": _alias_bomb_yaml(16),
    # PyYAML's tag constructors raise ValueError (not YAMLError) for bad explicit
    # scalars: the parse boundary must refuse them as a parse refusal.
    "bad-!!int-scalar": "v: !!int nope",
    "bad-!!float-scalar": "v: !!float nope",
    "bad-!!timestamp-scalar": "v: !!timestamp nope",
    "unclosed-bracket": "a: {b: 1",
    "bad-indentation": "a:\n  b: 1\n   c: 2",
    # An undefined alias is the error case (ComposerError). A DUPLICATE anchor name is
    # legal YAML — last wins — so it is not an error row.
    "undefined-alias": "v: *missing",
    "tab-indent": "a:\n\tb: 1",
    # A lone surrogate is the only in-process shape of non-UTF-8 bytes: the text
    # cannot be UTF-8 encoded, so it cannot round-trip through the Console.
    "non-utf8-bytes": "v: \ud800",
    "nul-byte": "v: a\x00b",
    # GA D-757(b): the byte limit, checked on raw text before any parse. Just OVER:
    "over-byte-limit": "v: " + "x" * (1_000_000 + 1),
}


@pytest.mark.parametrize("spec", sorted(BAD_INPUTS))
def test_malformed_input_is_the_one_fixed_refusal(spec):
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="could not be parsed"):
        _canon(BAD_INPUTS[spec])
    # refused QUICKLY: no pathological work — no 21MB materialised, no hang.
    assert time.monotonic() - t0 < 10.0


def test_a_real_sdl_just_under_both_limits_is_accepted():
    # GA D-757(b): the limits must not bite a real SDL. Just under the DEPTH limit
    # (48 levels of block mapping at 2-space steps, 96 spaces at the leaf, under the 100 limit)
    # and just under the BYTE limit (a ~900KB leaf brings the text to ~0.91MB, under
    # the 1_000_000 limit): accepted end to end, and the leaf comes back intact.
    leaf = "x" * 900_000
    lines = ["  " * i + "a:" for i in range(48)]
    lines.append("  " * 48 + "v: " + leaf)
    sdl = "\n".join(lines)
    assert len(sdl.encode("utf-8")) < 1_000_000  # just under the byte limit
    canonical = _canon(sdl)
    node = {"v": leaf}
    for _ in range(48):
        node = {"a": node}
    assert json.loads(canonical) == node  # the counted document, leaf intact
