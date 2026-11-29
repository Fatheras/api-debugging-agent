CREATE TABLE IF NOT EXISTS app.probe_model_runs (
    run_id uuid PRIMARY KEY,
    attempt_ceiling integer NOT NULL CHECK (attempt_ceiling > 0),
    token_ceiling bigint NOT NULL CHECK (token_ceiling > 0),
    cost_ceiling numeric NOT NULL CHECK (cost_ceiling > 0),
    deadline timestamptz NOT NULL,
    input_allowance integer NOT NULL CHECK (input_allowance > 0),
    output_allowance integer NOT NULL CHECK (output_allowance > 0),
    attempt_cost numeric NOT NULL CHECK (attempt_cost > 0),
    pricing_revision text NOT NULL,
    call_timeout double precision NOT NULL CHECK (call_timeout > 0),
    transport_attempt_ceiling integer NOT NULL CHECK (transport_attempt_ceiling BETWEEN 1 AND 3),
    used_attempts integer NOT NULL DEFAULT 0,
    used_tokens bigint NOT NULL DEFAULT 0,
    used_cost numeric NOT NULL DEFAULT 0,
    CHECK (used_attempts BETWEEN 0 AND attempt_ceiling),
    CHECK (used_tokens BETWEEN 0 AND token_ceiling),
    CHECK (used_cost BETWEEN 0 AND cost_ceiling)
);
CREATE TABLE IF NOT EXISTS app.probe_model_attempts (
    attempt_id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES app.probe_model_runs,
    reserved_tokens bigint NOT NULL CHECK (reserved_tokens > 0),
    reserved_cost numeric NOT NULL CHECK (reserved_cost > 0),
    outcome text NOT NULL DEFAULT 'unknown' CHECK (outcome IN ('unknown', 'failed', 'succeeded')),
    usage jsonb,
    reserved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz
);

ALTER TABLE app.probe_model_runs ADD COLUMN IF NOT EXISTS used_tool_calls integer NOT NULL DEFAULT 0 CHECK (used_tool_calls BETWEEN 0 AND 1);
ALTER TABLE app.probe_model_runs ADD COLUMN IF NOT EXISTS used_lab_requests integer NOT NULL DEFAULT 0 CHECK (used_lab_requests BETWEEN 0 AND 1);

-- Existing runs without pinned rates keep their historical reservations.
ALTER TABLE app.probe_model_runs ADD COLUMN IF NOT EXISTS input_rate numeric CHECK (input_rate > 0);
ALTER TABLE app.probe_model_runs ADD COLUMN IF NOT EXISTS output_rate numeric CHECK (output_rate > 0);
