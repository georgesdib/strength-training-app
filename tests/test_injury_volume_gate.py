"""MOD-INJURY-001: no added volume on a pattern an active injury loads directly.

The injury ceiling changes load and RIR; MOD-BACK-001 owns effort and erector dose. Neither
limits how much volume a session adds, so the budget and under-MEV used to stack sets on a
flaring pattern. These tests pin the gate: direct links block *additions* only, indirect links
stay eligible, and trimming is still allowed (DEC-INJURY-12). The compensation slot is the
third additive step and obeys the same gate (DEC-INJURY-13).
"""

from __future__ import annotations

from conftest import make_training

from strength_coach.features import injury_signal
from strength_coach.prescribe import build_prescription, engine, volume_budget
from strength_coach.store import db, importer, repositories

# Ledger key lists are YAML structural policy (issue #98 PR 4).
_MANAGED_KEYS = volume_budget.BudgetConfig.load().managed_keys
_LEDGER_KEYS = volume_budget.BudgetConfig.load().ledger_keys

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Competition Squat", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Overhead Press (seated)", "Weight_Used": "40",
     "RIR": "2", "Reps_Done": "8"},
    {"Date": "2024-01-01", "Exercise": "Dumbbell Row", "Weight_Used": "30",
     "RIR": "2", "Reps_Done": "10"},
    {"Date": "2024-01-01", "Exercise": "Ab Wheel", "Weight_Used": "0",
     "RIR": "2", "Reps_Done": "8"},
]


def region(name: str, status: str, direct=(), *, label: str | None = None):
    """A RegionSignal carrying only the field the gate reads."""
    return injury_signal.RegionSignal(
        region=name,
        label=label or name.replace("_", " ").title(),
        status=status,
        summary="",
        symptom_free_days=0,
        last_flare_on=None,
        prior_flares=0,
        window_days=28,
        required_tolerated_sessions=4,
        loaded_sessions=1,
        tolerated_sessions=0,
        unverified_sessions=0,
        irritant_exercises=(),
        direct_exercises=tuple(direct),
    )


def signal(*regions):
    return injury_signal.InjurySignal(
        status="active" if regions else "unknown", summary="", regions=tuple(regions),
    )


def prescribe_bench_squat(rows, *, shoulder_level: int | None = 1):
    """Build the bench+squat session with the weekly budget enabled."""
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        conn = store.connection
        importer.import_export(
            conn, training, training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01", block_start_date="2024-01-01",
            max_session_minutes=60, volume_budget_enabled=True,
        )
        if shoulder_level is not None:
            repositories.append_symptom(
                conn, logged_on="2024-01-02", timing="pre_session", region="shoulder",
                level=shoulder_level,
            )
        return build_prescription(
            conn, for_date="2024-01-02", session_type="bench_squat", use_resolver=False,
        )
    finally:
        store.close()


def item(prescription, exercise_id):
    return next(row for row in prescription.items if row.exercise_id == exercise_id)


def test_direct_shoulder_links_block_push_patterns_only():
    blocked = engine._active_injury_volume_keys(
        signal(region("shoulder", "active",
                      ["bench_press", "overhead_press_seated", "lateral_raise"])),
        managed_keys=_MANAGED_KEYS,
    )

    assert blocked["horizontal_push"] == "shoulder"
    assert blocked["vertical_push"] == "shoulder"
    # A row is an *indirect* shoulder link: it stays eligible for added volume.
    assert "horizontal_pull" not in blocked
    assert "vertical_pull" not in blocked


def test_monitoring_blocks_nothing():
    assert engine._active_injury_volume_keys(
        signal(region("shoulder", "monitoring", ["bench_press"])),
        managed_keys=_MANAGED_KEYS,
    ) == {}


def test_low_back_blocks_hinge_and_erector_patterns():
    """This lever adds volume, which MOD-BACK-001 never limits, so the back is included."""
    blocked = engine._active_injury_volume_keys(
        signal(region("low_back", "active",
                      ["conventional_deadlift", "back_extension"])),
        managed_keys=_MANAGED_KEYS,
    )

    assert blocked["hinge"] == "low_back"
    # erector_extension is a fixed template dose: the budget never tops it up, so the gate
    # does not need to list it (it is outside the managed keys).
    assert "erector_extension" not in blocked


def _budget_rows():
    return [{
        "index": 0,
        "item": None,
        "exercise_id": "dumbbell_row",
        "sets": 3,
        "essential": False,
        "main_lift": False,
        "rest_s": 90,
        "key": "horizontal_pull",
    }]


def test_budget_refuses_a_top_up_on_a_blocked_pattern():
    result = volume_budget.allocate_items(
        _budget_rows(),
        effective={"horizontal_pull": 10.0},
        completed={},
        future_sets=[],
        persistent={},
        config=volume_budget.BudgetConfig.load(),
        time_cap_minutes=120,
        blocked_volume={"horizontal_pull": "shoulder"},
    )

    assert result["changed"] == []
    assert result["injury_blocked"] == [
        {"key": "horizontal_pull", "region": "shoulder"}
    ]


def test_budget_still_tops_up_an_unblocked_pattern():
    result = volume_budget.allocate_items(
        _budget_rows(),
        effective={"horizontal_pull": 10.0},
        completed={},
        future_sets=[],
        persistent={},
        config=volume_budget.BudgetConfig.load(),
        time_cap_minutes=120,
    )

    assert result["changed"] == [
        # The budget's per-item accessory ceiling is 5; the row already has 3 sets.
        {"exercise_id": "dumbbell_row", "key": "horizontal_pull", "delta": 2}
    ]
    assert result["injury_blocked"] == []


