-- 0092_drop_readiness_ack — remove the retired readiness acknowledgement.
--
-- readiness_ack recorded whether the phone explicitly accepted issuing a plan without a
-- complete readiness score. Readiness was removed on 2026-12-06 (DEC-READINESS-25): there is
-- no score, no readiness gate and therefore nothing left to acknowledge. The flag is not an
-- index, trigger or CHECK target, so SQLite drops the leaf column in place and every other
-- column and row is kept. Its 0/1 history is retired with the feature; the current iOS build
-- sends no such field.

BEGIN IMMEDIATE;

ALTER TABLE ios_issued_plan DROP COLUMN readiness_ack;

COMMIT;
