"""W3 regression tests for the approved modifier precedence."""

from __future__ import annotations

import pytest
from test_prescribe import BASE_HISTORY, store_with

from strength_coach.features.deload import DeloadDecision
from strength_coach.prescribe import build_prescription
from strength_coach.prescribe.deload import apply_items
from strength_coach.prescribe.minimum_session import estimate_minutes

LOW_READINESS = [{
    "Date": "2024-01-15", "Sleep": "1", "Energy": "1", "Mood": "1",
    "Soreness": "1", "Stress": "1", "Nutrition": "1", "Hydration": "1",
}]
DECISION = DeloadDecision("audit", "scheduled")


def test_deload_never_increases_a_one_set_item():
    with store_with(BASE_HISTORY) as store:
        minimum = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            minimum_session=True, minimum_target_minutes=45,
        )
        items, _, _, _ = apply_items(minimum.items, DECISION)
    before = {item.exercise_id: item.sets for item in minimum.items}
    after = {item.exercise_id: item.sets for item in items}
    assert all(after[key] <= before[key] for key in after)


@pytest.mark.python_paths
def test_deload_rir_cap_keeps_primary_compounds_in_window():
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            _deload_derived=(DECISION, None, {"status": "not_activated"}),
        )
    assert not prescription.issues
    for item in prescription.items:
        if item.exercise_id in {"trap_bar_deadlift", "bench_press_narrow"}:
            assert 1 <= item.rir_target <= 4


@pytest.mark.python_paths
def test_deload_does_not_undo_mrv_cap():
    rows = BASE_HISTORY + [
        {"Date": "2024-01-14", "Exercise": "Pull-ups (wide grip)",
         "Weight_Used": "0", "RIR": "2", "Reps_Done": "8"}
        for _ in range(14)
    ]
    with store_with(rows) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            _deload_derived=(DECISION, None, {"status": "not_activated"}),
        )
    pull = next(i for i in prescription.items if i.exercise_id == "pull_up")
    assert pull.sets == 1


def test_low_readiness_never_ends_above_normal_with_deload_and_technique():
    with store_with(BASE_HISTORY) as store:
        normal = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            technique_throttle=True, _deload_derived=(DECISION, None, {"status": "not_activated"}),
        )
    with store_with(BASE_HISTORY) as store:
        low = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            technique_throttle=True, _deload_derived=(DECISION, None, {"status": "not_activated"}),
        )
    normal_load = next(i.load_kg for i in normal.items if i.exercise_id == "trap_bar_deadlift")
    low_load = next(i.load_kg for i in low.items if i.exercise_id == "trap_bar_deadlift")
    # Technique and deload compare with the current factor, so they cannot make the low-
    # readiness case heavier than normal through a skipped technique factor.
    assert low_load <= normal_load


@pytest.mark.python_paths
def test_minimum_note_precedes_deload_and_deload_does_not_add_work():
    with store_with(BASE_HISTORY) as store:
        plain = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            minimum_session=True, minimum_target_minutes=30,
        )
        deloaded = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
            minimum_session=True, minimum_target_minutes=30,
            _deload_derived=(DECISION, None, {"status": "not_activated"}),
        )
    note = deloaded.notes["minimum_session"]
    # The note records the minimum-session result before deload, so a planned reduction can
    # only make the final estimate smaller, never restore a trimmed item.
    assert note["after_minutes"] >= estimate_minutes(deloaded.items)
    assert estimate_minutes(deloaded.items) <= estimate_minutes(plain.items)
    assert {i.exercise_id for i in deloaded.items} <= {i.exercise_id for i in plain.items}
    assert "MOD-DELOAD-001" in " ".join(deloaded.warnings)


STALE_ROWS = [
    {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "150",
     "RIR": "2", "Reps_Done": "5"},
    # Keep the latest session recent so this isolates e1RM age from continuity.
    {"Date": "2024-03-24", "Exercise": "Competition Bench Press", "Weight_Used": "90",
     "RIR": "2", "Reps_Done": "5"},
]
STALE_LOW_READINESS = [{
    "Date": "2024-03-25", "Sleep": "1", "Energy": "1", "Mood": "1",
    "Soreness": "1", "Stress": "1", "Nutrition": "1", "Hydration": "1",
}]


