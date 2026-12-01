BEGIN;

ALTER TABLE app.runs
    ADD COLUMN IF NOT EXISTS agent_backend text DEFAULT 'stub';

ALTER TABLE app.runs
    ALTER COLUMN agent_backend DROP DEFAULT;

ALTER TABLE app.runs
    DROP CONSTRAINT IF EXISTS runs_agent_backend_check;

ALTER TABLE app.runs
    ADD CONSTRAINT runs_agent_backend_check
    CHECK (agent_backend IS NULL OR agent_backend IN ('stub', 'live'));

COMMIT;
