-- 0102_drop_high_intensity_exposure — retire the manual exposure ledger.
--
-- The high-intensity guard is now derived from logged RIR-0 sets on primary compounds, so the
-- table is no longer written or read. The table is empty in the owner's database; dropping it
-- removes the dead schema and its append-only triggers. The training sets themselves are the
-- authoritative record and are untouched.

BEGIN IMMEDIATE;

DROP TABLE high_intensity_exposure;

COMMIT;
