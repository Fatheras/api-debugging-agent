BEGIN;

ALTER TABLE app.runs DROP CONSTRAINT IF EXISTS runs_status_check;
ALTER TABLE app.runs ADD CONSTRAINT runs_status_check CHECK (status IN (
    'queued', 'running', 'diagnosed', 'partial', 'clarification_required',
    'candidate_ready_for_review', 'applying', 'resolved_verified', 'unresolved'
));

-- The run_ref is also the LangGraph thread ID.
CREATE TABLE IF NOT EXISTS app.investigation_threads (
    run_ref text PRIMARY KEY REFERENCES app.runs (run_ref),
    goal text NOT NULL,
    budget jsonb NOT NULL,
    remaining_active_seconds double precision NOT NULL CHECK (remaining_active_seconds >= 0),
    question_id text
);

CREATE TABLE IF NOT EXISTS app.jobs (
    job_id uuid PRIMARY KEY,
    run_ref text NOT NULL REFERENCES app.investigation_threads (run_ref),
    kind text NOT NULL CHECK (kind IN ('start', 'clarification', 'review')),
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'claimed', 'completed')),
    question_id text,
    reply text,
    operator_id text,
    approval_ref text UNIQUE REFERENCES app.approvals (approval_ref),
    operation_id text UNIQUE,
    worker_id uuid,
    claim_id uuid UNIQUE,
    queued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    claimed_at timestamptz,
    completed_at timestamptz,
    UNIQUE (run_ref, question_id),
    CHECK ((kind = 'clarification') = (question_id IS NOT NULL AND reply IS NOT NULL AND operator_id IS NOT NULL)),
    CHECK ((kind = 'review') = (approval_ref IS NOT NULL)),
    CHECK (operation_id IS NULL OR kind = 'review'),
    CHECK ((status = 'queued' AND worker_id IS NULL AND claim_id IS NULL AND claimed_at IS NULL)
        OR (status <> 'queued' AND worker_id IS NOT NULL AND claim_id IS NOT NULL AND claimed_at IS NOT NULL)),
    CHECK ((status = 'completed') = (completed_at IS NOT NULL))
);

CREATE UNIQUE INDEX IF NOT EXISTS jobs_one_active_per_run
    ON app.jobs (run_ref) WHERE status IN ('queued', 'claimed');
CREATE INDEX IF NOT EXISTS jobs_queue_order
    ON app.jobs (queued_at, job_id) WHERE status = 'queued';

COMMIT;
