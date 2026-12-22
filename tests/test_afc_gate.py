"""AFC-5a rolling gate: count-only, read-only and bounded to the H0 yield gate."""

from __future__ import annotations

import datetime as dt

from strength_coach import workout
from strength_coach.features import afc_gate, reviews
from strength_coach.store import db


def _session(conn, day: str, exercise_id: str, session_type: str) -> str:
    plan = {
        "for_date": day,
        "session_type": session_type,
        "items": [{
            "exercise_id": exercise_id,
            "sets": 3,
            "reps_low": 5,
            "reps_high": 5,
            "load_kg": 100,
            "rir_target": 2,
        }],
    }
    started = workout.start(conn, for_date=day, plan=plan)
    for _ in range(3):
        workout.add_set(
            conn, started["workout_id"], exercise_id=exercise_id,
            load_kg=100, reps=5, rir=2,
        )
    workout.end(conn, started["workout_id"], session_rpe=7, duration_min=45)
    return started["workout_id"]


def _seed(conn, counts: dict[str, int], *, start: dt.date) -> None:
    day = start
    for exercise_id, session_type in (
        ("trap_bar_deadlift", "hinge"),
        ("competition_squat", "squat"),
        ("bench_press", "bench_squat"),
    ):
        for _ in range(counts.get(exercise_id, 0)):
            _session(conn, day.isoformat(), exercise_id, session_type)
            day += dt.timedelta(days=3)


def test_afc5a_gate_reports_counts_without_outcome_metrics():
    with db.Store(":memory:") as store:
        conn = store.connection
        start = dt.date(2024, 1, 15)
        _seed(conn, {"trap_bar_deadlift": 8, "competition_squat": 12}, start=start)
        _session(conn, "2024-03-20", "seated_cable_row", "hinge")
        gate = afc_gate.status(conn, on_date="2024-04-01")

    assert gate["window_start"] == "2024-01-08"
    assert gate["window_end"] == "2024-04-01"
    assert gate["eligible_sessions"] == 20
    assert gate["base_comparable_sessions"] == 21
    assert gate["without_main_lift"] == 1
    assert gate["excluded"]["no_main_lift"] == 1
    assert gate["best_lift"]["exercise_id"] == "competition_squat"
    assert gate["best_lift"]["sessions"] == 12
    assert gate["met"] is True
    assert set(gate) == {
        "as_of", "window_start", "window_end", "met", "eligible_sessions",
        "required_sessions", "base_comparable_sessions", "without_main_lift",
        "required_lift_sessions", "best_lift", "excluded",
    }


def test_afc5a_gate_needs_both_twenty_sessions_and_eight_for_one_lift():
    with db.Store(":memory:") as store:
        conn = store.connection
        start = dt.date(2024, 1, 15)
        _seed(conn, {
            "trap_bar_deadlift": 7, "competition_squat": 7, "bench_press": 6,
        }, start=start)
        before = afc_gate.status(conn, on_date="2024-04-01")
        assert before["eligible_sessions"] == 20
        assert before["best_lift"]["sessions"] == 7
        assert before["met"] is False

        _session(conn, "2024-03-31", "trap_bar_deadlift", "hinge")
        after = afc_gate.status(conn, on_date="2024-04-01")
        assert after["eligible_sessions"] == 21
        assert after["best_lift"]["exercise_id"] == "trap_bar_deadlift"
        assert after["best_lift"]["sessions"] == 8
        assert after["met"] is True


def test_review_task_exposes_only_gate_state():
    with db.Store(":memory:") as store:
        conn = store.connection
        waiting = next(
            task for task in reviews.status(conn, "2024-04-01")["tasks"]
            if task["key"] == "afc_5a_historical"
        )
        assert waiting["status"] == "waiting"
        assert waiting["periodic"] is False
        assert waiting["details"]["gate"]["met"] is False

        _seed(conn, {"trap_bar_deadlift": 8, "competition_squat": 12},
              start=dt.date(2024, 1, 15))
        met = next(
            task for task in reviews.status(conn, "2024-04-01")["tasks"]
            if task["key"] == "afc_5a_historical"
        )
        assert met["status"] == "attention"
        assert met["details"]["gate"]["met"] is True
        assert "Gate met" in met["summary"]
