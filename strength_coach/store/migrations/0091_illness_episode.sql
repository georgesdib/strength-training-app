-- 0091_illness_episode — illness is an episode, not a daily checkbox.
--
-- The old readiness_context table held six display-only flags, one row per date. Only illness
-- ever changed a behaviour (the coaching cue), and a per-date flag is the wrong shape for it:
-- it silently "ends" at midnight. This migration promotes illness to an append-only episode
-- (start/end events), backfills the recorded illness dates as one-day episodes, and removes
-- the rest of the flags. The quick-readiness presets are gone, so readiness_entry no longer
-- accepts or stores source='preset'; historical preset rows become ordinary manual readings
-- before the constraint tightens. Nothing else is touched.

BEGIN IMMEDIATE;

CREATE TABLE illness_event (
    event_id   TEXT    PRIMARY KEY,
    on_date    TEXT    NOT NULL,
    kind       TEXT    NOT NULL CHECK (kind IN ('start', 'end')),
    note       TEXT,
    created_at TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX idx_illness_event_date ON illness_event(on_date, created_at);
CREATE TRIGGER illness_event_no_update BEFORE UPDATE ON illness_event
BEGIN SELECT RAISE(ABORT, 'append-only: illness_event rows cannot be updated'); END;
CREATE TRIGGER illness_event_no_delete BEFORE DELETE ON illness_event
BEGIN SELECT RAISE(ABORT, 'append-only: illness_event rows cannot be deleted'); END;

-- One recorded day of illness becomes a start and a next-day end: the evidence covers the
-- day it was logged, not an unknown longer episode.
INSERT INTO illness_event (event_id, on_date, kind, note, created_at)
SELECT lower(hex(randomblob(16))), on_date, 'start',
       COALESCE(note, 'backfilled from readiness_context'), created_at
  FROM (SELECT DISTINCT on_date, note, created_at FROM readiness_context WHERE flag = 'illness');
INSERT INTO illness_event (event_id, on_date, kind, note, created_at)
SELECT lower(hex(randomblob(16))), date(on_date, '+1 day'), 'end',
       COALESCE(note, 'backfilled from readiness_context'), created_at
  FROM (SELECT DISTINCT on_date, note, created_at FROM readiness_context WHERE flag = 'illness');

CREATE TABLE readiness_entry_new (
    entry_id    TEXT PRIMARY KEY,
    on_date     TEXT NOT NULL,
    field       TEXT NOT NULL,
    value       REAL NOT NULL,
    source      TEXT NOT NULL CHECK (source IN ('manual', 'import')),
    recorded_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    note        TEXT
);
INSERT INTO readiness_entry_new (
    entry_id, on_date, field, value, source, recorded_at, note
)
SELECT entry_id, on_date, field, value,
       CASE WHEN source = 'preset' THEN 'manual' ELSE source END,
       recorded_at, note
  FROM readiness_entry;
DROP TABLE readiness_entry;
ALTER TABLE readiness_entry_new RENAME TO readiness_entry;
CREATE INDEX idx_readiness_entry_date ON readiness_entry(on_date, field, recorded_at);
CREATE TRIGGER readiness_entry_no_update BEFORE UPDATE ON readiness_entry
BEGIN SELECT RAISE(ABORT, 'append-only: readiness_entry rows cannot be updated'); END;
CREATE TRIGGER readiness_entry_no_delete BEFORE DELETE ON readiness_entry
BEGIN SELECT RAISE(ABORT, 'append-only: readiness_entry rows cannot be deleted'); END;

DROP TABLE readiness_context;

COMMIT;
