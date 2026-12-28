"""Resolver policy: structural validation for the Step 1 skeleton."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from strength_coach.prescribe.resolver_policy import (
    ResolverPolicy,
    ResolverPolicyError,
    _load_yaml,
    load_collections,
    validate_text,
)
from strength_coach.utils import paths


def _base_text() -> str:
    return paths.template_resolver_yaml().read_text(encoding="utf-8")


def _body(**changes) -> str:
    raw = yaml.safe_load(_base_text())
    raw.update(changes)
    return yaml.safe_dump(raw, sort_keys=False)


def test_default_policy_loads_and_hashes() -> None:
    policy = ResolverPolicy.load()
    assert policy.schema_version == "2.0.0"
    assert policy.digest == hashlib.sha256(
        paths.template_resolver_yaml().read_bytes()
    ).hexdigest()
    assert len(policy.collections_digest) == 64
    assert set(policy.required_patterns) == {"squat", "hinge", "bench_squat", "bench_hinge"}
    # Candidate membership lives only in collections (issue #113 stage 1):
    # the duplicate slot-keyed mappings are gone from the policy.
    for gone in ("allowed_patterns", "allowed_families", "slot_pools",
                 "candidate_catalogue"):
        assert not hasattr(policy, gone)
    collections = load_collections()
    assert {"trap_bar_deadlift", "sumo_deadlift", "conventional_deadlift"} <= set(
        collections.by_name["hinge_main"].members
    )
    assert set(collections.by_name["hinge_support"].members) == {
        "sumo_deadlift", "trap_bar_deadlift",
    }
    assert policy.redundancy.max_per_pattern == 2
    assert "ssb_squat" in policy.top_set.eligible_lifts
    assert "conventional_deadlift" in policy.top_set.eligible_lifts


def test_digest_changes_with_content() -> None:
    first = ResolverPolicy.from_text(_base_text())
    second = ResolverPolicy.from_text(_base_text() + "\n# changed\n")
    assert first.digest != second.digest


def test_validate_text_uses_the_same_parser() -> None:
    policy = validate_text(_base_text())
    assert policy.required_patterns["squat"]
    assert len(policy.digest) == 64


def test_duplicate_yaml_key_is_rejected_at_top_level() -> None:
    with pytest.raises(ResolverPolicyError, match="duplicate key 'redundancy'"):
        ResolverPolicy.from_text(
            _base_text() + "\nredundancy:\n  max_per_pattern: 3\n"
        )


def test_duplicate_yaml_key_is_rejected_nested() -> None:
    body = _base_text().replace(
        "  max_per_pattern: 2\n  max_per_primary_muscle: 2",
        "  max_per_pattern: 2\n  max_per_pattern: 3\n  max_per_primary_muscle: 2",
    )
    with pytest.raises(ResolverPolicyError, match="duplicate key 'redundancy.max_per_pattern'"):
        ResolverPolicy.from_text(body)


def test_malformed_yaml_has_a_useful_error() -> None:
    with pytest.raises(ResolverPolicyError, match="invalid YAML"):
        ResolverPolicy.from_text("schema_version: [unclosed")


def test_yaml_merge_keys_are_rejected() -> None:
    with pytest.raises(ResolverPolicyError, match="merge key"):
        _load_yaml("a: {<<: {b: 1}}", "test")


def test_yaml_merge_keys_are_rejected_in_collections_document() -> None:
    with pytest.raises(ResolverPolicyError, match="merge key"):
        _load_yaml("<<: {collections: {}}\n", "catalogue")


def test_shared_yaml_aliases_are_allowed() -> None:
    raw = _load_yaml("a: &a [1]\nb: *a\n", "test")
    assert raw["a"] == [1]
    assert raw["b"] == [1]


def test_recursive_mapping_alias_is_rejected() -> None:
    with pytest.raises(ResolverPolicyError, match="recursive YAML alias"):
        _load_yaml("a: &a {b: *a}", "test")


def test_recursive_sequence_alias_is_rejected() -> None:
    with pytest.raises(ResolverPolicyError, match="recursive YAML alias"):
        _load_yaml("a: &a [*a]", "test")


def test_non_string_mapping_keys_are_rejected() -> None:
    with pytest.raises(ResolverPolicyError, match="must be a string"):
        _load_yaml("1: one", "test")
    with pytest.raises(ResolverPolicyError, match="must be a string"):
        _load_yaml("true: yes", "test")
    with pytest.raises(ResolverPolicyError, match="scalar string"):
        _load_yaml("[a]: one", "test")


def test_unsupported_schema_is_rejected() -> None:
    body = _base_text().replace('schema_version: "2.0.0"', 'schema_version: "9.0.0"')
    with pytest.raises(ResolverPolicyError, match="unsupported schema"):
        ResolverPolicy.from_text(body)


def test_unknown_top_level_key_is_rejected() -> None:
    with pytest.raises(ResolverPolicyError, match="unknown keys"):
        ResolverPolicy.from_text(_body(unexpected=True))


def test_required_patterns_must_cover_the_four_sessions() -> None:
    raw = yaml.safe_load(_base_text())
    raw["required_patterns"].pop("hinge")
    with pytest.raises(ResolverPolicyError, match="exactly"):
        ResolverPolicy.from_text(yaml.safe_dump(raw, sort_keys=False))


def test_unknown_pattern_is_rejected() -> None:
    raw = yaml.safe_load(_base_text())
    raw["required_patterns"]["squat"].append("not_a_pattern")
    with pytest.raises(ResolverPolicyError, match="unknown taxonomy pattern"):
        ResolverPolicy.from_text(yaml.safe_dump(raw, sort_keys=False))


def test_duplicate_pattern_is_rejected() -> None:
    raw = yaml.safe_load(_base_text())
    raw["required_patterns"]["squat"].append("squat")
    with pytest.raises(ResolverPolicyError, match="duplicate pattern"):
        ResolverPolicy.from_text(yaml.safe_dump(raw, sort_keys=False))


@pytest.mark.parametrize(
    "key,value",
    [
        ("allowed_patterns", {"squat_main": ["squat"]}),
        ("allowed_families", {"squat_main": ["squat"]}),
        ("slot_pools", {"squat": {"squat_main": ["ssb_squat"]}}),
        ("candidate_catalogue", {"mode": "reference", "path": "config/variants.v1.yaml"}),
    ],
)
def test_deleted_duplicate_mappings_are_rejected(key, value) -> None:
    """Stage 1 removed these; re-adding one must fail, not silently revive it."""
    with pytest.raises(ResolverPolicyError, match="unknown keys"):
        ResolverPolicy.from_text(_body(**{key: value}))


def test_required_pattern_must_be_reachable_through_collections() -> None:
    raw = yaml.safe_load(_base_text())
    # squat is a known pattern but no bench_hinge collection member has it.
    raw["required_patterns"]["bench_hinge"] = ["squat"]
    with pytest.raises(ResolverPolicyError, match="not reachable"):
        ResolverPolicy.from_text(yaml.safe_dump(raw, sort_keys=False))


def test_top_set_eligibility_comes_from_primary_compound() -> None:
    from strength_coach.utils import exercises

    policy = ResolverPolicy.load()
    expected = {
        exercise_id
        for exercise_id, entity in exercises.taxonomy().entities.items()
        if entity.get("primary_compound")
    }
    assert set(policy.top_set.eligible_lifts) == expected
    assert "conventional_deadlift" in policy.top_set.eligible_lifts


def test_top_set_rejects_a_second_eligible_list() -> None:
    raw = yaml.safe_load(_base_text())
    raw.setdefault("top_set", {})["eligible_lifts"] = ["ssb_squat"]
    with pytest.raises(ResolverPolicyError, match="unknown key"):
        ResolverPolicy.from_text(yaml.safe_dump(raw, sort_keys=False))


def test_collections_document_must_have_the_expected_structure() -> None:
    with pytest.raises(ResolverPolicyError, match="collections"):
        load_collections({"schema_version": "2.0.0", "collections": []})


def test_collections_reject_listed_exercises() -> None:
    document = {"schema_version": "2.0.0", "collections": {
        "main": {"role": "primary", "patterns": ["squat"],
                 "members": ["ssb_squat"]},
    }}
    with pytest.raises(ResolverPolicyError, match="only role and patterns"):
        load_collections(document)


def test_collections_reject_empty_derivation() -> None:
    document = {"schema_version": "2.0.0", "collections": {
        "main": {"role": "primary", "patterns": ["core_isometric"]},
    }}
    with pytest.raises(ResolverPolicyError, match="match no exercise"):
        load_collections(document)


def test_policy_load_missing_file_is_a_configuration_error(tmp_path) -> None:
    with pytest.raises(ResolverPolicyError, match="cannot read") as info:
        ResolverPolicy.load(tmp_path / "missing.yaml")
    assert isinstance(info.value.__cause__, FileNotFoundError)


def test_policy_load_invalid_utf8_is_a_configuration_error(tmp_path) -> None:
    path = tmp_path / "policy.yaml"
    path.write_bytes(b"\xff")
    with pytest.raises(ResolverPolicyError, match="cannot read") as info:
        ResolverPolicy.load(path)
    assert isinstance(info.value.__cause__, UnicodeDecodeError)


def test_policy_load_permission_error_is_a_configuration_error(tmp_path, monkeypatch) -> None:
    def denied(self, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", denied)
    with pytest.raises(ResolverPolicyError, match="cannot read") as info:
        ResolverPolicy.load(tmp_path / "policy.yaml")
    assert isinstance(info.value.__cause__, PermissionError)


def test_redundancy_must_be_positive() -> None:
    with pytest.raises(ResolverPolicyError, match="positive integer"):
        ResolverPolicy.from_text(_body(redundancy={"max_per_pattern": 0,
                                                   "max_per_primary_muscle": 2}))


def test_injected_parse_cache_is_content_keyed() -> None:
    """Fully-injected parses cache by content digest (issue #80): the
    same documents return the same policy, any changed document
    re-parses, and a validation error is never served from cache."""
    import copy

    from strength_coach.utils import exercises

    entities = exercises.taxonomy().entities
    templates_body = paths.session_types_yaml().read_text(encoding="utf-8")
    catalogue = yaml.safe_load(
        (paths.config_dir() / "catalogue.v1.yaml").read_text(encoding="utf-8")
    )
    patterns = yaml.safe_load(
        (paths.config_dir() / "patterns.v1.yaml").read_text(encoding="utf-8")
    )

    def parse(body: str, ents=entities, cat=catalogue):
        return ResolverPolicy.from_text(
            body,
            entities=ents,
            templates_body=templates_body,
            collections_document=cat,
            patterns_document=patterns,
        )

    first = parse(_base_text())
    # Equal content in fresh objects hits the cache.
    assert parse(_base_text(), copy.deepcopy(entities), copy.deepcopy(catalogue)) is first

    # A changed policy body re-parses and reflects the change.
    changed = parse(
        _body(redundancy={"max_per_pattern": 3, "max_per_primary_muscle": 2})
    )
    assert changed is not first
    assert changed.redundancy.max_per_pattern == 3

    # A changed taxonomy is not masked by the cached parse: removing
    # an eligible lift fails validation instead of returning `first`.
    broken = copy.deepcopy(entities)
    del broken["ssb_squat"]
    with pytest.raises(ResolverPolicyError):
        parse(_base_text(), broken)
    # The error was not cached and the good parse still works.
    assert parse(_base_text()) is first
