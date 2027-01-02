"""The core builds the same feature policies as `features_from_documents` (issue #172, 2B)."""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Mapping
from typing import Any

import pytest

from strength_coach import settings_profile
from strength_coach.features import injury_signal
from strength_coach.prescribe import gather
from strength_coach.prescribe.inputs import ConfigBundle, unfreeze
from strength_coach.prescribe.volume_budget import BudgetConfig, _deep_merge
from tests import config_core_cases as core
from tests.test_rust_prescriber import requires_cli

pytestmark = requires_cli

#: The budget fields the core resolves. The others belong to the flag-off resolver (#156).
#: `set_accounting` is the ledger's, in the volume policy; the budget keeps no second one.
BUDGET_FIELDS = (
    "weekly_target", "weekly_target_effective", "tolerance", "band_min", "set_seconds",
    "warmup_estimate_minutes",
)


def _plain(value: Any) -> Any:
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _plain(getattr(value, field.name))
            for field in dataclasses.fields(value)
            if field.name != "source_path"
        }
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _text(value: Any) -> str:
    """JSON text in order, so a changed type or group order is a difference."""
    return json.dumps(value)


def expected_policies(overrides: Mapping[str, Any], config: ConfigBundle) -> dict[str, Any]:
    """`FeatureSettings`, the injury policy and the ported budget fields, in the core's shape."""
    values = settings_profile.resolved_registry(overrides)
    budget = BudgetConfig.from_document(
        config.volume, config.volume_indirect,
        profile_budget=settings_profile._without_budget_totals(overrides.get("budget") or {}),
        profile_top_up=settings_profile.top_up_values(values),
        patterns_document=config.patterns,
    )
    features = settings_profile.features_from_documents(values, overrides, config, budget=budget)
    injuries = features.injury_config(
        injury_signal.InjuryConfig.from_document(unfreeze(config.injuries)),
        include_structural_overrides=True,
    )
    plain = {
        name: _plain(getattr(features, name))
        for name in ("undulation", "deload", "volume", "thresholds", "vbt", "decay",
                     "continuity", "fatigue", "warmup", "guard", "minimum_session")
    }
    plain["undulation"]["maximal_hinge_allowed"] = features.maximal_hinge_allowed
    # Only read when there are no landmarks, which the document must have.
    assert plain["volume"].pop("targets") == {}
    assert features.budget.managed_keys == features.volume.managed_keys
    assert features.budget.ledger_keys == features.volume.ledger_keys
    assert features.budget.indirect_by_group == features.volume.indirect_by_group
    assert features.budget.pattern_volume_keys == features.volume.pattern_volume_keys
    return {
        **plain,
        "spinal": {
            "cap": features.spinal_cap,
            "costs": features.spinal_costs,
            "set_factors": features.spinal_set_factors,
            "intensity_factors": features.spinal_intensity_factors,
        },
        "injuries": {**_plain(injuries), "regions": list(_plain(injuries.regions).values())},
        "budget": {name: _plain(getattr(features.budget, name)) for name in BUDGET_FIELDS},
    }