def test_the_engine_withholds_volume_from_a_direct_pattern_but_not_an_indirect_one():
    prescription = prescribe_bench_squat(ROWS)

    press = item(prescription, "overhead_press_seated")
    row = item(prescription, "dumbbell_row")
    assert press.sets == 3                       # no budget top-up, no under-MEV set
    assert "MOD-VOL-002" not in press.rationale_refs
    assert "MOD-VOL-003" not in press.rationale_refs
    assert {"key": "vertical_push", "region": "shoulder"} in (
        prescription.notes["under_mev"]["injury_blocked"]
    )
    # horizontal_pull is indirect for the shoulder, so it still receives added volume.
    assert row.sets == 5
    assert "MOD-VOL-002" in row.rationale_refs
    assert any(
        w.startswith("MOD-INJURY-001:") and "vertical_push (shoulder)" in w
        for w in prescription.warnings
    )


def _compensation_rows():
    """A squat session with a filled non-essential accessory, so 9b has a donor group."""
    return [
        {"exercise_id": "ssb_squat", "sets": 5, "essential": True, "rest_s": 180,
         "key": "squat"},
        {"exercise_id": "split_squat", "sets": 3, "essential": False, "rest_s": 90,
         "key": "squat"},
    ]


def test_compensation_skips_a_blocked_receiver_and_takes_the_next():
    result = volume_budget.simulate_compensation(
        session_type="squat",
        rows=_compensation_rows(),
        completed={"squat": 10},
        effective={"squat": 10, "horizontal_push": 12, "hinge": 6.5},
        projected={"squat": 13, "horizontal_push": 10, "hinge": 5},
        config=volume_budget.BudgetConfig(
            ledger_keys=_LEDGER_KEYS, managed_keys=_MANAGED_KEYS,
            compensation_enabled=True,
        ),
        blocked_volume={"horizontal_push": "shoulder"},
    )

    assert result["status"] == "simulated"
    # The blocked press group is not a receiver; the eligible hinge slot still is.
    assert result["selected"]["group"] == "hinge"
    assert [row["group"] for row in result["candidates"]] == ["hinge"]
    assert result["injury_blocked"] == [
        {"key": "horizontal_push", "region": "shoulder"}
    ]


def test_compensation_adds_nothing_when_every_receiver_is_blocked():
    result = volume_budget.simulate_compensation(
        session_type="squat",
        rows=_compensation_rows(),
        completed={"squat": 10},
        effective={"squat": 10, "horizontal_push": 12, "hinge": 6.5},
        projected={"squat": 13, "horizontal_push": 10, "hinge": 5},
        config=volume_budget.BudgetConfig(
            ledger_keys=_LEDGER_KEYS, managed_keys=_MANAGED_KEYS,
            compensation_enabled=True,
        ),
        blocked_volume={"horizontal_push": "shoulder", "hinge": "low_back"},
    )

    assert result["status"] == "no_receiver"
    assert result["selected"] is None
    assert {row["key"] for row in result["injury_blocked"]} == {
        "horizontal_push", "hinge"
    }


def _hinge_prescription(*, shoulder_level: int | None = None):
    """A hinge session with a filled squat group, so 9b would add a bench press."""
    rows = [
        {"Date": "2026-10-26", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"}
        for _ in range(10)
    ] + [
        {"Date": "2026-10-26", "Exercise": "Dumbbell Bench Press", "Weight_Used": "20",
         "RIR": "2", "Reps_Done": "10"}
        for _ in range(2)
    ]
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        conn = store.connection
        importer.import_export(
            conn, training, training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01", block_start_date="2024-01-01",
            sessions_per_week_target=1, max_session_minutes=60,
            volume_budget_enabled=True,
        )
        if shoulder_level is not None:
            repositories.append_symptom(
                conn, logged_on="2026-10-28", timing="pre_session", region="shoulder",
                level=shoulder_level,
            )
        return build_prescription(
            conn, for_date="2026-10-29", session_type="hinge", use_resolver=False,
        )
    finally:
        store.close()


def test_the_engine_withholds_the_compensation_slot_on_a_blocked_pattern():
    prescription = _hinge_prescription(shoulder_level=1)

    assert not any(
        item.exercise_id == "dumbbell_bench_press" for item in prescription.items
    )
    note = prescription.notes["compensation"]
    assert note["status"] == "no_receiver"
    selection = note["selection"]
    assert selection["selected"] is None
    assert selection["candidates"] == []
    assert selection["injury_blocked"] == [
        {"key": "horizontal_push", "region": "shoulder"}
    ]


def test_the_engine_passes_the_injury_map_into_the_compensation_slot(monkeypatch):
    """The additive compensation step receives the same blocked-pattern map as the budget.

    This pins the wiring, not just the selector: a future call that omits `blocked_volume`
    would let `simulate_compensation` select a blocked receiver, because its gate is the map.
    """
    captured: dict = {}
    original = volume_budget.simulate_compensation

    def capture(**kwargs):
        captured.update(kwargs)
        return original(**kwargs)

    monkeypatch.setattr(volume_budget, "simulate_compensation", capture)
    prescription = _hinge_prescription(shoulder_level=1)

    assert captured["blocked_volume"] == {
        "horizontal_push": "shoulder", "vertical_push": "shoulder",
    }
    assert prescription.notes["compensation"]["status"] == "no_receiver"


def test_without_a_flare_the_same_press_is_topped_up():
    prescription = prescribe_bench_squat(ROWS, shoulder_level=None)

    press = item(prescription, "overhead_press_seated")
    assert press.sets == 4
    assert "MOD-VOL-002" in press.rationale_refs
    assert prescription.notes["under_mev"]["injury_blocked"] == []
