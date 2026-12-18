-- 0093_drop_symptom_settled — a level-1 reading is always a flare.
--
-- settled_within_48h let a level-1 reading be dismissed as already settling. It could only be
-- answered retrospectively, so in live logging it was always unknown -- which meant "not
-- settled" -- and a later level-0 row already ends a flare. Level 1 now always counts as a
-- mild flare with an effort-only response (DEC-SYMPTOM-07/08). The column is a leaf (no index,
-- CHECK or trigger references it), so SQLite drops it in place and every other row is kept.

BEGIN IMMEDIATE;

ALTER TABLE symptom_log DROP COLUMN settled_within_48h;

COMMIT;
