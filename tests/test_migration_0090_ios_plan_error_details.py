"""0090 adds a nullable structured-failure column without touching existing plan rows."""

from __future__ import annotations

import json
import shutil

from strength_coach.store import db


def _before_0090(tmp_path):
    partial = tmp_path / "migrations-before-0090"
    partial.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.name.startswith("0090"):
            continue
        shutil.copy2(path, partial / path.name)
    return partial


def _insert_device_and_failure(conn):
    conn.execute(
        "INSERT INTO ios_device (device_id, label, token_hash, created_at) "
        "VALUES ('device-1', 'iPhone', 'hash', '2026-12-05T10:00:00Z')"
    )
    conn.execute(
        """
        INSERT INTO ios_issued_plan
            (issued_plan_id, device_id, status, requested_session_type, settings_json,
             build_inputs_json, for_date, created_at, request_expires_at,
             pairing_device_id, error_code, error_message, finished_at)
        VALUES ('plan-1', 'device-1', 'error', 'auto', '{}', '{}', '2026-12-05',
                '2026-12-05T10:00:00Z', '2026-12-05T11:00:00Z', 'device-1',
                'no_session_available', 'no session type is available',
                '2026-12-05T10:00:01Z')
        """
    )


def test_0090_preserves_a_failed_row_and_adds_nullable_details(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, _before_0090(tmp_path))
        _insert_device_and_failure(conn)

        applied = db.migrate(conn)
        assert "0090" in applied

        columns = {
            str(row["name"]) for row in conn.execute("PRAGMA table_info(ios_issued_plan)")
        }
        assert "error_details_json" in columns

        row = conn.execute(
            "SELECT status, error_code, error_message, error_details_json "
            "FROM ios_issued_plan WHERE issued_plan_id = 'plan-1'"
        ).fetchone()
        assert tuple(row) == (
            "error", "no_session_available", "no session type is available", None,
        )

        # The new column accepts the structured recovery facts the worker writes.
        conn.execute(
            "UPDATE ios_issued_plan SET error_details_json = ? "
            "WHERE issued_plan_id = 'plan-1'",
            ('{"reasons": {"squat": "blocked"}, "suggestions": []}',),
        )
        details = conn.execute(
            "SELECT error_details_json FROM ios_issued_plan "
            "WHERE issued_plan_id = 'plan-1'"
        ).fetchone()[0]
        assert json.loads(details) == {"reasons": {"squat": "blocked"}, "suggestions": []}
    finally:
        conn.close()
