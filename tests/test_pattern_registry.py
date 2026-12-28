"""Pattern registry, enablement filtering and Patterns panel backend (issue #72 PR1)."""

from __future__ import annotations

import copy
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from strength_coach.prescribe import (
    gather,
    generator,
    pattern_admin,
    resolver,
    resolver_policy,
)
from strength_coach.prescribe.store_view import StoreView
from strength_coach.store import db
from strength_coach.utils import config_io, exercises, pattern_registry


def _document() -> dict:
    return copy.deepcopy(config_io.load_yaml("patterns")[0])


def _bundle_with_disabled(pattern: str):
    """Gathered config with one pattern disabled, as a build snapshot."""
    bundle = gather.load_config_bundle()
    document = dict(bundle.patterns or {})
    body = dict(document.get("patterns") or {})
    body[pattern] = {**body[pattern], "enabled": False}
    document["patterns"] = body
    return replace(bundle, patterns=document)


def _pools_with_disabled_pattern(pattern: str):
    """Candidate pools and a valid assignment built from a disabled pattern snapshot."""
    store = db.Store(":memory:")
    try:
        view = StoreView.from_connection(
            store.connection, "2026-11-01", config=_bundle_with_disabled(pattern)
        )
        pools = generator.candidate_pools_from_store(
            view, for_date="2026-11-01", session_type="squat"
        )
        assignment = {
            slot.id: pools.pools[slot.id][0]
            for slot in pools.template.slots
            if pools.pools.get(slot.id)
        }
        return pools, assignment
    finally:
        store.close()


def test_shipped_registry_covers_all_34_patterns_enabled() -> None:
    registry = pattern_registry.PatternRegistry.load()
    assert len(registry.entries) == 34
    assert registry.disabled_patterns() == ()
    assert registry.power_patterns == ("power_jump", "power_throw")
    # Power policy is the YAML list + wording, nothing compiled in.
    assert registry.is_power_pattern("power_jump")
    assert registry.is_power_pattern("power_throw")
    assert not registry.is_power_pattern("squat")
    assert not registry.is_power_pattern(None)
    assert not registry.is_power_pattern("nope")
    assert registry.quality_stop_default == (
        "Maximal intent; full recovery; stop when jump height or quality drops"
    )


def test_registry_rejects_missing_unknown_and_bad_entries() -> None:
    doc = _document()
    del doc["patterns"]["squat"]
    with pytest.raises(pattern_registry.PatternRegistryError, match="missing"):
        pattern_registry.PatternRegistry.from_document(doc)

    doc = _document()
    doc["patterns"]["nope"] = {"enabled": True}
    with pytest.raises(pattern_registry.PatternRegistryError, match="unknown"):
        pattern_registry.PatternRegistry.from_document(doc)

    doc = _document()
    doc["patterns"]["squat"] = {"family": "squat", "enabled": True}
    with pytest.raises(pattern_registry.PatternRegistryError, match="unknown keys"):
        pattern_registry.PatternRegistry.from_document(doc)

    doc = _document()
    doc["patterns"]["squat"] = {"enabled": "yes"}
    with pytest.raises(pattern_registry.PatternRegistryError, match="boolean"):
        pattern_registry.PatternRegistry.from_document(doc)

    # No compiled fallback wording: missing/blank quality_stop_default
    # is a config error, never a silently substituted default.
    for bad in (None, "", "   ", 3):
        doc = _document()
        if bad is None:
            del doc["quality_stop_default"]
        else:
            doc["quality_stop_default"] = bad
        with pytest.raises(
            pattern_registry.PatternRegistryError, match="quality_stop_default"
        ):
            pattern_registry.PatternRegistry.from_document(doc)


def test_power_patterns_and_wording_are_yaml_mutable() -> None:
    doc = _document()
    doc["quality_stop_default"] = "Stop when the mutated wording says so"
    doc["power_patterns"] = ["power_throw", "squat"]
    registry = pattern_registry.PatternRegistry.from_document(doc)
    assert registry.quality_stop_default == "Stop when the mutated wording says so"
    assert not registry.is_power_pattern("power_jump")
    assert registry.is_power_pattern("power_throw")
    assert registry.is_power_pattern("squat")


def test_disabled_pattern_excludes_candidate() -> None:
    doc = _document()
    doc["patterns"]["core_anti_extension"]["enabled"] = False
    registry = pattern_registry.PatternRegistry.from_document(doc)
    taxonomy = exercises.taxonomy().entities
    assert not registry.exercise_enabled("ab_wheel", taxonomy)
    assert registry.exercise_enabled("hanging_leg_raise", taxonomy)


def test_disabled_required_pattern_ignored_with_warning() -> None:
    enabled_doc = _document()
    doc = _document()
    doc["patterns"]["core_anti_extension"]["enabled"] = False
    enabled = pattern_registry.PatternRegistry.from_document(enabled_doc)
    registry = pattern_registry.PatternRegistry.from_document(doc)
    policy = resolver_policy.ResolverPolicy.load()
    # The required key is the volume-target key (core), not the fine pattern name.
    assert "core" in generator._required_pattern_keys(policy, "squat", enabled)
    keys = generator._required_pattern_keys(policy, "squat", registry)
    assert "core" not in keys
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
        {"core_anti_extension": {"enabled": False}},
        path=target, backups=tmp_path / "backups",
    )
    row = next(r for r in result["patterns"] if r["pattern"] == "core_anti_extension")
    assert row["enabled"] is False
    with pytest.raises(pattern_registry.PatternRegistryError):
        pattern_admin.save(
            {"squat": {"enabled": "yes"}}, path=target,
            backups=tmp_path / "backups",
        )
    # Invalid save leaves the file untouched.
    saved = yaml.safe_load(target.read_text(encoding="utf-8"))
    assert saved["patterns"]["squat"]["enabled"] is True


