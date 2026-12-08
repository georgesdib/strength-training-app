"""Migration 0093 — the retired settlement column is dropped.

A level-1 reading is now always a flare; the 0 row is the only settlement (DEC-SYMPTOM-08).
"""

from __future__ import annotations

import shutil

from strength_coach.store import db


def _before_0093(tmp_path):
    source = db.MIGRATIONS_DIR
    partial = tmp_path / "migrations"
    partial.mkdir()
    for path in sorted(source.glob("*.sql")):
        if path.name.startswith("0093"):
            continue
        shutil.copy2(path, partial / path.name)
    return partial


def test_drops_settled_column_and_keeps_the_reading(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, _before_0093(tmp_path))
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(symptom_log)")}
        assert "settled_within_48h" in columns
        conn.execute(
            "INSERT INTO symptom_log (logged_on, timing, region, level, settled_within_48h, note) "
            "VALUES ('2024-01-25', 'pre_session', 'low_back', 1, 0, 'old row')"
        )

        assert db.migrate(conn) == ["0093"]

        columns = {row["name"] for row in conn.execute("PRAGMA table_info(symptom_log)")}
        assert "settled_within_48h" not in columns
        row = dict(conn.execute("SELECT * FROM symptom_log").fetchone())
        assert row["level"] == 1
        assert row["region"] == "low_back"
        assert row["note"] == "old row"
    finally:
        conn.close()
