"""MOD-INJURY-001: the active-injury working-set cap (DEC-INJURY-11).

The load ceiling shortens a load and raises RIR; it never limits set count. These tests pin
the set-side lever: a lift that loads an active non-back region is capped at the configured
main-lift or accessory number, over-cap accessory volume moves to another exercise in the
same pattern, monitoring is inert, and the low back is left to MOD-BACK-001.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest
from conftest import make_training

from strength_coach.features import injury_signal
from strength_coach.prescribe import build_prescription, engine, templates
from strength_coach.prescribe.models import PrescriptionItem
from strength_coach.rules import RuleContext, load_document
from strength_coach.store import db, importer, repositories
from strength_coach.utils import exercises

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Dumbbell Row", "Weight_Used": "30",
     "RIR": "2", "Reps_Done": "10"},
    {"Date": "2024-01-01", "Exercise": "Ab Wheel", "Weight_Used": "0",
     "RIR": "2", "Reps_Done": "8"},
]

SECOND_ROW = {"Date": "2024-01-01", "Exercise": "Seated Cable Row",
              "Weight_Used": "40", "RIR": "2", "Reps_Done": "10"}


def item(exercise_id: str, sets: int, *, essential: bool = False,
         order: int = 0) -> PrescriptionItem:
    """A minimal working item; only the set count and the essential flag matter here."""
    return PrescriptionItem(
        order_index=order,
        exercise_id=exercise_id,
        sets=sets,
        reps_low=6,
        reps_high=8,
        load_kg=40.0,
        load_basis="external",
        rounding_increment_kg=2.5,
        rir_target=2,
        rest_s=90,
        essential=essential,
    )


def region(name: str, status: str, linked=(), *, label: str | None = None):
    """A RegionSignal with just the fields the cap reads."""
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
        linked_exercises=tuple(linked),
    )


def signal(*regions):
    """An InjurySignal wrapper; status/summary are display-only for the cap."""
    return injury_signal.InjurySignal(
        status="active" if regions else "unknown",
        summary="",
        regions=tuple(regions),
    )


def context() -> RuleContext:
    """The cap reads only taxonomy facts, so an empty history is enough."""
    return RuleContext(
        sets=pd.DataFrame(),
        sessions=pd.DataFrame(),
        entities=exercises.taxonomy().entities,
    )


def document_with(caps: dict[str, int] | None) -> SimpleNamespace:
    """A minimal document carrying the modifier (or not) so the threshold is config-backed."""
    if caps is None:
        return SimpleNamespace(modifiers=[])
    return SimpleNamespace(modifiers=[{
        "id": "MOD-INJURY-001",
        "params": dict(caps),
    }])


def prescribe_squat(rows):
    """Build the squat session with the row slot forced to 7 and a level-1 shoulder flare."""
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        conn = store.connection
        importer.import_export(
            conn, training, training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            conn, effective_from="2024-01-01", block_start_date="2024-01-01",
            max_session_minutes=60,
        )
        repositories.append_symptom(
            conn, logged_on="2024-01-02", timing="pre_session", region="shoulder",
            level=1,
        )
        template = templates.SessionTemplate.load("squat")
        template = replace(
            template,
            slots=tuple(
                replace(slot, sets=6) if slot.id == "accessory_row" else slot
                for slot in template.slots
            ),
        )
        return build_prescription(
            conn, for_date="2024-01-02", session_type="squat", template=template,
        )
    finally:
        store.close()


def test_caps_an_accessory_and_a_main_lift_with_the_constitution_numbers():
    items = (
        item("seated_cable_row", 7),
        item("bench_press", 6, essential=True, order=1),
    )
    out, warnings, note = engine._apply_injury_set_cap(
        context(), items, "2024-01-02", load_document(),
        signal(region("shoulder", "active", ["seated_cable_row", "bench_press"])),
    )

    assert [row.sets for row in out] == [5, 5]
    assert (note["main_lift"], note["accessory"]) == (5, 5)
    assert note["applied"] is True
    assert [row["exercise_id"] for row in note["capped"]] == [
        "seated_cable_row", "bench_press",
    ]
    assert "MOD-INJURY-001" in out[0].rationale_refs
    assert any("seated_cable_row capped at 5" in w for w in warnings)
    assert any("(main lift)" in w for w in warnings)
    # No conn/template: the accessory overage cannot be relocated and must be reported. The
    # capped main lift is never split, so its one over-cap set is reported too.
    assert note["dropped"] == [
        {"exercise_id": "seated_cable_row", "region": "shoulder", "sets": 2,
         "reason": "no build context"},
        {"exercise_id": "bench_press", "region": "shoulder", "sets": 1,
         "reason": "main-lift overage is not moved"},
    ]


def test_monitoring_does_not_cap():
    """Only a live flare is a constraint; monitoring is advisory (DEC-INJURY-07)."""
    out, warnings, note = engine._apply_injury_set_cap(
        context(), (item("seated_cable_row", 7),), "2024-01-02", load_document(),
        signal(region("shoulder", "monitoring", ["seated_cable_row"])),
    )

    assert out[0].sets == 7
    assert warnings == ()
    assert note["applied"] is False


def test_the_low_back_is_left_to_mod_back_001():
    """The back response is owned by MOD-BACK-001; a second set-side lever would double it."""
    out, warnings, _note = engine._apply_injury_set_cap(
        context(), (item("competition_squat", 8, essential=True),), "2024-01-02",
        load_document(),
        signal(region("low_back", "active", ["competition_squat"])),
    )

    assert out[0].sets == 8
    assert warnings == ()


def test_a_lift_below_the_cap_is_untouched():
    out, warnings, note = engine._apply_injury_set_cap(
        context(), (item("seated_cable_row", 5), item("ab_wheel", 3, order=1)),
        "2024-01-02", load_document(),
        signal(region("shoulder", "active", ["seated_cable_row", "ab_wheel"])),
    )

    assert [row.sets for row in out] == [5, 3]
    assert warnings == ()
    assert note["applied"] is False


def test_the_caps_are_read_from_the_constitution_not_hard_coded():
    out, _warnings, note = engine._apply_injury_set_cap(
        context(), (item("seated_cable_row", 8), item("bench_press", 8, essential=True,
                                                      order=1)),
        "2024-01-02", document_with({"main_lift": 3, "accessory": 4}),
        signal(region("shoulder", "active", ["seated_cable_row", "bench_press"])),
    )

    assert [row.sets for row in out] == [4, 3]
    assert (note["main_lift"], note["accessory"]) == (3, 4)


def test_a_document_without_the_modifier_disables_the_cap():
    out, _warnings, note = engine._apply_injury_set_cap(
        context(), (item("seated_cable_row", 7),), "2024-01-02", document_with(None),
        signal(region("shoulder", "active", ["seated_cable_row"])),
    )

    assert out[0].sets == 7
    assert note["enabled"] is False


def test_a_non_positive_cap_is_rejected():
    with pytest.raises(ValueError):
        engine._apply_injury_set_cap(
            context(), (item("seated_cable_row", 7),), "2024-01-02",
            document_with({"main_lift": 5, "accessory": 0}),
            signal(region("shoulder", "active", ["seated_cable_row"])),
        )


def test_the_engine_moves_the_excess_to_another_exercise_in_the_pattern():
    """7 row sets on a flaring shoulder become 5 + 2 on a second horizontal pull."""
    prescription = prescribe_squat(ROWS + [SECOND_ROW])

    rows = [row for row in prescription.items
            if row.exercise_id in ("dumbbell_row", "seated_cable_row")]
    by_id = {row.exercise_id: row for row in rows}
    assert by_id["dumbbell_row"].sets == 5
    assert by_id["seated_cable_row"].sets == 2
    assert "MOD-INJURY-001" in by_id["seated_cable_row"].rationale_refs
    assert prescription.notes["injury_set_cap"]["spilled"] == [{
        "exercise_id": "seated_cable_row", "from": "dumbbell_row", "sets": 2,
        "pattern": "horizontal_pull",
    }]
    assert any(
        "2 set(s) of horizontal_pull moved from dumbbell_row to seated_cable_row" in w
        for w in prescription.warnings
    )


def test_the_engine_stops_at_the_cap_and_warns_when_no_alternative_exists():
    """No other row with a real load: the cap holds and the lost volume is named."""
    prescription = prescribe_squat(ROWS)

    row = next(row for row in prescription.items if row.exercise_id == "dumbbell_row")
    assert row.sets == 5
    assert prescription.notes["injury_set_cap"]["spilled"] == []
    assert prescription.notes["injury_set_cap"]["dropped"] == [{
        "exercise_id": "dumbbell_row", "region": "shoulder", "sets": 2,
        "reason": "no other eligible exercise in the pattern",
    }]
    assert any(
        "no other eligible horizontal_pull exercise to take 2 set(s)" in w
        for w in prescription.warnings
    )
