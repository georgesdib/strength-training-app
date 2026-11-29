"""The daily coaching cue is a pure projection of server decisions."""

from __future__ import annotations

from strength_coach.features import coaching


def _ready(**overrides):
    values = {
        "score": {
            "status": "ready",
            "score": 0.88,
            "components": [
                {"field": "sleep", "value": 4, "normalised": 0.8},
                {"field": "energy", "value": 4, "normalised": 0.8},
                {"field": "stress", "value": 4, "normalised": 0.8},
                {"field": "soreness", "value": 4, "normalised": 0.8},
            ],
        },
        "context_flags": [],
    }
    values.update(overrides)
    return values


def _plan(top_set=None, **notes):
    return {
        "top_set": top_set or {"status": "not_applicable"},
        "notes": notes,
        "issues": [],
    }


def _cue(readiness=None, plan=None, programme=None, attendance=None, week_end=None):
    return coaching.cue_for(
        on_date="2026-11-29",
        readiness=readiness if readiness is not None else _ready(),
        plan=plan,
        programme=programme,
        attendance=attendance,
        week_end=week_end,
    )


def test_missing_readiness_asks_for_it():
    cue = _cue(readiness={"known": False, "score": {"status": "unknown"}})
    assert cue["reason_code"] == "readiness_missing"


def test_partial_readiness_asks_for_the_rest():
    cue = _cue(readiness={"score": {"status": "insufficient", "components": []}})
    assert cue["reason_code"] == "readiness_partial"


def test_low_sleep_is_the_readiness_limiter():
    readiness = _ready(
        score={
            "status": "ready",
            "score": 0.62,
            "components": [
                {"field": "sleep", "value": 2, "normalised": 0.4},
                {"field": "energy", "value": 5, "normalised": 1.0},
            ],
        }
    )
    cue = _cue(readiness=readiness)
    assert cue["reason_code"] == "readiness_sleep_low"
    assert "sleep" in cue["body"].lower()


def test_low_stress_is_reported_as_stress_not_sleep():
    readiness = _ready(
        score={
            "status": "ready",
            "score": 0.7,
            "components": [
                {"field": "sleep", "value": 4, "normalised": 0.8},
                {"field": "stress", "value": 2, "normalised": 0.4},
            ],
        }
    )
    cue = _cue(readiness=readiness)
    assert cue["reason_code"] == "readiness_stress_low"
    assert "stress" in cue["body"].lower()


def test_deload_wins_over_training_cues():
    plan = _plan(top_set={"status": "applied", "top_set_load_kg": 110, "top_set_rir": 1})
    cue = _cue(plan=plan, programme={"deload": {"status": "suggested"}})
    assert cue["reason_code"] == "recover_deload"


def test_injury_signal_blocks_push():
    plan = _plan(injury_signal={"active_regions": ["low_back"]})
    cue = _cue(plan=plan)
    assert cue["reason_code"] == "recover_injury"


def test_constraint_veto_blocks_push():
    plan = {"top_set": {}, "notes": {}, "issues": ["CONSTRAINT_VETO:squat:back"]}
    cue = _cue(plan=plan)
    assert cue["reason_code"] == "recover_constraint"


def test_top_set_is_a_training_cue():
    plan = _plan(top_set={"status": "applied", "top_set_load_kg": 110, "top_set_rir": 1})
    cue = _cue(plan=plan)
    assert cue["reason_code"] == "plan_top_set"
    assert "110" in cue["body"]


def test_under_mev_adds_a_volume_push():
    plan = _plan(under_mev={"applied": True, "changes": ["quads:leg_press+1"]})
    cue = _cue(plan=plan, week_end="2026-12-06")
    assert cue["reason_code"] == "training_volume_under"
    assert "Quads" in cue["title"]
    assert cue["valid_until"] == "2026-12-06"


def test_attendance_shortfall_is_a_push_cue():
    cue = _cue(attendance={"completed": 1, "target": 3, "target_shortfall": 2})
    assert cue["reason_code"] == "training_attendance"
    assert "1 of 3" in cue["body"]


def test_nothing_to_say_returns_none():
    assert _cue() is None


def test_every_cue_fits_the_notification():
    cues = [
        _cue(readiness={"known": False, "score": {"status": "unknown"}}),
        _cue(plan=_plan(top_set={"status": "applied", "top_set_load_kg": 110, "top_set_rir": 1})),
        _cue(plan=_plan(under_mev={"applied": True, "changes": ["horizontal_push:bench+1"]})),
        _cue(attendance={"completed": 1, "target": 3, "target_shortfall": 2}),
    ]
    for cue in cues:
        assert len(cue["title"]) <= coaching.MAX_TITLE
        assert len(cue["body"]) <= coaching.MAX_BODY
