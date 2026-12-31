# Local development and reproduction

This repository implements the API debugging agent, authenticated MCP server,
versioned hybrid retrieval corpus, LangGraph worker, PostgreSQL-backed review
and verification pipeline, browser console, evaluation suite, and offline
configuration preflight. See the [compatibility record](compatibility.md) for
verified Phase 0–9 and hosted CI results alongside remaining limitations. Use
uv and CPython 3.13.18, pinned in `.python-version`:

```bash
uv sync --frozen
uv run python -m api_debugger.cli preflight --component lab --mode deterministic
# Bash: explicitly export the example local profile (replace example IDs for real use).
set -a
source .env.example
set +a
uv run python -m api_debugger.cli preflight --component worker --mode live
uv run --offline --frozen pytest -q -m offline
```

Once installed, both preflight commands work offline. Set `UV_OFFLINE=1` to
also disable uv's network access. Live mode checks configuration only; success
does not prove authentication, model access, or strict-msgpack serializer behavior.
The JSON report marks those probes `not_run`. Plain preflight does not import
the provider adapter or read credentials. Explicit `--live-probe` enables the
bounded Gemini/MCP experiment; see [manual settings and command](live-probe.md).
Explicit `--check-dependencies` checks the configured local checkpoint
database connection, identity and probe grants, and discovers the configured
local MCP tools without inference. Configured
local artifact directories and embedding manifests are checked offline; the
dependency flag also exercises artifact directory read/write access. See
[local preflight checks](local-preflight.md) for settings, scope and deferred
component prerequisites.
Only lab/deterministic and worker/live are currently supported.

`config.py` owns reusable Pydantic settings validation for startup and preflight.
The CLI reads process environment, then defaults; it never automatically reads
`.env`. Explicit local callers may pass `_env_file=...` to the settings classes;
precedence is constructor values, process environment, that file, defaults.
Deployment should inject environment settings and never pass `_env_file`.
Export `LANGGRAPH_STRICT_MSGPACK=true` before any future serializer imports.
No settings dumps or exception text are emitted. Validation failures contain
only field paths and error types (`$` denotes a cross-field validation error).

Every live budget in `.env.example` is required, finite, and strictly positive.
Counts must be integers. Bootstrap safety upper bounds are 1,000,000 for model,
tool, trial, HTTP and per-output token counts; 1,000,000,000 run tokens; 3
transport attempts; 86,400 active seconds; and USD 1,000 estimated run cost.
These are validation guardrails, not measured provider limits. Output tokens
cannot exceed run tokens; transport attempts cannot exceed model attempts.
Costs use `Decimal` in USD. Example ceilings are explicit local examples, not
production defaults or a provider-account billing cap.

Exposure currently permits only `private`; artifact backend permits `local` or
`gcs` (the latter requires a nonempty bucket). See the [GKE runbook](gcp-deployment.md) for GCS export verification.
The current local preflight settings and future component settings are documented
in `.env.example`. Owner settings must remain in a separate operator environment.

Contributor instructions: read [AGENTS.md](../AGENTS.md) and the relevant public
documentation, keep `uv.lock` with dependency changes, run focused offline
tests, and record actual [compatibility outcomes](compatibility.md).

## Architecture overview