def _differences(found: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    differences = []
    for name, fields in expected.items():
        assert set(found[name]) == set(fields), name
        differences += [
            f"{name}.{field}: {found[name][field]} != {value}"
            for field, value in fields.items()
            if _text(found[name][field]) != _text(value)
        ]
    assert set(found) == set(expected)
    return differences


#: Policy changes that one setting at a time does not reach.
POLICY_CASES: tuple[core.Case, ...] = (
    core.Case("DUP table alone", {"undulation.weeks": {"1": {"main": "maximal"}}}),
    core.Case("DUP table with switch", {
        "undulation.enabled": True,
        "undulation.weeks": {"1": {"main": "maximal"}, "2": {"accessory": "volume"}}}),
    core.Case("DUP shorter cycle", {"undulation.cycle_weeks": 2}),
    core.Case("spinal costs merged", {"spinal.override": {"costs": {"rdl": 1, "new": 2.5}}}),
    core.Case("spinal bands replaced", {
        "spinal.override": {"cap": 9, "set_factors": [{"max": 3, "factor": 1}]}}),
    core.Case("spinal bands empty", {"spinal.override": {"set_factors": []}}),
    core.Case("spinal band broken", {"spinal.override": {"set_factors": [{"max": 3}]}}),
    core.Case("guard merged", {"recovery_guard.override": {
        "lookback_days": 3, "windows_days": {"upper": 4}}}),
    core.Case("landmark pair", {"volume.landmarks.core.mev": 1, "volume.landmarks.core.mrv": 30}),
    core.Case("e1RM reps crossed", {"e1rm.max_reliable_reps": 15, "e1rm.max_usable_reps": 12}),
    core.Case("warm-up lists", {"warmup.percents": [0.4, 1], "warmup.reps": [6]}),
    core.Case("warm-up list empty", {"warmup.percents": [], "warmup.reps": []}),
    core.Case("warm-up list word", {"warmup.percents": ["half"]}),
    core.Case("unreliable lift", {"vbt.unreliable_exercises": ["rdl"]}),
    core.Case("budget target", {"budget": {"weekly_target": {"squat": 9}, "tolerance": 0.2}}),
    core.Case("budget effective", {"budget": {"weekly_target_effective": {"core": 4}}}),
    core.Case("budget limits", {"budget": {
        "band_min": 2, "set_seconds": 45, "warmup_estimate_minutes": 0}}),
    core.Case("budget new group", {"budget": {"weekly_target": {"neck": 3}}}),
    core.Case("budget effective new group", {"budget": {"weekly_target_effective": {"neck": 3}}}),
    core.Case("budget negative", {"budget": {"weekly_target": {"squat": -1}}}),
    core.Case("budget effective negative", {"budget": {"weekly_target_effective": {"core": -1}}}),
    core.Case("budget tolerance high", {"budget": {"tolerance": 1.5}}),
    core.Case("budget band negative", {"budget": {"band_min": -1}}),
    core.Case("budget seconds zero", {"budget": {"set_seconds": 0}}),
    core.Case("budget warm-up negative", {"budget": {"warmup_estimate_minutes": -1}}),
    core.Case("budget word", {"budget": {"tolerance": "wide"}}),
)


@pytest.fixture(scope="module")
def config() -> ConfigBundle:
    return gather.load_config_bundle()


def test_every_policy_matches_for_every_setting_change(config: ConfigBundle) -> None:
    cases = [*core.all_cases(), *POLICY_CASES]
    differences = []
    for case, ours in zip(cases, core.run(cases), strict=True):
        try:
            overrides = settings_profile._normalise_overrides(case.overrides)
            if case.saving:
                overrides = settings_profile._validate_overrides(
                    overrides, allow_guarded=case.guarded_confirmed
                )
            expected = expected_policies(overrides, config)
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            if "error" not in ours and ours["policies"] is not None:
                differences.append((case.name, f"Python refused it: {exc}"))
            continue
        if "error" in ours:
            differences.append((case.name, core.errors(ours)))
        elif ours["policies"] is None:
            differences.append((case.name, ours["policy_errors"]))
        elif found := _differences(ours["policies"], expected):
            differences.append((case.name, found))
    assert differences == []


def test_the_local_volume_overlay_is_merged(config: ConfigBundle) -> None:
    local = {
        "landmarks": {"squat": {"mev": 5}},
        "budget": {"weekly_target": {"squat": 8}, "tolerance": 0.3},
        "window_weeks": 6,
    }
    volume = copy.deepcopy(unfreeze(config.volume))
    _deep_merge(volume, copy.deepcopy(local))
    merged = dataclasses.replace(config, volume=volume)
    rows = [{"profile_id": 1, "effective_from": "2026-01-01",
             "overrides": {"volume.landmarks.squat.mrv": 20}}]
    ours = core.call(core.request(rows, docs={**core.documents(), "volume_local": local}))
    expected = expected_policies(rows[0]["overrides"], merged)
    assert _differences(ours["policies"], expected) == []
    assert ours["policies"]["volume"]["landmarks"]["squat"] == [5.0, 8.0, 12.0, 20.0]
    assert ours["settings"]["values"]["volume.landmarks.squat.mev"] == 6.0


@pytest.mark.parametrize(
    "field", ["tolerance", "band_min", "set_seconds", "warmup_estimate_minutes",
              "weekly_target_effective"],
)
def test_a_missing_budget_field_is_named(field: str) -> None:
    docs = copy.deepcopy(core.documents())
    del docs["volume"]["budget"][field]
    ours = core.call(core.request([], docs=docs))
    assert ours["policies"] is None
    assert [(row["document"], row["key"]) for row in ours["policy_errors"]] == [
        ("volume", f"budget.{field}")
    ]


@pytest.mark.parametrize(("document", "path", "value", "key"), [
    ("injuries", ("regions", "knee", "links", "direct", "patterns"), ["sqat"],
     "regions.knee.links.direct.patterns"),
    ("injuries", ("regions", "knee", "policy", "back_flare"), True,
     "injuries.policy.back_flare_region"),
    ("injuries", ("load_weights", "direct"), 0, "load_weights.direct"),
    ("injuries", ("defaults", "verify_within_days"), None,
     "defaults.verify_within_days"),
    ("recovery_guard", ("patterns", "upper"), ["hinge"], "patterns"),
    ("recovery_guard", ("windows_days", "arms"), 2, "windows_days.arms"),
    ("minimum_session", ("default_target_minutes",), 50, "default_target_minutes"),
    ("thresholds", ("load", "rounding"), "up", "load.rounding"),
    ("thresholds", ("modifiers", "core_min_factor"), None, "modifiers.core_min_factor"),
    ("undulation", ("weeks", "9"), {"main": "strength"}, "weeks.9"),
    ("undulation", ("fallback_schemes", "main"), " ", "fallback_schemes.main"),
    ("warmup", ("bar_kg",), -1, "bar_kg"),
    ("patterns", ("patterns", "hinge", "volume_key"), " ", "patterns.hinge.volume_key"),
])
def test_a_broken_document_is_named(
    document: str, path: tuple[str, ...], value: Any, key: str,
) -> None:
    docs = json.loads(json.dumps(core.documents()))
    node = docs[document]
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = value
    ours = core.call(core.request([], docs=docs))
    errors = ours.get("policy_errors") or core.errors(ours)
    assert (document, key) in [(row["document"], row["key"]) for row in errors]
