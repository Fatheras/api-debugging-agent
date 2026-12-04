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

Use Bash, [uv](https://docs.astral.sh/uv/), Docker with Compose v2, `jq`, and a
browser. Allow downloads for the first setup so uv can install pinned Python
3.13 and its dependencies, the cache script can fetch the checksummed embedding
files, and Docker can build the image. The demo uses the nonbillable Gemini
stub, local PostgreSQL, and real synthetic HTTP tests. It needs no GCP setup.

Run from the repository root in a fresh `api-debugger-demo` Compose project.
The API and PostgreSQL use loopback ports 8000 and 55432. The credentials below
are disposable values for this local stack.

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
`local-demo-operator-token`, and select **Fill webhook demo** then **Start
Investigation**. Answer the clarification with `customer.updated`. Inspect
the cited evidence and proposal, then choose **Approve & Apply**. The report
should reach `resolved_verified`. Run `demo down --volumes` in the same shell
to remove the disposable stack and database, including the completed run.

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
