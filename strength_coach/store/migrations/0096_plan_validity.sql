-- 0096_plan_validity — issued-plan validity fingerprint and origin (strength-app#5).
--
-- validity_fingerprint hashes the effective plan-affecting settings/config/generator
-- inputs for the row's for_date at issue time. A later settings/config/generator change
-- supersedes the live row instead of deleting it; rows issued before this migration keep
-- a NULL fingerprint, which the validity check treats as unprovable and supersedes on
-- first comparison. plan_origin records whether the athlete requested the plan or the
-- daily 02:00 pre-generation ensured it; existing rows were all requested.

ALTER TABLE ios_issued_plan ADD COLUMN validity_fingerprint TEXT;
ALTER TABLE ios_issued_plan ADD COLUMN plan_origin TEXT NOT NULL DEFAULT 'requested'
    CHECK (plan_origin IN ('requested', 'pregenerated'));
