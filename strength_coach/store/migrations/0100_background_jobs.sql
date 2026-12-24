-- 0100_background_jobs — durable due-state for app-owned background jobs.
--
-- The web process owns a small scheduler thread that replaces the former systemd timers
-- for cardio linking, analytics maintenance and daily plan pre-generation. The table is
-- operational state only: one row per job type, no training data, safe to clear or rebuild.
-- A trigger sets pending_at while a calendar schedule lives in calendar_at; completion is
-- guarded so a change arriving during a run is not lost.

CREATE TABLE scheduled_job (
    job_key          TEXT PRIMARY KEY,
    calendar_at      TEXT,
    pending_at       TEXT,
    pending_seq      INTEGER NOT NULL DEFAULT 0 CHECK (pending_seq >= 0),
    retry_at         TEXT,
    lease_owner      TEXT,
    lease_expires_at TEXT,
    attempt_count    INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    quarantine       INTEGER NOT NULL DEFAULT 0 CHECK (quarantine IN (0, 1)),
    last_started_at  TEXT,
    last_finished_at TEXT,
    last_success_at  TEXT,
    last_error       TEXT,
    updated_at       TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX idx_scheduled_job_due
    ON scheduled_job(calendar_at, pending_at);

INSERT INTO scheduled_job (job_key) VALUES
    ('analytics.core'),
    ('cardio.link'),
    ('plan.pregenerate');
