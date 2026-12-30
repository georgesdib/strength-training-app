"""0103 adds the per-job enable flag without touching existing settings rows."""

from __future__ import annotations

import shutil
import sqlite3

import pytest

from strength_coach.store import db


def _before_0103(tmp_path):
    partial = tmp_path / "migrations-before-0103"
    partial.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.name.startswith("0103"):
            continue
        shutil.copy2(path, partial / path.name)
    return partial


def test_0103_preserves_scheduler_settings_and_defaults_to_enabled(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, _before_0103(tmp_path))
        conn.execute(
            "INSERT INTO scheduler_setting (job_key, time_of_day, updated_at) "
            "VALUES ('analytics.core', '04:45', '2026-12-24T00:00:00+00:00')"
        )
        applied = db.migrate(conn)
        assert "0103" in applied
        row = conn.execute(
            "SELECT time_of_day, enabled FROM scheduler_setting "
            "WHERE job_key = 'analytics.core'"
        ).fetchone()
        assert tuple(row) == ("04:45", 1)
        columns = {
            str(item["name"])
            for item in conn.execute("PRAGMA table_info(scheduler_setting)")
        }
        assert columns == {"job_key", "time_of_day", "updated_at", "enabled"}
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE scheduler_setting SET enabled = 2")
    finally:
        conn.close()
