"""The core resolves settings exactly as Python did (issue #172, step 2A)."""

from __future__ import annotations

import copy
import json
from typing import Any

from strength_coach import core_config
from strength_coach.utils import config_io
from tests import config_core_cases as core
from tests.test_rust_prescriber import requires_cli

pytestmark = requires_cli


def _text(value: Any) -> str:
    """JSON text, so an int that became a float is a difference."""
    return json.dumps(value, sort_keys=True)


def test_the_core_lists_every_core_owned_document() -> None:
    result = core.call(core.request([]))
    assert "error" not in result, core.errors(result)
    unknown = core.call(core.request([], docs={**core.documents(), "ios": {}}))
    assert [row["document"] for row in core.errors(unknown)] == ["ios"]
    python_only = {
        "catalogue_exceptions", "derived_structure", "monitoring", "observations", "reviews",
        "shadow", "spinal_heavy_exposure", "strength_relationships",
    }
    assert set(config_io.document_keys()) - python_only == set(core_config.CORE_DOCUMENTS)


def test_definitions_and_defaults_match() -> None:
    result, expected = core.call(core.request([])), core.defaults()
    assert _text(result["definitions"]) == _text(expected["definitions"])
    assert result["landmark_groups"] == expected["landmark_groups"]
    assert _text(result["settings"]["values"]) == _text(expected["values"])
    assert list(result["settings"]["values"]) == [row["key"] for row in expected["definitions"]]


def test_every_setting_change_matches() -> None:
    differences = []
    for case, ours in zip(core.cases(), core.answers(), strict=True):
        found = core.errors(ours)
        messages = [row["message"] for row in found]
        if case.refused is not None:
            if not found:
                differences.append((case.name, "Python refused it", case.refused))
            elif case.refused not in messages and any(
                case.refused.startswith(f"{key} must be") for key in case.overrides
            ):
                # Type and range messages reach the settings page word for word.
                differences.append((case.name, case.refused, found))
        elif found:
            # Python stored a combination it could not read back: every later page and plan
            # failed. The core refuses that save.
            if not (case.saving and case.policies_refused):
                differences.append((case.name, "the core refused it", found))
        else:
            values = {**core.defaults()["values"], **(case.values or {})}
            if _text(ours["settings"]["values"]) != _text(values):
                differences.append((case.name, "values differ", ""))
            if _text(ours["settings"]["overrides"]) != _text(case.saved):
                differences.append((case.name, "saved changes differ", ""))
    assert differences == []


def test_all_errors_are_returned_together() -> None:
    overrides = {"cardio.max_hr_bpm": 5, "resolver.enabled": "yes", "nope": 1}
    rows = [{"profile_id": 1, "effective_from": "2026-01-01", "overrides": overrides}]
    result = core.call(core.request(rows))
    assert [row["key"] for row in core.errors(result)] == list(overrides)


def test_the_row_for_the_date_is_chosen() -> None:
    rows = [
        {"profile_id": 1, "effective_from": "2026-01-01", "overrides": {"vbt.reps_max": 5}},
        {"profile_id": 3, "effective_from": "2026-02-01", "overrides": {"vbt.reps_max": 7}},
        {"profile_id": 2, "effective_from": "2026-02-01", "overrides": {"vbt.reps_max": 6}},
        {"profile_id": 4, "effective_from": "2026-03-01", "overrides": {"vbt.reps_max": 9}},
    ]
    expected = {
        "2025-12-31": (None, None, "2026-01-01", 8),
        "2026-01-01": (1, "2026-01-01", "2026-02-01", 5),
        "2026-02-15": (3, "2026-02-01", "2026-03-01", 7),
        "2026-03-01": (4, "2026-03-01", None, 9),
    }
    for date, (profile_id, since, until, reps) in expected.items():
        settings = core.call(core.request(rows, on_date=date))["settings"]
        assert (
            settings["profile_id"], settings["effective_from"], settings["applies_until"],
            settings["values"]["vbt.reps_max"],
        ) == (profile_id, since, until, reps)


def test_old_forms_are_returned_up_to_date() -> None:
    overrides = {
        "resolver.top_set.mode": "on",
        "deload.scheduled.anchor_required": True,
        "recovery_guard.override": {"windows_hours": {"upper": 12, "lower_1rm": 49}},
        "budget": {"weekly_total": 90, "tolerance": 0.2},
    }
    rows = [{"profile_id": 1, "effective_from": "2026-01-01", "overrides": overrides}]
    result = core.call(core.request(rows))
    assert result["settings"]["overrides"] == {
        "resolver.top_set.mode": "required",
        "recovery_guard.override": {"windows_days": {"upper": 1, "lower_1rm": 3}},
        "budget": {"tolerance": 0.2},
    }


def test_a_new_save_may_not_use_a_retired_form() -> None:
    for overrides in ({"resolver.top_set.mode": "ask"}, {"resolver.top_set.mode": "on"},
                      {"deload.scheduled.anchor_required": True}):
        rows = [{"profile_id": None, "effective_from": "2026-01-01", "overrides": overrides}]
        refused = core.call(core.request(rows, saving={"guarded_confirmed": True}))
        assert [row["key"] for row in core.errors(refused)] == list(overrides)


def test_a_landmark_group_only_in_the_local_overlay_adds_no_setting() -> None:
    local = {"landmarks": {"neck": {"mev": 1, "mav": [2, 3], "mrv": 4}}}
    result = core.call(core.request([], docs={**core.documents(), "volume_local": local}))
    assert "neck" not in result["landmark_groups"]
    assert not any("neck" in row["key"] for row in result["definitions"])


def test_a_broken_document_names_every_missing_default() -> None:
    docs = copy.deepcopy(core.documents())
    del docs["warmup"]["enabled"]
    del docs["thresholds"]["load_adjustment"]["rir_cap"]
    found = core.errors(core.call(core.request([], docs=docs)))
    assert {(row["document"], row["key"]) for row in found} == {
        ("warmup", "warmup.enabled"), ("thresholds", "load_adjustment.rir_cap"),
    }
