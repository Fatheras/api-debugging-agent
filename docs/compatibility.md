# Phase 0 compatibility record

Last verified **2026-11-15**, Linux x86_64. The recorded Phase 0 feasibility
checks are complete; deterministic Phase 1 development can proceed. Automated
tests use offline checks or local services with stub Gemini HTTP transports.
Live results below are operator-reported manual runs, separate from the automated
suite. No live probe was repeated for publication.

The runtime is CPython **3.13.18** with uv **0.13.8**. Exact dependencies and
hashes are in [`uv.lock`](../uv.lock): google-genai 3.3.0, mcp 1.30.0,
LangGraph 1.2.21, langgraph-checkpoint 4.3.1,
langgraph-checkpoint-postgres 3.2.0, psycopg 3.3.9, Tenacity 9.1.4,
Pydantic 2.14.3, pydantic-settings 2.16.3, jsonschema 4.26.0,
FastEmbed 0.9.1, ONNX Runtime 1.32.0, pgvector 0.5.1, and pytest 9.2.0.
The digest-pinned database image is in [`compose.yaml`](../compose.yaml);
the observed server was PostgreSQL **16.16**, vector extension **0.8.7**.

## Current results

`passed` records an observed result within the stated scope. Deferred checks
below remain `not_run`; successful imports alone do not count as verification.

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Python, frozen dependencies, offline preflight | passed | Python 3.13.18; deterministic preflight needs no cloud credentials or network. Missing live settings and invalid/non-finite budgets fail with sanitized field errors. |
| Full offline suite | passed | **127 passed, 37 deselected in 1.22s**, exit 0, 2026-11-15. |
| Full integration suite | passed | **37 passed, 127 deselected in 13.14s**, exit 0, 2026-11-15. Real loopback HTTP/MCP, PostgreSQL and cached CPU embeddings; Gemini HTTP is stubbed. |
| Live Gemini → MCP → Gemini | passed | Operator-reported 2026-11-14: `gemini-3.8-flash`, `global`, API `v1`; history round trip and grounding passed; 2 model requests, 1 tool invocation, 1 lab request; `accounting=process_local`. |
| Live Gemini/MCP checkpoint restart | passed | Operator-reported successful process restart and continuation from a PostgreSQL checkpoint with `accounting=durable`. Raw output, run IDs, usage and timings were not supplied for this record. |
| Live structured output | passed | Operator run: exit 0, `structured_output=passed`, `grounding=passed`, 1 model request, 0 tool invocations, 0 lab requests; `accounting=process_local`, Python 3.13.18. Model, location and API version were not confirmed in the run settings. |
| MCP schema bridge | passed | Discovery-derived nested schemas preserve required fields, enums and closed objects in the SDK request. Missing/extra fields, invalid enums, unknown tools and tool errors are handled; unsupported schema constructs are rejected. Gemini transport is stubbed. |
| Structured-output validation | passed | Ten stub cases cover valid output, strict types, wrong count, missing/extra fields, empty summary, malformed JSON, absent candidates, unexpected function calls and excess reported usage. One request per case; no repair request. |
| Confirmed-stop checkpoint and strict serializer | passed | Two child processes use the same PostgreSQL thread and fresh connections. Original part order, call correlation, binary thought signatures and the actual tool response survive reload. One tool/lab action total; strict msgpack is effective before import and blocks unregistered-type reconstruction. |
| Deterministic pagination defect and repaired trial | passed | A wrong continuation field imports 2 of 5 fixture records with 1 HTTP request; the corrected field imports all 5 exactly once with 3 requests. Independent request/ID oracle; candidate chosen by the test. |
| CPU embedding and real pgvector retrieval | passed | Pinned artifact hashes match; finite, normalized 384-dimensional CPU vectors rank the pagination passage first using PostgreSQL cosine distance. Cached-process measurements are recorded below. |
| Durable reservations, retries and unknown outcomes | passed | Reservations commit before each send; a 503 retry needs a new attempt. Failed/unknown attempts stay charged across restart. Token/deadline exhaustion blocks sends before and between attempts; an awaited transport timeout cancels the call and leaves its reservation unknown. |
| Redaction at implemented sinks | passed | Configuration, CLI, child diagnostics, provider/tool errors and captured stdlib logs at INFO and above omit seeded secret canaries. Artifact and trace sinks remain deferred. |

The embedding smoke used `BAAI/bge-small-en-v1.5`, quantized CPU ONNX export
`Qdrant/bge-small-en-v1.5-onnx-Q`, revision
`aa8f8b060edb00e03bfdd08813a2949946c8ba55`. File hashes are in
[`knowledge/embedding-manifest.json`](../knowledge/embedding-manifest.json).
On 2026-11-13, one fresh interpreter with cached artifacts measured **0.178304323 s**
for model construction/load, **0.797852343 s** including import, integrity checks,
load and embedding, and **271440 KiB** current/peak RSS. These are local smoke
measurements; deployment image and uncached startup measurements remain deferred.

The checkpoint selector persists per-run budgets and reservations in PostgreSQL.
The round-trip and structured-output selectors retain process-local accounting.
Estimated costs use operator-supplied pricing; no provider-account billing cap
or automatic failover was verified. Live CLI output did not establish provider
token-usage availability.

## Reproduction

### Phase 1 pagination reuse follow-up (2026-11-17)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Seeded pagination setup/reset and existing MCP HTTP contract | passed | `uv run --offline --frozen pytest -q -m integration tests/integration/test_pagination.py tests/integration/test_model_mcp_probe.py tests/integration/test_schema_bridge_probe.py`: **12 passed in 2.96s**, exit 0. Seed 42 / `pagination-v1`: 2 of 5 customers in 1 request, corrected import of 5 unique customers in 3 requests, then reset of data/configuration/observations and identical repeated imports. Existing stubbed MCP probes pass without changing the HTTP server or client. |
| Offline regression suite | passed | `uv run --offline --frozen pytest -q -m offline`: **127 passed, 37 deselected in 1.22s**, exit 0. |
| Live provider probes during this follow-up | not_run | Not requested; no billable model calls. Historical Phase 0 live results above are unchanged. |

See [local pagination setup/reset](pagination-scenario.md) for reproduction.

### Phase 1 API version mismatch follow-up (2026-11-17)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Version mismatch, selector repair, healthy v1 and reset | passed | Seed 42 / `customer-contract-v1`: v2 with the v1 selector raises `ValueError` after 1 HTTP request and publishes no records, failing completeness. Changing only `records_path` to `data.customers` imports all 5 expected IDs and name/status values without duplicates in 3 requests. Healthy v1 also imports all 5 in 3 requests. Outputs are separate lists; reset restores data/configuration/observations and reproduces the results. Independent expected records remain in the test fixture. |
| Focused real HTTP, stubbed MCP and offline regression checks | passed | One invocation: `uv run --offline --frozen pytest -q tests/integration/test_api_version.py tests/integration/test_pagination.py tests/integration/test_model_mcp_probe.py tests/integration/test_schema_bridge_probe.py tests/test_*.py` — **141 passed in 3.70s**, exit 0 (14 integration, 127 offline). Checks both response envelopes, version/query/cursor errors, pagination/reset, existing MCP observations and offline preflight behavior. |
| Whitespace check | passed | `git diff --check`, exit 0. |
| Live provider probes during this follow-up | not_run | Not requested; no billable model calls. Historical Phase 0 live results above are unchanged. |

