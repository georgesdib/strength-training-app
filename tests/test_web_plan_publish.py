"""Web prescribe publishing: consumed days and what-if builds never churn the phone plan."""

from __future__ import annotations

import json

import pytest
from conftest import make_training

from strength_coach import plan_validity
from strength_coach.store import db, importer, ios_devices
from strength_coach.web import plan_amendments
from strength_coach.web.server import Handler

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


def _today() -> str:
    return plan_validity.london_today().isoformat()


def _live_rows(conn) -> list:
    return conn.execute(
        "SELECT * FROM ios_issued_plan WHERE status = 'ready' "
        "AND consumed_at IS NULL AND superseded_at IS NULL"
    ).fetchall()


def test_default_web_build_publishes_and_records_build_inputs(conn):
    payload = Handler._prescribe(conn, {"date": _today(), "session_type": "squat"})
    assert payload.get("issued_plan_id")
    rows = _live_rows(conn)
    assert len(rows) == 1
    build_inputs = json.loads(rows[0]["build_inputs_json"])
    assert build_inputs["requested_session_type"] == "squat"
    assert build_inputs["session_type"] == "squat"
    assert build_inputs["minimum_session"] is False
    settings = json.loads(rows[0]["settings_json"])
    assert settings["session_type"] == "squat"
    assert settings["minimum_session"] is False


def test_override_web_build_does_not_supersede_phone_plan(conn):
    first = Handler._prescribe(conn, {"date": _today(), "session_type": "squat"})
    assert first.get("issued_plan_id")
    what_if = Handler._prescribe(conn, {
        "date": _today(), "session_type": "squat",
        "minimum_session": True, "target_minutes": 30,
    })
    assert what_if["items"]
    assert not what_if.get("issued_plan_id")
    rows = _live_rows(conn)
    assert len(rows) == 1
    assert rows[0]["issued_plan_id"] == first["issued_plan_id"]


def test_web_build_does_not_resurrect_a_consumed_day(conn):
    first = Handler._prescribe(conn, {"date": _today(), "session_type": "squat"})
    assert first.get("issued_plan_id")
    conn.execute(
        "UPDATE ios_issued_plan SET consumed_at = ? WHERE issued_plan_id = ?",
        ("2026-01-01T10:00:00+00:00", first["issued_plan_id"]),
    )
    conn.commit()
    again = Handler._prescribe(conn, {"date": _today(), "session_type": "squat"})
    assert again["items"]
    assert not again.get("issued_plan_id")
    assert _live_rows(conn) == []


def test_publish_web_plan_refuses_consumed_day_directly(conn):
    plan = {"for_date": _today(), "session_type": "squat", "items": []}
    issued = plan_amendments.publish_web_plan(
        conn, plan, requested_session_type="squat",
        build_inputs={"minimum_session": False},
    )
    assert issued is not None
    conn.execute(
        "UPDATE ios_issued_plan SET consumed_at = ? WHERE issued_plan_id = ?",
        ("2026-01-01T10:00:00+00:00", issued["issued_plan_id"]),
    )
    conn.commit()
    assert plan_amendments.publish_web_plan(
        conn, plan, requested_session_type="squat",
    ) is None
    assert _live_rows(conn) == []
