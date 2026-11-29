-- Apply as the database owner.
BEGIN;
CREATE SCHEMA IF NOT EXISTS app;
REVOKE ALL ON SCHEMA app FROM PUBLIC;
SET LOCAL search_path TO pg_catalog, app, public;

CREATE TABLE IF NOT EXISTS app.integrations (
    integration_ref text PRIMARY KEY,
    authorized_scope text NOT NULL,
    fixture text NOT NULL CHECK (fixture IN ('events', 'pagination', 'version')),
    fixture_version text NOT NULL,
    seed integer NOT NULL,
    required_api_version text NOT NULL CHECK (required_api_version IN ('v1', 'v2')),
    expected_event text CHECK (expected_event IS NULL OR expected_event IN ('customer.created', 'customer.updated')),
    config jsonb NOT NULL,
    config_seq bigint NOT NULL DEFAULT 1 CHECK (config_seq >= 1),
    config_revision text NOT NULL CHECK (config_revision ~ '^[a-f0-9]{64}$'),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS app.integration_revisions (
    integration_ref text NOT NULL REFERENCES app.integrations (integration_ref),
    config_seq bigint NOT NULL CHECK (config_seq >= 1),
    config_revision text NOT NULL CHECK (config_revision ~ '^[a-f0-9]{64}$'),
    fixture_version text NOT NULL,
    config jsonb NOT NULL,
    source_operation_id text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (integration_ref, config_revision),
    UNIQUE (integration_ref, config_seq)
);

CREATE TABLE IF NOT EXISTS app.runs (
    run_ref text PRIMARY KEY,
    integration_ref text NOT NULL REFERENCES app.integrations (integration_ref),
    authorized_scope text NOT NULL,
    corpus_snapshot_id text NOT NULL CHECK (corpus_snapshot_id ~ '^[a-f0-9]{64}$'),
    model_id text NOT NULL,
    fixture text NOT NULL CHECK (fixture IN ('events', 'pagination', 'version')),
    baseline_revision text NOT NULL CHECK (baseline_revision ~ '^[a-f0-9]{64}$'),
    required_api_version text NOT NULL CHECK (required_api_version IN ('v1', 'v2')),
    expected_event text CHECK (expected_event IS NULL OR expected_event IN ('customer.created', 'customer.updated')),
    status text NOT NULL CHECK (status IN (
        'diagnosed', 'partial', 'clarification_required', 'candidate_ready_for_review',
        'applying', 'resolved_verified', 'unresolved'
    )),
    terminal_reason text NOT NULL,
    summary text NOT NULL,
    diagnosis_explanation text NOT NULL,
    report jsonb NOT NULL,
    resolved_revision text CHECK (resolved_revision IS NULL OR resolved_revision ~ '^[a-f0-9]{64}$'),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS app.proposals (
    proposal_ref text NOT NULL,
    proposal_revision integer NOT NULL CHECK (proposal_revision >= 1),
    run_ref text NOT NULL REFERENCES app.runs (run_ref),
    integration_ref text NOT NULL REFERENCES app.integrations (integration_ref),
    authorized_scope text NOT NULL,
    corpus_snapshot_id text NOT NULL CHECK (corpus_snapshot_id ~ '^[a-f0-9]{64}$'),
    baseline_revision text NOT NULL CHECK (baseline_revision ~ '^[a-f0-9]{64}$'),
    fixture_version text NOT NULL,
    candidate_fingerprint text NOT NULL CHECK (candidate_fingerprint ~ '^[a-f0-9]{64}$'),
    candidate_config jsonb NOT NULL,
    diff jsonb NOT NULL,
    evidence_refs jsonb NOT NULL,
    citations jsonb NOT NULL,
    trial_ref text NOT NULL,
    trial_result jsonb NOT NULL,
    explanation text NOT NULL,
    expected_effect text NOT NULL,
    proposal_fingerprint text NOT NULL CHECK (proposal_fingerprint ~ '^[a-f0-9]{64}$'),
    status text NOT NULL CHECK (status IN (
        'pending_review', 'approved', 'rejected', 'stale', 'applied', 'verified', 'failed_verification'
    )),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (proposal_ref, proposal_revision)
);

CREATE INDEX IF NOT EXISTS proposals_integration_status_idx
    ON app.proposals (integration_ref, status, created_at DESC);

CREATE TABLE IF NOT EXISTS app.approvals (
    approval_ref text PRIMARY KEY,
    proposal_ref text NOT NULL,
    proposal_revision integer NOT NULL,
    proposal_fingerprint text NOT NULL CHECK (proposal_fingerprint ~ '^[a-f0-9]{64}$'),
    candidate_fingerprint text NOT NULL CHECK (candidate_fingerprint ~ '^[a-f0-9]{64}$'),
    baseline_revision text NOT NULL CHECK (baseline_revision ~ '^[a-f0-9]{64}$'),
    integration_ref text NOT NULL REFERENCES app.integrations (integration_ref),
    authorized_scope text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('approved', 'rejected')),
    operator_id text NOT NULL,
    reason text,
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (proposal_ref, proposal_revision),
    FOREIGN KEY (proposal_ref, proposal_revision) REFERENCES app.proposals (proposal_ref, proposal_revision)
);

CREATE TABLE IF NOT EXISTS app.operations (
    operation_id text PRIMARY KEY,
    integration_ref text NOT NULL REFERENCES app.integrations (integration_ref),
    run_ref text NOT NULL REFERENCES app.runs (run_ref),
    proposal_ref text NOT NULL,
    proposal_revision integer NOT NULL,
    authorized_scope text NOT NULL,
    operator_id text NOT NULL,
    request_fingerprint text NOT NULL CHECK (request_fingerprint ~ '^[a-f0-9]{64}$'),
    status text NOT NULL CHECK (status IN (
        'pending', 'apply_rejected', 'applied_pending_verification',
        'verified_resolved', 'verification_failed_restored', 'verification_failed_needs_attention'
    )),
    error_code text,
    previous_seq bigint,
    previous_revision text CHECK (previous_revision IS NULL OR previous_revision ~ '^[a-f0-9]{64}$'),
    previous_config jsonb,
    applied_seq bigint,
    applied_revision text CHECK (applied_revision IS NULL OR applied_revision ~ '^[a-f0-9]{64}$'),
    applied_config jsonb,
    apply_result jsonb,
    restored_seq bigint,
    restored_revision text CHECK (restored_revision IS NULL OR restored_revision ~ '^[a-f0-9]{64}$'),
    restore_status text CHECK (restore_status IS NULL OR restore_status IN ('not_needed', 'restored', 'needs_operator_attention')),
    final_result jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    applied_at timestamptz,
    completed_at timestamptz,
    FOREIGN KEY (proposal_ref, proposal_revision) REFERENCES app.proposals (proposal_ref, proposal_revision)
);

CREATE TABLE IF NOT EXISTS app.verification_results (
    verification_ref text PRIMARY KEY,
    operation_id text NOT NULL UNIQUE REFERENCES app.operations (operation_id),
    run_ref text NOT NULL REFERENCES app.runs (run_ref),
    proposal_ref text NOT NULL,
    proposal_revision integer NOT NULL,
    integration_ref text NOT NULL REFERENCES app.integrations (integration_ref),
    verified_revision text NOT NULL CHECK (verified_revision ~ '^[a-f0-9]{64}$'),
    fixture_version text NOT NULL,
    passed boolean NOT NULL,
    checks jsonb NOT NULL,
    http_attempts integer NOT NULL CHECK (http_attempts >= 0),
    restore_outcome text NOT NULL CHECK (restore_outcome IN ('not_needed', 'restored', 'needs_operator_attention')),
    restored_revision text CHECK (restored_revision IS NULL OR restored_revision ~ '^[a-f0-9]{64}$'),
    verified_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    FOREIGN KEY (proposal_ref, proposal_revision) REFERENCES app.proposals (proposal_ref, proposal_revision)
);

COMMIT;
