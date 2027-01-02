"""The core builds the same exercises and templates as Python did (issue #172, step 3A)."""

from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Any

import pytest

from tests import config_core_cases as core
from tests import config_core_catalogue as frozen
from tests.test_rust_prescriber import requires_cli

pytestmark = requires_cli


def _answer(documents: dict[str, Any], rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return core.call(core.request(rows or [], docs=documents))


def _candidate(row: dict[str, Any], costs: dict[str, float]) -> dict[str, Any]:
    """One exercise as the plan exporter sent it."""
    step = row["rounding_increment_kg"]
    return {
        **{name: row[name] for name in (
            "pattern", "volume_target_key", "primary_muscles", "main_lift", "primary_compound",
            "loadable", "time_based", "selection_tax", "demands", "taxonomy_flags",
            "stimulus_rating", "direct_erector", "rir_window", "rounding_increment_kg",
        )},
        "exercise_id": row["id"],
        "bodyweight": row["bodyweight_type"],
        "load_increment_kg": step if row["loadable"] else None,
        "spinal_cost": (
            costs.get(row["id"], row["spinal_cost"]) if row["counts_toward_spinal_cap"] else 0.0
        ),
    }


def _volume_entry(row: dict[str, Any]) -> dict[str, Any]:
    """One exercise as the volume document sent it."""
    return {"label": row["display"], **{name: row[name] for name in (
        "pattern", "volume_target_key", "primary_muscles", "taxonomy_flags",
        "high_fatigue_spinal", "spinal_cost",
    )}}


def _session(
    session: dict[str, Any], exercises: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    required = session["required_patterns"]
    slots = [
        # A slot permits exactly the patterns of its own candidates, so the core does not say so.
        {**slot, "permitted_patterns": sorted(
            {exercises[exercise]["pattern"] for exercise in slot["candidates"]})}
        for slot in session["slots"]
    ]
    return {
        **{name: session[name] for name in (
            "label", "hinge_day", "family", "supports", "main_slot_id", "choose_one")},
        "required_patterns": [row["pattern"] for row in required],
        "required_keys": [row["volume_target_key"] for row in required if row["enabled"]],
        "slots": slots,
    }


def _as_python(answer: dict[str, Any]) -> dict[str, Any]:
    """The core's answer in the shape of the frozen one."""
    assert answer["catalogue_errors"] == []
    found = answer["catalogue"]
    costs = answer["policies"]["spinal"]["costs"]
    exercises = {row["id"]: row for row in found["exercises"]}
    sessions = found["sessions"]
    schemes = copy.deepcopy(found["schemes"])
    without = lambda row, *names: {k: v for k, v in row.items() if k not in names}  # noqa: E731
    return {
        "candidates": {name: _candidate(row, costs) for name, row in exercises.items()},
        "volume_entries": {name: _volume_entry(row) for name, row in exercises.items()},
        "identity": {name: {field: row[field] for field in (
            "log_names", "session_roles", "vbt_family", "e1rm_applicable",
            "history_equivalent_of", "rep_semantics",
        )} for name, row in exercises.items()},
        "sessions": {
            row["session_type"]: _session(row, exercises) for row in sessions["templates"]},
        "rotation": sessions["rotation"],
        "limits": sessions["limits"],
        "top_set_eligible": sorted(
            name for name, row in exercises.items() if row["primary_compound"]),
        "collections": {row["name"]: without(row, "name") for row in found["collections"]},
        "patterns": {row["name"]: without(row, "name") for row in found["patterns"]["patterns"]},
        "quality_stop_default": found["patterns"]["quality_stop_default"],
        "schemes": {row["name"]: without(row, "name") for row in schemes.pop("schemes")},
        "scheme_policy": {
            name: sorted(value) if isinstance(value, list) else value
            for name, value in schemes.items()},
        "role_quality": found["role_quality"]["settings"],
        "tax_scale": found["role_quality"]["tax"],
        "demands": found["demands"],
    }


def _changes(before: Any, after: Any) -> Any:
    """What differs, field by field, in the form the fixture records it. None means removed."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return after
    return {
        name: _changes(before.get(name), after.get(name))
        for name in {**before, **after} if before.get(name) != after.get(name)}


@lru_cache(maxsize=1)
def _shipped() -> dict[str, Any]:
    return _as_python(_answer(core.documents()))


def test_every_exercise_and_session_matches() -> None:
    ours, python = _shipped(), frozen.expected()["shipped"]
    assert list(ours["candidates"]) == list(python["candidates"])
    assert _changes(python, ours) == {}


def test_every_edit_changes_the_same_things() -> None:
    def one(name: str) -> dict[str, Any]:
        return _changes(_shipped(), _as_python(_answer(frozen.edited(name))))

    with ThreadPoolExecutor(4) as pool:
        ours = dict(zip(frozen.EDITS, pool.map(one, frozen.EDITS), strict=True))
    assert ours == frozen.expected()["edits"]


SLOT = ("session_types", "squat", "prescription", "slots", 1)
SLOT_KEY = "session_types.squat.prescription.slots.squat_main"
POWER = ("session_types", "squat", "prescription", "slots", 0)
POWER_KEY = "session_types.squat.prescription.slots.power"
PRESS = ("exercises", "bench_press", "technical")
EVIDENCE = ("evidence", "EV-ARAKAWA-2023")


@pytest.mark.parametrize(("document", "path", "value", "key"), [
    # Values that used to fall back to a default in the code.
    ("session_types", (*SLOT, "sets"), None, f"{SLOT_KEY}.sets"),
    ("session_types", (*SLOT, "essential"), None, f"{SLOT_KEY}.essential"),
    ("session_types", (*SLOT, "load_source"), None, f"{SLOT_KEY}.load_source"),
    ("taxonomy", ("entities", "plank", "loadable"), None, "entities.plank.loadable"),
    ("template_resolver", ("redundancy", "max_per_pattern"), None, "redundancy.max_per_pattern"),
    # Selection-tax rows that used to be dropped without a word.
    ("selection_tax", ("exercises", "belt_squat", "axial"), None, "exercises.belt_squat.axial"),
    ("selection_tax", ("exercises", "belt_squat", "skill"), 4, "exercises.belt_squat.skill"),
    ("selection_tax", ("exercises", "belt_squat", "rom"), "1", "exercises.belt_squat.rom"),
    ("selection_tax", ("exercises", "belt_squat"), 2, "exercises.belt_squat.axial"),
    # Exercises that do not exist.
    ("selection_tax", ("exercises", "nope"),
     {"axial": 1, "systemic": 1, "skill": 1, "rom": 1}, "exercises.nope"),
    ("exercise_demands", ("exercises", "nope"), {}, "exercises.nope"),
    ("thresholds", ("load", "per_exercise_increment_kg", "nope"), 1,
     "load.per_exercise_increment_kg.nope"),
    ("programme_rules", ("rules", "PRG-SPINE-001", "params", "costs", "nope"), 1,
     "PRG-SPINE-001.params.costs.nope"),
    ("programme_rules", ("rules", "PRG-RIR-001", "params", "per_exercise_rir"),
     {"nope": {"min": 0, "max": 4}}, "PRG-RIR-001.params.per_exercise_rir.nope"),
    ("schemes", ("maximal_hinge_exercise_ids",), ["nope"], "maximal_hinge_exercise_ids"),
    ("schemes", ("schemes", "maximal", "exclude"), ["nope"], "schemes.maximal.exclude"),
    ("template_resolver", ("top_set", "exceptions"), {"nope": "why"}, "top_set.exceptions.nope"),
    ("taxonomy", ("entities", "hyperextension", "history_equivalent_of"), "nope",
     "entities.hyperextension.history_equivalent_of"),
    ("taxonomy", ("alias_overrides", 0, "canonical"), "nope", "alias_overrides[0].canonical"),
    ("taxonomy", ("alias_overrides", 0, "historical_canonical"), "nope",
     "alias_overrides[0].historical_canonical"),
    ("taxonomy", ("classification_patterns", 0, "canonical"), "nope",
     "classification_patterns[0].canonical"),
    ("session_types", (*SLOT, "default_exercise"), "nope", f"{SLOT_KEY}.default_exercise"),
    # Exercises and names listed twice.
    ("schemes", ("maximal_hinge_exercise_ids",), ["sumo_deadlift", "sumo_deadlift"],
     "maximal_hinge_exercise_ids[1]"),
    ("taxonomy", ("alias_overrides", 1, "match"), "Competition Deadlift",
     "alias_overrides[1].match"),
    ("session_types", (*SLOT, "id"), "power", POWER_KEY.replace("slots.power", "slots[1].id")),
    # Exercises.
    ("taxonomy", ("entities", "plank", "session_roles"), ["main"],
     "entities.plank.session_roles"),
    ("taxonomy", ("entities", "plank", "time_based"), "yes", "entities.plank.time_based"),
    ("taxonomy", ("alias_overrides", 0, "switch_date"), "soon",
     "alias_overrides[0].switch_date"),
    ("thresholds", ("load", "increment_kg"), 0, "load.increment_kg"),
    ("programme_rules", ("rules", "PRG-RIR-001", "params", "default_rir"),
     {"min": 0, "max": 6}, "PRG-RIR-001.params.default_rir.max"),
    # Demands.
    ("exercise_demands", ("schema_version",), "2", "schema_version"),
    ("exercise_demands", ("total",), 1, "total"),
    ("exercise_demands", ("reviewed_on",), "today", "reviewed_on"),
    ("exercise_demands", (*EVIDENCE, "doi"), None, "evidence.EV-ARAKAWA-2023"),
    ("exercise_demands", (*EVIDENCE, "study_type"), "blog",
     "evidence.EV-ARAKAWA-2023.study_type"),
    ("exercise_demands", ("exercises", "bench_press", "pump"), {"level": "unknown"},
     "exercises.bench_press.pump"),
    ("exercise_demands", PRESS, {"level": "huge"}, "exercises.bench_press.technical.level"),
    ("exercise_demands", PRESS, {"level": "low", "reason": "x"},
     "exercises.bench_press.technical.confidence"),
    ("exercise_demands", PRESS, {"level": "low", "confidence": "provisional"},
     "exercises.bench_press.technical.reason"),
    ("exercise_demands", PRESS, {"level": "low", "confidence": "supported", "reason": "x"},
     "exercises.bench_press.technical.evidence"),
    ("exercise_demands", PRESS, {"level": "unknown", "evidence": ["EV-NONE"]},
     "exercises.bench_press.technical.evidence"),
    # Patterns and collections.
    ("patterns", ("patterns", "hinge"), None, "patterns.hinge"),
    ("patterns", ("patterns", "sqat"), {"enabled": True, "volume_key": "x"}, "patterns.sqat"),
    ("patterns", ("patterns", "hinge", "enabled"), "yes", "patterns.hinge.enabled"),
    ("patterns", ("patterns", "hinge", "on"), True, "patterns.hinge.on"),
    ("patterns", ("power_patterns",), ["sqat"], "power_patterns"),
    ("patterns", ("quality_stop_default",), " ", "quality_stop_default"),
    ("catalogue", ("collections", "squat_main", "role"), "main", "collections.squat_main.role"),
    ("catalogue", ("collections", "squat_main", "patterns"), ["sqat"],
     "collections.squat_main.patterns"),
    ("catalogue", ("collections", "squat_main", "patterns"), ["core"], "collections.squat_main"),
    ("catalogue", ("collections", "squat_main", "members"), ["rdl"],
     "collections.squat_main.members"),
    # Session types.
    ("session_types", ("session_types", "squat", "hinge_day"), None,
     "session_types.squat.hinge_day"),
    ("session_types", ("session_types", "arms"), {}, "session_types.arms"),
    ("session_types", ("session_types", "squat", "family"), "arms", "session_types.squat.family"),
    ("session_types", ("session_types", "bench_squat", "supports"), None,
     "session_types.bench_squat.supports"),
    ("session_types", ("rotation", "window_sessions"), 0, "rotation.window_sessions"),
    ("session_types", (*SLOT, "exercise"), "rdl", f"{SLOT_KEY}.exercise"),
    ("session_types", (*SLOT, "collection"), "nope", f"{SLOT_KEY}.collection"),
    ("session_types", (*SLOT, "role"), "support", f"{SLOT_KEY}.role"),
    ("session_types", (*SLOT, "essential"), False, f"{SLOT_KEY}.essential"),
    ("session_types", (*SLOT, "flare"), "rest", f"{SLOT_KEY}.flare"),
    ("session_types", (*SLOT, "rir", "low"), None, f"{SLOT_KEY}.rir.low"),
    ("session_types", (*SLOT, "rir"), {"low": 3, "high": 2}, f"{SLOT_KEY}.rir"),
    ("session_types", (*SLOT, "reps"), {"low": 5, "high": 3}, f"{SLOT_KEY}.reps"),
    ("session_types", (*SLOT, "quality_stop"), "stop", f"{SLOT_KEY}.quality_stop"),
    ("session_types", (*POWER, "quality_stop"), None, f"{POWER_KEY}.quality_stop"),
    ("session_types", (*POWER, "rir"), {"low": 2, "high": 3}, f"{POWER_KEY}.rir"),
    ("session_types", (*POWER, "power"), False, f"{POWER_KEY}.power"),
    ("session_types", ("session_types", "squat", "prescription", "choose_one", "core"),
     ["core_isometric"], "session_types.squat.prescription.choose_one.core"),
    ("session_types", ("session_types", "squat", "prescription", "choose_one", "core"),
     ["core_isometric", "core_stability"], "session_types.squat.prescription.choose_one.core"),
    ("session_types", ("session_types", "squat", "prescription", "choose_one", "two"),
     ["core_isometric", "core_flexion"], "session_types.squat.prescription.choose_one.two"),
    ("template_resolver", ("required_patterns", "squat"), ["vertical_pull"],
     "required_patterns.squat"),
    ("template_resolver", ("required_patterns", "squat"), [], "required_patterns.squat"),
    ("template_resolver", ("extra",), 1, "extra"),
    # Schemes and role quality.
    ("schemes", ("schemes", "volume", "reps"), [8, 6], "schemes.volume.reps"),
    ("schemes", ("main_only_schemes",), ["heavy"], "main_only_schemes"),
    ("schemes", ("maximal_hinge_scheme",), None, "maximal_hinge_scheme"),
    ("role_quality", ("criteria", "main"), [], "criteria.main"),
    ("role_quality", ("coverage", "tolerance"), 0.1, "coverage.tolerance"),
    ("role_quality", ("volume_usefulness", "tolerance"), None, "volume_usefulness.tolerance"),
    ("role_quality", ("exposure", "classes", "full"), None, "exposure.classes.full"),
    ("role_quality", ("stimulus", "rubric", "low"), 4, "stimulus.rubric.low"),
])
def test_a_broken_document_is_named(
    document: str, path: tuple[str | int, ...], value: Any, key: str,
) -> None:
    documents = copy.deepcopy(core.documents())
    frozen.apply(documents, document, path, value)
    answer = _answer(documents)
    errors = answer.get("catalogue_errors") or core.errors(answer)
    assert (document, key) in [(row["document"], row["key"]) for row in errors]
    assert answer.get("catalogue") is None


def test_the_local_demands_are_named_in_their_own_document() -> None:
    local = {"schema_version": "1.0.0", "reviewed_on": "2026-12-01",
             "exercises": {"bench_press": {"technical": {"level": "huge"}}}}
    answer = _answer({**core.documents(), "exercise_demands_local": local})
    assert [(row["document"], row["key"]) for row in answer["catalogue_errors"]] == [
        ("exercise_demands_local", "exercises.bench_press.technical.level")]


def test_a_broken_saved_setting_leaves_the_exercises_readable() -> None:
    rows = [{"profile_id": 1, "effective_from": "2026-01-01",
             "overrides": {"vbt.target_rir_low": 4, "vbt.target_rir_high": 2}}]
    answer = _answer(core.documents(), rows)
    assert answer["policies"] is None
    assert json.dumps(answer["catalogue"]) == json.dumps(_answer(core.documents())["catalogue"])
