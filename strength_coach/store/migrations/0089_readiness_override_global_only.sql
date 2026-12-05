-- 0089_readiness_override_global_only — the readiness override is one global value per day.
--
-- The per-pattern (`category:<name>`) scope was removed from the product on 2026-11-28. It
-- only ever duplicated the computed score, and the vocabulary behind it existed for no other
-- consumer once the per-category score map was deleted with it.
--
-- SQLite cannot alter a CHECK constraint in place, so the table is rebuilt. Owner-approved
-- (2026-11-28): rows with a non-global scope are DELETED rather than preserved. There were 0
-- such rows on the live database, so the copy is a no-op there; the delete is recorded here
-- because it is a deliberate deviation from the "migrations preserve all data" rule.
--
-- Every surviving row keeps its original override_id, effective_on, value, reason, source and
-- created_at. Append-only triggers and the read index are recreated on the new table.

CREATE TABLE readiness_override_v2 (
    override_id  TEXT    PRIMARY KEY,
    effective_on TEXT    NOT NULL,
    scope        TEXT    NOT NULL CHECK (scope = 'global'),
    value        REAL    NOT NULL CHECK (value BETWEEN 0.0 AND 1.0),
    reason       TEXT    NOT NULL,
    source       TEXT    NOT NULL DEFAULT 'user',
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

INSERT INTO readiness_override_v2
    (override_id, effective_on, scope, value, reason, source, created_at)
SELECT override_id, effective_on, scope, value, reason, source, created_at
  FROM readiness_override
 WHERE scope = 'global';

DROP TABLE readiness_override;
ALTER TABLE readiness_override_v2 RENAME TO readiness_override;

CREATE INDEX idx_readiness_override_date
    ON readiness_override(effective_on, scope, created_at);

CREATE TRIGGER readiness_override_no_update BEFORE UPDATE ON readiness_override
BEGIN SELECT RAISE(ABORT, 'append-only: readiness_override rows cannot be updated'); END;
CREATE TRIGGER readiness_override_no_delete BEFORE DELETE ON readiness_override
BEGIN SELECT RAISE(ABORT, 'append-only: readiness_override rows cannot be deleted'); END;
