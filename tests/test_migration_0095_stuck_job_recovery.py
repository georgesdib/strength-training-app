"""0095 adds recoverable retry state without touching existing analytics or cardio rows."""

from __future__ import annotations

import shutil

from strength_coach.store import db


def _before_0095(tmp_path):
    partial = tmp_path / "migrations-before-0095"
    partial.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.name.startswith("0095"):
            continue
        shutil.copy2(path, partial / path.name)
    return partial


def test_0095_preserves_analytics_build_and_adds_cardio_attempts(tmp_path):
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, _before_0095(tmp_path))
        conn.execute(
            "INSERT INTO analytics_build (family, method_version, dependency_fingerprint, "
            " status, processed_revision, source_revision, last_error) "
            "VALUES ('probe_family', '1.0.0', 'fingerprint', 'failed', 2, 5, 'boom')"
        )
        conn.execute(
            "INSERT INTO external_workout (external_workout_id, external_key, origin, "
            " activity_type, started_at, ended_at, duration_s, source_name, imported_at) "
            "VALUES ('workout-1', zeroblob(16), 'healthkit', "
            " 'HKWorkoutActivityTypeTraditionalStrengthTraining', "
            " '2026-01-01T10:00:00Z', '2026-01-01T11:00:00Z', 3600, 'iPhone', "
            " '2026-01-01T12:00:00Z')"
        )

        applied = db.migrate(conn)
        assert "0095" in applied

        row = conn.execute(
            "SELECT status, processed_revision, source_revision, last_error, attempt_count, "
            "       next_retry_at, quarantine, lease_owner, lease_expires_at "
            "FROM analytics_build WHERE family = 'probe_family'"
        ).fetchone()
        assert tuple(row) == ("failed", 2, 5, "boom", 0, None, 0, None, None)

        columns = {
            str(item["name"])
            for item in conn.execute("PRAGMA table_info(cardio_link_attempt)")
        }
        assert columns == {
            "external_workout_id", "attempts", "next_retry_at", "quarantine",
            "last_error", "updated_at",
        }
        conn.execute(
            "INSERT INTO cardio_link_attempt (external_workout_id, attempts, updated_at) "
            "VALUES ('workout-1', 1, '2026-01-01T12:00:00Z')"
        )
        assert conn.execute(
            "SELECT attempts FROM cardio_link_attempt WHERE external_workout_id = 'workout-1'"
        ).fetchone()[0] == 1
    finally:
        conn.close()