The [versioned contract and local command](pagination-scenario.md#versioned-http-contract)
describe the enforced HTTP behavior. This completes the version mismatch slice,
not the full Phase 1 gate. Phase 1 still has the event-subscription fault family
and broader deterministic cases (including empty results/pages) outstanding
(`not_run`). The Phase 1 assignments under Deferred checks also remain
`not_run`: representative Pyright checks for Pydantic/SDK interfaces, and general
dependency/identity/grant preflight plus artifact/manifest CLI checks. Later
persistence types, indexing and deployment portions retain their listed phases.

### Phase 1 event subscription follow-up (2026-11-17)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Valid subscription with wrong intent, corrected subscription and reset | passed | Seed 42 / `customer-events-v1`: `customer.created` receives and consumes exactly `evt-42-created`, with receipt `delivery-sub-1-evt-42-created`. The target `cust-412` keeps name `Dogwood`, failing the intended update invariant, while the unrelated new customer is inserted. Resetting and changing only the subscription to `customer.updated` receives and consumes exactly `evt-42-updated`, with receipt `delivery-sub-1-evt-42-updated`, and changes the target name to `Dogwood North`. The remaining 4 original records stay unchanged and the creation event is excluded. Outputs are isolated; the source snapshot and captured prior evidence remain unchanged. Reset restores mutated data, configuration, subscriptions, receipts and request observations and reproduces the wrong run. Expected records, event IDs and receipts remain in the test fixture. |
| Catalog, subscription validation and delivery filtering | passed | Real loopback HTTP verifies both documented event types, rejection of unknown topics and malformed subscription bodies, unknown-subscription errors, exact filtered payloads, and empty repeat polls with no duplicate receipts. |
| Focused scenarios, stubbed MCP and offline regression checks | passed | One quiet invocation: `uv run --offline --frozen pytest -q tests/integration/test_event_subscription.py tests/integration/test_pagination.py tests/integration/test_api_version.py tests/integration/test_model_mcp_probe.py tests/test_*.py` — **137 passed in 2.27s**, exit 0 (10 integration, 127 offline). No database, cloud credentials or billable inference required. |
| Whitespace check | passed | `git diff --check`, exit 0. |
| Live provider probes during this follow-up | not_run | Not requested; historical Phase 0 live results are unchanged. |

See the [event HTTP contract and local command](pagination-scenario.md#event-subscriptions-and-delivery).
This resolves the event-subscription slice listed as outstanding in the previous
follow-up; all three initial fault families now have a deterministic case.
The full Phase 1 gate is not declared complete. Remaining Phase 1 items are
`not_run`: broader deterministic cases including empty customer results/pages;
representative Pyright checks for implemented Pydantic/SDK interfaces; and
general dependency/identity/grant preflight plus artifact/manifest CLI checks.
Later-phase persistence, indexing and deployment checks retain their assignments
under Deferred checks. Event delivery currently uses in-memory polling; durable
recovery/acknowledgement is outside this slice.

### Phase 1 remaining local checks (2026-11-17)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Empty result and continued empty page over real HTTP | passed | Four new cases cover v1/v2. A final empty array imports `[]` in exactly 1 request. An empty page with a valid encoded continuation imports the expected later record and values in exactly 2 requests. Existing client behavior needed no repair. |
| Representative Pydantic/MCP/Google SDK types | passed | `uv run --offline --frozen pyright --project pyrightconfig.json`: **0 errors, 0 warnings, 0 informations**, exit 0, Pyright **1.1.414**. Scope: config, local checks, CLI/preflight, lab and schema bridge. SDK boundaries now type the discovered MCP tool/session, Google function declaration/call and tool-budget protocol. An initial run found 3 environment-loaded settings constructor diagnostics; the typed shared environment factory resolves them without weakening runtime validation or suppressing diagnostics. |
| Offline and opt-in local preflight CLI | passed | One quiet invocation below verifies offline networking is forbidden, default preflight does not load DB credentials/driver, and manifest/hash/directory checks produce sanitized failures. Real PostgreSQL verifies the configured login identity, rejects an expected-role mismatch, and rejects a login lacking probe grants. |
| Current local resources through CLI | passed | `ARTIFACT_DIRECTORY=.cache/preflight-artifacts EMBEDDING_ARTIFACT_MANIFEST=knowledge/embedding-manifest.json CHECKPOINT_DATABASE_URL=<local Compose probe URL> uv run --offline --frozen python -m api_debugger.cli preflight --component lab --mode deterministic --check-dependencies`: exit 0. Database connectivity, configured checkpoint identity, probe CONNECT/CREATE/CREATEDB grants, directory read/write and actual pinned manifest structure all `passed`. The CLI performs no DB mutations or inference. |
| Cached embedding files in this checkout | not_run | No cache is present/configured. Exact prerequisite: explicitly provision the manifest-pinned files and set `EMBEDDING_MODEL_PATH`. CLI hash verification is covered with matching/missing/corrupt offline fixtures. The deterministic Phase 1 lab does not load embeddings; staging model weights is needed for later retrieval, not this local lab gate. |
| Affected tests and regressions | passed | One invocation: `uv run --offline --frozen pytest -q tests/integration/test_pagination.py tests/integration/test_api_version.py tests/integration/test_event_subscription.py tests/integration/test_preflight_dependencies.py tests/integration/test_model_mcp_probe.py tests/integration/test_schema_bridge_probe.py tests/test_*.py` — **158 passed in 4.00s**, exit 0 (21 integration, 137 offline). Includes all three fault families and stubbed MCP regressions; no billable inference. |
| Whitespace check | passed | `git diff --check`, exit 0. |
| Live provider probes during this follow-up | not_run | Not requested. Historical Phase 0 results remain unchanged. |

**Phase 1 is ready to close for the current local deterministic lab scope.**
All three initial defects fail their independent invariants under the wrong
configuration and pass with the known correct configuration; seeded resets,
healthy-version regression, empty cases, representative types and applicable
local preflight checks are verified. No remaining local Phase 1 blocker is known.
This supersedes the outstanding local items in earlier follow-ups, without
claiming the later application/persistence/cloud checks passed.

Exact prerequisites for remaining `not_run` component checks are implemented in
the CLI and documented in [local preflight](local-preflight.md): Phase 2 needs
a persistent configured MCP service/discovery contract; Phase 3 needs the corpus
manifest/indexer (and a staged model cache for retrieval); Phase 5 needs migrations,
restricted runtime roles/object grants and SQLAlchemy persistence types; Phase 8
needs GCS/workload identity and explicit cloud connectivity configuration. The
current checkpoint setup role's grants do not verify production runtime grants.

### Phase 2 local read-only MCP slice (2026-11-18)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Official MCP client against the CLI over Streamable HTTP | passed | `uv run --offline --frozen pytest -q --tb=short tests/integration/test_observation_mcp.py`: **1 passed in 0.75s** after correcting CLI startup. The test starts real lab runs for seeds 42 and 43, discovers and calls all four tools, and verifies bounded pagination, empty results, strict inputs, denied cross-scope references and cursors, and absence of credential and input canaries from replies and CLI output. |
| Affected Phase 1 and stubbed Phase 0 regressions | passed | **23 passed** on loopback across the event, pagination, API-version, model/MCP, schema bridge and probe-redaction integration modules. |
| Offline regressions | passed | **137 passed** from `tests/test_*.py` in the initial targeted invocation. The sandbox denied loopback sockets in that invocation, so only the affected integration tests were rerun with loopback access. |
| Whitespace and type checks | passed | `git diff --check` exited 0. Pyright reported **0 errors, 0 warnings, 0 informations** for the new MCP modules. |
| MCP Inspector, dependency-preflight discovery and live provider probes | not_run | The official Python client verified local discovery independently. No billable inference was run. |

The local CLI serves an in-memory snapshot for each configured scope. See
[startup and discovery](pagination-scenario.md#read-only-mcp-observations).

### Phase 2 local MCP diagnostics and evidence (2026-11-18)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Official client diagnostics and scoped evidence | passed | `uv run --offline --frozen pytest -q --tb=short tests/integration/test_observation_mcp.py tests/integration/test_event_subscription.py tests/integration/test_pagination.py tests/integration/test_api_version.py`: **11 passed in 1.44s**. The real CLI served customer-list probes, two isolated baseline trials reproducing the saved subscription, and bounded, redacted evidence for startup and diagnostic references. The same invocation rejected unsupported operations, configuration overrides and cross-scope evidence reads, and passed the existing read-only MCP and Phase 1 regressions. |
| Whitespace and type checks | passed | `git diff --check` exited 0. Pyright reported **0 errors, 0 warnings, 0 informations** for the changed Python modules. |
| Redirect and timeout failure paths, MCP Inspector, and live provider probes | not_run | The real lab fixtures exercise successful HTTP operations and a returned HTTP 400. No billable inference was run. |

### Phase 2 authenticated bridge and discovery (2026-11-18)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Focused bridge, MCP and preflight suite | passed | `uv run --offline --frozen pytest -q --tb=short tests/integration/test_schema_bridge_probe.py tests/integration/test_model_mcp_probe.py tests/integration/test_observation_mcp.py tests/test_preflight.py` returned **140 passed in 6.26s**. |
| Ordered Gemini tool turn | passed | The pinned Gemini SDK used an HTTP stub and the pinned official MCP client connected to the real authenticated loopback CLI. Discovery built all seven declarations in one catalog, fingerprinted the original schemas, and replayed the original content and binary signature. Six responses kept call order and IDs, including a sanitized MCP failure and three calls rejected before dispatch. The Phase 0 fixture verified nested and enum constraints. |
| Opt-in MCP dependency discovery | passed | The real endpoint returned seven tools and a schema fingerprint. An unauthorized token produced only the fixed failure code in the report. The default preflight test forbade networking and ignored MCP settings. |
| Probe redirect and timeout | passed | A deterministic redirect fixture recorded one outbound customer-list request. A timeout injected at the lab HTTP transport returned `TIMEOUT` over the normal CLI, with the canary absent from the response and server output. |
| MCP Inspector | passed | Inspector **2.16.0** listed all seven tools and returned `status: ok` for an authenticated `get_integration_context` call over loopback Streamable HTTP. npm emitted an engine-version warning on local Node.js **24.20.0**, and both commands exited 0. See the [reproduction commands](pagination-scenario.md#mcp-inspector). |
| Whitespace and type checks | passed | `git diff --check` exited 0. Pyright returned **0 errors, 0 warnings, 0 informations**. |
| Real Gemini verification | not_run | The provider transport was stubbed. Live acceptance of the seven-tool declarations and ordered responses requires an explicit bounded probe. |

The local Phase 2 exit gate passed. The official Python client and Inspector
both discovered and exercised the service. The automated tests rejected invalid
inputs and denied cross-scope requests.

### Phase 3 local corpus indexing (2026-11-18)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Pinned CPU model and local PostgreSQL/pgvector publication | passed | The existing cache script verified all seven artifact hashes. After applying `deploy/postgres/002-corpus.sql`, the normal CLI published **3 documents and 8 chunks** at snapshot `0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`. Embedding fingerprint `2356e648c6a02ed46a1320bfd90bb9f464dfc6610312fdf429b6988f92bec8d6`. |
| Focused corpus, embedding, and preflight suite | passed | `uv run --offline --frozen pytest -q --tb=short tests/integration/test_corpus_index.py tests/integration/test_embedding_smoke.py tests/test_corpus_sources.py tests/test_preflight.py` returned **131 passed in 9.45s**. The CLI reused the same IDs and rows for identical input, published changed content under a new snapshot, and rolled back a database failure during chunk insertion. An oversized section exceeded 512 tokens before splitting, and every stored chunk used at most 300 tokens including special tokens. The tests verified vector dimensions and norms, the GIN full-text index, and the missing-cache diagnostic. |
| Whitespace and type checks | passed | `git diff --check` exited 0. Pyright returned **0 errors, 0 warnings, 0 informations** for the indexer and shared embedding modules. |
| Hybrid retrieval and labeled query evaluation | not_run | This slice builds and publishes the corpus. Retrieval and evaluation belong to the next slice. |

See the [local indexing example](local-development.md#index-the-local-documentation-corpus).

### Phase 3 local hybrid retrieval (2026-11-18)

The evaluation used snapshot
`0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`
with the `public` scope and five results per query for both methods. The
[34 labeled queries](../eval/retrieval-queries.json) live outside the indexed
corpus. Recall@5 averages the fraction of labeled sections retrieved for each
answerable query. Hit@1 counts queries whose first result is a labeled section.

| Method | Recall@5 | Labeled sections found | Hit@1 | Unanswerable queries with results |
| --- | ---: | ---: | ---: | ---: |
| Hybrid | **100%** | 30/30 | **75.00%** (21/28) | 6/6 |
| Keyword-only | **96.43%** | 29/30 | **78.57%** (22/28) | 5/6 |

Hybrid met the provisional **85% Recall@5** target on all 28 answerable
queries. Keyword-only missed the event catalog for `pa-05`.

- Hybrid Hit@1 misses were `ex-08`, `pa-01`, `pa-02`, `pa-04`, `pa-05`,
  `pa-06` and `ve-04`.
- Keyword-only Hit@1 misses were `pa-01`, `pa-02`, `pa-05`, `pa-06`,
  `ve-04` and `ve-08`.
- Unanswerable queries were scored separately. Keyword-only returned no
  result for `un-06`. Hybrid returned candidates for all six, so this
  ranking evaluation does not establish reliable abstention.

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Labeled evaluation | passed | After setting `CORPUS_READ_DATABASE_URL` and the snapshot above in `CORPUS_SNAPSHOT_ID`, `uv run --offline --frozen python scripts/eval_retrieval.py` exited 0 with the scores above. |
| Targeted retrieval, corpus, MCP and preflight suite | passed | `uv run --offline --frozen pytest -q --tb=short tests/integration/test_corpus_retrieval.py tests/integration/test_corpus_index.py tests/integration/test_observation_mcp.py tests/integration/test_schema_bridge_probe.py tests/test_corpus_ranking.py tests/test_preflight.py` reported **138 passed, 1 failed in 14.12s** after resolving a test module name collision. Moving pgvector adapter registration before cursor creation fixed the failing retrieval test. The focused rerun of `tests/integration/test_corpus_retrieval.py` reported **1 passed in 3.98s**. It verified the eight-tool bridge and preflight catalog, versioned retrieval, denied cross-scope citations, embedding fingerprint checks and snapshot pinning across activation. |
| Whitespace and type checks | passed | `git diff --check` exited 0. Pyright reported **0 errors, 0 warnings, 0 informations** for the affected retrieval, indexing, MCP and evaluation modules. |

The local Phase 3 exit gate passed for the approved synthetic corpus. The
official MCP client retrieved versioned evidence and read back authorized chunk
citations. The evaluation measures retrieval on this snapshot.

### Phase 4 local investigation (2026-11-19)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Seeded investigation | passed | Scripted Gemini HTTP transport, real authenticated loopback MCP, and the indexed PostgreSQL corpus. The trace was `get_integration_context → inspect_event_delivery → search_docs → finish_investigation`. The SDK sent three requests with three MCP tool calls. The CLI returned `diagnosed` and cited `lab-demo:delivery:1` and chunk `c33dc22e69d6f4d24999e6a914473b9ad2e14f911156e1829f48ab3662e61114` at `#/paths/~1v1~1event-deliveries/post` in `customer-events.openapi.yaml`, API `v1`, snapshot `0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`. |
| Continuation, terminal actions, and budgets | passed | The next model request included the real MCP result with matching call IDs, preserved response order and the original thought-signature bytes. Tests covered mismatched integration and snapshot, a specific missing fact, an invented citation, repeated actions, model and MCP ceilings before another send, and in-flight deadline cancellation on both paths. |
| Targeted tests | passed | Frozen offline pytest over `test_investigation.py`, `test_observation_mcp.py`, `test_model_mcp_probe.py`, `test_schema_bridge_probe.py`, and `test_probe_limits.py` reported **28 passed in 9.34s**. After fixes and adding the deadline checks, the affected rerun of `test_investigation.py` and `test_observation_mcp.py` reported **14 passed in 7.67s**. |
| Whitespace and types | passed | `git diff --check` exited 0. After correcting type errors, Pyright reported **0 errors, 0 warnings, 0 informations** for the investigation, CLI, settings, and MCP server modules. |
| Billable provider and verified application | not_run | The local run used a fixed script over the regular SDK transport and graph. Live provider behavior, model diagnostic quality, and verified application remain deferred. |

See the [local investigation command](local-development.md#run-a-local-investigation).

### Phase 4 isolated candidate trial (2026-11-19)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Seeded CLI trial | passed | The Gemini stub cited the MCP delivery and the v1 corpus contract, then proposed `/event_type` from `customer.created` to `customer.updated`. The baseline missed the intended event, the candidate delivered and consumed it with all five expected records and values, the healthy one-page regression passed, and a fresh repeat of the baseline reproduced the miss. The report returned `candidate_ready_for_review` with three model attempts, three MCP attempts, and 18 real loopback HTTP attempts across the four lab runs. |
| Focused frozen tests | passed | The targeted investigation, trial, Phase 1, MCP observation, probe-limit, and preflight invocation reported **165 passed, 1 setup error in 6.33s** because local PostgreSQL was stopped. After starting the Compose service, the seeded CLI test passed in **3.56s**. Checks covered selector, pagination, and event patches, invalid evidence and stale baseline refusal, failed-check feedback, baseline reuse, and trial and HTTP limits before further dispatch. |
| Whitespace | passed | `git diff --check` exited 0. |
| Billable Gemini and verified application | not_run | The seeded demo used the scripted transport and an isolated configuration copy. Approval and application are deferred. |

### Phase 4 paired smoke evaluation (2026-11-19)

`uv run --offline --frozen python -m api_debugger.cli eval-smoke --stub --max-runs 6`
exited 0 using PostgreSQL 16.16, real authenticated loopback MCP and
customer HTTP, and indexed snapshot
`0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`.
Six runs used the same budgets and a fresh copy of each fixture for each
workflow. MCP counts are tool calls. Lab HTTP counts cover the investigations.
Fixture setup took one HTTP request per version or pagination run and five
per event run, outside the measured investigation. Elapsed time includes MCP
session setup and the investigation.

| Case | Workflow | Outcome | Model | MCP | Lab HTTP | Trials | Seconds |
| --- | --- | --- | ---: | ---: | ---: | ---: | ---: |
| Version mismatch | Adaptive | `candidate_ready_for_review` | 4 | 3 | 6 | 1 | 0.2906 |
| Version mismatch | Fixed | `candidate_ready_for_review` | 1 | 3 | 6 | 1 | 0.2319 |
| Competing explanations | Adaptive | `candidate_ready_for_review` | 4 | 3 | 6 | 1 | 0.2500 |
| Competing explanations | Fixed | `candidate_ready_for_review` | 1 | 3 | 6 | 1 | 0.2432 |
| Ambiguous event intent | Adaptive | `clarification_required` | 1 | 0 | 0 | 0 | 0.0282 |
| Ambiguous event intent | Fixed | `clarification_required` | 1 | 3 | 0 | 0 | 0.1867 |

- Both version runs cited `lab-demo:request:1` and v2 List Customers chunk
  `0ab401f37ff825737fc3ae44e38209964ddb0619f3458a12ffc37206e2700dce`.
  The selector changed from `customers` to `data.customers`. The baseline
  returned no records and the candidate verified all five.
- Both pagination runs cited `lab-demo:request:1` and v1 Pagination chunk
  `f052780791f15b934f74c5c85ec9b5a9c7ba473dc3f32a10bbc849750f747403`.
  The adaptive model saw the first request return HTTP 200 with two records
  and a continuation marker, then chose `search_docs` on model attempt 3.
  The fixed workflow supplied those docs with the request observation on
  attempt 1. Changing only the marker in the observed SDK request changed the
  scripted next action to `finish_investigation` with insufficient evidence.
  The patch changed `continuation_token` to `next_cursor` and verified all
  five records from a two-record baseline.
- All four candidates passed the healthy one-page regression and reproduced
  the failure in a fresh baseline replay. The rubric passed their diagnoses
  and citation support independently of those trial results.
- Both event runs asked which customer event the integration should consume
  before any proposal or trial. The fixed workflow had the saved delivery
  and the v1 docs. The adaptive workflow asked from the symptom alone.

The fixed workflow used three fewer model attempts on each repair. The adaptive
workflow saved three MCP calls on the clarification. This scripted smoke
exercises the decision and verification paths. It does not measure live
diagnostic quality or establish an elapsed-time advantage.

Frozen targeted pytest over `test_phase4_smoke.py`, `test_investigation.py`,
`test_investigation_trials.py`, `test_model_mcp_probe.py`, and
`test_schema_bridge_probe.py` reported **38 passed in 10.93s**.
`git diff --check` exited 0. The live Phase 4 agent-value gate is **not_run**.

### Phase 5 durable review, apply, and verification (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Webhook happy path, replay, and operation conflicts | passed | `db-migrate`, `seed-integration`, read-only `serve-mcp`, `investigate --demo`, `review submit`, `review list/show`, `review approve`, and `review apply` ran against PostgreSQL 16.16 and loopback HTTP (`customer.created` → `customer.updated`). Investigation left `app.integrations` untouched; approval bound operator identity, timestamp, proposal revision, and fingerprint; apply updated `app.integrations` atomically; loopback verification recorded `resolved_verified`; replay reused the stored result (`replayed=true`); differing inputs on the same `operation_id` returned `OPERATION_CONFLICT`. |
| Supported proposal families | passed | Paired stub investigations for `version` (`records_path`: `customers` → `data.customers`, preserving `v2`) and `pagination` (`continuation_token_field`: `continuation_token` → `next_cursor`) persisted, approved, applied, and passed post-apply loopback verification. |
| Rejection, authorization scope, stale baseline, and tampering | passed | Rejection closed the proposal with diagnosis and citations preserved; secondary-scope credentials were rejected (`NOT_AUTHORIZED`) on show/approve/reject/apply; pre-approval apply returned `APPROVAL_REQUIRED`; intervening baseline edits and DB proposal tampering failed inside the write transaction (`STALE_BASELINE`, `PROPOSAL_FINGERPRINT_MISMATCH`). |
| Failed verification, guarded CAS restore, and pending-verification retry | passed | Budget-exhausted and loopback invariant failures (`SAVED_CHECKS_FAILED`) restored the prior config as a new revision (`config_seq=3`) via CAS; an intervening edit during verification blocked restore and marked `needs_operator_attention`; a crash after apply commit resumed pending verification without re-applying the config. |
| Offline checks and static types | passed | `pyright --project pyrightconfig.json` reported **0 errors, 0 warnings, 0 informations**; `-m offline` (`175 passed`) verified operator auth/scope settings, diff reconstruction, fingerprints, and canary redaction with networking disabled. |
| Focused local Postgres and loopback integration checks | passed | `tests/integration/test_durable_execution.py`, `test_investigation.py`, `test_investigation_trials.py`, and `test_observation_mcp.py` reported **37 passed**; `git diff --check` exited 0. |
| Live Vertex probes, full adaptive-vs-fixed eval, and Phase 5 next-slice items | not_run | Kept out of this slice by scope. Worker scheduling (`SKIP LOCKED`), graph interrupt/resume, confirmed-stop worker recovery, and restricted runtime SQL roles/grants remain `not_run`. |

### Phase 5 queued webhook investigation (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| PostgreSQL queue and local worker | passed | A locked queued row was skipped, the claim and worker IDs committed before execution, the active-job unique index rejected a second job for a claimed run, and a fresh connection left prior claims parked. An overlapping worker could not acquire the local worker slot. |
| Clarification, review, and fresh-process resume | passed | Three separate `runs work-once` processes used one PostgreSQL LangGraph thread. The nonbillable Gemini stub paused for a webhook event topic. A stored reply of `customer.updated` resumed through a passing trial and paused for review. The report retained the original action trace, corpus snapshot, citations, and cumulative allowance use. The clarification and review commands reused identical submissions and refused stale or conflicting inputs. |
| Approved apply and rejected diagnosis | passed | Approval queued one job with a preassigned operation ID. The worker reached `resolved_verified` and the saved config advanced once from sequence 1 (`customer.created`) to sequence 2 (`customer.updated`). Rejection resumed to `diagnosed`, preserved the report, and left sequence 1 intact. |
| Focused regression batch and reruns | passed | The frozen offline pytest batch over the worker, durable execution and review, checkpoint restart, and investigation modules reported **29 passed, 2 failed**. Both failures came from the stub expecting an MCP observation in the clarification response. After correction and checkpoint validation updates, the final rerun of both failed worker cases reported **2 passed in 37.18s**. Pyright reported **0 errors, 0 warnings, 0 informations** for the affected modules. |
| Phase 0 PostgreSQL checkpoint restart probe | passed | The three existing stubbed probe cases passed in the same batch, including the confirmed-stop history round trip and the two provider-error cases. |
| Offline preflight and whitespace | passed | Deterministic lab preflight exited 0 on Python 3.13.18. Optional dependency and live checks were `not_run`. `git diff --check` exited 0. |
| Confirmed-stop worker reconciliation, full evals, and live Vertex | not_run | The queue leaves unfinished claims parked. The existing Phase 0 restart probe covers its own controlled checkpoint scenario. |

See the [worker commands](local-development.md#run-the-webhook-investigation-with-a-local-worker).

### Phase 5 confirmed-stop worker recovery (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Confirmed stop and lost apply response | passed | A real worker subprocess stopped after the atomic apply commit and before the outcome checkpoint and verification. The test sent SIGTERM and observed process exit. Without confirmation the recovery command refused, and a live worker held the slot. Explicit confirmation requeued the exact job once and recorded the operator and timestamp. Ordinary workers left the abandoned claim parked. |
| Same thread, operation, and saved revision | passed | The restarted worker used the original PostgreSQL thread and operation. It verified the saved webhook at sequence 2 with `customer.updated` and returned `resolved_verified`. The recovered run wrote one operation and one verification result. Recovery after verification commit reused that result. |
| Stale approval and inconsistent mutation records | passed | An intervening revision after approval caused recovered pending apply to return `STALE_BASELINE`. Missing applied revision history caused recovery to park with `MUTATION_OUTCOME_UNKNOWN`. The scoped operator check and stale claim check refused recovery. |
| Saved wait and spent allowances | passed | Recovery published a checkpointed clarification without another model attempt. A stopped model dispatch retained its reservation and exhausted the original attempt cap after resume. Recovery after the first verification reservation retained it and recorded nine total reservations, including the eight used by the finished check. |
| Focused regression batch | passed | Frozen offline pytest over `test_worker_recovery.py`, `test_investigation_worker.py`, and the existing stale-baseline and pending-verification tests reported **11 passed in 106.56s** on PostgreSQL 16. Deterministic offline preflight and `git diff --check` passed. |
| Further Phase 5 and release checks | not_run | Restricted runtime SQL roles and grants, persisted cancellation and retry handling, live Vertex, and GKE recovery were outside this local slice. |

See the [local worker recovery procedure](local-development.md#recover-a-stopped-local-worker).

### Phase 6 versioned evaluation suite (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Suite definitions | passed | `eval-validate` validated 36 fixtures and 20 templates, with 18 development, 6 validation, and 12 held-out cases. The 18 supported repairs are evenly divided across pagination, API version, and event subscriptions. The other cases comprise 6 ambiguous or missing-evidence, 4 healthy, 4 unsupported, and 4 noisy. |
| Paired development smoke | passed | `eval-smoke --stub --case pg-first-batch --case amb-event-wrong-kind --max-runs 4` ran against the indexed local corpus and authenticated loopback MCP. Both workflows reached `candidate_ready_for_review` after changing the field to `next_cursor` in one passing isolated trial. Adaptive used 4 model and 3 MCP attempts, fixed used 1 model and 3 MCP attempts, and both used 6 trial HTTP attempts. Both workflows asked which event topic was required and proposed no patch for the ambiguous case. |
| Focused offline checks | passed | **135 passed, 1 deselected**. Tests check schema and split validation, fixture independence, supported patch definitions, and selection errors before connecting to services. Targeted Pyright, deterministic lab preflight, and `git diff --check` passed. |
| Held-out execution and release evaluation | not_run | Release scoring, additional baselines and retrieval ablations, repeated held-out trials, and live Gemini remain deferred. |

See the [evaluation commands](local-development.md#validate-and-run-the-phase-6-evaluation-suite).

### Phase 6 scoring and comparison (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Scoped apply and verified scoring | passed | The two-case development comparison scheduled eight independent attempts. Adaptive, fixed, and deterministic each scored **1/1** for both verified resolution and candidate-trial success. Blind scored **0/1** in both under the same one-trial cap. Three disposable integrations advanced to sequence 2 and the original seeded integration stayed at its baseline. Trial-only evidence earned no verified credit. A mismatched revision or missing regression also earned no verified credit. |
| Clarification and review | passed | Each workflow scored **1/1** for clarification and proposed no patch on the ambiguous case. False resolution was **0/2** for each workflow. All eight attempts remained unreviewed in the sample report. A fixture annotation exercised offline rescoring without supplying a human judgment for the sample. |
| Matched retrieval comparison | passed | One pinned snapshot and 34 identical labeled queries per mode, with public scope and top five. On 28 answerable queries, hybrid macro recall was **100%** and keyword-only **96.4%**. Raw labeled evidence found was **30/30** and **29/30**, respectively. |
| Focused offline batch | passed | **15 passed in 12.05s** on the seeded local PostgreSQL and loopback lab with the Gemini stub, including the legacy smoke path and stale baseline/tamper guards. Deterministic preflight, targeted Pyright, and `git diff --check` passed. |
| Held-out, human review, and live provider | not_run | The three-trial held-out run, real diagnosis and citation annotations, and live Vertex execution remain pending. The development sample supports no release-quality estimate. |

See the [comparison and scoring commands](local-development.md#run-and-score-the-comparison).

### Phase 6 held-out benchmark (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Live configuration, access, and usage | passed | The configured Vertex profile passed configuration preflight. Adaptive validation received two real Vertex responses and recorded 3,740 provider tokens. |
| Live validation through saved-config verification | failed | `pg-query-key` hit `input_allowance_exceeded` at the 16,000 input allowance before adaptive's third provider request and before fixed's first. Both stopped before a candidate trial or apply. |
| Offline held-out baseline matrix | passed | The same configured ceilings were used for 72 independently seeded attempts. On 21 supported attempts each, deterministic verified **21/21** and blind verified **15/21**. Both recorded **0/36** false resolutions. |
| Resume, scoring, and retrieval | passed | The focused offline batch reported **2 passed**. Matched retrieval on 28 answerable queries had **100%** hybrid and **96.4%** keyword-only query-averaged recall@5, with **30/30** and **29/30** evidence labels found. Deterministic preflight, targeted Pyright, and `git diff --check` passed. |
| Live held-out and human grading | not_run | The validation blocker left 36 adaptive and 36 fixed held-out cells untouched. No human annotations were supplied. The 72 recorded held-out reports are in the review packet. |

See the [benchmark report and reproduction commands](../eval/phase6-benchmark/REPORT.md).

### Phase 6 live validation resume (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Fixed Vertex-to-verification validation | passed | At the 32,000 allowance, the targeted fixed replay reached `resolved_verified` in three Vertex calls with 16,819 provider tokens and passing saved and regression checks. The original fixed attempt had stopped before its fifth call at the input guard. |
| Adaptive Vertex-to-verification validation | failed | Adaptive used four Vertex calls and 144,384 of the 150,000 reserved-token cap. The fifth call would require another 36,096 tokens. Provider usage was recorded for all four responses. |
| Live held-out and human grading | not_run | The adaptive validation blocker left all 72 live held-out cells pending. Rescoring preserved the 72 offline records and the 0/72 held-out review coverage. |

See the [validation resume report](../eval/phase6-benchmark/REPORT.md#live-validation-resume-at-32000).

### Phase 6 completed live matrix (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Revised live validation | passed | At a 45,000 input allowance and 300,000-token run ceiling, adaptive and fixed each recorded `resolved_verified` and provider usage on `pg-query-key`. |
| Held-out matrix and provenance | passed | Scored all 144 cells, including 72 new Vertex cells and the 72 original offline cells. Separate checkpoints retain their source and budget profiles. |
| Live verified-resolution target | failed | Adaptive and fixed each verified **0/21** supported attempts and had **0/36** structured false resolutions. The dominant failures were the combined token/cost reservation guard and the serialized-input guard. |
| Diagnosis and citation review | not_run | All 144 held-out results remain unreviewed. Joint repair quality has no reviewed denominator. |

See the [benchmark report](../eval/phase6-benchmark/REPORT.md).

### Live model budget admission (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Local settlement and diagnostics | passed | Four known stub responses released enough headroom for a fifth call under the original token ceiling. Missing and incomplete usage kept the full charge, repeat settlement did not release it twice, and an oversized request wrote a numeric diagnostic before dispatch. |
| Phase 0 durable accounting and restart regressions | passed | PostgreSQL recorded completion and settlement together, kept failed and unknown attempts fully charged, and ignored duplicate completion. Eleven focused accounting and checkpoint tests passed after the final type-only edits. |
| Bounded Vertex validation | passed | The existing 45,000/300,000/$0.30 profile was used on `pg-query-key` once per workflow. Adaptive recorded 7 calls and 32,735 charged tokens. Fixed recorded 4 calls and 21,807 charged tokens. Both reached `resolved_verified`. |
| Held-out benchmark rerun | not_run | The original 144-cell benchmark was preserved. |

See the [admission investigation and validation commands](../eval/phase6-budget-admission/REPORT.md).

### Phase 6 held-out follow-up after usage settlement (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Matched follow-up matrix and artifact scoring | passed | All 72 new Vertex cells were scored with 72 compatible offline cells. The original checkpoint, validation records, fixture definitions, and scoring rules remained intact. |
| Live verified-resolution target | failed | Adaptive and fixed each verified **0/21** supported cells, with **0/36** structured false resolutions each. Combined token/cost refusals fell from 42 to zero. Input refusals rose from 17 to 53 at the unchanged input limit. |
| Human diagnosis and citation review | not_run | All 144 combined attempts remain unreviewed. |

See the [follow-up report and reproduction commands](../eval/phase6-follow-up/REPORT.md).

### Phase 7 local investigation API (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Seeded HTTP investigation | passed | Real loopback FastAPI and MCP, local PostgreSQL, and the Gemini stub. The worker published a clarification and the exact `/event_type` diff. After HTTP approval the worker saved the corrected revision, passed the saved-config and regression checks, and published a `resolved_verified` report. The API served the stored verification by its run-qualified evidence ID. |
| Request replay and authorization | passed | Concurrent approval submissions and replay after an API restart referenced one approval and left one review job. Stale and conflicting submissions returned HTTP 409. The restricted operator received HTTP 403 on the primary run and its artifacts, and the MCP credential received HTTP 401 on the application API. |
| Health endpoints | passed | Liveness responded over loopback. Readiness passed with the migrated local database and authenticated MCP scope and returned HTTP 503 with MCP stopped. The readiness checks made no inference requests. |
| Focused local checks | passed | **150 tests passed in 126.51s** across the HTTP console, worker, recovery, durable review and preflight. Deterministic lab preflight, targeted Pyright, the offline uv lock check, and `git diff --check` passed. |
| Live provider and cloud checks | not_run | The HTTP flow used the seeded local worker and Gemini stub. |

See the [local API startup and endpoint contract](local-development.md#serve-the-local-investigation-api).

### Phase 7 local investigation console (2026-11-29)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Same-origin web console walkthrough | passed | Real headless Google Chrome for Testing 150.0.7871.24 drove the built `web/dist` React/TypeScript UI served by FastAPI (`127.0.0.1:8000`) against local PostgreSQL 16, authenticated `serve-mcp`, and the continuous `worker` loop with the Gemini stub. Entered session bearer credential in memory (zero `localStorage`/`sessionStorage`/cookie writes), enqueued the incomplete `lab-demo` webhook run (`run-3c5ec558e4ab44d68524bbd1445345bd`), answered `customer.updated` for `question_id` `b406b7068b22cb3cb28b6c0a79248af9`, inspected the `/event_type` diff (`customer.created` → `customer.updated`) at proposal revision `1`, approved, reached `resolved_verified` (`verify-24e41392a6f847d0b708d97f9f547c7d`), and downloaded non-empty `.md` (5,658 bytes) and `.json` (13,742 bytes) reports with no credential leakage and zero browser console/page/HTTP errors. |
| Retry idempotency and HTTP 409 refresh | passed | Real Chrome verification exercised `503` submission retry on run start, clarification answer, and proposal decision reusing identical `Idempotency-Key` headers, and verified real FastAPI HTTP `409` responses (`STALE_QUESTION` and `PROPOSAL_ALREADY_DECIDED`) triggered immediate run refresh and displayed the changed question/proposal conflict banner. |
| Continuous local worker command | passed | `worker --poll-interval` calls `run_one_job`, sleeps between empty polls, completes the full clarification/review/apply lifecycle, and exits cleanly between jobs on `SIGTERM`/`SIGINT` without claiming another queued job. |
| Frontend, offline, static, and integration checks | passed | `pnpm --dir web typecheck`, `pnpm --dir web build`, deterministic lab preflight, `uv sync --offline --frozen`, targeted Pyright (**0 errors, 0 warnings, 0 informations**), **177 passed** offline tests (`tests/test_*.py`), **12 passed in 128.52s** integration tests (`test_console_api.py`, `test_worker_loop.py`, `test_investigation_worker.py`, `test_worker_recovery.py`), and `git diff --check` all exited 0. |
| Live provider and cloud checks | not_run | The console walkthrough and worker checks used the local seeded lab and Gemini stub. |

### Phase 8 private networking and checkpoint bootstrap preparation (2026-11-30)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Default loopback enforcement and private target validation | passed | Offline checks (**196 passed** across `tests/test_*.py`) verified default loopback bind/URL/DB targets, preserved diagnostic probe loopback restrictions (`CHECKPOINT_DATABASE_URL`), rejected untrusted hosts/URLs/`Host` headers, verified DB connection helpers omit `hostaddr` for configured private targets, and verified MCP Bearer auth + `Host`/`Origin` enforcement. |
| Private service targets and TCP connection path | passed | Integration test drove `db-migrate --include-corpus`, `docs-index`, `seed-integration`, `serve-mcp` (`0.0.0.0`), `serve-api` (`0.0.0.0`), and `runs work-once` over a non-default-loopback TCP forwarder (`127.0.0.2`) and `Host: mcp:<port>` with `POSTGRES_TRUSTED_HOSTS`, `MCP_ALLOWED_HOSTS`, and `MCP_TRUSTED_URLS` explicitly set, verifying `/health/ready` and MCP auth/Host/Origin checks. |
| Operator checkpoint bootstrap and pre-claim worker validation | passed | `db-migrate` runs `PostgresSaver.setup()` in schema `app` idempotently while preserving existing checkpoints. Both `runs work-once` and `worker` reject missing checkpoint schema, missing/false `LANGGRAPH_STRICT_MSGPACK`, late `LANGGRAPH_STRICT_MSGPACK` export (`STRICT_SERIALIZATION_REQUIRED`), missing/untrusted `MCP_SERVER_URL`, and missing checkpoint DML grants before claiming any job, leaving queued jobs `queued`. |
| Restricted non-DDL runtime role execution | passed | After `db-migrate` and schema/DML grants, a PostgreSQL login with `NOCREATEDB NOSUPERUSER` and no `CREATE` privilege on `app` or `public` processed the full seeded webhook lifecycle (`clarification_required` → `candidate_ready_for_review` → `resolved_verified`) with `OPERATOR_DATABASE_URL` unset. |
| Phase 0 probes and static checks | passed | `uv sync --offline --frozen`, `preflight --component lab --mode deterministic`, Pyright (**0 errors, 0 warnings, 0 informations** across `pyrightconfig.json` and modified runtime modules), and the focused integration batch (**26 passed in 163.24s** across `test_phase8_bootstrap.py`, `test_checkpoint_restart.py`, `test_investigation_worker.py`, `test_worker_loop.py`, `test_worker_recovery.py`, `test_console_api.py`, `test_observation_mcp.py`, and `test_preflight_dependencies.py`) exited 0. |
| Live provider probes and cloud/GKE checks | not_run | No billable Gemini calls were requested; GKE Workload Identity, live Vertex AI, GCS artifact backend, and Cloud SQL connectivity remain deferred. |

### Phase 8 container packaging and Compose smoke (2026-11-30)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Multi-stage non-root application container build | passed | Built `api-debugger:phase8` (`785,758,547` bytes / `786MB` Docker disk usage, `215MB` content size) from `Dockerfile` using `python:3.13.18-slim-bookworm` (`.python-version`), `uv.lock` (`--frozen --no-dev --no-editable`), `web/pnpm-lock.yaml` (`pnpm install --frozen-lockfile && pnpm build`), SQL migrations (`deploy/postgres`), approved knowledge files (`knowledge/manifest.yaml`, `knowledge/corpus/`, `knowledge/embedding-manifest.json`), and SHA-256 verified embedding artifacts (`.cache/embedding-model`). Container runs as UID/GID `10001:10001` (`app`), passes `preflight --component lab --mode deterministic` from `WORKDIR /tmp` with `embedding_manifest: passed` and `embedding_artifacts: passed`, and loads UI/migrations/knowledge/embeddings via explicit env paths (`WEB_DIST_DIR`, `POSTGRES_MIGRATIONS_DIR`, `CORPUS_MANIFEST_PATH`, `EMBEDDING_ARTIFACT_MANIFEST`, `EMBEDDING_MODEL_PATH`). |
| Opt-in Compose service isolation and DML-only runtime role | passed | Using `compose.yaml` + `compose.smoke.yaml` with `POSTGRES_TRUSTED_HOSTS=["postgres"]`, `MCP_TRUSTED_URLS=["http://mcp:8765/mcp"]`, and `MCP_ALLOWED_HOSTS` including `mcp`/`mcp:8765`, explicit bootstrap steps (`db-migrate --include-corpus`, `bootstrap-role`, `docs-index`, `seed-integration`) ran with owner credentials while `mcp`, `api`, and `worker` ran read-only (`cap_drop: ["ALL"]`, `no-new-privileges:true`, UID `10001`) using only `app_runtime` (`has_schema_privilege(app, CREATE) = false`, `has_schema_privilege(public, CREATE) = false`). Console published only on `127.0.0.1:8000` (`GET /` 200, built asset `/assets/index-CH4lowh3.js` 200 / `285937` bytes, `/health/ready` 200); MCP port `8765` remained private on the Compose network (refused on host `127.0.0.1:8765`), and private-network `search_docs` returned `5` results for snapshot `0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`. |
| End-to-end Compose HTTP smoke and DB-backed MCP scope refresh | passed | Run 1 (`run-6dfbc03f052b4ba79d92862ce3c9f938`, seeded `customer.created`) progressed over HTTP through `clarification_required` → answer `customer.updated` → `candidate_ready_for_review` → approval → `resolved_verified`, advancing `app.integrations` to `config_seq=2` (`a74fa0cea1e01090ab2ad7c918cc7e38f9b540a5491a669766582d524192dcb7`). Without restarting `mcp` or reseeding, Run 2 (`run-ce688b84c30b471d8693c7b88b1a9fd1`) bound the updated `baseline_revision`, avoided `SCOPE_MISMATCH`, executed `get_integration_context`, `inspect_event_delivery`, `search_docs`, and `propose_config_patch` (`EMPTY_DIFF`), ended as `partial` (`budget_exhausted`), and left `app.integrations` unchanged (`config_seq=2`, `customer.updated`). Stale rev1 checkpoint resumption and `open_mcp_session` single-leaf `BaseExceptionGroup` unwrapping still fail closed with `SCOPE_MISMATCH`. |
| Offline checks, type check, and focused integration regression | passed | `uv sync --offline --frozen`, `preflight --component lab --mode deterministic`, Pyright (`0 errors, 0 warnings, 0 informations`), offline suite (**200 passed** across `tests/test_*.py`), and focused integration suite (**22 passed in 85.58s** across `test_mcp_scope_refresh.py`, `test_observation_mcp.py`, `test_phase8_bootstrap.py`, `test_console_api.py`, `test_corpus_index.py`, `test_corpus_retrieval.py`, `test_durable_execution.py`) passed, and `git diff --check` exited `0`. |
| GKE Workload Identity, GCS artifacts, Cloud SQL, and live probes | not_run | `artifact_backend="gcs"` is unimplemented (`local_checks.py`), `cloud_identity` and live Gemini probes are `not_run` (stub transport only), Cloud SQL socket/TLS paths (`validate_postgres_url` rejects Unix socket `/cloudsql/...` paths) and GKE manifests/IAM/Secret Manager/horizontal worker locking remain pending. |

### Phase 8 Terraform and Helm deployment preparation (2026-12-01)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Terraform bootstrap and lab stack formatting and validation | passed | `terraform fmt -check -recursive infra`, `terraform -chdir=infra/bootstrap validate`, and `terraform -chdir=infra/lab validate` (`Terraform 1.17.2`, `hashicorp/google v6.50.0` via `-backend=false`) exited `0`. `infra/bootstrap/` keeps the protected state bucket, retained artifact bucket, Artifact Registry repo (`immutable_tags = true`), and deployer identity independent with `prevent_destroy = true`. `infra/lab/` defines explicit `project_id`, `region`, and `vertex_location`, a VPC-native private-node GKE Autopilot cluster with non-wildcard authorized control-plane CIDRs, private PostgreSQL 16 Cloud SQL (`ipv4_enabled = false`), scoped workload identities (`roles/aiplatform.user` only on `worker`), and Secret Manager secret containers without credential values in Terraform state. |
| Helm chart lint, template rendering, and manifest boundaries | passed | `helm lint` (`Helm v3.22.1`) passed across default `values.yaml`, `values-demo.yaml`, and `values-bootstrap.yaml`. `helm template` rendered 12 runtime manifests for the initial demo (`ClusterIP` services for `api` and internal `mcp`, no `Ingress`, single `worker` with `strategy.type: Recreate` and `LANGGRAPH_STRICT_MSGPACK=true`, shared digest-pinned image, Cloud SQL Auth Proxy native sidecars on `127.0.0.1:5432`, Gemini `stub` mode, `ARTIFACT_BACKEND=local`, and runtime-only credentials with zero `OPERATOR_DATABASE_URL`/`CORPUS_DATABASE_URL`/`owner-db` references) and 5 separate bootstrap manifests (`db-migrate`, `docs-index`, `seed-integration` Jobs using `api-debugger-db-operator` and `api-debugger-owner-db`). Unsafe overrides (`worker.replicas=2`, `LoadBalancer`, `NodePort`, mutable image tag, `agent.mode=live`, `artifacts.backend=gcs`, `app.exposureMode=public`, overlapping secret names) failed template rendering as expected. |
| Offline deployment checks, existing offline suite, type check, and whitespace | passed | `UV_OFFLINE=1 uv run --frozen python -m api_debugger.cli preflight --component lab --mode deterministic`, `UV_OFFLINE=1 uv run --frozen pyright --project pyrightconfig.json` (**0 errors, 0 warnings, 0 informations**), `UV_OFFLINE=1 uv run --frozen pytest -q tests/test_*.py` (**203 passed** including `tests/test_deployment_configs.py`), and `git diff --check` exited `0`. |
| Cloud provisioning, live Vertex AI, GCS artifacts, and GKE recovery | not_run | Configuration and rendered manifests only; no cloud infrastructure was provisioned (`terraform apply` / `helm upgrade` `not_run`). Live Vertex AI worker execution, persistent GCS artifact storage (`ARTIFACT_BACKEND=gcs`), Cloud SQL `pgvector` extension/role smoke, Dataplane V2 `NetworkPolicy` validation, seeded GKE runs, confirmed-stop worker Pod recovery, and lab teardown/recreate/restore remain pending in the [GCP deployment guide](gcp-deployment.md#remaining-cloud-acceptance-work-phase-8-cloud-gate). |

See the [GCP deployment lifecycle and teardown runbook](gcp-deployment.md).

### Phase 8 live Vertex AI worker mode and Helm wiring (2026-12-01)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Live Vertex worker selection, pre-claim validation, and checkpoint pinning | passed | Added `007-worker-backend.sql` (`app.runs.agent_backend`), `WorkerEnvironmentSettings.agent_mode` (`stub` default, `live`), pre-claim `LiveProbeSettings` + per-request budget admission in `WorkerRuntimeSettings` for both `worker` and `runs work-once`, backend/model/target claim & resume pinning in `claim_job` and `RunContext.agent_backend`, and `deploy/chart/values-live.yaml` (`agent.mode=live` injected only into `worker`; `api` and `mcp` startup requirements unchanged). |
| Helm chart modes and Terraform validation | passed | `helm lint` (`Helm v3.22.1`) passed across default `values.yaml`, `values-demo.yaml`, `values-live.yaml`, and `values-bootstrap.yaml`. `helm template` rendered 12 runtime manifests each for `values-demo.yaml` (`AGENT_MODE=stub`) and `values-live.yaml` (`AGENT_MODE=live`, `gemini-3.8-flash`, `GOOGLE_CLOUD_LOCATION=global`, `PROBE_PRICING_REVISION=vertex-gemini-3.8-flash-global-2026-11-29`) with `ClusterIP` services, single `Recreate` worker, and zero `AGENT_*` env vars on `api` or `mcp`; `--set agent.mode=live` without required `agent.live.*` settings failed template validation. `terraform fmt -check -recursive infra` and `terraform validate` (`infra/bootstrap`, `infra/lab`) exited `0`. |
| Offline checks, type check, and focused PostgreSQL 16 integration suite | passed | `UV_OFFLINE=1 uv run --frozen python -m api_debugger.cli preflight --component lab --mode deterministic`, Pyright (**0 errors, 0 warnings, 0 informations**), offline suite (**224 passed** across `tests/test_*.py` including legacy `RunContext` msgpack compatibility and incomplete live-setting refusal tests), focused integration batch (**18 passed in 176.39s** across `test_live_worker_mode.py`, `test_phase8_bootstrap.py`, `test_investigation_worker.py`, `test_worker_loop.py`, `test_console_api.py`, `test_worker_recovery.py`), and `git diff --check` exited `0`. |
| Bounded live Vertex AI API-to-queue webhook validation probe | passed | Executed one bounded webhook run (`run-447c009177004b2985a3704685fb2539`) via `POST /api/runs` on `serve-api` (`127.0.0.1`, no Vertex env) -> `runs work-once` (`AGENT_MODE=live`, `eval/phase6-benchmark/profile-45000.sh`, ADC on `PROJECT_ID`, `gemini-3.8-flash`, `global`, `v1`) with `serve-mcp`. Worker bound `agent_backend='live'`, made **8 Vertex AI calls** and **19 MCP calls**, recorded provider usage on all 8 responses (`prompt_token_count: 22,295`, `candidates_token_count: 468`, `thoughts_token_count: 824`, `total_token_count: 23,587`), and settled usage charges from `392,768` reserved tokens (`$0.39288`) down to **`23,587` charged tokens (`$0.02156625`)**. Run stopped cleanly before turn 9 at the **`45,000`-byte serialized input guard** (`status: "partial"`, `terminal_reason: "budget_exhausted"`, `model_error: "input_allowance_exceeded"`, `estimate: 45,099`, `limit: 45,000`), without reaching proposal approval or verification (`config_seq=1`, `customer.created`). |
| GKE Workload Identity Vertex execution, GCS artifacts, and cloud recovery | not_run | Live Vertex validation ran against local PostgreSQL 16 and host ADC; in-cluster GKE Autopilot provisioning (`terraform apply` / `helm upgrade`), `worker` Workload Identity (`roles/aiplatform.user`), Dataplane V2 `NetworkPolicy` Vertex egress, `ARTIFACT_BACKEND=gcs`, and GKE Pod recovery remain pending in the [GCP deployment guide](gcp-deployment.md#remaining-cloud-acceptance-work-phase-8-cloud-gate). |

See the [GCP deployment lifecycle and teardown runbook](gcp-deployment.md).

### Phase 8 GCS sanitized artifact export and readback (2026-12-01)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Sanitized GCS export, create-only retry, and authorized API readback (`ARTIFACT_BACKEND=gcs`) | passed | Added `008-gcs-exports.sql` (`app.runs.report_version`, `app.run_exports`), `artifact_storage.py` (`HttpGCSArtifactClient` using ADC + GCS JSON API `ifGenerationMatch=0`, deterministic `runs/<run_ref>/v<report_version>/` keys, credential/DSN scrubbing), `run_exports.py`, post-commit worker export hook in `investigation_worker.py`, independent retry CLI (`runs export --run-ref` / `--pending`), and scope-checked readback routes (`GET /api/runs/<run_ref>/export`, `GET /api/runs/<run_ref>/export/evidence/<ref>`). Offline `HttpGCSArtifactClient` over `httpx.MockTransport` and injected-store tests verified create-only upload order, lost-response/412 content-match recovery, mismatch refusal (`EXPORT_CONTENT_MISMATCH`), independent retry without re-applying/re-verifying after post-commit failure, secret redaction, and `403 NOT_AUTHORIZED` before any GCS access. |
| Offline export test batch, Helm GCS config, and PostgreSQL regression checks | passed | `UV_OFFLINE=1 uv run --frozen pytest -q tests/test_*.py` (**229 passed**, including `tests/test_gcs_exports.py`, `tests/test_deployment_configs.py`, `tests/test_container_paths.py`, `tests/test_preflight.py`), Pyright (**0 errors, 0 warnings, 0 informations**), deterministic preflight (`preflight --component lab --mode deterministic` default and `ARTIFACT_BACKEND=gcs` offline config check), Helm lint/template across `values-demo.yaml`, `values-live.yaml`, `values-gcs.yaml`, and `values-bootstrap.yaml` (keeping `artifacts.backend=local` default and rejecting `artifacts.backend=gcs` without valid `artifacts.bucket`), `terraform fmt`/`validate`, `10 passed in 98.27s` on PostgreSQL 16 (`test_phase8_bootstrap.py`, `test_console_api.py`, `test_investigation_worker.py`, `test_live_worker_mode.py`), and `git diff --check` exited `0`. |
| Real GCS bucket upload, ADC/Workload Identity permissions, and GKE readback | not_run | All GCS upload/readback checks ran offline using `httpx.MockTransport` and an in-memory injected storage client without cloud credentials or network access; live bucket upload (`roles/storage.objectUser` on `worker`), `preflight --check-dependencies` GCS check, and authorized API readback (`roles/storage.objectViewer` on `api`) against the retained `artifact_bucket_name` remain recorded to run later in GKE in [gcp-deployment.md](gcp-deployment.md#remaining-cloud-acceptance-work-phase-8-cloud-gate). |

See the [GCP deployment lifecycle and teardown runbook](gcp-deployment.md).

### Phase 8 local live webhook validation (`resolved_verified`, 2026-12-01)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Serialized input size breakdown (sizes only) | passed | Measured with the existing serializer across baseline `45,000`-byte refusals (`eval/phase6-follow-up/held-out-live.json`: `53/72` `input_allowance_exceeded` stops at `45,075–53,720 B`), `config` + 10 tool declarations measured `11,809 B` (`11,814 B` with webhook event prompt; `11,817 B` after `patch_declaration()` `enum` normalization; `10,191 B` raw `GenerateContentConfig` JSON, `2,688 B` wrapped `system_instruction`, `10,794 B` wrapped tool declarations). Across held-out refusals, `mcp_responses` averaged `20,031.5 B` adaptive / `18,961.7 B` fixed (`search_docs`: `594,433 B` across `108` calls with `135/501` repeated chunks across `27/72` multi-search runs, max `20,209 B`; `read_evidence`: `98,057 B` across `152` calls with `27/27` chunk reads overlapping `search_docs`), and preserved `model_history` + overhead averaged `15,699.4 B` / `16,520.9 B`. On a calibrated 8-turn / 19-MCP webhook replay, bounding `search_docs`/`read_evidence` lowered serialized input from `57,165 B` (`13,059 B` `search_docs`, `11,476 B` `read_evidence`) to `49,994 B` (`8,006 B` `search_docs`, `9,358 B` `read_evidence`). |
| Bounded retrieval, Vertex patch schema normalization, and named smoke profile | passed | Updated `src/api_debugger/investigation.py` to bound new model-facing `search_docs` (`MODEL_SEARCH_MAX_RESULTS=5`, `MODEL_SEARCH_EXCERPT_BYTES=768`, `MODEL_SEARCH_MAX_BYTES=5632`, deduplicating already-seen chunk references) and `read_evidence` (`MODEL_READ_EVIDENCE_EXCERPT_BYTES=2048`) responses while retaining evidence references and full sanitized evidence in run state/artifacts and preserving Gemini response `parts`, `thoughtSignature`s, and function-call order. Added `_replace_const_with_enum` in `patch_declaration()` so `propose_config_patch` emits single-value `enum` instead of JSON Schema `const` (fixing Vertex AI constrained-decoding collapse that previously forced `/pagination/cursor_parameter` `EMPTY_DIFF` retries up to `repeated_action` at `52,165 B` on turn 9 in `run-8d357221ea4f47e58c67f8fa196066d3`). Added `scripts/profile-live-webhook-smoke.sh` (`PROBE_INPUT_TOKEN_ALLOWANCE=64000`, `ARTIFACT_BACKEND=local`, preserving `MAX_RUN_TOKENS=300000`, `MAX_ESTIMATED_RUN_COST=0.30`, `MAX_MODEL_TURNS=15`, `MAX_TOOL_CALLS=25`, `MAX_TRIALS=3`, `MAX_LAB_HTTP_REQUESTS=100`, `MAX_ATTEMPTS_PER_REQUEST=3`, `MAX_MODEL_OUTPUT_TOKENS=4096`, `MAX_ACTIVE_SECONDS=300`) while keeping the published Phase 6 benchmark (`eval/phase6-benchmark/*`, `eval/investigations-v1.json`) and `deploy/chart/values-live.yaml` unchanged. |
| Bounded live webhook E2E (`API -> queue -> worker -> approval -> resolved_verified`) | passed | Executed live webhook run `run-5744c5f93a56430f941f335cf2ee5ecc` via `POST /api/runs` -> `runs work-once` (`scripts/profile-live-webhook-smoke.sh`, local artifacts, seeded `lab-demo` on `customer.created` requesting `customer.updated`). Turn-by-turn serialized input sizes remained within `64,000 B` across 5 Vertex AI calls: `12,337 B` (turn 1: config `11,817 B`, initial prompt `520 B`, model history `2 B`), `15,435 B` (turn 2: model history `1,656 B`, MCP `1,442 B`), `25,821 B` (turn 3: model history `4,179 B`, `search_docs` `6,064 B`, `read_evidence` `854 B`, other MCP `2,416 B`, MCP total `9,276 B`), `30,700 B` (turn 4: model history `6,240 B`, MCP total `12,065 B`), and `34,006 B` (turn 5: model history `7,638 B`, MCP total `13,944 B`). Provider usage across 5 responses: `prompt_token_count: 16,255`, `thoughts_token_count: 899`, `candidates_token_count: 546`, `total_token_count: 17,700`, settled from `340,480` reserved (`$0.31680`) to **`17,700` charged tokens (`$0.01761000`)**. Worker paused at `candidate_ready_for_review` with `[{'path': '/event_type', 'before': 'customer.created', 'after': 'customer.updated'}]`; after `POST /api/runs/run-5744c5f93a56430f941f335cf2ee5ecc/approvals`, `runs work-once` verified the applied change (`verify-c1d71f0aa69a4d9dad98678a56f64f0b`, `http_attempts: 8`, `saved` 5 customers and `healthy_regression` 2 customers both `customer.updated`, `op-57a59a9d4aa444fc8cb58dfc40112de1` `verified_resolved`), advancing saved `lab-demo` config once (`config_seq` `1` -> `2`, revision `a74fa0cea1e01090ab2ad7c918cc7e38f9b540a5491a669766582d524192dcb7`, `customer.updated`), storing `13` local artifacts, and reaching `status: "resolved_verified"`, `terminal_reason: "resolved_verified"`. |
| Offline checks, type check, and PostgreSQL 16 integration regression suite | passed | `UV_OFFLINE=1 uv run --frozen pytest -q tests/test_model_retrieval_bounds.py tests/test_*.py` (**233 passed in 2.54s**), Pyright on `src/api_debugger/investigation.py` (**0 errors, 0 warnings, 0 informations**), PostgreSQL 16 integration suite (`tests/integration/test_investigation.py`, `test_phase4_smoke.py`, `test_live_worker_mode.py`, `test_investigation_worker.py`, `test_console_api.py`: **19 passed in 64.46s**), deterministic `preflight --component lab --mode deterministic`, and `git diff --check` exited `0`. |

See the [GCP deployment lifecycle and teardown runbook](gcp-deployment.md).

### Phase 8 private GKE live Vertex and GCS smoke (2026-12-02)

*Note: Environment-specific identifiers (`PROJECT_ID`, `PROJECT_NUMBER`,
`OPERATOR_CIDR`, `SQL_PRIVATE_IP`, `TF_STATE_BUCKET`, `ARTIFACTS_BUCKET`, and
`ARTIFACT_REGISTRY_REPOSITORY`) in the historical Phase 8 records below replace
the original environment values used when those runs executed.*

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Bootstrap & lab Terraform provisioning (`infra/bootstrap/`, `infra/lab/`) | passed | Applied saved `infra/bootstrap` (`12` created, `0` changed, `0` destroyed) and migrated bootstrap state to `gs://TF_STATE_BUCKET/bootstrap/default.tfstate`; verified shared APIs keep `disable_on_destroy = false`. Applied saved `infra/lab` (`44` created: private GKE Autopilot `api-debugger-gke` in `us-central1` restricted to operator CIDR `OPERATOR_CIDR`, private Cloud SQL PostgreSQL 16 `api-debugger-pg16` tier `db-custom-1-3840` at private IP `SQL_PRIVATE_IP`, PSA peering, 4 Workload Identity GSAs, 4 Secret Manager secret containers). Fixed `infra/lab/gke.tf` after live `403` pull failure on Autopilot `ek` nodes: removed ignored `node_config` (which caused Autopilot to fall back to default Compute SA `PROJECT_NUMBER-compute@developer.gserviceaccount.com` and reject `cluster_autoscaling` overrides with `400 Overriding Autopilot autoscaling settings is not allowed`) and added `data.google_compute_default_service_account.default` with scoped `roles/artifactregistry.reader` on repository `api-debugger` (`1` resource added in-place, zero cluster replacement). Also updated [gcp-deployment.md](gcp-deployment.md) with `--set networkPolicy.cloudSqlCidr=${SQL_PRIVATE_IP}/32` for bootstrap Jobs and in-VPC `app_runtime` role creation. |
| Digest-pinned image push and ordered Cloud SQL bootstrap | passed | Built `linux/amd64` container from committed `e8f8ecd2fb5a793a7e22021e4a56f2f67ce8c595` (`api-debugger:e8f8ecd`), pushed to `ARTIFACT_REGISTRY_REPOSITORY@sha256:569d586029eb100cadb5a0342175f1d1c8b4fab25157d8e8d075ce0569214fb2` (`us-central1`), and pinned `cloud-sql-proxy:2.14.2` to `sha256:7d2c1b6ed1b92a0320ddf5bb540164797355fcd2ba81d5990aba4262f8753ed1`. Created `db_owner_operator` and Secret Manager versions out-of-band, installed/verified `gke-gcloud-auth-plugin` (`0.5.21`), created `app_runtime` (`NOCREATEDB NOSUPERUSER NOCREATEROLE NOINHERIT`), ran `db-migrate` (`001-vector.sql`, `002..008`, `checkpoint_schema_version: 9`, non-DDL grants verified), `docs-index` (`chunk_count: 8`, `document_count: 3`, `snapshot_id: 0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`), and `seed-integration` (`lab-demo`, `config_seq: 1`, `customer.created`), then deleted bootstrap Jobs and `api-debugger-owner-db` secret from `api-debugger`. |
| Private live Vertex + GCS Helm deploy & seeded webhook E2E (`resolved_verified`) | passed | Deployed `api-debugger` release with `-f deploy/chart/values-live.yaml -f deploy/chart/values-gcs.yaml`, `cloud.vertexLocation=global`, `agent.live.probeInputTokenAllowance=64000`, `maxRunTokens=300000`, `maxEstimatedRunCost="0.30"`, `artifacts.bucket=ARTIFACTS_BUCKET`, `app.corpusSnapshotId=0bd8bf4ab4252caff98f05d38792e9fdb61911c087cc10863886109753024b4d`, and `networkPolicy.cloudSqlCidr=${SQL_PRIVATE_IP}/32` (`api`, `mcp`, `worker` `2/2 Running` behind `ClusterIP` services; accessed via `kubectl port-forward`). Worker pod verified `GOOGLE_APPLICATION_CREDENTIALS=None` with `api-debugger-worker` Workload Identity. First webhook run `run-7c946c2e7ffd4fc3beb10356e3678428` completed 2 Vertex AI turns (`3,873` tokens) and exported `v2` artifacts to GCS before stopping `partial` (`model_error: "provider_http_504"`, `config_seq=1` unchanged). Second run `run-7a182cbe105242a6bc26b2a9078fa52e` completed 6 Vertex AI turns (`prompt_token_count: 25,303`, `thoughts_token_count: 1,166`, `candidates_token_count: 717`, `total_token_count: 27,186`, `$0.02603850` charged), 11 MCP calls, and 1 trial (`trial-f9eeb51aa4f94a0ba65e0d2980ddbe98`), proposed `proposal-bcf5031ae99e410db71acbaf2252a8f2` (`[{'path': '/event_type', 'before': 'customer.created', 'after': 'customer.updated'}]`), received operator API approval (`approval-836af246593c49c8a4ce6da7cdd1b99c`), verified (`verify-263ae334c8464d859bcba078982b9ba4`, `op-5915bf59b8504b029a05ca1ade0ee90e`), advanced `lab-demo` once (`config_seq` `1` -> `2`, `a74fa0cea1e01090ab2ad7c918cc7e38f9b540a5491a669766582d524192dcb7`, `customer.updated`), and reached `status: "resolved_verified"`. |
| Sanitized GCS export and authorized API readback | passed | Worker published `runs/run-7a182cbe105242a6bc26b2a9078fa52e/v3/report.json` (`13,488 B`) and `13` evidence objects (`12,608 B`) under `v3/evidence/` (`app.run_exports.status = completed`, `attempts = 1`). Port-forwarded `GET /api/runs/run-7a182cbe105242a6bc26b2a9078fa52e/export` returned `200` (`sha256: f096aa11258ce849f2acec3e1d1a0928f96e3b38ec3684d4f026516bf044c252`, `report.status: resolved_verified`), `GET /api/runs/run-7a182cbe105242a6bc26b2a9078fa52e/export/evidence/870ead7ba67a73e7052da95a1176605b178d9bbbad6ee5a4b16fef27ac31c02c` returned `200` (`sha256: 22038c1a4310c1469f1190b8065055b178d9bbbad6ee5a4b16fef27ac31c02c`), and unauthenticated export requests returned `401`. |
| Targeted deployment checks & final GKE recovery/teardown gate | passed / pending | `terraform fmt -check -recursive infra`, `terraform -chdir=infra/bootstrap validate`, `terraform -chdir=infra/lab validate`, `helm lint` (`values-demo.yaml`, `values-live.yaml` + `values-gcs.yaml`), `UV_OFFLINE=1 uv run --frozen pytest -q tests/test_deployment_configs.py tests/test_gcs_exports.py tests/test_container_paths.py` (**12 passed in 1.18s**), deterministic `preflight --component lab --mode deterministic`, and `git diff --check` exited `0`; `infra/lab/` left running (`not_run`: abrupt Pod confirmed-stop recovery `runs recover --confirm-stopped` and manual `infra/lab` teardown/recreate/restore remain for the final Phase 8 step). |

See the [GCP deployment lifecycle and teardown runbook](gcp-deployment.md).

### Phase 8 GKE recovery and database restore (2026-12-03)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Completed-run durability after GKE worker restart | passed | Restarted the idle deployment from Pod `api-debugger-worker-786779899c-gfvtm` to `api-debugger-worker-786779899c-6vcpv`. Authorized API reads before and after the restart returned `run-7a182cbe105242a6bc26b2a9078fa52e` as `resolved_verified`, the same GCS `v3` report SHA-256 `f096aa11258ce849f2acec3e1d1a0928f96e3b38ec3684d4f026516bf044c252`, and all 13 evidence objects with matching hashes. Unauthenticated export returned `401`. The source database still had `lab-demo` at `config_seq=2`, `customer.updated`. |
| Interrupted-job confirmed-stop recovery in GKE | passed | Used the same deployed worker image in a one-shot stub Job with a fresh `lab-demo` events seed in disposable database `api_debugger_phase8_fault` on the private PostgreSQL instance. Hooked `_apply_approved_config_tx` as in the integration test and exited after it committed. The fault marker bound review job `483840e9-b679-4cff-8747-d0a3b7ff488e`, worker UUID `cbdac8cb-78d9-466e-8203-b56638c7d99f`, and claim `24c6089a-5483-4a0b-9038-71ea9d4d9dfa` to Pod `api-debugger-isolated-fault-d2bwk`, UID `70fda8be-c72e-4d94-86fa-22c545d09b14`. Recorded `state.terminated` for worker container `containerd://737626d754d51d3e51b658e1fb7f126b88d9848a7545e8c487e747fb9a323136` on a Ready node, exit `137` at `2026-12-04T01:09:07Z`, before confirming the stop at `2026-12-04T01:12:21.945828Z`. At exit, the operation was `applied_pending_verification` with zero verification requests and results. The replacement completed the same review job under new claim `13cff448-cb39-4c4d-b999-fe5ddd00edb3`. SQL confirmed one checkpoint thread and the same run and thread `run-79d417c8f90a4d4082f16e60a15bacbd`, one operation `op-5704227ca6ea496ea5f6e88d0d5e5d1d`, one revision advance `1 → 2`, one passing verification `verify-2f446039bae14dd7842d974af4676c9a` after eight verification HTTP requests, and one recovery record. Removed the temporary Jobs and database after saving the record. The CLI relied on operator attestation backed by Kubernetes evidence. |
| Cloud SQL backup and disposable PostgreSQL restore | passed | PostgreSQL 16.16 dumped `api_debugger` through the existing API Pod's Cloud SQL proxy. Restored into `api_debugger_phase8_restore` in a separate, network-isolated local pgvector PostgreSQL 16 container. Restored rows matched the dump's source snapshot, including the completed smoke run, exact config revision `a74fa0cea1e01090ab2ad7c918cc7e38f9b540a5491a669766582d524192dcb7`, revision history `1, 2`, one passing verification, completed GCS export metadata, and the run's 17 checkpoints, 75 checkpoint blobs, and 114 checkpoint writes. Stopped the disposable container. The final archive is `$HOME/.local/state/api-debugger/backups/api-debugger-pg16-2026-12-03-final.dump` (363,831 bytes, SHA-256 `ed665ddde3885c9d652a2b5c8b5c6d4cfb0e350e371ec7bf1982a737c040d065`). The adjacent `.verified.json` contains the restore summary. |
| Lab-only teardown preview | passed | `scripts/lab-down.sh "$PROJECT_ID" "$TF_STATE_BUCKET"` checked the `lab/default.tfstate` backend and project and displayed `0 to add, 0 to change, 45 to destroy` (placeholder variables replace the original project and state bucket values). |
| Focused checks | passed | Bash syntax, ShellCheck, eight teardown CLI cases using a Terraform stub, and `git diff --check` passed. Offline deployment, GCS export, and container path tests passed under Python 3.13.18 (**12 passed in 0.72s**) outside the sandbox after the sandboxed run stalled in the async API test. |
| Lab teardown, recreate, and restore on recreated infrastructure | not_run | Manual teardown remains pending. The GKE API, MCP, and live worker deployments each had one ready replica, and Cloud SQL was `RUNNABLE`. |

The exact backup and restore invocations used the loopback tunnel and
`PGPASSFILE` setup from the [deployment runbook](gcp-deployment.md#back-up-and-verify-the-lab-database).
The verifier kept the source repeatable-read, read-only transaction open after
`SELECT pg_export_snapshot()` so the dump and source row checks used the same
snapshot. `pg_dump` ran on the host from the pgvector image's client binaries:

```bash
kubectl -n api-debugger port-forward --address 127.0.0.1 deploy/api-debugger-api 15432:5432
# In the backup process, with SNAPSHOT set to the exported snapshot and PGPASSFILE set.
DUMP="$HOME/.local/state/api-debugger/backups/api-debugger-pg16-2026-12-03-final.dump"
pg_dump --host 127.0.0.1 --port 15432 --username db_owner_operator --dbname api_debugger \
  --format=custom --no-owner --no-privileges --snapshot="$SNAPSHOT" > "$DUMP"
docker run --rm -d --network=none --name api-debugger-phase8-restore \
  -e POSTGRES_HOST_AUTH_METHOD=trust \
  pgvector/pgvector@sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f
docker exec api-debugger-phase8-restore createdb -U postgres api_debugger_phase8_restore
docker exec -i api-debugger-phase8-restore pg_restore -U postgres -d api_debugger_phase8_restore \
  --exit-on-error --single-transaction --no-owner --no-privileges < "$DUMP"
docker stop api-debugger-phase8-restore
```

### Phase 8 teardown verification and recreate (2026-12-03)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| GKE and Cloud SQL removal after manual teardown | passed | Read-only GKE and Cloud SQL inventories showed no clusters or instances in the lab project. No lab subnets, VM instances, disks, forwarding rules, snapshots, routers, or Secret Manager containers were found. The lab service accounts were gone. The retained deployer and default Compute identities remained. |
| Empty lab Terraform state | failed | Remote `lab/default.tfstate` at serial 13 still had nine managed instances and no outputs. The `api-debugger-vpc` VPC, `api-debugger-sql-psa` reserved range, and active `servicenetworking-googleapis-com` peering still existed. The other six entries tracked APIs configured to stay enabled at teardown. |
| Retained bootstrap state, registry image, and GCS exports | passed | Read bootstrap outputs and the remote `bootstrap/default.tfstate` object metadata. Resolved app digest `sha256:569d586029eb100cadb5a0342175f1d1c8b4fab25157d8e8d075ce0569214fb2` through Artifact Registry and Buildx. Downloaded the successful smoke's GCS `v3` report and 13 evidence objects. The report SHA-256 matched the original and its status remained `resolved_verified`. |
| Minimal CI and release validation | passed | Actionlint 1.7.12, Bash syntax, ShellCheck, deterministic preflight, and the 12 focused offline tests passed in the local environment with Python 3.13.18. Terraform 1.17.2 format and validation passed for both stacks from a clean copy initialized with the remote backend disabled. Helm 3.22.1 lint passed for demo, live with GCS, and restore. The restore chart rendered one migration Job and no runtime workloads. Built the `linux/amd64` image locally using the existing Docker build cache and ran its deterministic preflight with `--network none`, including embedding manifest and file checks. `git diff --check` passed. |
| GitHub-hosted release and OIDC push | not_run | The current bootstrap state has no GitHub OIDC provider, and the repository has no Actions release variables. Locally verified the registry digest lookup. The workflow adds a default-branch manual release path with optional OIDC publishing. Helm runs from the operator network. |
| Saved Terraform recreate plan and apply | passed | Reviewed and approved `36 to add, 0 to change, 0 to destroy` in `us-central1`. The plan reused the retained lab networking and created `api-debugger-gke`, `api-debugger-pg16`, and the lab-scoped identities and secret containers. Applied the same saved plan, SHA-256 `57d6c2db14b1700979d60494248cc977de03dd614ee6d9d3f3e50c7e4f594876`. Terraform reported `36 added, 0 changed, 0 destroyed`. |
| Restore into recreated Cloud SQL | passed | Verified the SHA-256 of `$HOME/.local/state/api-debugger/backups/api-debugger-pg16-2026-12-03-final.dump`, then restored it with PostgreSQL 16 `pg_restore --exit-on-error --single-transaction --no-owner --no-privileges` through a loopback port-forward to the in-cluster private proxy. The first port-forward returned `No agent available` during Autopilot startup. After the nodes became ready, the retry succeeded. SQL matched the archive verification summary, including `lab-demo` at `config_seq=2`, the saved `customer.updated` revision, one verification result, 17 checkpoints, 75 checkpoint blobs, and 114 checkpoint writes. The restore profile's migration Job reported checkpoint schema version 9, and the runtime SQL role could read the restored records without either schema's DDL privilege. |
| Recreated GKE runtime and authorized GCS export readback | passed | Deployed the retained image digest through Helm from the authorized operator network with the nonbillable stub and GCS overlays. API, MCP, and worker rollouts completed. Authorized reads returned the existing `run-7a182cbe105242a6bc26b2a9078fa52e` as `resolved_verified` and fetched its original `v3` GCS report and all 13 evidence objects with matching hashes. The unauthenticated export returned `401`. |
| Restore cleanup and final lab state | passed | Removed the temporary proxy Pod, migration Helm release, and in-cluster owner Secret copy. The API, MCP, and stub worker each had one ready replica and Cloud SQL was `RUNNABLE`. Final teardown remains manual. |

The reviewed price estimate was about USD 0.24 per hour (USD 5.80 per
day) before credits, or about USD 0.14 per hour with available GKE
management credit. It used USD 0.072/hour for zonal Cloud SQL Enterprise
(one vCPU, 3.75 GiB RAM, 20 GiB SSD), about USD 0.069/hour for the chart's
Autopilot pod requests, and USD 0.10/hour for the GKE cluster fee.
Usage-based backup storage, logging, egress, and taxes are separate.
[Cloud SQL list pricing](https://cloud.google.com/sql/pricing)
[GKE list pricing](https://cloud.google.com/kubernetes-engine/pricing)

### Phase 9 reviewer package (2026-12-04)

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| README quickstart and webhook walkthrough | passed | Ran the README's commands with the local dependency and image caches and a fresh Compose volume. The built UI assets loaded, and the API returned passing database and MCP readiness checks. Drove the equivalent console requests over HTTP with the Gemini stub. The run paused for clarification, retrieved delivery and corpus evidence, presented the `/event_type` diff, accepted approval, and reached `resolved_verified` with eight verification requests. PostgreSQL recorded `config_seq=2` and `customer.updated`. Removed the disposable stack and volume. |
| Recorded examples and benchmark | passed | Compared the sanitized webhook example with the Phase 8 backup restored in a disposable local database and checked the recovery example against the saved termination and verification record. Cross-checked both archived held-out score summaries and the seven follow-up review annotations. Offline `eval-validate` reported 36 cases, 20 templates, and 12 held-out cases. |
| Repository links and formatting | passed | Checked repo-relative Markdown paths and section anchors and ran `git diff --check`. |

### Post-Phase 9 hosted verification (2026-12-30)

Verified on published commit `0bb079803b74b6ec3587c876d9f552b6aa58aaae`
(`main`, GitHub Actions on 2026-12-30):

| Check | Status | Recorded evidence and scope |
| --- | --- | --- |
| Build and offline quality | passed | [`quality.yml` run `52864414496`](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414496) (~4m41s): **695** offline Python tests, web build, deterministic preflight, `eval-validate`, both Pyright checks (`0` errors), and whitespace checks. |
| Integration quality | passed | [`quality.yml` run `52864414496`](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414496) (~5m21s): **115** integration Python tests against PostgreSQL 16 + `pgvector`, loopback HTTP/MCP, and checksum-verified CPU embeddings (Gemini transport stubbed). |
| Evaluation quality | passed | [`quality.yml` run `52864414496`](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414496) (~2m04s): all three deterministic `--stub --apply` splits (`development`, `validation`, `held-out`), semantic verification, and the hybrid retrieval Recall@5 quality gate (`0.85`) passed (keyword-only retrieval is reported as a comparison metric). |
| Browser acceptance quality | passed | [`quality.yml` run `52864414496`](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414496) (~5m03s): **9** recorder regression tests and **7** serialized Playwright browser tests on a real cold-start `api-debugger-managed-demo` stack (ownership establishment, image build, readiness, acceptance tests, and teardown before final success reporting). |
| Deployment checks | passed | [`deployment.yml` run `52864414407`](https://github.com/Fatheras/api-debugging-agent/actions/runs/52864414407): **12** deployment configuration tests, shell checks, offline Terraform validation, and Helm lint/render passed. |
| Manual image release | not_run | Skipped by design on push (`workflow_dispatch` only). |

### Phase 0 environment and full-suite reproduction

Run from the repository root using uv and the Python version in
[`.python-version`](../.python-version). Initial Python/dependency installation
may need network access:

```bash
uv sync --frozen
```

With that environment installed, the following require no cloud credentials or
network access. The offline tests also reject socket/DNS access in preflight:

```bash
uv sync --offline --frozen
UV_OFFLINE=1 uv run --frozen python -m api_debugger.cli preflight --component lab --mode deterministic
UV_OFFLINE=1 uv run --frozen pytest -q --tb=short -m offline
```

For local integration tests, provision the pinned database image and embedding
artifacts first. These setup commands may download the image/model:

```bash
uv run --frozen python scripts/cache_embedding_model.py
docker compose up -d --wait postgres
```

PostgreSQL listens on `127.0.0.1:55432`. The test role needs `CREATEDB`; fixtures
create and remove isolated databases. Connection defaults are in
[`compose.yaml`](../compose.yaml). `CHECKPOINT_DATABASE_URL` may select another
loopback PostgreSQL 16 instance. Model files default to ignored
`.cache/embedding-model`; `EMBEDDING_MODEL_PATH` may select a cache with the exact
manifest hashes. With these local prerequisites present:

```bash
UV_OFFLINE=1 uv run --frozen pytest -q --tb=short -m integration
git diff --check
# Stop the local database when finished.
docker compose stop postgres
```

No real Gemini requests or cloud credentials are needed for these integration
tests. For live reproduction, follow the separate
[manual probe instructions](live-probe.md) for ADC, verified target settings,
explicit pricing and bounded token/cost/time ceilings. Each invocation requires
explicit authorization. Plain preflight stays offline, including `--mode live`
without `--live-probe`.

## Deferred checks

Historical Phase 0–1 items below have been reconciled against subsequent
verified runs above. Completed items remain linked to their verification
records; open items remain `not_run` or limited as stated:

### Resolved since the original Phase 0–1 record

- **Phase 2 (live tool schemas and individual calls):** Live Vertex AI
  validation, benchmark runs, and the December 2, 2026 GKE webhook run
  exercised discovered tool declarations (including `enum` normalization for
  `propose_config_patch`) and individual live tool interactions. See
  [Phase 6 benchmark](#phase-6-held-out-benchmark-2026-11-29) and
  [Phase 8 private GKE live smoke](#phase-8-private-gke-live-vertex-and-gcs-smoke-2026-12-02).
  *(Dedicated live verification of ordered multi-call response handling remains
  deferred below.)*
- **Phase 4 (provider token usage and baseline comparison):** Usage reporting,
  usage settlement, full synthetic diagnosis/repair flows, and deterministic
  plus blind-search baselines were exercised in Phase 6. See
  [Live model budget admission](#live-model-budget-admission-2026-11-29) and
  [docs/evaluation.md](evaluation.md).
- **Phase 5 (restricted runtime roles/grants and single-worker recovery):**
  Non-DDL `app_runtime` role enforcement and confirmed-stop post-commit
  recovery were verified locally and in GKE. See
  [Phase 5 confirmed-stop worker recovery](#phase-5-confirmed-stop-worker-recovery-2026-11-29),
  [Phase 8 private networking](#phase-8-private-networking-and-checkpoint-bootstrap-preparation-2026-11-30),
  and [Phase 8 GKE recovery](#phase-8-gke-recovery-and-database-restore-2026-12-03).
- **Phase 8 (container build, local cold start, GCS export, and GKE identity):**
  Multi-stage non-root image build, container size/preflight, managed-demo
  cold-start verification in hosted CI, `ARTIFACT_BACKEND=gcs` create-only
  export/readback, and GKE Workload Identity connectivity passed. See
  [Phase 8 container packaging](#phase-8-container-packaging-and-compose-smoke-2026-11-30),
  [Phase 8 GCS export](#phase-8-gcs-sanitized-artifact-export-and-readback-2026-12-01),
  and [Post-Phase 9 hosted verification](#post-phase-9-hosted-verification-2026-12-30).
- **Hosted quality and browser CI:** Offline, integration, deterministic
  evaluation, and cold-start Playwright browser acceptance jobs passed on
  commit `0bb0798`.

### Still deferred or limited

- **Phase 5 (SQLAlchemy types):** `not_run` / not applicable — persistence uses
  `psycopg` directly rather than SQLAlchemy.
- **Phases 2 / 4 / 5 (observability and redaction):** Interleaved and nested
  correlation context, trace-span redaction, and worker context propagation
  beyond the implemented configuration, CLI, API, and export sinks remain
  `not_run`.
- **Phase 5 (broader runtime resilience):** `Retry-After` handling, explicit
  cancellation during backoff/in-flight work, multi-replica/overlapping worker
  claims, and automated crash recovery without operator stop attestation remain
  `not_run` (Helm pins one worker with `strategy.type: Recreate`).
- **Phase 2 (ordered multi-call response handling):** Dedicated live Gemini
  verification of the stubbed ordered multi-call contract (matching call order
  and IDs across mixed successful, failing, and pre-dispatch-rejected calls in
  one turn) remains `not_run`.
- **Phase 8 (build/runtime targets and CI release):** Non-`linux/amd64` CPU
  targets, uncached embedding bootstrap timing, deployment container RSS/cold
  start benchmarks, and manual GitHub-hosted image release (`workflow_dispatch`)
  remain `not_run`.
- **Live evaluation target and human review:** Neither live Vertex AI workflow
  met the 80% held-out target in November 2026 (`0/21` each); no newer full
  live held-out matrix has run since the December 1 retrieval/schema fixes, and
  `137/144` follow-up attempts remain unreviewed (`116` lacking complete review
  material).
