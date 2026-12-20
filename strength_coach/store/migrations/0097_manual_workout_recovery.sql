-- 0097_manual_workout_recovery — manual recovery of a refused issued plan (strength-app#6).
--
-- A workout the athlete performed after the server refused to start its issued plan
-- (expired, superseded, consumed by another workout, not executable, not bindable, or
-- the plan row is gone) is recovered as a real completed session under a fresh
-- workout_id. provenance distinguishes it from an ordinary issued-plan start so
-- adherence never claims a prescription comparison the recovered session cannot
-- support, while history/volume/fatigue/progression still count the training.
-- recovered_from_issued_plan_id deliberately has no foreign key: the plan_not_found
-- case recovers work whose plan row no longer exists. recovered_execution_id is the
-- refused execution's identity; the unique partial index makes a second recovery of
-- the same execution impossible at the schema level. recovery_payload_hash is the
-- canonical request hash, so a duplicate recovery with different content is an
-- explicit conflict rather than a silent second session. Existing rows are all
-- ordinary issued-plan starts and keep their data unchanged.

ALTER TABLE workout_session ADD COLUMN provenance TEXT NOT NULL DEFAULT 'issued_plan'
    CHECK (provenance IN ('issued_plan', 'manual_recovery'));
ALTER TABLE workout_session ADD COLUMN recovered_from_issued_plan_id TEXT;
ALTER TABLE workout_session ADD COLUMN recovered_execution_id TEXT;
ALTER TABLE workout_session ADD COLUMN recovery_payload_hash TEXT;

CREATE UNIQUE INDEX idx_workout_session_recovered_execution
    ON workout_session (recovered_execution_id)
    WHERE recovered_execution_id IS NOT NULL;
