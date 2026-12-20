-- 0095_stuck_job_recovery — bounded retries for derived analytics and cardio linking.
--
-- A timer that retries a poison-pill batch every 15/10 minutes forever turns one bad row
-- into permanent background CPU and journal noise. Analytics build state gains attempt,
-- backoff and lease fields so a failed family quarantines after a few attempts and an
-- interrupted run can be reclaimed; cardio linking gets its own small attempt table so one
-- malformed workout is skipped with the same bounded backoff and quarantine. Both are
-- operational state: they never hold training history and are safe to clear explicitly.

ALTER TABLE analytics_build ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE analytics_build ADD COLUMN next_retry_at TEXT;
ALTER TABLE analytics_build ADD COLUMN quarantine INTEGER NOT NULL DEFAULT 0;
ALTER TABLE analytics_build ADD COLUMN lease_owner TEXT;
ALTER TABLE analytics_build ADD COLUMN lease_expires_at TEXT;

CREATE TABLE cardio_link_attempt (
    external_workout_id TEXT PRIMARY KEY REFERENCES external_workout(external_workout_id),
    attempts            INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_retry_at       TEXT,
    quarantine          INTEGER NOT NULL DEFAULT 0 CHECK (quarantine IN (0, 1)),
    last_error          TEXT,
    updated_at          TEXT NOT NULL
);
