BEGIN;

CREATE TABLE IF NOT EXISTS app.console_requests (
    operator_id text NOT NULL,
    request_key_hash text NOT NULL CHECK (request_key_hash ~ '^[a-f0-9]{64}$'),
    request_fingerprint text NOT NULL CHECK (request_fingerprint ~ '^[a-f0-9]{64}$'),
    response jsonb,
    PRIMARY KEY (operator_id, request_key_hash)
);

COMMIT;
