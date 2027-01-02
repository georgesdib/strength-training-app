"""Weekly undulation: a config cycle of rep schemes, keyed to the declared anchor."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from types import MappingProxyType

import pytest
from conftest import make_training

from strength_coach.prescribe import build_prescription
from strength_coach.prescribe.schemes import Schemes
from strength_coach.prescribe.undulation import Undulation
from strength_coach.store import db, importer, repositories

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"},
    {"Date": "2024-01-01", "Exercise": "Lateral Raise", "Weight_Used": "12.5",
     "RIR": "2", "Reps_Done": "10"},
    {"Date": "2024-01-01", "Exercise": "Split Squat", "Weight_Used": "30",
     "RIR": "3", "Reps_Done": "8"},
    {"Date": "2024-01-08", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-15", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
]


@contextmanager
def store_with(block_start=None):
    training = make_training(ROWS)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        if block_start:
            repositories.append_athlete_profile(
                store.connection,
                effective_from=block_start,
                block_start_date=block_start,
            )
        yield store
    finally:
        store.close()


def item(prescription, exercise_id):
    return next(i for i in prescription.items if i.exercise_id == exercise_id)


def test_week_three_puts_main_lifts_on_maximal():
    with store_with("2024-01-01") as store:
        # 2024-01-15 is week 3 of the cycle.
        prescription = build_prescription(store.connection, for_date="2024-01-15",
                                          session_type="squat")

    bench = item(prescription, "bench_press_narrow")
    assert (bench.reps_low, bench.reps_high) == (1, 3)
    assert bench.load_kg > 84.5           # fewer reps at the same RIR means more load
    assert prescription.notes["undulation_week"] == 3
    assert any("DUP week 3" in warning for warning in prescription.warnings)


def test_the_hinge_allows_the_maximal_scheme_with_a_warning():
    with store_with("2024-01-01") as store:
        prescription = build_prescription(store.connection, for_date="2024-01-15",
                                          session_type="hinge")

    trap_bar = item(prescription, "trap_bar_deadlift")
    assert (trap_bar.reps_low, trap_bar.reps_high) == (1, 3)
    assert any("maximal hinge allowed" in warning for warning in prescription.warnings)


def test_maximal_hinge_override_does_not_include_risk_accessories():
    schemes = Schemes.load()
    assert schemes.applicable(
        "maximal", exercise_id="trap_bar_deadlift", essential=True,
        maximal_hinge_allowed=True,
    )
    assert not schemes.applicable(
        "maximal", exercise_id="rdl", essential=True,
        maximal_hinge_allowed=True,
    )


def test_week_two_puts_accessories_on_volume():
    with store_with("2024-01-01") as store:
        prescription = build_prescription(store.connection, for_date="2024-01-08",
                                          session_type="squat")

    ab_wheel = item(prescription, "ab_wheel")
    assert (ab_wheel.reps_low, ab_wheel.reps_high) == (6, 8)


def test_without_an_anchor_the_day_templates_apply():
    with store_with() as store:
        prescription = build_prescription(store.connection, for_date="2024-01-15",
                                          session_type="squat")

    bench = item(prescription, "bench_press_narrow")
    assert (bench.reps_low, bench.reps_high) == (3, 5)
    assert prescription.notes["undulation_week"] is None


@pytest.mark.python_paths
def test_undulation_can_be_disabled():
    disabled = Undulation(
        enabled=False, cycle_weeks=4,
        weeks=MappingProxyType({3: MappingProxyType({"main": "maximal"})}),
    )
    with store_with("2024-01-01") as store:
        prescription = build_prescription(store.connection, for_date="2024-01-15",
                                          session_type="squat", undulation=disabled)

    bench = item(prescription, "bench_press_narrow")
    assert (bench.reps_low, bench.reps_high) == (3, 5)
    assert not any("DUP" in warning for warning in prescription.warnings)


def test_dup_overrides_a_chosen_choose_one_alternative() -> None:
    """The accessory DUP scheme applies to the alternative the group actually chose."""
    from strength_coach.prescribe import gather

    bundle = gather.load_config_bundle()
    document = dict(bundle.patterns or {})
    body = dict(document.get("patterns") or {})
    body["core_anti_extension"] = {
        **body["core_anti_extension"], "enabled": False,
    }
    document["patterns"] = body
    bundle = replace(bundle, patterns=document)
    with store_with("2024-01-01") as store:
        # 2024-01-08 is week 2: accessories use the volume scheme (6-8 reps).
        prescription = build_prescription(
            store.connection, for_date="2024-01-08", session_type="squat",
            config=bundle, use_resolver=False,
        )

    plank = item(prescription, "plank")
    assert (plank.reps_low, plank.reps_high) == (6, 8)
    assert not any(
        entry.exercise_id == "ab_wheel" for entry in prescription.items
    )
