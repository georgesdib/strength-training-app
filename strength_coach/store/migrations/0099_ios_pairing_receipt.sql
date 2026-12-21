-- 0099_ios_pairing_receipt — short-lived response receipt for lost pair responses.
--
-- The pair response contains the newly minted bearer token. Retain it only long enough
-- to recover a lost response; never put the plaintext pairing code or token in this table
-- outside response_json, and delete the complete receipt at expiry.

CREATE TABLE ios_pairing_receipt (
    code_hash     TEXT NOT NULL,
    operation_id  TEXT NOT NULL,
    request_hash  TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    expires_at    TEXT NOT NULL,
    PRIMARY KEY (code_hash, operation_id)
);

CREATE INDEX idx_ios_pairing_receipt_expiry
    ON ios_pairing_receipt(expires_at);
