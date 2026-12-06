"""The daily coaching cue is a pure projection of server decisions."""

from __future__ import annotations

import pytest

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
    }
    values.update(overrides)
    return values


def _plan(top_set=None, **notes):
    return {
        "top_set": top_set or {"status": "not_applicable"},
        "notes": notes,
        "issues": [],
    }


ON_DATE = "2026-11-29"
PARTIAL = {"score": {"status": "insufficient", "components": []}}
MISSING = {"known": False, "score": {"status": "unknown"}}


def _cue(readiness=None, plan=None, programme=None, attendance=None, illness=False):
    return coaching.cue_for(
        on_date=ON_DATE,
        readiness=readiness if readiness is not None else _ready(),
        plan=plan,
        programme=programme,
        attendance=attendance,
        illness=illness,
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


def test_an_active_deload_wins_over_training_cues():
    plan = _plan(top_set={"status": "applied", "top_set_load_kg": 110, "top_set_rir": 1})
    cue = _cue(plan=plan, programme={"deload": {"status": "active"}})
    assert cue["reason_code"] == "recover_deload"


def test_a_plan_note_confirms_an_applied_deload():
    plan = _plan(deload={"trigger": "reactive", "reason": "two flaring sessions"})
    assert _cue(plan=plan)["reason_code"] == "recover_deload"


def test_a_suggested_deload_is_not_described_as_implemented():
    # "suggested" is a due decision the athlete has not accepted; the AFC review nudge owns
    # that question. The cue must not claim the plan is already backing off.
    assert _cue(programme={"deload": {"status": "suggested"}}) is None


def test_a_failed_deload_evaluation_withholds_a_training_push():
    plan = _plan(top_set={"status": "applied", "top_set_load_kg": 110, "top_set_rir": 1})
    cue = _cue(
        plan=plan,
        programme={"deload": {"status": "none", "evaluation": {"status": "failed"}}},
    )
    assert cue["reason_code"] == "deload_evaluation_failed"


@pytest.mark.parametrize("readiness", [PARTIAL, MISSING], ids=["partial", "missing"])
def test_safety_precedes_readiness_completeness(readiness):
    cases = [
        (
            "illness",
            readiness,
            _plan(),
            {},
            "recover_illness",
        ),
        (
            "injury",
            readiness,
            _plan(injury_signal={"active_regions": ["low_back"]}),
            {},
            "recover_injury",
        ),
        ("back_flare", readiness, _plan(back_flare=True), {}, "recover_injury"),
        (
            "constraint",
            readiness,
            {"top_set": {}, "notes": {}, "issues": ["CONSTRAINT_VETO:squat:back"]},
            {},
            "recover_constraint",
        ),
        ("deload", readiness, _plan(), {"deload": {"status": "active"}}, "recover_deload"),
        (
            "deload_check",
            readiness,
            _plan(),
            {"deload": {"status": "none", "evaluation": {"status": "failed"}}},
            "deload_evaluation_failed",
        ),
    ]
    for name, ready, plan, programme, expected in cases:
        cue = _cue(
            readiness=ready, plan=plan, programme=programme, illness=(name == "illness")
        )
        assert cue is not None, name
        assert cue["reason_code"] == expected, name


def test_safety_precedes_a_session_in_progress():
    plan = _plan(injury_signal={"active_regions": ["low_back"]})
    cue = coaching.cue_for(
        on_date=ON_DATE,
        readiness=_ready(),
        plan=plan,
        programme={},
        active_session=True,
    )
    assert cue["reason_code"] == "recover_injury"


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
    cue = _cue(plan=plan)
    assert cue["reason_code"] == "training_volume_under"
    assert "Quads" in cue["title"]
    # The wording names today's plan, so it is true for today only and must not be reused.
    assert cue["valid_until"] == ON_DATE


def test_attendance_shortfall_is_a_push_cue():
    cue = _cue(attendance={"completed": 1, "target": 3, "target_shortfall": 2})
    assert cue["reason_code"] == "training_attendance"
    assert "1 of 3" in cue["body"]
    # The counts change as the week goes on; later reminders must not repeat them.
    assert cue["valid_until"] == ON_DATE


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
