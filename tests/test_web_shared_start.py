"""Web shared-plan start binds the plan's execution id as the workout id (#59)."""

from __future__ import annotations

import pytest
from conftest import make_training

from strength_coach import plan_validity, workout
from strength_coach.store import db, importer, ios_devices
from strength_coach.web.server import Handler, RequestError

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Bench Press (narrow grip)", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
]


@pytest.fixture
def conn(tmp_path):
    store = db.Store(tmp_path / "coach.db")
    training = make_training(ROWS)
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    code = ios_devices.mint_pairing_code(store.connection)["code"]
    ios_devices.pair(store.connection, code=code, label="iPhone")
    store.connection.commit()
    yield store.connection
    store.close()


def _handler() -> Handler:
    return Handler.__new__(Handler)


def _published_plan(conn) -> dict:
    today = plan_validity.london_today().isoformat()
    payload = Handler._prescribe(conn, {"date": today, "session_type": "squat"})
    assert payload.get("issued_plan_id")
    assert payload.get("execution_id")
    conn.commit()
    return payload


def _workout_count(conn) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM workout_session").fetchone()[0])


def test_web_start_uses_execution_id_as_workout_id(conn):
    payload = _published_plan(conn)
    result = _handler()._workout_start_shared_plan(
        conn, payload["issued_plan_id"], {},
    )
    assert result["workout"]["workout_id"] == payload["execution_id"]
    row = conn.execute(
        "SELECT workout_id, consumed_at FROM ios_issued_plan WHERE issued_plan_id = ?",
        (payload["issued_plan_id"],),
    ).fetchone()
    assert row["workout_id"] == payload["execution_id"]
    assert row["consumed_at"] is not None


def test_phone_offline_start_then_web_start_reconciles_to_one_workout(conn):
    payload = _published_plan(conn)
    # The phone started offline under the execution id and that start synced,
    # but the plan row was not yet marked consumed when the web start arrives.
    phone = workout.start(
        conn,
        for_date=plan_validity.london_today().isoformat(),
        plan=payload,
        session_type=payload.get("session_type"),
        workout_id=payload["execution_id"],
        allow_concurrent=True,
    )
    conn.commit()
    result = _handler()._workout_start_shared_plan(
        conn, payload["issued_plan_id"], {},
    )
    assert result["workout"]["workout_id"] == phone["workout_id"]
    assert _workout_count(conn) == 1


def test_web_start_after_synced_phone_start_returns_existing(conn):
    payload = _published_plan(conn)
    phone = workout.start(
        conn,
        for_date=plan_validity.london_today().isoformat(),
        plan=payload,
        session_type=payload.get("session_type"),
        workout_id=payload["execution_id"],
        allow_concurrent=True,
    )
    conn.execute(
        "UPDATE ios_issued_plan SET consumed_at = ?, workout_id = ? "
        "WHERE issued_plan_id = ?",
        ("2026-01-01T10:00:00+00:00", phone["workout_id"],
         payload["issued_plan_id"]),
    )
    conn.commit()
    result = _handler()._workout_start_shared_plan(
        conn, payload["issued_plan_id"], {},
    )
    assert result["workout"]["workout_id"] == phone["workout_id"]
    assert _workout_count(conn) == 1


def test_web_start_of_consumed_plan_with_other_workout_still_refused(conn):
    payload = _published_plan(conn)
    other = workout.start(
        conn,
        for_date=plan_validity.london_today().isoformat(),
        plan=payload,
        session_type=payload.get("session_type"),
        allow_concurrent=True,
    )
    conn.execute(
        "UPDATE ios_issued_plan SET consumed_at = ?, workout_id = ? "
        "WHERE issued_plan_id = ?",
        ("2026-01-01T10:00:00+00:00", other["workout_id"],
         payload["issued_plan_id"]),
    )
    conn.commit()
    with pytest.raises(RequestError) as excinfo:
        _handler()._workout_start_shared_plan(conn, payload["issued_plan_id"], {})
    assert excinfo.value.status == 410
    assert _workout_count(conn) == 1  # only the unrelated workout
