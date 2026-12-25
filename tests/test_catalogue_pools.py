"""Structured family pools and allowed_families (issue #72 PR2)."""

from __future__ import annotations

import pytest

from strength_coach.prescribe import resolver_policy
from strength_coach.utils import catalogue_pools, exercises, pattern_registry


def test_list_only_pool_rejected() -> None:
    with pytest.raises(catalogue_pools.CataloguePoolError, match="list-only"):
        catalogue_pools.parse_pool("x", ["ab_wheel"])


def test_family_expansion_order_and_dedupe() -> None:
    entities = exercises.taxonomy().entities
    registry = pattern_registry.PatternRegistry.load(entities=entities)
    pool = catalogue_pools.parse_pool(
        "core_family", {"exercises": ["ab_wheel"], "families": ["core"]}
    )
    expanded = catalogue_pools.expand_pool(pool, entities=entities, registry=registry)
    assert expanded[0] == "ab_wheel"
    assert expanded.count("ab_wheel") == 1
    assert "plank" in expanded and "carry" in expanded
    derived = expanded[1:]
    keys = [(entities[item]["pattern"], item) for item in derived]
    assert keys == sorted(keys)


def test_unknown_family_and_exercise_rejected() -> None:
    entities = exercises.taxonomy().entities
    registry = pattern_registry.PatternRegistry.load(entities=entities)
    with pytest.raises(catalogue_pools.CataloguePoolError, match="unknown family"):
        catalogue_pools.expand_pool(
            catalogue_pools.parse_pool("x", {"families": ["nope"]}),
            entities=entities, registry=registry,
        )
    with pytest.raises(catalogue_pools.CataloguePoolError, match="unknown exercise"):
        catalogue_pools.expand_pool(
            catalogue_pools.parse_pool("x", {"exercises": ["nope"]}),
            entities=entities, registry=registry,
        )


def test_shipped_catalogue_pools_structured() -> None:
    import yaml

    from strength_coach.utils import paths

    doc = yaml.safe_load(paths.config_dir("catalogue.v1.yaml").read_text())
    pools = catalogue_pools.parse_pools(doc)
    assert pools["squat_main"].exercises[0] == "ssb_squat"
    assert all(pool.exercises for pool in pools.values())


def test_allowed_families_unioned_with_allowed_patterns() -> None:
    body = __import__("pathlib").Path("config/template-resolver.v1.yaml").read_text(encoding="utf-8")
    body = body.replace(
        "allowed_patterns:\n",
        "allowed_families:\n  accessory_row: [pull]\nallowed_patterns:\n",
        1,
    )
    policy = resolver_policy.ResolverPolicy.from_text(body)
    assert policy.allowed_families["accessory_row"] == ("pull",)
    permitted = set(policy.allowed_patterns["accessory_row"])
    assert {"horizontal_pull", "vertical_pull", "rear_delt_pull",
            "lat_isolation"} <= permitted


def test_allowed_families_rejects_unknown_family_and_slot() -> None:
    body = __import__("pathlib").Path("config/template-resolver.v1.yaml").read_text(encoding="utf-8")
    bad = body.replace(
        "allowed_patterns:\n",
        "allowed_families:\n  accessory_row: [nope]\nallowed_patterns:\n", 1,
    )
    with pytest.raises(resolver_policy.ResolverPolicyError, match="unknown family"):
        resolver_policy.ResolverPolicy.from_text(bad)
    bad = body.replace(
        "allowed_patterns:\n",
        "allowed_families:\n  nope_slot: [pull]\nallowed_patterns:\n", 1,
    )
    with pytest.raises(resolver_policy.ResolverPolicyError, match="unknown slot"):
        resolver_policy.ResolverPolicy.from_text(bad)
