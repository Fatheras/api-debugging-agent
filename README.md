# API Debugging Agent

A customer sync finishes, yet an existing customer's update never arrives.
The seeded client subscribes to `customer.created`. The agent inspects the
integration and its delivery receipts, retrieves the versioned contract, and
tests a bounded change to `customer.updated`. An operator approves the exact
diff before the worker applies it and verifies the saved behavior.

The lab reproduces three fault families over synthetic HTTP.

| Fault | Observable failure |
| --- | --- |
| Pagination configuration | The sync silently drops later pages because of a cursor field, query key, or request cap. |
| API version and response shape | The client calls v2 with the v1 records selector and misses `data.customers`. |
| Webhook subscription | The endpoint accepts a valid topic that delivers the wrong customer event. |

## Architecture

```mermaid
flowchart LR
    OP["Operator"] --> UI["React console"]
    UI <-->|"Submit, inspect, approve"| API["FastAPI"]
    API -->|"Investigation and approval jobs"| Q["PostgreSQL queue"]
    Q --> W["LangGraph worker"]
    W <-->|"Observations and scoped search"| MCP["Private MCP"]
    MCP --> LAB["Synthetic HTTP lab"]
    MCP -->|"Versioned corpus"| DB["PostgreSQL and pgvector"]
    W <-->|"Bounded model calls"| V["Gemini on Vertex AI or local stub"]
    W -->|"Run the approved diff"| VERIFY["Apply and verify saved config"]
    VERIFY --> LAB
    W -->|"Checkpoints and evidence"| DB
    VERIFY -->|"Revision and result"| DB
    API -->|"Read authorized records"| DB
    W -->|"Sanitized terminal export"| GCS["Optional Cloud Storage"]
    API -->|"Authorized export readback"| GCS
```

The worker tests proposals on isolated fixtures before review. After approval,
an independent verifier checks the persisted config and a healthy regression.
PostgreSQL stores the run, approval, operation, and verification result.

## Local quickstart

Use Bash, [uv](https://docs.astral.sh/uv/), Docker with Compose v2.24.4+ (for
`!reset` and `!override` merge tags), `jq`, `curl`, `flock`, and a browser. On
the first run, allow downloads so `uv` can install pinned Python 3.13
dependencies, `scripts/cache_embedding_model.py` can fetch the checksummed
embedding files, and Docker can build `api-debugger:managed-demo` and pull
`pgvector/pgvector:pg16`. Subsequent startups reuse valid local caches and
preserve existing demo state. The demo uses the nonbillable Gemini **stub**
(`AGENT_MODE=stub`, scripted transport), local PostgreSQL, and real synthetic
HTTP tests. It requires no cloud credentials, Vertex AI access, or paid
inference.

Run from anywhere (the script resolves the repository root automatically):

```bash
./scripts/demo.sh up
```

The managed stack uses Compose project `api-debugger-managed-demo` and keeps
PostgreSQL and MCP private on the Compose network (only loopback
`http://127.0.0.1:8000/` is published, so it does not conflict with PostgreSQL
on port `55432`). Retrieve the disposable local operator token without printing
it in routine logs or status output:

```bash
jq -er '.app_operator_credential' .cache/managed-demo/state.json
```

Open [the local console](http://127.0.0.1:8000/), paste that token, select
**Fill webhook demo**, leave the event **Unspecified**, and choose **Start
Investigation**. Answer the clarification with `customer.updated`. Inspect the
cited evidence and `/event_type` diff, then choose **Approve & Apply**. The
report should reach `resolved_verified` (`config_seq` 1 → 2).

```bash
./scripts/demo.sh status   # Read-only check (exit 0 ready, 3 absent, 1 unhealthy/stopped)
./scripts/demo.sh down     # Stop runtime; preserve database volume, history, and caches
./scripts/demo.sh reset    # DESTRUCTIVE (demo DB only): fresh sequence-1 customer.created seed
```

`up` and `down`/`up` preserve the demo database, repaired revisions, run
history, approvals, operations, and verification results. `reset` is the only
command that discards demo business state: it stops the API and worker first,
checks `app.jobs` and `app.operations`, refuses queued/claimed/unfinished work
(including stale claims requiring confirmed-stop recovery), discards idle runs
waiting at `clarification_required` or `candidate_ready_for_review`, removes
only the verified `api-debugger-managed-demo_checkpoint-postgres` volume, and
restarts from a fresh sequence-1 broken seed. Startup checks verify ownership,
port isolation, schema/role/corpus/seed, authenticated MCP scope,
`GET /health/ready`, the built console HTML and JS bundle, and a post-start
worker ready event; they do not enqueue or execute an investigation. See
[docs/demo.md](docs/demo.md#managed-demo-lifecycle-and-troubleshooting) for
troubleshooting (Docker availability, port `8000` conflicts, active/claimed
jobs, and state mismatches).

### Manual quickstart (disposable developer stack)

The manual workflow below uses a separate `api-debugger-demo` Compose project
(distinct from `api-debugger-managed-demo`) and publishes PostgreSQL on
`127.0.0.1:55432`. Do **not** run it while another Compose project (such as a
local QA database) holds port `55432`, and do not run `down --volumes` against
the managed demo or QA projects.

```bash
uv sync --frozen
uv run --frozen --no-sync python scripts/cache_embedding_model.py

demo() { docker compose -p api-debugger-demo -f compose.yaml -f compose.smoke.yaml "$@"; }
export OPERATOR_DATABASE_URL=postgresql://checkpoint:checkpoint-local@postgres:5432/checkpoint_probe
export CORPUS_DATABASE_URL="$OPERATOR_DATABASE_URL"
export APP_RUNTIME_PASSWORD=local-demo-runtime-password
export MCP_SERVICE_CREDENTIAL=local-demo-mcp-service-token
export APP_OPERATOR_CREDENTIAL=local-demo-operator-token

demo build api
demo up -d --wait postgres
demo run --rm -T db-migrate
demo run --rm -T bootstrap-role
CORPUS_SNAPSHOT_ID="$(demo run --rm -T docs-index | jq -er .snapshot_id)"
export CORPUS_SNAPSHOT_ID
demo run --rm -T seed-integration
demo up -d --wait api worker
```

Open [the local console](http://127.0.0.1:8000/), enter
`local-demo-operator-token`, and follow the same webhook walkthrough. Run
`demo down --volumes` in the same shell to remove only the disposable manual
`api-debugger-demo` stack and database.

## What was measured

Across 144 held-out attempts, the offline deterministic and blind baselines
verified **21/21** and **15/21** supported attempts respectively. Live adaptive
and fixed workflows each verified **0/21**, missing the 80% target. The
later live webhook smoke verified a single repair, and the GKE restore
verified that the same saved run survived recreation.

- [Seven-minute demo and offline replay](docs/demo.md)
- [Sanitized webhook report](docs/examples/webhook-report.md)
- [Evaluation results and review coverage](docs/evaluation.md)
- [Architecture decisions](docs/adr/0001-adaptive-and-fixed-workflows.md)
- [Local development and CLI commands](docs/local-development.md)
- [Private GKE deployment runbook](docs/gcp-deployment.md)
- [Compatibility and verification record](docs/compatibility.md)
