-- 0094_server_identity — one stable identity for this server's data.
--
-- The iOS client cached exercise reference data and the exercise catalogue by address, so the
-- same server reached through Home and through the remote route looked like two servers and the
-- whole reference capture ran twice. One row gives the pairing a single identity to key its
-- caches on. The code reads or creates the row, so a restored database keeps its identity and a
-- fresh one gets a new one.

CREATE TABLE IF NOT EXISTS server_identity (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
