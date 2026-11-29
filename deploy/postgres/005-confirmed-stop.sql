BEGIN;

ALTER TABLE app.jobs
    ADD COLUMN IF NOT EXISTS worker_pid integer CHECK (worker_pid > 0),
    ADD COLUMN IF NOT EXISTS recovery_error text;
ALTER TABLE app.investigation_threads
    ADD COLUMN IF NOT EXISTS reservations jsonb;
ALTER TABLE app.operations
    ADD COLUMN IF NOT EXISTS verification_deadline timestamptz,
    ADD COLUMN IF NOT EXISTS verification_http_limit integer,
    ADD COLUMN IF NOT EXISTS verification_timeout double precision,
    ADD COLUMN IF NOT EXISTS verification_requests integer NOT NULL DEFAULT 0 CHECK (verification_requests >= 0);

CREATE TABLE IF NOT EXISTS app.job_recoveries (
    claim_id uuid PRIMARY KEY,
    job_id uuid NOT NULL REFERENCES app.jobs (job_id),
    worker_id uuid NOT NULL,
    worker_pid integer,
    claimed_at timestamptz NOT NULL,
    operator_id text NOT NULL,
    confirmed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

COMMIT;
