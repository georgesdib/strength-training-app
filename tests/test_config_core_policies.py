"""The core builds the same feature policies as Python did (issue #172, step 2B)."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from tests import config_core_cases as core
from tests.test_rust_prescriber import requires_cli

pytestmark = requires_cli


def _differences(found: dict[str, Any], changes: dict[str, Any]) -> list[str]:
    """Every `policy.field` that is not the default with `changes` applied, as JSON text."""
    expected = core.defaults()["policies"]
    assert set(found) == set(expected)
    differences = []
    for name, fields in expected.items():
        assert set(found[name]) == set(fields), name
        for field, default in fields.items():
            value = changes.get(f"{name}.{field}", default)
            if json.dumps(found[name][field]) != json.dumps(value):
                differences.append(f"{name}.{field}: {found[name][field]} != {value}")
    return differences


def test_every_policy_matches_for_every_setting_change() -> None:
    differences = []
    for case, ours in zip(core.cases(), core.answers(), strict=True):
        if case.policies is None:
            if "error" not in ours and ours["policies"] is not None:
                differences.append((case.name, case.refused or case.policies_refused))
        elif "error" in ours:
            differences.append((case.name, core.errors(ours)))
        elif ours["policies"] is None:
            differences.append((case.name, ours["policy_errors"]))
        elif found := _differences(ours["policies"], case.policies):
            differences.append((case.name, found))
    assert differences == []


def test_the_local_volume_overlay_is_merged() -> None:
    local = {
        "landmarks": {"squat": {"mev": 5}},
        "budget": {"weekly_target": {"squat": 8}, "tolerance": 0.3},
        "window_weeks": 6,
    }
    rows = [{"profile_id": 1, "effective_from": "2026-01-01",
             "overrides": {"volume.landmarks.squat.mrv": 20}}]
    ours = core.call(core.request(rows, docs={**core.documents(), "volume_local": local}))
    shipped = core.defaults()["policies"]
    assert _differences(ours["policies"], {
        "volume.landmarks": {**shipped["volume"]["landmarks"], "squat": [5.0, 8.0, 12.0, 20.0]},
        "volume.window_weeks": 6,
        "budget.weekly_target": {**shipped["budget"]["weekly_target"], "squat": 8.0},
        "budget.tolerance": 0.3,
    }) == []
    # The settings page shows the shipped value as the default, not the overlay's.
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