The detailed component flow below complements the simplified overview in
[README.md](../README.md#architecture), including optional Cloud Storage export
and Vertex AI vs stub backend selection:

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

## Manual quickstart (disposable developer stack)

For the primary one-command isolated stub demo (`api-debugger-managed-demo`,
PostgreSQL internal to Compose), use `./scripts/demo.sh up` as shown in
[README.md](../README.md#local-quickstart). The manual workflow below uses a
separate `api-debugger-demo` Compose project and publishes PostgreSQL on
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

## Shared offline verification

After provisioning the pinned tools once (`uv sync --frozen` with CPython
3.13.18 and `pnpm --dir web install --frozen-lockfile` with Node.js 24 and
pnpm 12.23.0), run the same offline gate used by
[`.github/workflows/quality.yml`](../.github/workflows/quality.yml):

```bash
./scripts/verify.sh offline
```

The script resolves the repository root regardless of your current working
directory, performs no installs or upgrades, uses `--offline --no-sync --frozen`
for `uv run`, and exits nonzero on the first failed check. It runs:

1. `pnpm --dir web build` (before `pytest`, since default asset-loader tests require `web/dist/index.html`)
2. `uv run --offline --no-sync --frozen python -m api_debugger.cli preflight --component lab --mode deterministic`
3. `uv run --offline --no-sync --frozen python -m api_debugger.cli eval-validate`
4. `uv run --offline --no-sync --frozen pytest -q -ra --tb=short -m offline`
5. `uv run --offline --no-sync --frozen pyright --project pyrightconfig.json`
6. `uv run --offline --no-sync --frozen pyright src/api_debugger/config.py src/api_debugger/investigation_trial.py tests/integration/test_reference_repairs.py`
7. Read-only Git whitespace checks

Note that `uv run --offline` only prevents `uv` from accessing the network; it
does not guarantee application-level network isolation if you invoke other
commands or live modes. The `offline`, `integration`, `eval`, `browser`, and
`all` modes are implemented. The configured `pyrightconfig.json` covers 9
project entries (`config.py`, `local_checks.py`, `preflight.py`, `cli.py`,
`lab`, `schema_bridge.py`, `execution_database.py`, `durable_execution.py`,
and `review_cli.py`); `offline` mode runs that configured project plus the
explicit check of `src/api_debugger/config.py`,
`src/api_debugger/investigation_trial.py`, and
`tests/integration/test_reference_repairs.py`. Modules outside those entries
are not covered by `pyrightconfig.json`.

## Shared integration verification

After provisioning pinned tools and embedding artifacts once
(`uv sync --frozen`, `pnpm --dir web install --frozen-lockfile`, and
`uv run --frozen python scripts/cache_embedding_model.py`), start a disposable
local PostgreSQL 16 + `pgvector` instance explicitly and pass its loopback URL
via `CHECKPOINT_DATABASE_URL`:

```bash
CHECKPOINT_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe \
  ./scripts/verify.sh integration
```

`./scripts/verify.sh integration` never installs packages, downloads models, or
starts, stops, or removes Docker projects or volumes, and it never runs
migrations against existing corpus (`checkpoint_probe`) or historical evaluation
(`portfolio_eval`) databases. The target PostgreSQL instance must still be
**disposable**: while the script's own prerequisite check is read-only, the
integration test fixtures create, initialize, and drop temporary
`phase0_<uuid>` databases and temporary test login roles (such as in
`test_preflight_dependencies.py`) inside that instance. It runs:

1. Read-only validation and prerequisite checks on `CHECKPOINT_DATABASE_URL`
   (`SET default_transaction_read_only = on`; requires an explicit `postgres://`
   or `postgresql://` loopback URL with user and database, no
   `hostaddr`/`service`, PostgreSQL major version 16, `pgvector` extension
   available, and `CONNECT`/`CREATE`/`CREATEDB`/`CREATEROLE` privileges)
2. Local SHA-256 verification of `EMBEDDING_MODEL_PATH` (default
   `.cache/embedding-model`) against `EMBEDDING_ARTIFACT_MANIFEST` (default
   `knowledge/embedding-manifest.json`) without network access
3. `pnpm --dir web build`
4. `uv run --offline --no-sync --frozen pytest -q -ra --tb=short -m integration`
   in an isolated environment with both embedding variables set together and
   inherited database, cloud, provider, diff, and `PYTEST_ADDOPTS` /
   `PYTEST_PLUGINS` / `PYTEST_DISABLE_PLUGIN_AUTOLOAD` variables stripped
   (leaving existing corpus and evaluation databases untouched)

The `integration-quality` job in
[`.github/workflows/quality.yml`](../.github/workflows/quality.yml) runs this
same command independently alongside the other quality jobs, using the
digest-pinned `pgvector/pgvector:pg16` image from `compose.yaml`, disposable
CI-only credentials, loopback port binding `'127.0.0.1:55432:5432'`, and an
exact `actions/cache` key derived from
`hashFiles('knowledge/embedding-manifest.json')`. On cache miss, it invokes
`scripts/cache_embedding_model.py` and removes `.cache/embedding-model/.cache`
before caching; `./scripts/verify.sh integration` still verifies checksums on
every hit or miss.

Git whitespace checks (supported in `offline` and `all` modes) stay strictly
read-only and never stage, commit, or switch branches:

- By default locally, the script inspects unstaged changes, staged changes, and
  untracked non-ignored regular files (symlinks are skipped and noted). If all
  three are empty, it logs a notice rather than implying committed changes were
  checked.
- To check a committed change range locally, pass `--diff-base <rev>` (and
  optionally `--diff-head <rev>`, defaulting to `HEAD`):
  ```bash
  ./scripts/verify.sh --diff-base main offline
  ```
- In GitHub Actions (with full history via `fetch-depth: 0`), pull requests set
  `VERIFY_DIFF_MODE=merge-base` to check `merge-base(base.sha, head.sha)..head.sha`,
  and pushes to `main` set `VERIFY_DIFF_MODE=push` to check `before..sha`.
  Missing, empty, invalid, or all-zero comparison bases fail explicitly (except
  an all-zero push base on a true initial root commit, which checks against the
  empty tree).

`.github/workflows/deployment.yml` remains separate for Terraform, Helm, and
manual image release checks.

## Shared browser verification

After provisioning frontend dependencies and Chromium once (see
[Browser end-to-end verification and rehearsal](demo.md#browser-end-to-end-verification-and-rehearsal)),
run the complete browser acceptance suite through the shared script with
explicit destructive-test authorization:

```bash
E2E_ALLOW_RESET=1 ./scripts/verify.sh browser
```

This command resets **only** the recognized `api-debugger-managed-demo`
database (never QA databases on port `55432` or unrelated Docker resources). It
refuses unset, empty, or invalid `E2E_ALLOW_RESET` values (only exact `1` is
accepted) and rejects any `E2E_BASE_URL` other than `http://127.0.0.1:8000`
before starting work or invoking `pnpm --dir web test:e2e:reset`.

Prerequisites: `uv`, Node.js 24, `pnpm` 12.23.0, frozen `web/node_modules`,
Playwright Chromium (plus required system libraries on Ubuntu/WSL), Docker with
Compose v2.24.4+, `jq`, `curl`, and `flock`. `uv` is required even when a
managed demo is already running because `test:e2e:reset` invokes
`scripts/demo.sh reset`, which checks the Python environment and embedding
cache and rebuilds `api-debugger:managed-demo`. On cold or incomplete
environments, `scripts/demo.sh up`/`reset` may download Python dependencies,
checksummed embedding artifacts, or Docker base layers; `verify.sh` itself
never installs Chromium or system packages, and `offline` mode remains
network-independent once dependencies are installed. It runs:

1. Playwright and Chromium prerequisite check (verifies `web/node_modules` and
   that Chromium exists and launches headless cleanly)
2. `pnpm --dir web typecheck:e2e`
3. `node --test web/e2e/capture-media.test.mjs` (recorder regression tests;
   executed here rather than `offline` mode because `capture-media.mjs` imports
   `@playwright/test` and exercises Playwright's bundled `ffmpeg-linux`)
4. Managed-demo lifecycle check via `./scripts/demo.sh status` in an isolated
   environment:
   - Exit `0` (already ready): reuses the existing verified managed demo and
     leaves it running after verification.
   - Exit `3` (absent): runs `./scripts/demo.sh up` with a private startup
     outcome file (`DEMO_STARTUP_OUTCOME_FILE`). Only when `demo.sh up`
     succeeds after confirming absence under its exclusive `lifecycle.lock`
     does `verify.sh` claim teardown ownership and run `./scripts/demo.sh down`
     (before printing final success, or during failure/interruption cleanup,
     preserving the volume and caches). Concurrent startups or pre-existing
     reused resources are left running, and failed or partial startups are left
     intact for explicit inspection (`./scripts/demo.sh status`) rather than
     torn down automatically.
   - Exit `1` (stopped, unhealthy, stale image, or ownership/port conflict):
     fails closed with recovery instructions and never auto-resets or overwrites
     pre-existing resources.
5. `pnpm --dir web test:e2e:reset` (`smoke`, `acceptance`, and
   `async-regressions` projects; serialized, `retries: 0`)

For a **non-destructive** smoke check that never resets demo history, run
`pnpm --dir web test:e2e` directly against a running managed demo. For common
prerequisite and recovery actions:

- Missing `web/node_modules`: `pnpm --dir web install --frozen-lockfile`
- Missing Chromium binary: `pnpm --dir web exec playwright install chromium`
- Missing Ubuntu/WSL Chromium libraries:
  `sudo apt-get update && sudo apt-get install -y libnspr4 libnss3 libasound2t64`
  (or `sudo ./web/node_modules/.bin/playwright install-deps chromium`)
- Stale demo image (`worker_image_mismatch`): inspect `./scripts/demo.sh status`,
  confirm no active work remains, then run `./scripts/demo.sh reset` manually
- Stopped pre-existing demo: start explicitly with `./scripts/demo.sh up`
- Ownership or port conflicts: resolve manually without running broad Docker
  cleanup or stopping QA PostgreSQL on port `55432`

## Shared full local gate (`all`)

To execute the complete deterministic local quality gate (no cloud credentials
or paid inference), pass both `E2E_ALLOW_RESET=1` and a running disposable
loopback PostgreSQL 16 + `pgvector` URL via `CHECKPOINT_DATABASE_URL`:

```bash
E2E_ALLOW_RESET=1 \
CHECKPOINT_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe \
  ./scripts/verify.sh all
```

`all` validates `--diff-*` options, `E2E_ALLOW_RESET=1`, and `E2E_BASE_URL`
(if set), checks that `CHECKPOINT_DATABASE_URL` is set and non-empty (full URL
validation, loopback connectivity, PostgreSQL 16, `pgvector`, and privilege
checks run during `integration` and `eval`), resolves relative paths
(`EMBEDDING_MODEL_PATH`, `EMBEDDING_ARTIFACT_MANIFEST`, `EVAL_OUTPUT_DIR`), and
checks required CLI tools before starting work. It then runs the same underlying
stage functions in order, failing fast and reporting the failing stage:

1. `offline` (receives `--diff-*` / `VERIFY_DIFF_*` options; requires no Docker,
   PostgreSQL, browser, or network)
2. `integration` (isolated environment with `CHECKPOINT_DATABASE_URL` and
   verified embedding cache)
3. `eval` (isolated environment; writes artifacts, summaries, and logs to a
   fresh `.cache/evaluations/eval-gate-*` directory or `EVAL_OUTPUT_DIR`)
4. `browser` (isolated environment stripping QA, evaluation, cloud, Compose, and
   `E2E_CAPTURE_SCREENSHOTS` variables so nothing can redirect the demo)

| Mode | Offline | Docker & PostgreSQL | Chromium | Resets managed demo |
| --- | :---: | :---: | :---: | :---: |
| `offline` | Yes | No | No | No |
| `integration` | No | Disposable loopback PG 16 | No | No |
| `eval` | No | Disposable loopback PG 16 | No | No |
| `browser` | No | Managed demo Compose stack | Yes | Yes (`E2E_ALLOW_RESET=1`) |
| `all` | No | Disposable PG 16 + demo stack | Yes | Yes (`E2E_ALLOW_RESET=1`) |

## GitHub Actions quality workflow

[`.github/workflows/quality.yml`](../.github/workflows/quality.yml) runs four
independent jobs with `permissions: contents: read` on pull requests and pushes
to `main` (all actions pinned to full commit SHAs, checkout credentials
disabled, no cloud secrets, no artifact uploads, and no live provider calls).
`./scripts/verify.sh all` is the combined local equivalent; it is not run as a
fifth CI job.

| Hosted job (`quality.yml`) | Timeout | Local equivalent | Dependencies & services | Mode / determinism | Resets managed demo |
| --- | ---: | --- | --- | --- | :---: |
| `build-and-offline-quality` | 10 min | `./scripts/verify.sh offline` | Python 3.13.18 (`uv 0.13.8`), Node.js 24 (`pnpm 12.23.0`), full Git history | Offline deterministic (no DB/browser/network after install) | No |
| `integration-quality` | 20 min | `CHECKPOINT_DATABASE_URL=... ./scripts/verify.sh integration` | Python, Node.js/pnpm, disposable PG 16 + `pgvector` on `127.0.0.1:55432`, embedding cache | Stubbed Gemini; real loopback DB/HTTP/MCP and CPU embeddings | No |
| `evaluation-quality` | 20 min | `CHECKPOINT_DATABASE_URL=... ./scripts/verify.sh eval` | Python only, disposable PG 16 + `pgvector` on `127.0.0.1:55432`, embedding cache | Deterministic stub (`--stub`); isolated disposable DBs | No |
| `browser-quality` | 30 min | `E2E_ALLOW_RESET=1 ./scripts/verify.sh browser` | Python, Node.js/pnpm, Playwright Chromium + system deps (bundled FFmpeg), embedding cache, runner Docker/Compose (internal demo PG only) | Scripted stub (`AGENT_MODE=stub`); real managed demo stack | Yes (`E2E_ALLOW_RESET=1`) |

- **Embedding integrity:** `integration-quality`, `evaluation-quality`, and
  `browser-quality` share the exact `actions/cache` key derived from
  `hashFiles('knowledge/embedding-manifest.json')` (no `restore-keys`), remove
  `.cache/embedding-model/.cache` after cache-miss downloads via
  `scripts/cache_embedding_model.py`, and verify SHA-256 checksums before use.
  In `integration` and `eval`, `./scripts/verify.sh` fails on any missing or
  corrupted artifact. In `browser-quality`, `scripts/demo.sh up` fails closed
  on corrupt caches, downloads and checksum-verifies missing artifacts, and
  re-verifies the cache inside the `Dockerfile` image build (`.dockerignore`
  excludes `.cache/embedding-model/.cache/`, credentials, demo state, and
  browser evidence while retaining `.cache/embedding-model/`).
- **Clean-runner browser lifecycle:** `browser-quality` provisions Chromium and
  required Ubuntu 24.04 system libraries via
  `pnpm --dir web exec playwright install --with-deps chromium` (using the
  repository's pinned `@playwright/test` version, including Playwright's
  bundled FFmpeg required by `web/e2e/capture-media.test.mjs`) and runs
  `./scripts/verify.sh browser` with `E2E_ALLOW_RESET: '1'` scoped to that
  step only. In order, `./scripts/verify.sh browser` verifies Playwright and
  Chromium prerequisites, runs `pnpm --dir web typecheck:e2e`, runs the
  recorder regression tests (`node --test web/e2e/capture-media.test.mjs`)
  **before** starting the managed demo, then checks `scripts/demo.sh status`.
  On a clean runner, `status` reports absent (exit `3`), `scripts/demo.sh up`
  builds and starts the isolated `api-debugger-managed-demo` stack (keeping
  PostgreSQL internal rather than publishing port `55432`, restricting the
  console to `http://127.0.0.1:8000`), establishes startup ownership under
  `lifecycle.lock`, and verifies readiness. The script then runs the serialized
  Playwright suite (`retries: 0`) and tears down via `scripts/demo.sh down`
  before reporting success. Do not pre-start the managed demo in a separate
  step. The hosted `browser-quality` job passed on commit `0bb0798`
  ([Quality checks run 52864414496](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414496),
  December 30, 2026, approximately `5m03s`), exercising the full cold-start
  lifecycle end to end.
- **Reproducing browser failures locally:** Run
  `E2E_ALLOW_RESET=1 ./scripts/verify.sh browser` (destroys only
  `api-debugger-managed-demo` history, never QA databases on port `55432`). For
  a non-destructive check against an already running demo, run
  `pnpm --dir web test:e2e`. To inspect failures without uploading raw browser
  traces or screenshots in CI, rely on the sanitized console output or rerun
  locally with `E2E_CAPTURE_SCREENSHOTS=1 pnpm --dir web test:e2e:reset` (writes
  only to ignored `.cache/browser-evidence/`).
- **Outside `quality.yml`:** Terraform validation, Helm linting/rendering,
  deployment config tests, and manual container image builds/releases remain in
  [`.github/workflows/deployment.yml`](../.github/workflows/deployment.yml).
  Live Gemini/Vertex AI inference, cloud deployments, human grading, and raw
  report/trace artifact uploads are excluded from `quality.yml`.

## Shared evaluation verification

After provisioning pinned Python tools and embedding artifacts once
(`uv sync --frozen` and `uv run --frozen python scripts/cache_embedding_model.py`),
point `CHECKPOINT_DATABASE_URL` at an already running disposable loopback
PostgreSQL 16 + `pgvector` instance and run:

```bash
CHECKPOINT_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe \
  ./scripts/verify.sh eval
```

`./scripts/verify.sh eval` delegates to `scripts/run_eval_gate.py` in an
isolated environment (stripping inherited database, cloud, provider, app, diff,
and pytest override variables). It never installs packages, downloads models,
invokes live providers, manages Docker containers, or modifies, reuses, or drops
existing databases (`checkpoint_probe`, historical `portfolio_eval`, etc.).

1. Validates `CHECKPOINT_DATABASE_URL` (explicit loopback PostgreSQL 16 with
   `pgvector` available and `CONNECT`/`CREATE`/`CREATEDB` privileges) and
   records the PostgreSQL cluster `system_identifier`.
2. Verifies SHA-256 checksums of `EMBEDDING_MODEL_PATH` (default
   `.cache/embedding-model`) against `EMBEDDING_ARTIFACT_MANIFEST` (default
   `knowledge/embedding-manifest.json`).
3. Runs `eval-validate` and allocates a fresh private directory under
   `.cache/evaluations/eval-gate-*` (or an explicit empty/non-existent
   `EVAL_OUTPUT_DIR`) with separate `artifacts/`, `summaries/`, and `logs/`
   subdirectories (`0700` / `0600`).
4. Creates two uniquely named disposable child databases
   (`api_dbg_eval_corpus_<hex>` and `api_dbg_eval_matrix_<hex>`) using safe
   SQL identifier composition. While creating each database, `SIGINT` and
   `SIGTERM` are deferred across `CREATE DATABASE`, OID lookup, and ownership
   registration inside the creation connection context, then honored once the
   handlers are restored. Generated identities are tracked as pending until
   a positive integer OID is captured and registered.
5. Enables `pgvector` (`001-vector.sql`), runs `db-migrate --include-corpus`,
   and runs `docs-index --manifest knowledge/manifest.yaml` in the corpus DB;
   runs `db-migrate` in the separate evaluation DB.
6. Runs all three splits (`development`: 18, `validation`: 6, `held-out`: 12)
   with `--stub` exclusively and `--apply` exclusively against the disposable
   evaluation DB (`72` smoke attempts and `144` scored matrix attempts, 1 trial
   per workflow across `adaptive`, `fixed`, `deterministic`, and `blind`).
7. Runs `scripts/check_eval.py --mode semantic` with the evaluated Git revision
   and indexed corpus snapshot, writes sanitized `summaries/summary.json` and
   `summaries/summary.md`, and enforces the documented hybrid retrieval
   Recall@5 threshold (`0.85`).
8. During cleanup, drops **only** databases whose cluster
   `system_identifier`, generated name (not reserved and not the admin
   database), and recorded OID match what this invocation created (never
   solely by name), while retaining `artifacts/`, `summaries/`, and private
   `logs/` locally for post-failure inspection. Automated cleanup cannot
   guarantee removal after uncatchable signals (`SIGKILL`), process crashes,
   connection loss during or immediately after `CREATE DATABASE`, or failed
   OID lookup. When a creation outcome is uncertain or OID capture fails, the
   gate leaves the database untouched, prints sanitized unresolved-cleanup
   diagnostics (`UNRESOLVED_DB:`) with read-only verification instructions
   for manual recovery, and marks the GitHub step summary `FAILED`.

Expected local runtime is roughly **1.5–2 minutes** once PostgreSQL and the
embedding cache are warm. Exit status `0` requires all steps, semantic
verification, retrieval threshold enforcement, summary generation, no
unresolved pending databases, and disposable database cleanup to succeed; any
failure exits nonzero with a sanitized criterion (`eval_smoke_failed`,
`eval_run_failed`, `semantic_check_failed`, `retrieval_recall_below_target`,
`database_ownership_unconfirmed`, `cleanup_failed`, etc.).

The independent `evaluation-quality` job in
[`.github/workflows/quality.yml`](../.github/workflows/quality.yml) runs this
same command without Node/pnpm, cloud secrets, or publishing permissions, and
writes a concise sanitized summary to `$GITHUB_STEP_SUMMARY`. Downloadable
artifact upload is deferred until an official `actions/upload-artifact` commit
SHA can be verified online.

The reusable synthetic pagination scenario uses the existing real loopback HTTP
server and client with three fixture pages. Run its integration test separately:

```bash
uv run --offline --frozen pytest -q -m integration tests/integration/test_pagination.py
```

This requires permission to bind a loopback socket, but needs no cloud access or
credentials. The test checks the same client against the same fixture with an
incorrect and a corrected continuation-field configuration, asserting both IDs
and the server-observed request targets. Expected IDs remain in the test fixture.
The test also resets the same running scenario and repeats both imports. See
[local setup and reset](pagination-scenario.md) to use it from Python.
The runtime code lives in `src/api_debugger/lab/`; configuration preflight remains
offline and does not run the HTTP experiment.

The same lab also serves v2 records under `data.customers`. The seeded API
version mismatch scenario requests v2 with the v1 records selector; changing
only the selector restores a complete import. See the
[versioned contract and focused reproduction](pagination-scenario.md#versioned-http-contract).

The event scenario demonstrates a valid subscription to the wrong topic: a
creation event arrives, while the intended customer update is missed. Resetting
and changing only the subscription delivers and consumes the update in isolated
customer output. See the [event contract and local reproduction](pagination-scenario.md#event-subscriptions-and-delivery).

`serve-mcp` runs the deterministic event flow at startup and serves its
observations over loopback Streamable HTTP. The service can probe the customer
list, run isolated baseline trials, and read the resulting evidence. Use the
official Python client to discover and call the tools in the
[local MCP example](pagination-scenario.md#read-only-mcp-observations).

The checkpoint integration probe uses the pinned local PostgreSQL 16 Compose
service and the same Gemini stub/MCP setup:

```bash
docker compose up -d --wait postgres
uv run --offline --frozen pytest -q tests/integration/test_checkpoint_restart.py
```

It creates and removes an isolated test database, checkpoints primitive history
envelopes in its private `app` schema, and starts process B only after process A
has exited. The children export strict msgpack before LangGraph imports and test
the configured serializer's type reconstruction boundary. No real inference is
used. PostgreSQL listens on `127.0.0.1:55432`; the local-only connection defaults
are in `compose.yaml`. An optional `CHECKPOINT_DATABASE_URL` may select another
loopback PostgreSQL 16 instance; its test role needs `CREATEDB`. Stop the local
service with `docker compose stop postgres` when finished.

For the CPU embedding/pgvector smoke probe, explicitly download the pinned public
model once, then run the integration test with the cached model:

```bash
uv sync --frozen
uv run --frozen python scripts/cache_embedding_model.py
docker compose up -d --wait postgres
uv run --offline --frozen pytest -q -s tests/integration/test_embedding_smoke.py
```

The shared PostgreSQL 16 service now uses the pinned pgvector image, retaining
its existing volume. New volumes enable `vector` through the init SQL; for an
existing volume, run `docker compose exec -T postgres psql -U checkpoint -d
checkpoint_probe -c 'CREATE EXTENSION IF NOT EXISTS vector'`. The test installs
`vector` independently in its isolated database. Model files stay under ignored
`.cache/embedding-model`; their pinned revision and SHA-256 hashes are recorded
in `knowledge/embedding-manifest.json` and checked before every smoke run.
`EMBEDDING_MODEL_PATH` can select another directory with those exact files.
The test spawns a fresh CPU process, blocks Python network access, measures load
time and RSS, and queries real pgvector cosine distance. Plain preflight remains
offline and does not import FastEmbed or load/download models.

## Index the local documentation corpus

From the repository root, prepare the pinned model cache and start PostgreSQL.
Apply the corpus migration as the local database owner, then publish the
approved corpus with the corpus writer connection string. These commands use
the Compose example credentials.

```bash
uv run --frozen python scripts/cache_embedding_model.py
docker compose up -d --wait postgres
docker compose exec -T postgres psql -X -v ON_ERROR_STOP=1 -U checkpoint -d checkpoint_probe \
  < deploy/postgres/002-corpus.sql
export CORPUS_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe
uv run --offline --frozen python -m api_debugger.cli docs-index --manifest knowledge/manifest.yaml
```

For an older database volume, enable `vector` using the command above before
applying the corpus migration. The indexer uses the verified local cache and
reports the active snapshot ID, embedding fingerprint, and document and chunk
counts. Repeating the command with identical inputs reuses the snapshot.
Content and vectors from earlier snapshots remain addressable by snapshot ID.
The [corpus manifest](../knowledge/manifest.yaml) lists the approved public sources.

### Search and evaluate the corpus

After indexing, configure a local corpus reader to enable `search_docs` in
`serve-mcp`. The same setting lets the local evaluation run both retrieval
methods against one pinned snapshot. Use a database role with read access to
the corpus tables. The Compose example uses the local owner.

```bash
export CORPUS_READ_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe
# Optional: export CORPUS_SNAPSHOT_ID=<snapshot ID printed by docs-index>
uv run --offline --frozen python scripts/eval_retrieval.py
```

The MCP server and evaluator resolve the active snapshot once at startup
unless `CORPUS_SNAPSHOT_ID` selects a prior snapshot. See the
[MCP search and citation example](pagination-scenario.md#search-the-corpus)
and the [measured retrieval results](compatibility.md#phase-3-local-hybrid-retrieval-2026-11-18).

## Run a local investigation

Index the corpus as above and export the snapshot ID from `docs-index`. Start
the MCP server in one terminal with the corpus reader, the pinned snapshot, and
a local bearer credential.

```bash
export CORPUS_READ_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe
export CORPUS_SNAPSHOT_ID='<snapshot_id from docs-index>'
export MCP_PRIMARY_FIXTURE=events
export MCP_LOCAL_TOKEN="$(uv run --offline --frozen python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run --offline --frozen python -m api_debugger.cli serve-mcp
```

In a second terminal, export the same snapshot and credential (as
`MCP_SERVICE_CREDENTIAL`). Run the scripted Gemini demo through the normal
investigation command.

```bash
export CORPUS_SNAPSHOT_ID='<same snapshot_id>'
export MCP_SERVICE_CREDENTIAL='<same MCP_LOCAL_TOKEN>'
export MCP_SERVER_URL=http://127.0.0.1:8765/mcp
export INVESTIGATION_INTEGRATION_REF=lab-demo
export INVESTIGATION_EXPECTED_EVENT=customer.updated
uv run --offline --frozen python -m api_debugger.cli investigate --demo \
  'Customer updates are missing from the sync. The integration should consume customer.updated.'
```

The demo uses three model attempts, three MCP calls, and one synthetic trial
with no cloud credentials or billing. It observes the saved subscription,
retrieves the v1 delivery contract, and proposes `/event_type` changing from
`customer.created` to `customer.updated`. The runner tests the baseline, exact
candidate, healthy one-page regression, and original baseline on four
independent loopback fixtures. The report shows the original missed update,
successful delivery and consumption by the candidate, and the repeat baseline
that still misses the update. It includes the exact diff, candidate fingerprint,
citations, and 18 lab HTTP attempts.

`candidate_ready_for_review` means that the exact candidate passed the synthetic
checks. Approval and application come later. The other report statuses are
`diagnosed`, `partial`, and `clarification_required`.

Pass `--live` in place of `--demo` to authorize Gemini requests for an arbitrary
symptom. Set the verified target, ADC, pricing and explicit budget variables
described in the [Gemini probe setup](live-probe.md), adjusting caps for the
number of turns and tool calls you intend to allow. The CLI uses process-local
reservations with one transport attempt per decision. Completed calls with
usable provider usage release unused token and cost allowance. Reports
keep cumulative reservations and charged amounts separately. An input-size
refusal reports the serialized byte estimate, its limit, and the remaining
model allowance. MCP discovery verifies
the configured integration and snapshot before inference. Model and MCP calls
use the smaller of the per-request timeout and remaining active time. The
authenticated MCP server controls which corpus scopes are searchable.

Set `MCP_PRIMARY_FIXTURE=pagination` or `MCP_PRIMARY_FIXTURE=version` on the
server to investigate the other Phase 1 scenarios with `--live`. The agent
can propose bounded changes to `/pagination/records_path`,
`/pagination/continuation_token_field`, `/pagination/cursor_parameter`,
`/pagination/max_requests`, and `/event_type` as applicable. The saved API
version is pinned. Set `INVESTIGATION_REQUIRED_API_VERSION` to assert an explicit
version requirement. Set `INVESTIGATION_EXPECTED_EVENT` when the user has
specified which event the integration must consume. Missing event intent calls
for clarification before a trial. The backend uses the same trial and HTTP
budgets for checks and regressions as for the baseline and candidate.

## Compare the Phase 4 workflows

Start PostgreSQL and index the corpus as above. The smoke command starts a fresh
authenticated loopback MCP server and seeded lab for each run. It pins the
selected snapshot for all six runs and uses the cached embedding model.

```bash
docker compose up -d --wait postgres
export CORPUS_READ_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe
# Optional: export CORPUS_SNAPSHOT_ID='<snapshot_id from docs-index>'
uv run --offline --frozen python -m api_debugger.cli eval-smoke --stub --max-runs 6 > phase4-smoke.json
```

The fixed workflow prefetches integration context, one request or delivery
observation, and versioned docs before the first model turn. The adaptive
workflow chooses when to request that evidence. Both use the same provider mode,
case inputs, corpus scope, run budgets, proposal validation, and verifier.
The report includes evidence attached to model attempts, the decision trace,
independent diagnosis and citation checks, trial or clarification results,
physical attempts, and elapsed time. MCP attempt counts cover `tools/call`.
The report records the fresh fixture's setup HTTP requests separately from
investigation attempts. See the [measured comparison](compatibility.md#phase-4-paired-smoke-evaluation-2026-11-19).

To opt in to six billable Gemini runs, set verified target and ADC credentials,
explicit per-run budgets, and current token prices as described in the
[Gemini probe setup](live-probe.md). The total run cap must allow the full
pair for all three cases. Keep the corpus settings above. For example, with
the target and pricing variables already set, use these per-run caps.

```bash
export MAX_MODEL_TURNS=5 MAX_TOOL_CALLS=8 MAX_TRIALS=2 MAX_LAB_HTTP_REQUESTS=30
export MAX_ATTEMPTS_PER_REQUEST=1 MAX_RUN_TOKENS=250000 MAX_MODEL_OUTPUT_TOKENS=1024
export PROBE_INPUT_TOKEN_ALLOWANCE=48000 PROBE_REQUEST_TIMEOUT_SECONDS=20
export MAX_ACTIVE_SECONDS=120 MAX_ESTIMATED_RUN_COST=0.50
uv run --offline --frozen python -m api_debugger.cli eval-smoke --live --max-runs 6 > phase4-live-smoke.json
```

The live command uses Gemini over the network even though uv runs offline.
It reserves attempts and estimated cost through the existing provider adapter.
A passing isolated candidate is reported as `candidate_ready_for_review`.

## Validate and run the Phase 6 evaluation suite

The [versioned suite](../eval/investigations-v1.json) contains 36 cases in 20
scenario templates. Each template belongs to one split. Fixture recipes define
the executable lab and observable evidence. Grading expectations are used
after investigation, and the symptom and explicit integration requirements
are the user input.

Validate all definitions without PostgreSQL, MCP, or model calls.

```bash
uv run --offline --frozen python -m api_debugger.cli eval-validate
```

With the indexed local corpus and reader settings from the smoke setup above,
run two development cases with the nonbillable Gemini stub.

```bash
uv run --offline --frozen python -m api_debugger.cli eval-smoke --stub \
  --case pg-first-batch --case amb-event-wrong-kind --max-runs 4
```

Repeat `--case` to select stable IDs or use `--split development`,
`--split validation`, or `--split held-out`. The default `eval-smoke` still
runs the six Phase 4 investigations. A selected suite run uses two
invocations per case. The fixed workflow prefetches its standard evidence
and can use the same MCP tools as the adaptive workflow within the shared
limits. Each invocation gets a fresh copy of the selected fixture.

The JSON report includes the suite version, case split, workflow, raw
outcome, evidence and trial references, counters, and per-case checks.
`candidate_ready_for_review` records a passing isolated trial.
`resolved_verified` requires recorded post-apply verification. Suite
execution reports `completed` when the selected runs return, with the
individual expectation checks alongside each outcome. Use the comparison
command below for post-apply scoring.

### Run and score the comparison

`eval-run` records adaptive, fixed, deterministic, and blind attempts. It
also runs hybrid and keyword-only retrieval against the same pinned corpus,
public scope, top-five limit, and [34 labeled queries](../eval/retrieval-queries.json).
The deterministic baseline checks the saved configuration and tests mismatches
against public contract values. The blind baseline tries one-field changes in
the fixed order of selector, continuation field, cursor key, request cap, then
event topic. Its finite candidate catalog uses the documented names, a few
common alternatives, the seeded lab's one-to-three-page cap, and the two
supported topics. Both baselines use the production patch policy, trial limit,
and verifier.

Opt in to apply with `--apply` and point `EVAL_DATABASE_URL` at a disposable
local database with the execution migrations. Keep the corpus reader
settings from the smoke setup. This example creates the evaluation database
once.

```bash
docker compose exec -T postgres createdb -U checkpoint phase6_eval
export EVAL_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/phase6_eval
OPERATOR_DATABASE_URL="$EVAL_DATABASE_URL" \
  uv run --offline --frozen python -m api_debugger.cli db-migrate

uv run --offline --frozen python -m api_debugger.cli eval-run --stub --apply \
  --case pg-first-batch --case amb-event-wrong-kind --trials 1 --max-runs 8 \
  > phase6-comparison.json
```

Each attempt gets a fresh integration and a separate operator scope.
Eligible candidates go through persisted proposal review, approval, apply,
and post-apply verification. The database keeps the evidence for inspection.
Omit `--apply` to run through isolated trials and export trial-stage results
without writing evaluation integration rows. Select cases or a split
explicitly. The cap must cover four workflows per case per trial.
`--trials 3` schedules independent attempts for a repeated comparison.

Score a saved report offline, optionally with human review annotations.

```bash
uv run --offline --frozen python -m api_debugger.cli eval-score \
  --report phase6-comparison.json --reviews phase6-reviews.json \
  > phase6-scored.json
```

The review file is a JSON array. Each annotation has an `attempt_id`
from the report, a `reviewer`, and Boolean `diagnosis_correct` and
`citations_supported` judgments. Optional `claims_resolution` can flag
a claim expressed in prose, and `notes` can explain the judgment.
Omit `--reviews` to score the report as saved.

Mechanical repair metrics use all scheduled supported attempts.
First-candidate success requires a verified resolution from the first
proposal. Verified credit requires a matching saved revision, operation,
and passing outcome and regression checks. False resolution counts claims
that lack that evidence. Clarification and escalation use the ambiguous
and unsupported cases. Unnecessary changes count healthy cases with an
attempted proposal or apply. Diagnosis, citation support, and joint repair
quality use reviewed denominators. The report also counts unreviewed
attempts and retains individual failures and skipped applies.

Use `--checkpoint PATH` to save a benchmark cell before dispatch and its
result on completion. Reusing the path continues missing cells with the same
source, corpus, suite, model profile, and budgets. Use repeated
`--workflow` filters to execute part of the planned matrix. A cell with
an interrupted dispatch remains visible as unknown. `eval-score --review-packet`
exports evidence and annotation drafts. The [Phase 6 benchmark
report](../eval/phase6-benchmark/REPORT.md) records the observed results and
the live validation blocker.

### Check evaluation report integrity offline

Each `./scripts/verify.sh eval` run creates a unique directory under
`.cache/evaluations/eval-gate-*` with three subdirectories:

- `artifacts/` — input directory containing
  `{development,validation,held-out}.{smoke,checkpoint,scored}.json`
- `summaries/` — gate-generated `summary.json` and `summary.md`
- `logs/` — private step stderr logs and `timings.json`

Run `scripts/check_eval.py` against the `artifacts/` subdirectory of an
existing completed run without PostgreSQL, Docker, network access, or model
calls. Replace `eval-gate-REPLACE_ME` with the name of an actual completed
evaluation gate directory:

```bash
RUN_DIR=".cache/evaluations/eval-gate-REPLACE_ME"
uv run --offline --no-sync --frozen python scripts/check_eval.py \
  --artifacts-dir "$RUN_DIR/artifacts" \
  --suite eval/investigations-v1.json
```

Pass `--expected-revision <40-hex-sha>` and `--expected-snapshot <64-hex-sha>`
to assert exact provenance values (and optional `--retrieval-labels <path>` to
override the default `eval/retrieval-queries.json`). Historical runs are not
required to match the current checkout `HEAD`. The default `stub-matrix` profile
checks schema and suite versions, fingerprints, cross-artifact provenance, stub
mode and model identity, complete unique keys (36 unique cases, 72 smoke
attempts, and 144 matrix attempts), global cross-split matrix attempt and
integration uniqueness, execution/accounting/HTTP budgets, complete retrieval
evidence and recomputed retrieval metrics, raw checkpoint vs scored equality,
recomputed `summary`/`per_attempt`/`coverage` via `load_report()` and
`score_report()`, and recomputed smoke grades via `grade_suite()`. Untrusted
report identifiers, unexpected keys, and raw payloads are redacted from failure
diagnostics. Pass `--mode semantic` to run Stage 2.3B semantic repair correctness and
persisted-outcome verification after integrity checks pass (the default
`--mode integrity` keeps Stage 2.3A integrity-only validation independently
available and sets `semantic_correctness_verified: false`). Semantic mode
reconstructs original fixtures and candidates with production helpers, verifies
exact expected patches, proposal-to-trial links, all four trial legs,
recomputed proposal fingerprints and sequence-2 revisions, operator-facing
`review_record` consistency with the approved proposal, deterministic
`RunChecks` facts across trial and post-apply legs (including failing baseline
invariants), persisted approval / operation / verification chains
(`verified_resolution()` plus additional invariants), protected no-change and
structured event-intent clarification choice invariants, structured observation
receipt chronology, action linkage, and citation linkage (for
`adaptive`/`fixed`), smoke grade criteria,
and `blind` comparison behavior (rejecting incorrect applies and false
resolutions while allowing speculative unapplied searches). It exits
nonzero on failures and distinguishes offline JSON verification from live
PostgreSQL queries and unreviewed human judgments.

To emit reproducible offline summary reports into a separate preview directory
(outside `"$RUN_DIR/artifacts"` and separate from the gate-generated
`"$RUN_DIR/summaries"` so existing evidence and summaries are not overwritten),
replace both placeholders and pass optional `--summary-json` and/or
`--summary-md`:

```bash
RUN_DIR=".cache/evaluations/eval-gate-REPLACE_ME"
PREVIEW_DIR=".cache/evaluations/preview-REPLACE_ME"
uv run --offline --no-sync --frozen python scripts/check_eval.py \
  --artifacts-dir "$RUN_DIR/artifacts" \
  --suite eval/investigations-v1.json \
  --mode semantic \
  --summary-json "$PREVIEW_DIR/summary.json" \
  --summary-md "$PREVIEW_DIR/summary.md"
```

Both outputs render from one versioned summary structure (`scripts/eval_report.py`,
`schema_version: 1`) reusing validated evidence and existing scoring helpers.
Reporting enforces explicit public-output allowlists (patch paths/values, event
topics, check scalars, metadata, and manifest-backed retrieval labels) so
arbitrary untrusted strings, credentials, private paths, and extra nested check
payloads are withheld or redacted from JSON and Markdown. In `--mode integrity`,
scoring matches are labeled as structural (`semantic_correctness_verified: false`,
verified repairs `not_run`), never as semantically verified repairs. Output paths
inside `--artifacts-dir`, symlinks, non-directory ancestors, ancestor/descendant
conflicts, protected input manifests, and protected artifact filenames are
refused before creating directories or files. Both outputs are rendered before
writing; each file is replaced atomically on its own (best-effort cleanup on
write failure, not a multi-file transaction). If integrity or semantic
validation fails, the checker keeps its nonzero exit status and writes clearly
labeled `failed` summaries with sanitized actionable criteria and no passing
benchmark tables. For the automated evaluation gate wired into
[`.github/workflows/quality.yml`](../.github/workflows/quality.yml), see
[Shared evaluation verification](#shared-evaluation-verification).

## Review, approve, and apply a tested candidate

Apply `deploy/postgres/003-durable-execution.sql` (or run `db-migrate` with
`OPERATOR_DATABASE_URL`), index the corpus, and seed the target integration
into `app.integrations`. In local Compose development, all URLs below can point
to `checkpoint_probe`, keeping `APP_OPERATOR_CREDENTIAL` distinct from
`MCP_LOCAL_TOKEN`.

```bash
docker compose up -d --wait postgres
export OPERATOR_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe
export DATABASE_URL="$OPERATOR_DATABASE_URL"
export CORPUS_DATABASE_URL="$OPERATOR_DATABASE_URL"
export CORPUS_READ_DATABASE_URL="$DATABASE_URL"
export APP_OPERATOR_CREDENTIAL="$(uv run --offline --frozen python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export APP_OPERATOR_ID=local-operator

uv run --offline --frozen python -m api_debugger.cli db-migrate --include-corpus
export CORPUS_SNAPSHOT_ID="$(uv run --offline --frozen python -c '
import json, subprocess, sys
out = subprocess.check_output([sys.executable, "-m", "api_debugger.cli", "docs-index", "--manifest", "knowledge/manifest.yaml"], text=True)
print(json.loads(out)["snapshot_id"])
')"
uv run --offline --frozen python -m api_debugger.cli seed-integration \
  --integration lab-demo --fixture events --expected-event customer.updated --required-version v1
```

Run `serve-mcp` and `investigate --demo` as above (`investigate` and `eval-smoke`
remain read-only with respect to `app.integrations`; optionally export
`DATABASE_URL` so runtime reads the current persisted revision). Persist the
`candidate_ready_for_review` report for review, inspect the diff, approve the
exact proposal revision, and apply/verify with a stable operation ID:

```bash
uv run --offline --frozen python -m api_debugger.cli investigate --demo \
  'Customer updates are missing from the sync. The integration should consume customer.updated.' \
  > phase4-report.json
PROPOSAL_REF="$(uv run --offline --frozen python -c '
import json, subprocess, sys
out = subprocess.check_output([sys.executable, "-m", "api_debugger.cli", "review", "submit", "--report", "phase4-report.json"], text=True)
print(json.loads(out)["proposal_ref"])
')"
uv run --offline --frozen python -m api_debugger.cli review show --proposal-ref "$PROPOSAL_REF"
uv run --offline --frozen python -m api_debugger.cli review approve --proposal-ref "$PROPOSAL_REF" --proposal-revision 1
uv run --offline --frozen python -m api_debugger.cli review apply --proposal-ref "$PROPOSAL_REF" --proposal-revision 1 --operation-id op-webhook-1
# Replaying the same operation ID returns the stored outcome without re-applying:
uv run --offline --frozen python -m api_debugger.cli review apply --proposal-ref "$PROPOSAL_REF" --proposal-revision 1 --operation-id op-webhook-1
```

Use `review reject --proposal-ref ...` to close a proposal while preserving the
diagnosis. If post-application loopback verification fails, the failure is
persisted and the previous config is restored as a new revision only when a
compare-and-swap confirms the applied revision is still current.

## Run the webhook investigation with a local worker

Use the PostgreSQL, corpus, seed, and authenticated `serve-mcp` setup above.
Run `db-migrate --include-corpus` again on an existing local database to add
the queue tables. In the worker shell, keep the same database URL, operator
credential, and MCP URL and credential. Set
`INVESTIGATION_INTEGRATION_REF=lab-demo` and export the indexed
`CORPUS_SNAPSHOT_ID`. Clear the event setting to exercise clarification.

```bash
export LANGGRAPH_STRICT_MSGPACK=true
unset INVESTIGATION_EXPECTED_EVENT
uv run --offline --frozen python -m api_debugger.cli runs enqueue --demo \
  'A customer event is missing from the sync.'
# Set RUN_REF to the run_ref printed by enqueue.
uv run --offline --frozen python -m api_debugger.cli runs work-once
uv run --offline --frozen python -m api_debugger.cli runs status --run-ref "$RUN_REF"
# Set QUESTION_ID to the question_id printed by status.
uv run --offline --frozen python -m api_debugger.cli runs reply \
  --run-ref "$RUN_REF" --question-id "$QUESTION_ID" --event customer.updated
uv run --offline --frozen python -m api_debugger.cli runs work-once
# Set PROPOSAL_REF to report.proposals[0].proposal_ref in the worker output.
uv run --offline --frozen python -m api_debugger.cli review show \
  --proposal-ref "$PROPOSAL_REF" --proposal-revision 1
uv run --offline --frozen python -m api_debugger.cli review approve \
  --proposal-ref "$PROPOSAL_REF" --proposal-revision 1
uv run --offline --frozen python -m api_debugger.cli runs work-once
uv run --offline --frozen python -m api_debugger.cli runs status --run-ref "$RUN_REF"
```

Each `work-once` invocation uses its own worker and claims at most one job.
The first two invocations save a checkpoint and return
`clarification_required` and `candidate_ready_for_review`. The final one
uses the stored decision and operation ID, then records
`resolved_verified` after loopback verification. Use `review reject` in
place of `review approve` to end with the stored diagnosis on the next
worker invocation. Repeating the same reply or decision reuses its record.
An unfinished claim stays `claimed` after a worker exits. Use the
confirmed-stop procedure below to continue it.

### Recover a stopped local worker

Run `db-migrate` with the owner profile to install the recovery migration.
Inspect the run with the same operator profile used for review. The claimed
job includes its claim ID, worker ID, PID, and claim timestamp.

```bash
uv run --offline --frozen python -m api_debugger.cli runs status --run-ref "$RUN_REF"
```

On the worker host, match the PID and claim time to the worker you launched.
If it is still running, stop it through the terminal or supervisor that
launched it. Confirm exit by reaping the worker with `wait` when it is
your shell's child, or by checking the supervisor's recorded exit for that
process. With a launcher such as uv, confirm that the reported Python
worker also exited. If the process identity or exit cannot be established,
leave the claim parked. A free database lock or an unreachable host cannot
establish process exit.

Set `CLAIM_ID` to the exact claim ID from the status response after matching
it to the stopped worker.

```bash
uv run --offline --frozen python -m api_debugger.cli runs recover \
  --run-ref "$RUN_REF" --claim-id "$CLAIM_ID" --confirm-stopped
uv run --offline --frozen python -m api_debugger.cli runs work-once
uv run --offline --frozen python -m api_debugger.cli runs status --run-ref "$RUN_REF"
```

Recovery records the authenticated operator and confirmation time, then
requeues the same job. Repeating the command with the old claim ID returns
that record. If the checkpoint already holds a question or report, the
worker publishes it. If apply committed, the worker uses the recorded
operation and completes pending verification or returns the stored
verification result. Conflicting mutation records leave the claim parked
with `recovery_required` and a `recovery_error` in the job status.

Outbound reservations stay charged across restarts. For an interrupted
investigation, the worker conservatively charges time through stop
confirmation and freezes the remaining active time while the job is queued.
Verification keeps its original deadline and request allowance once
verification begins. An older claim without durable accounting can require
operator attention when its spent allowance cannot be established.

## Serve the local investigation API

For the isolated one-command stub demo (`api-debugger-managed-demo`, PostgreSQL
internal to Compose, persistent `down`/`up`, safe `reset`), use
`./scripts/demo.sh up` as documented in [README.md](../README.md#local-quickstart)
and [docs/demo.md](demo.md#managed-demo-lifecycle-and-troubleshooting). For
Playwright browser end-to-end tests against the production console (separate
from `./scripts/verify.sh offline`), see
[docs/demo.md](demo.md#browser-end-to-end-verification-and-rehearsal). The
manual commands below bind PostgreSQL on `127.0.0.1:55432` and are separate
from the managed demo and QA Compose projects.

Use the PostgreSQL and corpus setup under
[Review, approve, and apply a tested candidate](#review-approve-and-apply-a-tested-candidate).
Run the current `db-migrate --include-corpus` before starting the API so the
database has the request-key table. Seed a fresh `lab-demo` events integration
with `--expected-event customer.updated` and build the `web/` console once with
pnpm so `serve-api` serves the production UI over the same origin.

```bash
pnpm --dir web install --frozen-lockfile
pnpm --dir web build
```

Start MCP against that seeded baseline and the pinned corpus snapshot.

```bash
# MCP terminal, with DATABASE_URL, CORPUS_READ_DATABASE_URL and CORPUS_SNAPSHOT_ID exported.
export MCP_PRIMARY_FIXTURE=events
export MCP_LOCAL_TOKEN='<local MCP token>'
uv run --offline --frozen python -m api_debugger.cli serve-mcp
```

In the API and worker terminals, export the same `DATABASE_URL` and
`CORPUS_SNAPSHOT_ID` used above.

```bash
export MCP_SERVER_URL=http://127.0.0.1:8765/mcp
export MCP_SERVICE_CREDENTIAL='<same local MCP token>'
export APP_OPERATOR_CREDENTIAL='<distinct local operator token>'
export INVESTIGATION_INTEGRATION_REF=lab-demo
export LANGGRAPH_STRICT_MSGPACK=true
unset INVESTIGATION_EXPECTED_EVENT

# API terminal (serves the built console at http://127.0.0.1:8000/ and /api)
uv run --offline --frozen python -m api_debugger.cli serve-api

# Worker terminal (polls continuously between jobs and stops cleanly on SIGINT/SIGTERM)
uv run --offline --frozen python -m api_debugger.cli worker
```

Use `runs work-once` in place of `worker` when stepping one queued job at a
time. Both invoke the same single-worker claim and confirmed-stop recovery
service. Open `http://127.0.0.1:8000/` in a browser and enter
`APP_OPERATOR_CREDENTIAL`; the console holds the bearer token in React session
memory only.

`serve-api` listens on `127.0.0.1:8000`. Use `--port` to select another port.
The API saves requests and reads results while the worker runs the seeded
investigation with the Gemini stub. To exercise scope checks, set
`APP_SECONDARY_OPERATOR_CREDENTIAL` to a second operator token before starting
the API. That operator defaults to the `secondary` scope.

Send `Authorization: Bearer <operator token>` to `/api` endpoints. Every POST
also requires an `Idempotency-Key` header. Use one key per logical submission
and reuse it with the same payload to retry. A successful replay returns the
original reference with `reused: true`. Conflicting keys or stale decisions
return HTTP 409. The two health endpoints are public on loopback.

| Endpoint | Request or result |
| --- | --- |
| `POST /api/runs` | Send `symptom` and optionally `integration_ref` and `expected_event`. Returns HTTP 202 with `run_ref` and a status URL in `Location`. Omit the event to use the configured default, or send `null` to leave the intent unspecified. |
| `GET /api/runs/{run_ref}` | Read status, budget and usage, the pending clarification, and any saved proposal with its exact diff and trial summary. |
| `GET /api/runs/{run_ref}/events` | Page through the recorded action trace with `after` and `limit` (1–100). Use `next_after` to continue polling after the worker publishes another stage. |
| `POST /api/runs/{run_ref}/answers` | Send the displayed `question_id` and selected `event`. |
| `POST /api/runs/{run_ref}/approvals` | Send `proposal_ref`, `proposal_revision`, and `decision` (`approved` or `rejected`), with an optional `reason`. |
| `GET /api/runs/{run_ref}/report` | Read the latest published report and any recorded post-apply verification. Returns HTTP 404 until the worker publishes the first report. |
| `GET /api/evidence/{id}` | Use a run-qualified ID from `artifacts` to read a saved citation, observation, trial, or verification from the same authorized run. |
| `GET /health/live`, `GET /health/ready` | Liveness reports the HTTP process. Readiness checks the local database schema and seed and the authenticated MCP tool catalog and pinned scope. |

The verified report has top-level status `resolved_verified` and records the
saved revision and regression checks in `proposal.verification`. The OpenAPI
schema is at `/openapi.json`.
