from __future__ import annotations

import shutil
import sqlite3

import pytest

from strength_coach.store import db


def _before_0089(tmp_path):
    partial = tmp_path / "migrations-before-0089"
    partial.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.name.startswith("0089"):
            continue
        shutil.copy2(path, partial / path.name)
    return partial


def _insert(conn, override_id, day, scope, value):
    conn.execute(
        """
        INSERT INTO readiness_override
            (override_id, effective_on, scope, value, reason, source, created_at)
        VALUES (?, ?, ?, ?, 'test reason', 'user', '2026-11-01T00:00:00Z')
        """,
        (override_id, day, scope, value),
    )


def test_0089_keeps_global_rows_and_deletes_category_rows(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, _before_0089(tmp_path))
        _insert(conn, "global-1", "2026-11-01", "global", 0.62)
        _insert(conn, "category-1", "2026-11-01", "category:squat", 0.40)

        applied = db.migrate(conn)
        assert "0089" in applied

        rows = conn.execute(
            "SELECT override_id, effective_on, scope, value, reason, source, created_at "
            "FROM readiness_override ORDER BY override_id"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("global-1", "2026-11-01", "global", 0.62, "test reason", "user",
             "2026-11-01T00:00:00Z"),
        ]

        with pytest.raises(sqlite3.IntegrityError):
            _insert(conn, "category-2", "2026-11-02", "category:hinge", 0.40)

        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE readiness_override SET value = 0.9")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM readiness_override")

        index = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name = 'idx_readiness_override_date'"
        ).fetchone()
        assert index is not None
    finally:
        conn.close()
