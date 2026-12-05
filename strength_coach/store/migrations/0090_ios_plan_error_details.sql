-- 0090_ios_plan_error_details — structured recovery facts for a failed plan request.
--
-- A no-session failure carries per-session reasons and recovery suggestions. error_code and
-- error_message alone cannot drive the client's "no workout available" state, and rebuilding
-- the request to recover them would be wrong: the row records what happened at build time.
-- The JSON is nullable, so every existing failure row stays valid and the API payload is
-- additive; no plan, prescription or history row is touched.

BEGIN IMMEDIATE;

ALTER TABLE ios_issued_plan ADD COLUMN error_details_json TEXT;

COMMIT;
