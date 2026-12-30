"""0104 seeds the deload.cache_warm job row without touching existing jobs."""

from __future__ import annotations

import shutil

from strength_coach.store import db


def _before_0104(tmp_path):
    partial = tmp_path / "migrations-before-0104"
    partial.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.name.startswith("0104"):
            continue
        shutil.copy2(path, partial / path.name)
    return partial


def test_0104_seeds_warm_job_and_preserves_existing_job_state(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, _before_0104(tmp_path))
        conn.execute(
            "UPDATE scheduled_job SET calendar_at = '2026-12-31T02:00:00+00:00', "
            "last_success_at = '2026-12-30T02:00:00+00:00' "
            "WHERE job_key = 'plan.pregenerate'"
        )
        conn.commit()
        applied = db.migrate(conn)
        assert "0104" in applied
        rows = {
            str(row["job_key"]): row
            for row in conn.execute(
                "SELECT job_key, calendar_at, pending_at, last_success_at "
                "FROM scheduled_job"
            )
        }
        assert set(rows) == {
            "analytics.core",
            "cardio.link",
            "plan.pregenerate",
            "deload.cache_warm",
        }
        # Existing operational state is preserved exactly.
        assert rows["plan.pregenerate"]["calendar_at"] == "2026-12-31T02:00:00+00:00"
        assert rows["plan.pregenerate"]["last_success_at"] == "2026-12-30T02:00:00+00:00"
        # The new row has no due time: the first scheduler run catches it
        # up once, then advances it to the next 01:30 Europe/London.
        assert rows["deload.cache_warm"]["calendar_at"] is None
        assert rows["deload.cache_warm"]["pending_at"] is None
    finally:
        conn.close()
