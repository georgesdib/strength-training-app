"""Pattern registry, enablement filtering and Patterns panel backend (issue #72 PR1)."""

from __future__ import annotations

import copy

import pytest
import yaml

from strength_coach.prescribe import generator, pattern_admin
from strength_coach.utils import config_io, exercises, pattern_registry


def _document() -> dict:
    return copy.deepcopy(config_io.load_yaml("patterns")[0])


def test_shipped_registry_covers_all_34_patterns_enabled() -> None:
    registry = pattern_registry.PatternRegistry.load()
    assert len(registry.entries) == 34
    assert registry.disabled_patterns() == ()
    assert registry.family_of("core_anti_extension") == "core"
    assert registry.family_of("core") == "core"
    assert set(registry.patterns_in_family("core")) == {
        "core", "core_anti_extension", "core_flexion", "core_isometric",
        "core_stability", "carry",
    }


def test_registry_rejects_missing_unknown_and_bad_entries() -> None:
    doc = _document()
    del doc["patterns"]["squat"]
    with pytest.raises(pattern_registry.PatternRegistryError, match="missing"):
        pattern_registry.PatternRegistry.from_document(doc)

    doc = _document()
    doc["patterns"]["nope"] = {"family": "x", "enabled": True}
    with pytest.raises(pattern_registry.PatternRegistryError, match="unknown"):
        pattern_registry.PatternRegistry.from_document(doc)

    doc = _document()
    doc["patterns"]["squat"] = {"family": "  ", "enabled": True}
    with pytest.raises(pattern_registry.PatternRegistryError, match="family"):
        pattern_registry.PatternRegistry.from_document(doc)

    doc = _document()
    doc["patterns"]["squat"] = {"family": "squat", "enabled": "yes"}
    with pytest.raises(pattern_registry.PatternRegistryError, match="boolean"):
        pattern_registry.PatternRegistry.from_document(doc)


def test_disabled_pattern_excludes_candidate() -> None:
    doc = _document()
    doc["patterns"]["core_anti_extension"]["enabled"] = False
    registry = pattern_registry.PatternRegistry.from_document(doc)
    taxonomy = exercises.taxonomy().entities
    assert not registry.exercise_enabled("ab_wheel", taxonomy)
    assert registry.exercise_enabled("hanging_leg_raise", taxonomy)


def test_disabled_required_pattern_ignored_with_warning() -> None:
    from strength_coach.prescribe import resolver_policy

    doc = _document()
    doc["patterns"]["core_anti_extension"]["enabled"] = False
    registry = pattern_registry.PatternRegistry.from_document(doc)
    policy = resolver_policy.ResolverPolicy.load()
    keys = generator._required_pattern_keys(policy, "squat", registry)
    assert "core_anti_extension" not in keys
    warnings = generator._disabled_required_warnings(policy, "squat", registry)
    assert any("core_anti_extension" in w and "disabled" in w for w in warnings)


def test_slot_disabled_only_detection() -> None:
    doc = _document()
    doc["patterns"]["core_anti_extension"]["enabled"] = False
    doc["patterns"]["core_stability"]["enabled"] = False
    registry = pattern_registry.PatternRegistry.from_document(doc)
    taxonomy = exercises.taxonomy().entities
    assert generator._slot_disabled_only(
        None, ("ab_wheel",), {"core_anti_extension", "core_stability"},
        registry, taxonomy,
    )
    assert not generator._slot_disabled_only(
        None, ("ab_wheel", "hanging_leg_raise"),
        {"core_anti_extension", "core_flexion"}, registry, taxonomy,
    )


def test_pattern_admin_save_validates_and_writes(tmp_path) -> None:
    target = tmp_path / "patterns.v1.yaml"
    target.write_text(yaml.safe_dump(_document()), encoding="utf-8")
    result = pattern_admin.save(
        {"core_anti_extension": {"family": "core", "enabled": False}},
        path=target, backups=tmp_path / "backups",
    )
    row = next(r for r in result["patterns"] if r["pattern"] == "core_anti_extension")
    assert row["enabled"] is False
    with pytest.raises(pattern_registry.PatternRegistryError):
        pattern_admin.save(
            {"squat": {"family": "", "enabled": True}}, path=target,
            backups=tmp_path / "backups",
        )
    # Invalid save leaves the file untouched.
    saved = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert saved["patterns"]["squat"]["family"] == "squat"


def test_history_identity_unchanged_by_registry() -> None:
    """Exercise IDs and fine pattern values are the history keys; registry adds none."""
    taxonomy = exercises.taxonomy().entities
    registry = pattern_registry.PatternRegistry.load()
    assert set(registry.entries) == {
        str(e["pattern"]) for e in taxonomy.values() if e.get("pattern")
    }
    assert taxonomy["ab_wheel"]["pattern"] == "core_anti_extension"
