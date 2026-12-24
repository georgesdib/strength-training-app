-- User-configured daily wall-clock times for the app-owned background jobs.
-- Absent rows mean the code defaults; the scheduler still owns due state in scheduled_job.
CREATE TABLE scheduler_setting (
    job_key      TEXT PRIMARY KEY,
    time_of_day  TEXT NOT NULL CHECK (time_of_day GLOB '[0-2][0-9]:[0-5][0-9]'),
    updated_at   TEXT NOT NULL
);
