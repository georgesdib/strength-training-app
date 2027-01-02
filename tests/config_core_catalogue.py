"""What the Python parsers of exercises and templates answered (issue #172, step 3A).

`tests/fixtures/config_core/catalogue.json` was written at commit 2c81b23 by the Python code that
step 3B then deleted: what the plan exporter sent to the core for every exercise and for the five
session types, and what each parser held. `EDITS` are changes to the documents of
`config_core_cases`; the fixture holds the answer without an edit and, per edit, what differs.
Nothing regenerates it: a difference means a rule changed.
"""

from __future__ import annotations

import copy
import json
from functools import lru_cache
from typing import Any

from tests import config_core_cases as core

#: Edit name -> (document, path, value) rows. None removes the field.
EDITS: dict[str, list[tuple[str, tuple[str | int, ...], Any]]] = {
    "pattern_off": [("patterns", ("patterns", "vertical_pull", "enabled"), False)],
    "pattern_group_moved": [("patterns", ("patterns", "core_flexion", "volume_key"), "core_x")],
    "power_reclassified": [("patterns", ("power_patterns",), ["power_jump"])],
    "tax_row_absent": [("selection_tax", ("exercises", "belt_squat"), None)],
    "tax_changed": [("selection_tax", ("exercises", "belt_squat", "systemic"), 3)],
    "exercise_rir_window": [
        ("programme_rules", ("rules", "PRG-RIR-001", "params", "per_exercise_rir"),
         {"bench_press": {"min": 1, "max": 3}}),
    ],
    "no_usual_rir_window": [
        ("programme_rules", ("rules", "PRG-RIR-001", "params", "default_rir"), None)],
    "load_steps": [
        ("thresholds", ("load", "per_exercise_increment_kg"), {"dumbbell_row": 4}),
        ("thresholds", ("load", "increment_kg"), 1.25),
    ],
    "spinal_pattern_excluded": [
        ("programme_rules", ("rules", "PRG-SPINE-001", "params", "excluded_patterns"),
         ["hinge"])],
    "role_changed": [
        ("taxonomy", ("entities", "squat_to_box", "session_roles"), ["support", "accessory"])],
    "pattern_changed": [("taxonomy", ("entities", "dumbbell_row", "pattern"), "rear_delt_pull")],
    "properties": [
        ("taxonomy", ("entities", "plank", "loadable"), True),
        ("taxonomy", ("entities", "plank", "time_based"), False),
        ("taxonomy", ("entities", "plank", "primary_muscles"), None),
        ("taxonomy", ("entities", "plank", "display"), None),
        ("taxonomy", ("entities", "rdl", "spinal_cost"), None),
        ("taxonomy", ("entities", "bench_press", "high_fatigue_spinal"), True),
        ("taxonomy", ("entities", "bench_press", "e1rm_applicable"), False),
    ],
    "demand_changed": [
        ("exercise_demands", ("exercises", "ssb_squat", "local_muscular", "level"), "low")],
    "demand_removed": [("exercise_demands", ("exercises", "ssb_squat"), None)],
    "local_demands": [("exercise_demands_local", (), {
        "schema_version": "1.0.0", "reviewed_on": "2026-12-01",
        "evidence": {"EV-OWN": {"citation": "Own log", "url": "https://example.org/a",
                                "study_type": "other"}},
        "exercises": {
            "ssb_squat": {"technical": {"level": "unknown"}},
            "nordic_curl": {"local_muscular": {
                "level": "high", "confidence": "supported", "reason": "felt", "evidence": ["EV-OWN"],
            }},
        },
    })],
    "stimulus_rubric": [
        ("role_quality", ("stimulus", "rubric", "high_isolation"), 3),
        ("role_quality", ("stimulus", "rubric", "low"), None),
    ],
    "role_quality": [
        ("role_quality", ("volume_usefulness", "tolerance"), 0.25),
        ("role_quality", ("tax", "mandatory_axes", "accessory"), []),
        ("role_quality", ("criteria", "accessory"), ["stimulus_to_fatigue", "coverage"]),
        ("role_quality", ("exposure", "classes", "missing"), 0),
    ],
    "slot": [
        ("session_types", ("session_types", "squat", "prescription", "slots", 3, "flare"),
         "erector_dose"),
        ("session_types", ("session_types", "squat", "prescription", "slots", 3, "sets"), 5),
        ("session_types", ("session_types", "squat", "prescription", "slots", 3, "rest_s"), None),
        ("session_types",
         ("session_types", "squat", "prescription", "slots", 1, "default_exercise"), None),
        ("session_types", ("session_types", "squat", "prescription", "slots", 2, "load_source"),
         "double_progression"),
    ],
    "slot_flare_auto": [
        ("session_types", ("session_types", "squat", "prescription", "slots", 3, "flare"),
         "auto")],
    "collection_widened": [
        ("catalogue", ("collections", "accessory_row", "patterns"),
         ["vertical_pull", "horizontal_pull"])],
    "required_patterns": [
        ("template_resolver", ("required_patterns", "hinge"), ["hinge", "vertical_pull"]),
        ("template_resolver", ("redundancy", "max_per_pattern"), 3),
        ("template_resolver", ("top_set", "exceptions"), {"bench_press": "sore elbow"}),
    ],
    "rotation": [
        ("session_types", ("rotation", "window_sessions"), 8),
        ("session_types", ("session_types", "hinge", "hinge_day"), False),
    ],
    "schemes": [
        ("schemes", ("schemes", "volume", "reps"), [5, 9]),
        ("schemes", ("schemes", "volume", "exclude"), ["plank"]),
        ("schemes", ("main_only_schemes",), ["maximal"]),
    ],
}


def edited(name: str) -> dict[str, Any]:
    """The fixture documents with one edit applied."""
    documents = copy.deepcopy(core.documents())
    for document, path, value in EDITS[name]:
        apply(documents, document, path, value)
    return documents


def apply(documents: dict[str, Any], document: str, path: tuple[str | int, ...], value: Any) -> None:
    if not path:
        documents[document] = value
        return
    node: Any = documents[document]
    for step in path[:-1]:
        node = _child(node, step)
    if value is None:
        del node[path[-1]]
    else:
        node[path[-1]] = value


def _child(node: Any, step: str | int) -> Any:
    """A rule is found in its list by id."""
    if isinstance(node, list) and isinstance(step, str):
        return next(item for item in node if item["id"] == step)
    return node[step]


@lru_cache(maxsize=1)
def expected() -> dict[str, Any]:
    return json.loads((core.FIXTURES / "catalogue.json").read_text(encoding="utf-8"))
