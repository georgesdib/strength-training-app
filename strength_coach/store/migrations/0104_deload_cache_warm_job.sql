-- 0104_deload_cache_warm_job — seed the deload cache-warm background job.
--
-- The 01:30 Europe/London deload.cache_warm job warms today's narrow deload
-- derivation in the Rust daemon cache ahead of the 02:00 plan pre-generation
-- (issue #126 item 1). Operational state only, like the rows migration 0100
-- seeded: no calendar yet, so the first scheduler run after upgrade catches
-- it up once (a no-op while the Rust resolver is off) and then advances it to
-- the next 01:30. Existing job rows are untouched.

INSERT INTO scheduled_job (job_key) VALUES
    ('deload.cache_warm');
