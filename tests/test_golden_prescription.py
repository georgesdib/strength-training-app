"""Golden prescriptions: exact numbers for all four canonical session types."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml
from conftest import make_training

from strength_coach import settings_profile
from strength_coach.prescribe import build_prescription, validate_references
from strength_coach.rules import RuleContext
from strength_coach.store import db, importer

pytestmark = pytest.mark.golden

FIXTURE = Path(__file__).parent / "fixtures" / "golden_session_types.yaml"
HISTORY_DAYS = ("2024-01-04", "2024-01-11", "2024-01-18", "2024-01-25")
SESSION_TYPES = ("squat", "hinge", "bench_squat", "bench_hinge")
# Provenance: computed at baseline 6cf77d5, the parent of the selector-extraction commit
# 5e40080, by running the same build_store/build_prescription fixture and hashing
# json.dumps(p.as_rows(), sort_keys=True, separators=(",", ":")). They are not regenerated
# from the extracted implementation. Regenerated 2026-11-11 for the approved empty-bar warm-up
# rung (first warm-up = min(20 kg, 50% ramp), 10 reps), a deliberate prescription change.
# Regenerated 2026-11-24 for the owner's template volume reduction (DEC-PROGRAMME-11).
# Regenerated 2026-11-30 for the squat bench_support split (narrow/pause instead of plain).
# Regenerated 2026-12-06 for the readiness removal (resolver weights renormalised).
# Regenerated 2026-12-19 to drop the inert time_cap_s metadata key from prescription rows.
# Regenerated 2026-12-20 for the owner's 3-set main/support lift reduction (DEC-PROGRAMME-22).
# Regenerated 2026-12-25 for issue #72 choose_one core/accessory_optional groups.
# Regenerated 2026-12-27 for PR #107: the shared main-lift top-up is on by
# default, so under-MEV now adds the main-lift set where it has no accessory.
# Regenerated 2026-12-28 for issue #113 stage 1: the fixed path prescribes the
# slot default (seated cable leg curl) instead of the most recently trained
# variant (lying leg curls); fixture history follows the default.
GOLDEN_ROWS_SHA256 = {
    "squat": "f35a002af471d0a1f5ebd683790d334b0a6642265e20d71150d82c94573f2594",
    "hinge": "1b465ea6ed3afdfcc55fe07dd35f68623a7c95285a8a5209cf1934449c70df17",
    "bench_squat": "a67eb96e6226a56f6ae1f2fd873a90280364092e4d113f200f0785f80b88d3e9",
    "bench_hinge": "fda2c0a2169f3bcf1cbcad9eaa596da49b5fe046a04d6ca956be75d09fed13c8",
}


def history_rows_all_days() -> list[dict]:
    rows: list[dict] = []
    for day in HISTORY_DAYS:
        rows += [
            {"Date": day, "Exercise": "Safety Squat Bar", "Weight_Used": "100",
             "RIR": "2", "Reps_Done": "5"},
            # DEC-PROGRAMME-08: the bench+squat support is the competition squat, so the
            # fixture must hold its history or the session is not executable.
            {"Date": day, "Exercise": "Competition Squat", "Weight_Used": "105",
             "RIR": "2", "Reps_Done": "5"},
            {"Date": day, "Exercise": "Competition Bench Press", "Weight_Used": "80",
             "RIR": "2", "Reps_Done": "5"},
            {"Date": day, "Exercise": "Box Jumps", "Weight_Used": "0",
             "RIR": "4", "Reps_Done": "4"},
            {"Date": day, "Exercise": "Back Extension", "Weight_Used": "0",
             "RIR": "2", "Reps_Done": "12"},
            {"Date": day, "Exercise": "Ab Wheel", "Weight_Used": "0",
             "RIR": "2", "Reps_Done": "8"},
            {"Date": day, "Exercise": "Hanging Leg Raise", "Weight_Used": "0",
             "RIR": "2", "Reps_Done": "10"},
            {"Date": day, "Exercise": "Split Squat", "Weight_Used": "30",
             "RIR": "3", "Reps_Done": "8"},
            {"Date": day, "Exercise": "Dumbbell Row", "Weight_Used": "30",
             "RIR": "2", "Reps_Done": "10"},
            # DEC-KNEEFLEX-01: the knee-flexion accessory needs history to be executable and
            # to carry a double-progression load.
            {"Date": day, "Exercise": "Seated Cable Leg Curl", "Weight_Used": "30",
             "RIR": "2", "Reps_Done": "10"},
            {"Date": day, "Exercise": "Overhead Press (seated)", "Weight_Used": "40",
             "RIR": "2", "Reps_Done": "8"},
            {"Date": day, "Exercise": "Single Leg DB RDL", "Weight_Used": "20",
             "RIR": "2", "Reps_Done": "8"},
            {"Date": day, "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
             "RIR": "2", "Reps_Done": "5"},
            # DEC-PROGRAMME-12: hinge-day accessories need a starting load in the fixture.
            {"Date": day, "Exercise": "Hip Thrust", "Weight_Used": "60",
             "RIR": "2", "Reps_Done": "8"},
            {"Date": day, "Exercise": "Single Leg DB RDL", "Weight_Used": "20",
             "RIR": "2", "Reps_Done": "8"},
            {"Date": day, "Exercise": "Sumo Deadlift", "Weight_Used": "120",
             "RIR": "2", "Reps_Done": "5"},
            {"Date": day, "Exercise": "Bench Press (narrow grip)", "Weight_Used": "90",
             "RIR": "2", "Reps_Done": "5"},
            # Issue #72: the accessory_optional choose_one group needs a starting load.
            {"Date": day, "Exercise": "Dumbell Curl (alternating)", "Weight_Used": "12",
             "RIR": "2", "Reps_Done": "10"},
        ]
    return rows


def build_store():
    training = make_training(history_rows_all_days())
    store = db.Store(":memory:")
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    # These hashes pin the fixed-template path. Resolver mode is on by default now, so opt out
    # explicitly rather than relying on the historical default.
    settings_profile.save(
        store.connection,
        set_values={"resolver.enabled": False},
        effective_from="2024-01-01",
    )
    return store


@pytest.mark.python_paths
@pytest.mark.parametrize("session_type", SESSION_TYPES)
def test_golden_session_types(session_type):
    expected = yaml.safe_load(FIXTURE.read_text(encoding="utf-8"))[session_type]
    with build_store() as store:
        prescription = build_prescription(
            store.connection, for_date="2024-02-01", session_type=session_type
        )
        context = RuleContext.from_store(store.connection, end="2024-02-01")
        assert validate_references(prescription, context, store.connection) == []

    assert prescription.session_type == session_type
    assert prescription.executable is expected["executable"]
    assert prescription.fallback_level == expected["fallback_level"]
    want = expected["items"]
    assert len(prescription.items) == len(want)
    for item, target in zip(prescription.items, want, strict=True):
        assert item.exercise_id == target["exercise_id"]
        assert item.sets == target["sets"]
        assert item.reps_low == target["reps_low"]
        assert item.reps_high == target["reps_high"]
        assert item.load_kg == pytest.approx(target["load_kg"], abs=1e-9)
        assert item.load_basis == target["load_basis"]
        assert item.rir_target == target["rir_target"]
        assert item.rest_s == target["rest_s"]
        assert item.essential is target["essential"]


@pytest.mark.python_paths
@pytest.mark.parametrize("session_type", SESSION_TYPES)
def test_golden_prescription_rows_are_byte_stable(session_type):
    with build_store() as store:
        prescription = build_prescription(
            store.connection, for_date="2024-02-01", session_type=session_type
        )

    payload = json.dumps(
        prescription.as_rows(), sort_keys=True, separators=(",", ":")
    )
    assert hashlib.sha256(payload.encode()).hexdigest() == GOLDEN_ROWS_SHA256[session_type]


def test_golden_fatigue_reduction_is_gone():
    # Readiness was removed from the decision path (DEC-READINESS-25): a low sleep score no
    # longer reduces a load or changes the fallback level.
    with build_store() as store:
        prescription = build_prescription(
            store.connection, for_date="2024-02-01", session_type="hinge"
        )
    assert prescription.fallback_level == "full"
    assert not any(
        "MOD-FAT-001" in item.rationale_refs
        for item in prescription.items if item.load_kg is not None
    )
