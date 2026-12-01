BEGIN;

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS report_version integer NOT NULL DEFAULT 1 CHECK (report_version >= 1);

CREATE TABLE IF NOT EXISTS app.run_exports (
    run_ref text NOT NULL REFERENCES app.runs (run_ref),
    report_version integer NOT NULL CHECK (report_version >= 1),
    backend text NOT NULL CHECK (backend IN ('gcs')),
    bucket text NOT NULL,
    report_object_key text NOT NULL,
    report_sha256 text NOT NULL CHECK (report_sha256 ~ '^[a-f0-9]{64}$'),
    evidence_objects jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('pending', 'completed', 'failed')),
    last_error text,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    PRIMARY KEY (run_ref, report_version),
    CHECK ((status = 'completed') = (completed_at IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS run_exports_retry_idx
    ON app.run_exports (status, updated_at)
    WHERE status IN ('pending', 'failed');

COMMIT;
