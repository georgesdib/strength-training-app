"""Migration 0092 — the retired readiness acknowledgement column is dropped.

readiness_ack stopped storing anything when readiness was removed (DEC-READINESS-25). The
migration drops the leaf column in place, so every other column and row must survive.
"""

from __future__ import annotations

import shutil

from strength_coach.store import db


def _before_0092(tmp_path):
    source = db.MIGRATIONS_DIR
    partial = tmp_path / "migrations"
    partial.mkdir()
    for path in sorted(source.glob("*.sql")):
        if path.name.startswith("0092"):
            continue
        shutil.copy2(path, partial / path.name)
    return partial


def _columns(conn):
    return {row["name"] for row in conn.execute("PRAGMA table_info(ios_issued_plan)")}


def test_drops_readiness_ack_and_keeps_every_other_column_and_row(tmp_path):
    migrations = _before_0092(tmp_path)
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, migrations)
        assert "readiness_ack" in _columns(conn)
        conn.execute(
            "INSERT INTO ios_device (device_id, label, token_hash, created_at) "
            "VALUES ('device-a', 'iPhone', 'hash-a', '2026-01-02T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO ios_issued_plan "
            "(issued_plan_id, device_id, requested_session_type, for_date, created_at, "
            " request_expires_at, readiness_ack) "
            "VALUES ('plan-1', 'device-a', 'auto', '2026-01-02', "
            "        '2026-01-02T08:00:00+00:00', '2026-01-02T09:00:00+00:00', 1)"
        )

        assert db.migrate(conn) == ["0092"]

        assert "readiness_ack" not in _columns(conn)
        row = dict(
            conn.execute(
                "SELECT * FROM ios_issued_plan WHERE issued_plan_id = 'plan-1'"
            ).fetchone()
        )
        assert row["device_id"] == "device-a"
        assert row["status"] == "queued"
        assert row["requested_session_type"] == "auto"
        assert row["for_date"] == "2026-01-02"
        assert row["request_expires_at"] == "2026-01-02T09:00:00+00:00"

        # The live-row uniqueness and queue indexes survive the column drop.
        indexes = {
            row["name"]
            for row in conn.execute("PRAGMA index_list(ios_issued_plan)")
        }
        assert "idx_ios_issued_plan_live" in indexes
        assert "idx_ios_issued_plan_queue" in indexes
    finally:
        conn.close()