def test_candidate_pools_validate_against_build_registry_snapshot() -> None:
    pools, assignment = _pools_with_disabled_pattern("core_anti_extension")
    assert pools.pattern_registry is not None
    assert not pools.pattern_registry.is_enabled("core_anti_extension")
    assert "core_anti_extension" not in {slot.id for slot in pools.template.slots}
    assert "core" not in pools.required_patterns

    policy = resolver_policy.ResolverPolicy.load()
    taxonomy = exercises.taxonomy().entities
    assert generator.required_pattern_violations(
        pools.template, assignment, policy, taxonomy, pools.pattern_registry
    ) == ()

    best = SimpleNamespace(
        assignment=assignment,
        assignment_preserved=True,
        session_replaced=False,
        infeasibility_reason=None,
        prescription=SimpleNamespace(session_type="squat"),
    )
    assert resolver._validated_best(
        result=SimpleNamespace(best=best), pools=pools, policy=policy,
        session_type="squat", entities=taxonomy,
    ) is best


def test_generate_skips_disabled_required_pattern(monkeypatch) -> None:
    """End-to-end: a disabled required pattern is skipped, and repair sees the registry."""
    bundle = _bundle_with_disabled("core_anti_extension")
    monkeypatch.setattr(gather, "load_config_bundle", lambda: bundle)
    seen: dict[str, object] = {}
    real = generator._repair_required

    def spy(*args, **kwargs):
        seen["registry"] = kwargs.get("registry")
        return real(*args, **kwargs)

    monkeypatch.setattr(generator, "_repair_required", spy)
    store = db.Store(":memory:")
    try:
        session = generator.generate(
            store.connection, for_date="2026-11-01", session_type="squat"
        )
    finally:
        store.close()

    registry = seen["registry"]
    assert isinstance(registry, pattern_registry.PatternRegistry)
    assert not registry.is_enabled("core_anti_extension")
    assert "core_anti_extension" not in {slot.slot_id for slot in session.slots}
    assert "ab_wheel" not in session.exercise_ids
    assert any(
        "core_anti_extension" in warning and "disabled" in warning
        for warning in session.warnings
    )


def test_history_identity_unchanged_by_registry() -> None:
    """Exercise IDs and fine pattern values are the history keys; registry adds none."""
    taxonomy = exercises.taxonomy().entities
    registry = pattern_registry.PatternRegistry.load()
    assert set(registry.entries) == {
        str(e["pattern"]) for e in taxonomy.values() if e.get("pattern")
    }
    assert taxonomy["ab_wheel"]["pattern"] == "core_anti_extension"


def test_volume_key_is_config_owned_and_fail_fast() -> None:
    # Issue #113 stage 2: the pattern -> volume target key mapping lives
    # in config/patterns.v1.yaml, explicit for every pattern.
    registry = pattern_registry.PatternRegistry.load()
    assert registry.volume_key("squat_unilateral") == "squat"
    assert registry.volume_key("hinge_ballistic") == "hinge"
    assert registry.volume_key("horizontal_push_bw") == "horizontal_push"
    assert registry.volume_key("squat") == "squat"
    assert len(registry.volume_keys()) == 34
    with pytest.raises(pattern_registry.PatternRegistryError, match="volume_key"):
        registry.volume_key("impossible_pattern")
    for bad in (None, "", "   "):
        doc = _document()
        if bad is None:
            del doc["patterns"]["squat"]["volume_key"]
        else:
            doc["patterns"]["squat"]["volume_key"] = bad
        with pytest.raises(pattern_registry.PatternRegistryError, match="volume_key"):
            pattern_registry.PatternRegistry.from_document(doc)
        with pytest.raises(pattern_registry.PatternRegistryError, match="volume_key"):
            pattern_registry.volume_keys_from_document(doc)


def test_pattern_admin_volume_key_round_trip_and_partial_save(tmp_path) -> None:
    target = tmp_path / "patterns.v1.yaml"
    target.write_text(yaml.safe_dump(_document()), encoding="utf-8")
    result = pattern_admin.save(
        {"squat_unilateral": {"volume_key": "squat_unilateral"}},
        path=target, backups=tmp_path / "backups",
    )
    row = next(r for r in result["patterns"] if r["pattern"] == "squat_unilateral")
    assert row["volume_key"] == "squat_unilateral"
    # A partial save preserves the other field instead of dropping it.
    assert row["enabled"] is True
    result = pattern_admin.save(
        {"squat_unilateral": {"enabled": False}},
        path=target, backups=tmp_path / "backups",
    )
    row = next(r for r in result["patterns"] if r["pattern"] == "squat_unilateral")
    assert row["enabled"] is False
    assert row["volume_key"] == "squat_unilateral"
    with pytest.raises(pattern_registry.PatternRegistryError):
        pattern_admin.save(
            {"squat": {"volume_key": "  "}}, path=target,
            backups=tmp_path / "backups",
        )
