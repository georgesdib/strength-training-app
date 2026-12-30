-- Per-job enable switch for automatic background-job runs.
-- Absent rows stay enabled; the scheduler still owns due state in scheduled_job.
ALTER TABLE scheduler_setting ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1
    CHECK (enabled IN (0, 1));
