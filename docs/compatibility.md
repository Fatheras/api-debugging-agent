# Phase 0 compatibility record

Observed 2026-11-13 on Linux x86_64. This delivery covers offline bootstrap,
configuration validation, the deterministic HTTP pagination slice, and a local
confirmed-stop PostgreSQL checkpoint restart. All agreed Phase 0 exit checks have
passed, including the operator's verified live structured-output probe;
see the current close-out inventory below. The following sections preserve
chronological measurements and may describe earlier pending states.
Automated verification performed no billable probes, provider calls, or cloud
authentication. The operator-reported manual live run is recorded separately in
the Gemini → MCP → Gemini probe section below.

## Exact versions

CPython **3.13.18**, pinned in `.python-version`; uv **0.13.8**
(`x86_64-unknown-linux-gnu`). `uv sync` generated `uv.lock` and installed:

| Distribution | Version |
| --- | --- |
| api-debugger (editable) | 0.1.0 |
| annotated-types | 0.8.0 |
| iniconfig | 2.3.1 |
| packaging | 26.3 |
| pluggy | 1.7.0 |
| pydantic | 2.14.3 |
| pydantic-core | 2.50.4 |
| pydantic-settings | 2.16.3 |
| pygments | 2.21.0 |
| pytest | 9.2.0 |
| python-dotenv | 1.2.4 |
| typing-extensions | 4.16.0 |
| typing-inspection | 0.4.5 |

The lock also contains Windows-only colorama 0.4.6, not installed on this host.
Provider/MCP/SQLAlchemy/LangGraph/embedding versions, protocol compatibility,
container digest, model ID, embedding revision, and prompt version: `not_run`
(not selected or verified in this bootstrap).

## Commands and observed outcomes

The host initially had Python 3.12.3 and no uv or Python 3.13. uv's installer
installed uv into `/tmp/api-debugger-tools`. Python and uv caches were deliberately
kept in writable `/tmp` directories. The initial sandboxed uv download, Python
download, and dependency resolution failed with DNS errors; authorized retries
with network access succeeded. Bootstrap/configuration probes needed no network access.
A first `uv pip list` without a cache override failed because the host's default
cache directory was read-only; the invocation below succeeded.

The exact bootstrap commands after installing uv were:

```bash
UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python UV_PYTHON_BIN_DIR=/tmp/api-debugger-tools /tmp/api-debugger-tools/uv python install 3.13.18
UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv python pin 3.13.18
UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv sync
```

All three completed with exit 0 (the final sync resolved 14 packages and installed
13). After installation the following exact commands ran without network access
from uv (`UV_OFFLINE=1`):

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv sync --frozen
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m offline
env -i PATH=/tmp/api-debugger-tools:/usr/bin:/bin UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python uv run python -m api_debugger.cli preflight --component lab --mode deterministic
set -a
source .env.example
set +a
PATH=/tmp/api-debugger-tools:/usr/bin:/bin UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python uv run python -m api_debugger.cli preflight --component worker --mode live
env -i PATH=/tmp/api-debugger-tools:/usr/bin:/bin UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python uv run python -m api_debugger.cli preflight --component worker --mode live
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache /tmp/api-debugger-tools/uv pip list --python .venv/bin/python
git diff --check
```

| Check | Status | Observed outcome |
| --- | --- | --- |
| Frozen offline sync | passed | Exit 0, checked 13 packages |
| Focused offline pytest suite | passed | Exit 0, **101 passed in 0.82s** |
| Deterministic lab with empty environment | passed | Exit 0; configuration, Python and installed versions passed; external probes `not_run` |
| Live worker with exported example profile | passed | Exit 0, same offline check statuses; example IDs were not contacted or verified |
| Live worker with empty environment | passed | Expected exit 1; 14 missing-field errors containing only paths/types |
| Missing each required setting | passed | Parameterized CLI tests returned nonzero for every required live field |
| Invalid budgets | passed | Every budget rejected zero, negative, NaN, Infinity, -Infinity, inf and 1e1000; upper-bound and relationship tests passed |
| Sanitized error output | passed | Canary connection URL/secret omitted from CLI output and stringified validation exception; exact safe error objects asserted |
| No-network/no-credential settings checks | passed | Tests clear process environment and reject socket creation/DNS for in-process preflight; subprocess CLI checks also passed with empty or example-only environment |
| Installed version inventory | passed | Exit 0, versions above |
| Tracked diff whitespace check | passed | Exit 0, no output (`git diff --check`; new files were untracked) |

The example profile and all validation ceilings/source precedence are documented
in `README.md` and `.env.example`. No inference credentials, database clients,
provider SDKs, or operator credentials are consumed. The strict-msgpack process
flag is validated, but actual serializer behavior remains untested. Configuration tests use `offline`; the pagination smoke uses `integration`.
The `live` marker is registered for future explicitly authorized provider work.

## Current close-out inventory (2026-11-15)

This matrix supersedes the pending statuses in the chronological records below.
Recorded successes are reused; no live inference or model download was repeated
for this close-out. Phase 0's agreed exit checks are complete, with the operator's
successful live structured-output run recorded below.

| Probe | Status | Evidence / remaining scope | Planned phase for unverified work |
| --- | --- | --- | --- |
| Python 3.13 / frozen dependencies / safe offline configuration | passed | Existing resolution and configuration records; current offline suite below | — |
| Other CPU targets, deployment container build/size/cold start/RSS | not_run | Local cached CPU startup/RSS does not measure a deployment image | Phase 8 |
| Representative Pyright checks across Pydantic/SQLAlchemy/SDK types | not_run | No checker or SQLAlchemy path was introduced in this focused close-out | Phase 1 for implemented interfaces; Phase 5 for SQLAlchemy persistence |
| Google access and native Gemini/MCP tool round trip | passed | Existing operator-reported live success | — |
| Live Gemini/MCP PostgreSQL checkpoint continuation | passed | Operator-reported success identified in the current close-out request; no new raw output, IDs, token usage, or timing supplied. Historical failure remains below | — |
| Provider token-usage availability on real calls | not_run | Historical successful CLI output did not report usage | Phase 4 accounting/observability validation |
| Ordered multiple tool calls / real-provider nested schemas | not_run | Current probe deliberately accepts one call; nested constraints passed with stub transport | Phase 2 |
| Nested schema bridge and invalid/tool-error cases | passed | Existing six-case discovery/dispatch test | — |
| Structured output validation with stub Gemini | passed | Current ten-case test covers strict types, required/extra fields, malformed JSON, grounding, empty summary, absent content, function calls, and excess usage | — |
| Live structured output | passed | Operator run of `uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe --probe structured-output` succeeded with exit code 0 (`structured_output=passed`, `grounding=passed`, `model_requests=1`, `tool_invocations=0`, `lab_requests=0`, `accounting=process_local`, Python 3.13.18; model, location, and API version were not confirmed in run settings). Accounting result is scoped strictly to this probe; checkpoint restart has its own recorded `accounting=durable` result | — |
| Same-thread confirmed-stop checkpoint and strict serializer | passed | Existing real PostgreSQL/two-child tests, rerun in current integration suite | — |
| Deterministic HTTP pagination defect/repaired trial | passed | Reused independent request/ID oracle; rerun in current integration suite | — |
| Full agent-driven diagnosis and repair demonstration | not_run | Current candidate is test-selected; no claim of autonomous diagnosis | Phase 4 |
| Cached CPU embedding / real pgvector retrieval / local startup and RSS | passed | Reused manifest hashes, 384-dimensional ranking and measured local metrics; rerun in current integration suite | — |
| Uncached embedding bootstrap timing | not_run | Existing downloads were bootstrap, not a timed uncached run | Phase 8 |
| Durable model reservation/retry/unknown restart | passed | Existing accounting test plus current pre-send/between-attempt refusal and in-flight timeout checks | — |
| Retry-After, explicit cancellation during backoff/in-flight, overlapping claims and full recovery/grants policy | not_run | Timeout cancellation is tested; a general worker recovery platform is not implemented | Phase 5 |
| Secret rejection at current configuration/CLI/child-output/error/log sinks | passed | Existing config and child tests plus provider/header/URL/body/tool canaries in current sink checks | — |
| Interleaved/nested correlation context, artifact and trace-span sinks | not_run | These production sinks/context bindings are not part of the current probe | Phase 2 for tool error/artifact policy; Phase 4 for correlated logs/traces; Phase 5 for worker propagation |
| General dependency/identity/grant preflight and artifact/manifest CLI checks | not_run | Tests connect to local DB/MCP and verify embedding manifest; generic CLI checks still report not_run | Phase 1 local startup, Phase 3 indexing artifacts, Phase 8 deployed identity/grants |

No probe is marked passed merely because its modules import. Local/stub outcomes
are distinct from real-provider verification. All agreed Phase 0 exit checks have
passed; deferred items remain assigned to their planned phases. Deterministic Phase 1 work can proceed.


## Tiny pagination slice (2026-11-13)

The synthetic API and configurable client use only the Python standard library
and the already installed Pydantic dependency. No dependencies or lockfile
changed. The versions above remain in use; rechecked CPython 3.13.18 and
uv 0.13.8 for this run.

The test fixture owns five explicit expected customer IDs and an independent
request-sequence oracle. The runtime API receives only executable page payloads,
with two customers on each of the first two pages and one on the final page.
No expected total or grading information is exposed by HTTP. Both trials use the
same `CustomerClient` instance and the same running server, bound to an ephemeral
`127.0.0.1` port. Only the continuation-field configuration changes.

Exact commands:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m integration tests/integration/test_pagination.py
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m offline
```

| Check | Status | Observed outcome |
| --- | --- | --- |
| Initial sandbox integration invocation | failed | Exit 1, socket creation denied with `PermissionError: [Errno 1] Operation not permitted` before serving HTTP |
| Integration smoke, same command with authorized socket access outside sandbox | passed | Exit 0, **1 passed in 0.07s** |
| Existing offline suite | passed | Exit 0, **101 passed, 1 deselected in 0.63s**; integration test excluded by marker |
| Wrong continuation field (`continuation_token`) | passed | Imported exactly `cust-101`, `cust-205`; server observed exactly one request |
| Correct continuation field (`next_cursor`) | passed | Imported `cust-101`, `cust-205`, `cust-309`, `cust-412`, `cust-518` exactly once; server observed exactly three requests |

Server-observed request targets, asserted literally by the fixture:

```text
Wrong configuration:
/v1/customers

Correct configuration:
/v1/customers
/v1/customers?cursor=batch%2F2+%2B%3D
/v1/customers?cursor=batch%2F3+%3F%26
```

The second and third requests forward, respectively, `batch/2 +=` and
`batch/3 ?&` from their preceding response. The server rejects unknown cursors,
so the successful full import also exercises decoding of those query values.
The test retains the first trial's request evidence after the repair. The client
has explicit finite per-request timeouts and a three-request default ceiling;
the server shuts down through a context manager, including on assertion failure.

This proves the deterministic pagination slice, with a test-selected candidate.
Model-driven diagnosis/candidate selection remains `not_run`; the complete
Phase 0 gate and all other outstanding probes above remain open. Routine
configuration preflight does not start this server or issue HTTP requests.

## Gemini → MCP → Gemini probe (2026-11-13)

**Real Google/ADC live result: passed.** Operator-reported manual verification,
recorded 2026-11-14, used `gemini-3.8-flash`, location `global`, and API `v1`.
The single-call native tool loop passed. Multiple calls, real-provider
continuation after PostgreSQL restart, structured output, and durable accounting
remain `not_run`. Automated verification used stub model transports; the manual
live result is recorded separately here. The earlier version tables describe the
bootstrap snapshot; the SDK dependencies are locked in `uv.lock`.

Operator's manual command:

```bash
uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe
```

Observed CLI results: `grounding=passed`, `history_roundtrip=passed`,
2 model requests, 1 MCP invocation, 1 lab HTTP request, and
`accounting=process_local`. The CLI did not report token usage; this run does
not establish provider token-usage availability or durable accounting.

| Runtime/tool | Exact version |
| --- | --- |
| CPython / uv | 3.13.18 / 0.13.8 |
| google-genai | 3.3.0 |
| google-auth | 2.62.2 |
| mcp (official Python SDK) | 1.30.0 |
| httpx / httpx2 | 0.28.1 / 2.16.0 |
| uvicorn | 0.54.0 |
| starlette / sse-starlette | 1.10.0 / 3.7.0 |
| anyio | 4.16.0 |
| jsonschema | 4.26.0 |
| Pydantic / pydantic-settings / pytest | 2.14.3 / 2.16.3 / 9.2.0 |

All transitive versions and hashes are in `uv.lock`. Dependencies were installed
with this exact command (exit 0, resolved 52 packages, installed 37 after
replacing the editable project; the first sandbox attempt failed with DNS errors):

```bash
UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv add google-genai 'mcp<2' uvicorn jsonschema
```

Verification commands:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m integration
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m offline
git diff --check
```

| Check | Status | Observed outcome |
| --- | --- | --- |
| Final loopback integration suite, authorized outside sandbox | passed | Exit 0; **6 passed, 109 deselected in 1.47s** (5 Gemini/MCP cases, 1 existing pagination smoke) |
| Final offline suite | passed | Exit 0; **109 passed, 6 deselected in 0.91s** |
| Happy Gemini/MCP case | passed | Exactly 2 physical stub GenerateContent HTTP requests, 1 server-observed MCP invocation, 1 actual lab GET |
| Serialized/reloaded original content | passed | Ordered thought/text/function parts and call ID `call-007` preserved; non-UTF8 signature bytes equal on second HTTP request |
| Actual MCP observation forwarded | passed | Second request contains actual structured result, including fixture-specific `observed-only-742`; final answer uses that ID |
| Transient 503, no hidden retry | passed | Exactly 1 stub model request, zero lab requests, non-success outcome |
| Unknown name / extra arguments | passed | Each rejected after 1 model request, zero lab requests; model cannot supply a target URL |
| Ungrounded final answer | passed | Rejected after 2 model requests and 1 lab GET |
| Preflight gating and safe config errors | passed | Plain preflight works with live adapter import blocked; live probe requires additional settings and rejects lab mode |
| Process-local allowance guards | passed | Insufficient attempts/time/tokens/cost refused; caps of 2 model / 1 tool / 1 lab enforced, reservations retained |
| Real ADC/model access and final real model response | passed | Operator manual run: `gemini-3.8-flash`, `global`, API `v1`; `grounding=passed`, `history_roundtrip=passed`; 2 model requests, 1 MCP invocation, 1 lab HTTP request; `accounting=process_local`; CLI did not report token usage |
| Durable reservation/accounting/restart recovery | not_run | **Pending**; no existing shared reservation path was present, this manual probe uses conservative process-local reservations only |
| Multiple tool calls / broader schema bridge / structured final report | not_run | Outside this single-tool manual probe; local checkpoint restart is recorded separately below |

The initial focused test command was:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q tests/integration/test_model_mcp_probe.py
```

Its first sandbox run failed before HTTP with socket permission denied. Initial
outside-sandbox development runs failed on anonymous stub credential refresh,
a missing structured result due to a bare `dict` return annotation, and a test
comparison of standard versus URL-safe base64. These were corrected: the test
uses a nonrefreshing fake token, the tool declares `dict[str, object]`, and the
signature assertion decodes the SDK's URL-safe base64 and checks byte equality.
The focused success case then passed (1 passed in 0.59s); the final parameterized
suite above additionally verifies failure boundaries. No SDK behavior was mocked
above the HTTP transport: discovery, initialization, invocation, lab GET, SDK
request serialization and response parsing all execute normally.

The history envelope is versioned JSON with tagged base64 bytes, serialized and
reloaded in memory. This is not a persistent database checkpoint or a restart
claim. Tool declarations come from official MCP discovery; the bridge accepts
only this no-argument object schema, passes it through intact, validates the
requested name and JSON arguments, and rejects unsupported arguments before
invoking MCP. No arbitrary URL, credentials, scenario controls, or expected-ID
oracle is model-visible. The diagnostic tool is annotated read-only.

GenerateContent uses the configured Vertex project/location/model/API version
and ADC. SDK retry attempts are set to 1; automatic function calling and the
SDK's automatic response continuation are disabled. Each model dispatch reserves
input/output token allowances and Decimal estimated USD before send; reported
over-allowance usage stops continuation. A bounded size check covers the history
and declaration/config. No refunds occur, including on unknown outcomes. Prices
are explicit operator inputs identified by a pricing revision, not verified rates
or a provider-account billing cap. Active-time and per-request timeouts are
explicit. CLI output omits transcript, signatures, final answer, and raw errors.

The exact shell settings and manual command are in [live-probe.md](live-probe.md).
The command ends with:

```bash
uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe
```

Plain preflight remains offline, including `--mode live` without `--live-probe`.

## Local PostgreSQL checkpoint restart (2026-11-13)

| Check | Status | Observed outcome |
| --- | --- | --- |
| Focused two-process checkpoint test | passed | Exit 0; **1 passed in 2.93s** |
| Existing integration probes with shared stub setup | passed | Exit 0; **7 passed, 109 deselected in 3.56s** |
| Offline regression suite | passed | Exit 0; **109 passed, 7 deselected in 1.13s** |
| Process A stops before B starts | passed | Parent awaits/reaps A with exit 0 before launching B; distinct OS process IDs asserted |
| Fresh Postgres connection and same thread | passed | Distinct PostgreSQL backend PIDs, identical thread ID and `app` schema asserted |
| Primitive/binary-envelope state round trip | passed | Three history envelopes saved before interrupt, read by B from PostgreSQL; SDK reconstruction happens only at provider boundary |
| Matching tool result and signature preservation | passed | Resumed stub HTTP request asserts ordered model parts, call ID, exact decoded non-UTF8 signature bytes, and actual prior MCP observation |
| No duplicate MCP call on resume | passed | Real server-side invocation count and actual lab GET sequence remain exactly 1 across both processes; A sends no model request, B sends exactly 1 stub GenerateContent request |
| Strict serializer effective before imports | passed | Child environment is set before interpreter launch; import-time strict flag and the actual compiled checkpointer serializer are checked in A and B |
| Harmless unregistered type reconstruction | passed | Valid msgpack constructor extension returns inert `{'label': 'canary'}`; custom constructor is never invoked in either child |
| Tracked diff whitespace check | passed | `git diff --check` exit 0, no output |
| Durable model/tool budget reservations | not_run | Still pending; this restart probe is nonbillable and does not implement durable accounting |
| Real-provider continuation after restart | not_run | Stub transport only; no cloud credentials, ADC authentication, or real Gemini calls used |
| Uncertain/crashed-operation recovery and automatic failover | not_run | This probe demonstrates controlled interrupt and confirmed process exit only |

Exact setup and focused test commands:

```bash
UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv add 'langgraph-checkpoint-postgres>=3.2.0,<4' 'langgraph-checkpoint>=4.3.0,<5' langgraph 'psycopg[binary,pool]>=3.2,<4'
docker compose up -d --wait postgres
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q tests/integration/test_checkpoint_restart.py
```

Dependency installation and Compose startup succeeded with authorized network/
Docker access. The initial sandbox dependency attempt failed with DNS errors;
the first sandbox test invocation failed at local PostgreSQL connection setup
(`OperationalError`, 1 error in 0.53s). The exact focused command above then
passed outside the sandbox with local socket access. No application changes were
needed between those test attempts.

Regression commands (integration run also requires local socket access):

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m integration
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m offline
git diff --check
```

Exact versions locked in `uv.lock` for this addition:

| Distribution/runtime | Version |
| --- | --- |
| CPython / uv | 3.13.18 / 0.13.8 |
| langgraph | 1.2.21 |
| langgraph-checkpoint-postgres | 3.2.0 |
| langgraph-checkpoint | 4.3.1 |
| langgraph-prebuilt / langgraph-sdk | 1.1.1 / 0.4.14 |
| langchain-core / langchain-protocol | 1.8.0 / 0.0.21 |
| langsmith | 0.14.17 |
| psycopg / psycopg-binary / psycopg-pool | 3.3.9 / 3.3.9 / 3.3.3 |
| ormsgpack / orjson | 1.13.1 / 3.13.0 |
| jsonpatch / jsonpointer | 1.47 / 3.12 |
| pyyaml / requests-toolbelt | 6.0.3 / 1.0.0 |
| uuid-utils / xxhash / zstandard | 0.19.0 / 4.1.0 / 0.25.0 |
| PostgreSQL container server (observed, not a uv package) | 16.16 (Debian 16.16-1.pgdg13+1) |

Existing Gemini, MCP, HTTPX, pytest, and Pydantic versions are unchanged from the
preceding probe record. The checkpoint dependency floors satisfy the plan's
patched package baseline; this is not a claim of a complete security audit.

No existing Compose service or running container was available. `compose.yaml`
adds a minimal loopback-only service on `127.0.0.1:55432`, with a health check and
persistent local volume. The image is pinned to the exact pulled digest:

```text
postgres:16@sha256:63e83b5a3dc36a917dccb76fe1bd2ac51f1ec9c1deb47ff20d4f04233bf6eae9
```

The server version was observed with:

```bash
docker compose exec -T postgres psql -U checkpoint -d checkpoint_probe -Atc 'SHOW server_version'
```

Each test creates an isolated database, restricts public schema privileges,
creates the `app` schema without PUBLIC access, and removes only that generated
test database in teardown. The official `AsyncPostgresSaver.from_conn_string`
opens each child connection with its supported connection defaults; `.setup()`
runs the official checkpointer migrations. The local bootstrap role is not a
production runtime-role/grants demonstration.

The reusable graph is in `src/api_debugger/checkpoint_probe.py`. The completed
observation node stores the pending tool response before a separate side-effect-free
interrupt node. On resume that interrupt node replays, then only the model node
runs. B receives no seed history: it loads the same saved thread from PostgreSQL.
The graph stores the existing Gemini/MCP `pack_content` JSON envelope, not SDK
objects, and uses the default `JsonPlusSerializer` under the effective process
flag, without permissive pickle fallback or broad type allowances.

`tests/integration/probe_support.py` shares the prior probe's settings and actual
`httpx.MockTransport` client construction; `checkpoint_child.py` is a fresh-process
test driver, not a live model entry point. The parent keeps the real loopback MCP
and synthetic lab servers running to observe dispatches across A/B. Each child
is launched with `LANGGRAPH_STRICT_MSGPACK=true` before any LangGraph import;
tracing is explicitly disabled. The serializer canary uses a valid constructor
extension referring to an available harmless custom class. The configured
serializer blocks reconstruction by returning inert plain kwargs rather than
raising an exception; the test checks both the returned data and zero constructor
calls. It does not weaken the serializer or register the canary to make state load.

PostgreSQL remains available through Compose for local development; use
`docker compose stop postgres` to stop it. Plain preflight and offline tests do
not connect to PostgreSQL. The complete Phase 0 gate remains open pending the
real-provider and other outstanding probes.

## CPU FastEmbed / pgvector smoke (2026-11-13)

| Check | Status | Observed outcome |
| --- | --- | --- |
| Focused embedding integration test | passed | Exit 0; **1 passed in 1.23s** |
| Integration regressions after image/fixture change | passed | Exit 0; **8 passed, 109 deselected in 5.02s** |
| Offline regressions | passed | Exit 0; **109 passed, 8 deselected in 1.25s** |
| Model and tokenizer integrity | passed | Every SHA-256 in `knowledge/embedding-manifest.json` matched before inference |
| CPU vectors | passed | Three passage vectors and one query vector: 384 dimensions, finite, unit norm; only `CPUExecutionProvider`, one thread |
| Real cosine retrieval | passed | pgvector `<=>` ranked pagination first: passage 0 distance **0.2703822037691531**, bread passage 1 **0.5130228102207184**, astronomy passage 2 **0.5944578824775778** |
| Cached-model startup in fresh process | passed | Model constructor/load **0.178304323 s**; import + artifact verification + load + embedding **0.797852343 s** |
| Process RSS after embedding | passed | Current RSS **271440 KiB** (~265.1 MiB); peak RSS **271440 KiB**, Linux process measurements |
| Image size | not_run | No image-size measurement performed; no embedding runtime image built |
| Uncached download/startup timing | not_run | Download was explicit bootstrap; measured test used cached artifacts |
| Cloud/model-provider calls | not_run | Local CPU model only; no credentials or billable inference |

Exact commands used to install dependencies, bootstrap artifacts, and run the
focused test from the repository root:

```bash
UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv add fastembed pgvector
HF_HUB_DISABLE_XET=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen python scripts/cache_embedding_model.py
docker compose up -d --wait postgres
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -s tests/integration/test_embedding_smoke.py
```

Dependency and public-model downloads used authorized network access. The
initial sandbox dependency resolution failed with DNS errors. The model
bootstrap records the immutable Hugging Face revision, then subsequent runs
fetch only that revision and verify all hashes. The focused test itself sets
`HF_HUB_OFFLINE=1`, requests `local_files_only=True` with an explicit model path,
and rejects Python socket/DNS calls in the embedding child. PostgreSQL access
requires local socket permission, so integration tests ran outside the sandbox.

The initial focused run failed before embedding because the previous PostgreSQL
image used Debian's collation 2.41 while the pgvector image provides 2.36:
**1 error in 0.28s**, template database collation mismatch. The existing local
databases were reindexed before refreshing metadata; the volume was preserved:

```bash
docker compose exec -T postgres psql -U checkpoint -d template1 -c 'REINDEX DATABASE template1' -c 'ALTER DATABASE template1 REFRESH COLLATION VERSION'
docker compose exec -T postgres psql -U checkpoint -d checkpoint_probe -c 'REINDEX DATABASE checkpoint_probe' -c 'ALTER DATABASE checkpoint_probe REFRESH COLLATION VERSION' -c 'CREATE EXTENSION IF NOT EXISTS vector' -c 'SHOW server_version' -c "SELECT extversion FROM pg_extension WHERE extname='vector'"
```

These commands succeeded. The current shared service runs PostgreSQL **16.16
(Debian 16.16-1.pgdg12+1)** with vector extension **0.8.7**, using the same
loopback port and data volume. `compose.yaml` pins the pulled image:

```text
pgvector/pgvector:pg16@sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f
```

`deploy/postgres/001-vector.sql` enables vector on new volumes. Existing volumes
use the explicit `CREATE EXTENSION` above. The shared isolated database fixture
was moved to `tests/integration/conftest.py`; embedding tests enable vector in
that database's `app` schema and remove the database on teardown. The checkpoint
restart regression also passed on the updated service.

Exact locked versions (CPython 3.13.18, uv 0.13.8):

| Distribution | Version |
| --- | --- |
| fastembed | 0.9.1 |
| onnxruntime | 1.32.0 |
| tokenizers | 0.23.3 |
| numpy | 2.5.4 |
| pgvector (Python adapter) | 0.5.1 |
| huggingface-hub / hf-xet | 1.33.0 / 1.8.0 |
| filelock / fsspec | 4.2.10 / 2026.9.0 |
| flatbuffers / protobuf | 25.12.19 / 7.36.2 |
| loguru / mmh3 | 0.7.3 / 5.3.1 |
| pillow / py-rust-stemmers / tqdm | 13.0.0 / 0.1.8 / 4.70.1 |

Remaining dependency versions are unchanged and locked in `uv.lock`.

Model identity: **BAAI/bge-small-en-v1.5**, FastEmbed's quantized CPU ONNX export
from `Qdrant/bge-small-en-v1.5-onnx-Q`, revision
`aa8f8b060edb00e03bfdd08813a2949946c8ba55`. SHA-256 fingerprints:

| Artifact | SHA-256 |
| --- | --- |
| model_optimized.onnx | `51f1bd0addd6e859e42c2c8021a5e5461385bb676a649f4b269aa445449f2431` |
| tokenizer.json | `d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66` |
| tokenizer_config.json | `0b29c7bfc889e53b36d9dd3e686dd4300f6525110eaa98c76a5dafceb2029f53` |
| special_tokens_map.json | `5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a` |
| vocab.txt | `07eced375cec144d27c900241f3e339478dec958f92fddbc551f295c992038a3` |
| config.json | `13582bcf2effc85b7bf3d3f5532e686bc1c9ce86bb009d10f0ec33cbe92299dd` |
| ort_config.json | `99881c45e073696289224931dd48694398bc6bcd1fe7cb7018bca1e0cc00e1fc` |

The public passage is `knowledge/pagination.md`: `/v1/customers`, the
`customers` array, `next_cursor`, forwarding it as `cursor`, and final null
continuation match the implemented lab. It contains no private expected IDs or
total. The test adds bread-making and astronomy passages, then queries:
“How can I fetch the remaining customers after receiving the initial batch?”

`passage_embed` and `query_embed` are used separately. For this installed BGE
implementation both delegate to the same text embedding preprocessing, adding
no prefix. The child verifies the query embedding matches direct embedding of
the same text and checks normalized output; no second prefix is injected. Four
vectors are sent to actual PostgreSQL, where a temporary `vector(384)` table is
ranked by exact cosine distance without an approximate index.

Metrics come from one fresh child interpreter loading cached artifacts, not a
warm model object. Constructor timing excludes imports, integrity hashing and
embedding; the second timing includes those stages. Current RSS comes from
`/proc/self/status`, peak from `resource.getrusage`; both include the imports,
artifact verification, ONNX session, and small embedding batch. This is a smoke
measurement, not a deployment capacity or retrieval-quality benchmark.

Regression commands:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m integration
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache UV_PYTHON_INSTALL_DIR=/tmp/api-debugger-python /tmp/api-debugger-tools/uv run --frozen pytest -q -m offline
git diff --check
```

Plain preflight does not import or initialize FastEmbed, download artifacts, or
connect to PostgreSQL. The complete Phase 0 gate remains open for other probes.

## Structured-output probe (2026-11-14)

**Structured-output live result: passed.** Operator-reported live verification
of `uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe --probe structured-output`
succeeded with exit code 0. Reported outcomes: `structured_output=passed`,
`grounding=passed`, `model_requests=1`, `tool_invocations=0`, `lab_requests=0`,
and `accounting=process_local`. This process-local accounting result is scoped
strictly to this probe; the checkpoint restart probe has its own recorded
`accounting=durable` result. CPython 3.13.18 was used; model ID, location, and
API version were not explicitly confirmed in the operator's run settings.

The worker preflight now accepts `--live-probe --probe structured-output`.
Without a selector, `--live-probe` still runs the existing two-turn round trip;
`--probe round-trip` selects that path explicitly. A selector without
`--live-probe` is rejected without inference. Plain preflight remains offline.

The new probe shares the Gemini adapter, request timeout, input-size check,
Decimal token/cost reservation path, and post-response usage checks with the
round-trip probe. It reserves a one-request allowance, and works with
`MAX_MODEL_TURNS=1`; the default round trip still requires two allowances.
SDK retries, automatic function execution, and automatic continuation are
disabled. It requests JSON with a schema for `summary` and
`observed_record_count`, using a synthetic pagination observation with count 2.
Strict Pydantic validation forbids coercion and extra fields; the count is also
checked against the supplied observation. Invalid output produces the sanitized
CLI `probe_failed` error, with no raw report or validation exception. There is
no repair attempt, MCP invocation, or lab HTTP request on this path.

Exact focused test command and observed result:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q tests/integration/test_structured_output_probe.py
```

| Check | Status | Observed outcome |
| --- | --- | --- |
| Parameterized structured-output stub test | passed | Exit 0; **2 passed in 0.52s** |
| Valid report | passed | Strict integer count 2 accepted; CLI success; exactly 1 physical GenerateContent HTTP request |
| Valid JSON with wrong count type | passed | String `"2"` rejected; nonzero CLI exit; exactly 1 physical request; safe error object and no canary summary in output |
| Outbound schema | passed | Both cases assert JSON MIME type, required string/integer fields, no extra fields, and no tool declaration |
| Offline regressions | passed | Exit 0; **111 passed, 10 deselected in 1.21s**; includes selector gating and unchanged default round-trip selection |
| Default round-trip stub regressions | passed | Exit 0; **5 passed in 1.41s**; shared GenerateContent helper preserves the prior loop |
| Real structured-output model run | passed | Operator manual run: exit code 0, `structured_output=passed`, `grounding=passed`, `model_requests=1`, `tool_invocations=0`, `lab_requests=0`, `accounting=process_local`; Python 3.13.18 (model, location, and API version unconfirmed in run settings) |
| Durable accounting | not_run | Process-local reservations only, scoped to this probe (checkpoint restart has recorded `accounting=durable`) |

No dependency changes were needed: CPython 3.13.18, uv 0.13.8, google-genai
3.3.0, Pydantic 2.14.3, and pytest 9.2.0 remain locked as previously recorded.
The old session's `/tmp/api-debugger-tools/uv` path was absent (initial attempted
test command exited 127); subsequent checks used installed `uv` from PATH.

Regression commands:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -m offline
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q tests/integration/test_model_mcp_probe.py
git diff --check
```

The initial round-trip regression attempt in the sandbox failed in all five
cases before HTTP because loopback socket creation was denied. It was rerun
with authorized local socket access; model inference remained stubbed.

Manual command (with the environment documented in `docs/live-probe.md`):

```bash
uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe --probe structured-output
```

## MCP schema bridge probe (2026-11-14)

| Check | Status | Observed outcome |
| --- | --- | --- |
| Six-case schema bridge plus existing round-trip regressions | passed | Exit 0; **11 passed in 2.84s** (6 new schema cases, 5 prior round-trip cases) |
| Valid nested options, optional boolean omitted | passed | Exactly 1 GenerateContent request, 1 tools/call dispatch, 1 server invocation and 1 actual lab GET; server applies boolean default |
| Missing required field | passed | Required nested `page` omitted: `INVALID_ARGUMENT`, zero tools/call dispatches and zero lab requests |
| Invalid enum | passed | Unknown page value rejected as `INVALID_ARGUMENT`, zero dispatches |
| Extra nested field | passed | `additionalProperties: false` rejects the field as `INVALID_ARGUMENT`, zero dispatches |
| Unknown tool | passed | `UNKNOWN_TOOL`, zero dispatches |
| MCP tool error | passed | Real SDK result has `isError=true` after a malformed synthetic lab page; exactly 1 dispatch and 1 lab GET; returned error is only `{"type":"MCP_TOOL_ERROR"}`, with no raw tool content |
| Outbound schema constraints | passed | All cases inspect actual stub Gemini HTTP JSON: required options/page, page enum, optional boolean, and root/nested `additionalProperties: false` preserved |
| Unsupported schema constructs | passed | Root composition/pattern/items keywords and nested pattern rejected explicitly as `UNSUPPORTED_SCHEMA`; no additional model request |
| Offline regressions | passed | Exit 0; **111 passed, 16 deselected in 1.09s** |
| Real-provider nested-schema probe | not_run | All Gemini calls for this probe use the existing stub HTTP transport |
| Multiple tool calls | not_run | Outside this one-tool schema probe |

Exact focused/regression invocation:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q tests/integration/test_schema_bridge_probe.py tests/integration/test_model_mcp_probe.py
```

This selects the single six-case parameterized schema test and the five existing
round-trip cases, exercising their shared loopback server. It ran outside the
sandbox with authorized local socket access; no real provider calls were made.
The first sandbox-only focused invocation failed before HTTP with socket creation
denied (6 failed in 0.45s). Initial outside-sandbox development assertions assumed
`parametersJsonSchema` or `parameters`; inspecting the locked SDK's actual HTTP
serialization showed `parameters_json_schema`. The final test asserts that exact
wire field and its complete schema contents.

Additional verification:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -m offline
git diff --check
```

No dependencies changed. Exact versions remain those in `uv.lock`: CPython
3.13.18, uv 0.13.8, official mcp 1.30.0, google-genai 3.3.0, jsonschema 4.26.0,
Pydantic 2.14.3, HTTPX 0.28.1, Uvicorn 0.54.0, pytest 9.2.0.

The existing `diagnostic_server` optionally exposes the same read-only tool with
strict nested pagination arguments for this probe. Its public SDK `Tool` metadata
uses the same strict argument model to generate discovery data and revalidate at
the server. The nested options require `page` (`first` or `next`) and accept an
optional `include_continuation` boolean, default true. Both the argument root and
nested object forbid additional properties. The host binds the lab destination;
model arguments cannot choose arbitrary URLs or credentials. Existing no-argument
round-trip and checkpoint callers retain their original server contract.

`src/api_debugger/schema_bridge.py` builds declarations from the discovered
`inputSchema`, with no handwritten provider schema. It supports primitive/object
schemas, required fields, enums, defaults, annotations, closed objects, and
acyclic local `$defs` references. Local definitions are inlined without dropping
constraints; external/recursive references, composition, arrays, and unrecognized
validation keywords are explicitly rejected. The original discovered schema is
retained for `Draft202012Validator` argument validation before `tools/call`; its
name/schema SHA-256 fingerprint is included in the probe outcome. Unsupported
schemas fail before inference. No broad claim of support for arbitrary JSON
Schema or real-provider acceptance of this nested declaration is made.

`run_schema_bridge_probe` reuses the existing Gemini adapter, bounded single-send
reservation/timeout helper, loopback Streamable HTTP transport, and synthetic lab.
The test intercepts only Gemini's HTTP transport and observes both actual
`ClientSession.call_tool` sends and server-side invocation/lab HTTP counters.
Invalid arguments, unknown names, and MCP error results return fixed typed errors,
without rejected inputs, raw validation exceptions, or tool error text. The
optional boolean is omitted from the valid model call, proving no invented
required field or client-side default is needed. Plain preflight remains offline;
no new live CLI mode or real inference run was introduced by this probe.

## Durable Gemini accounting probe (2026-11-14)

All model requests in this task used the existing Gemini stub HTTP transport.
No real provider request, ADC authentication, or billable model call was made.
The existing local PostgreSQL 16 Compose service and isolated `app` database
fixture were reused. The service was started with `docker compose up -d --wait
postgres`; its pinned image and data volume are unchanged.

Exact focused test command:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -s tests/integration/test_durable_accounting.py
```

Observed result: exit 0, **2 passed in 1.97s**. The parameterized test's two
cases assert these counts against actual stub HTTP sends and committed rows:

| Case | HTTP requests before restart | HTTP requests after restart | Distinct reservations | Final outcomes |
| --- | --- | --- | --- | --- |
| Provider 503 then success | 2 | Not applicable | 2 | `failed`, `succeeded` |
| Process exit with unresolved last allowance | 1 | 0 | 1 | `unknown`, unchanged after restart |

| Check | Status | Observed outcome |
| --- | --- | --- |
| Reservation committed before send | passed | At each transport invocation, a separate PostgreSQL connection sees the unique attempt row and matching updated attempt/token/cost counters |
| Fresh reservation per retry | passed | Exactly 2 physical sends and 2 distinct attempt IDs; hidden SDK retries would fail the transport assertions |
| Unknown outcome remains charged | passed | Process A exits inside the stub transport after observing the committed reservation, before recording an outcome; parent reaps A before starting B |
| Reused attempt ID never sends again | passed | B gets `AttemptAlreadyReserved` for the old ID; a fresh ID gets `BudgetExceeded`; both send zero requests. A completed attempt ID is also refused in the retry case |
| Saved ceilings and deadline survive restart | passed | Original attempt, token and Decimal estimated-cost ceilings and deadline equal their post-restart values; B's new process settings cannot reset them |
| Token/cost/deadline checks independently block sends | passed | Extra checks inside the retry case each refuse before HTTP with attempt slots still available; zero counters/reservations consumed on those refusals |
| Known usage recorded | passed | Success row stores provider stub `total_token_count=15`; conservative full reservations remain charged |
| Existing default dispatcher regressions | passed | **7 passed in 1.49s**, exit 0 |
| Offline regressions | passed | **111 passed, 18 deselected in 1.10s**, exit 0 |
| Tracked whitespace check | passed | `git diff --check` exit 0, no output |
| Real-provider durable accounting | not_run | Stub only; existing manual CLI remains on its prior process-local path |
| Full worker claims, cancellation, Retry-After and production role/grant integration | not_run | Outside this focused Phase 0 accounting probe |

Exact regression commands:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q tests/integration/test_model_mcp_probe.py tests/integration/test_structured_output_probe.py
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -m offline
git diff --check
```

The initial focused test attempt inside the sandbox could not connect to local
PostgreSQL (**2 setup errors in 0.45s**). It was rerun with authorized local
socket access; the final focused result above includes the token/cost/deadline
refusal checks. Those tests make no external model request.

Tenacity is now an explicit project dependency (`tenacity>=9.1.4,<10`) and remains
locked at **9.1.4**. The offline dependency-add attempt lacked registry metadata;
authorized `uv add 'tenacity>=9.1.4,<10'` resolved it and updated `pyproject.toml`
and `uv.lock` without upgrading package versions. Other exact versions remain
CPython **3.13.18**, uv **0.13.8**, psycopg **3.3.9**, google-genai **3.3.0**,
HTTPX **0.28.1**, pytest **9.2.0**.

`src/api_debugger/accounting.sql` defines two narrow probe tables in `app`.
The run stores its attempt/token/cost ceilings, absolute database-clock deadline,
input/output allowances, estimated per-attempt cost with pricing revision,
per-call timeout, and local transport-attempt ceiling. Run creation is INSERT-only;
resume opens the existing run rather than overwriting its limits or deadline.
For each attempt, `PostgresAccounting.reserve` locks the run, checks the saved
allowances and deadline, inserts a globally unique attempt ID with initial
`unknown` outcome, and increments all counters in one transaction. The connection
context commits before returning to the dispatcher. Existing IDs are refused
regardless of their outcome. A fresh ID still needs fresh allowance. Failed
transactions roll back both the row and counters; no send follows refusal.

The shared `generate_once` dispatcher now accepts the durable authority as an
explicit alternative to its existing local limits. It checks input size and output
allowance against saved values, reserves before sending, and bounds the awaited
SDK call by the saved timeout/deadline. Known provider failures are recorded as
failed; success records reported usage. Transport uncertainty, cancellation, or
process exit leaves the initial unknown reservation charged. No outcome refunds
the conservative input/output allowance in this probe. This is estimated-cost
accounting using explicit operator pricing, not a provider-account billing cap.

`generate_with_durable_retry` owns an explicit Tenacity `AsyncRetrying` loop.
Only a provider `ServerError` with code 503 qualifies here. Each retry uses a fresh
UUID and a new committed reservation. Capped exponential jitter backoff is checked
against the persisted remaining allowance and deadline, including the saved
request timeout, before sleeping; the next reservation rechecks them under the
run lock. Database time is sampled again after acquiring that lock. SDK retries
remain disabled by the existing shared Gemini adapter, and test configurations
also disable automatic tool execution and response continuation.

Each retry-case reservation consumes **17000 tokens** and estimated **USD 0.021**;
its run ceilings are **2 attempts / 34000 tokens / USD 0.042**. The unresolved
case has ceilings **1 attempt / 17000 tokens / USD 0.021**, all consumed by the
unknown row. `accounting_child.py` deliberately uses `os._exit` during the first
process's transport, bypassing outcome recording and cleanup. B is a fresh
interpreter/connection and attempts both the old ID and a new ID. It observes the
persisted accounting state and sends zero requests. The parent compares the saved
ceilings/deadline before and after and verifies the unknown row remains unchanged.

This demonstrates the two requested durable-accounting invariants. It does not
claim full production orchestration, actual crash-time provider reconciliation,
or durable tool/lab accounting. Earlier `process_local` manual-run records remain
accurate; no live CLI behavior was silently migrated. Plain preflight stays
offline and does not initialize this PostgreSQL authority.

## Explicit checkpoint-restart selector (2026-11-14)

**Real-provider result: not_run.** No real inference was executed for this change.
`preflight --component worker --mode live --live-probe --probe checkpoint-restart`
now selects a two-process Gemini/MCP restart experiment. The default round trip
and structured-output selector remain separate. The exact PostgreSQL profile,
required exported settings, and manual command are in `docs/live-probe.md`.

Exact local focused command:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -s tests/integration/test_checkpoint_restart.py
```

Observed result: exit 0, **1 passed in 2.95s**, with sanitized outcome:

```json
{"restart":"passed","grounding":"passed","history_roundtrip":"passed","model_requests":2,"tool_invocations":1,"lab_requests":1,"accounting":"durable"}
```

The CLI also reports opaque run/thread IDs. They are shared by both child
processes; no credentials, model transcript, signatures or final answer appear
in the outcome. The focused test was upgraded from a synthetic pre-seeded model
turn to use the same `run_checkpoint_restart` and `restart_child` implementation
as the new manual selector, with the existing stub HTTP client injected only
by the test driver.

| Check | Status | Observed outcome |
| --- | --- | --- |
| Model turn A → tool → committed checkpoint → process exit → model turn B | passed | One stub GenerateContent request in A and one in B; no pre-seeded model content |
| Confirmed stop and fresh connection | passed | Parent reaps successful A before launching B; distinct process and PostgreSQL backend PIDs asserted |
| Same run/thread and persisted budget | passed | Both phases load the same IDs and see identical saved attempt/token/cost ceilings and deadline |
| Original content integrity | passed | B's actual stub HTTP request asserts original part order, call name/ID, exact decoded non-UTF8 thought-signature bytes, and matching tool response |
| Final grounding | passed | Final stub answer includes the real lab observation's first customer ID |
| Durable model reservations | passed | Independent connections see one committed attempt during A's transport and two during B's; two distinct succeeded reservations stored |
| Durable action ceilings | passed | Saved MCP/lab counters and actual lab request sequence both show exactly one; B does not repeat the tool |
| Strict serializer | passed | Child environment set before imports; both phases verify strict serializer behavior and zero unregistered-type reconstruction |
| CLI gating/local database validation | passed | Explicit selector routes to restart runner; missing/nonlocal database settings fail with sanitized field errors; secret canaries omitted |
| Offline regression suite | passed | Exit 0, **115 passed, 18 deselected in 1.39s** |
| Accounting/dispatcher/schema/structured regressions | passed | Exit 0, **15 passed in 4.17s** |
| Tracked whitespace check | passed | `git diff --check` exit 0, no output |
| Real-provider restart/grounding | not_run | Operator manual verification remains required |
| Automatic crash recovery/failover | not_run | Controlled successful exit only; failures stop the experiment |

The first sandbox focused attempt failed during local PostgreSQL connection
setup (**1 error in 0.54s**). The existing service was confirmed healthy with
`docker compose up -d --wait postgres`; focused/regression integration tests then
ran with authorized local socket access. Gemini HTTP calls were always stubbed.

Other exact verification commands:

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q tests/integration/test_durable_accounting.py tests/integration/test_model_mcp_probe.py tests/integration/test_schema_bridge_probe.py tests/integration/test_structured_output_probe.py
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -m offline
git diff --check
```

No dependency changes: CPython 3.13.18, uv 0.13.8, google-genai 3.3.0, official
mcp 1.30.0, LangGraph 1.2.21, checkpoint 4.3.1, checkpoint-postgres 3.2.0,
psycopg 3.3.9, and Tenacity 9.1.4 remain as locked in `uv.lock`. The existing
pinned local PostgreSQL 16 Compose image and data volume are reused.

The parent initializes a fresh durable run with a hard two-attempt cap and
one-attempt-per-request policy. Additive accounting DDL persists MCP and lab
counters capped at one each. Those action reservations check the same saved
deadline as the model attempts, commit before work, and are never reset between
children. The two required input/output allowances and estimated USD reservations
are checked before the experiment. Both children call the existing `generate_once`
with that run's `PostgresAccounting`; neither uses `generate_with_durable_retry`.
SDK retries, automatic tool execution, and automatic continuations are disabled.

The shared PostgreSQL checkpoint graph now has a first-model node before its
completed observation node. Its state holds only plain-data content envelopes,
the discovered declaration/schema, and IDs/counters. The separate interrupt
node remains free of HTTP side effects. A checkpoints the original candidate
content and actual MCP function response, then exits. B receives no initial
history and validates that the saved run ID matches before resuming that same
thread. It restores the SDK content at the adapter boundary, validates tool-call
correlation, and executes only the final model node. The first and final requests
use the discovered declaration, with function-calling modes ANY and NONE.

`CheckpointRestartSettings` requires a secret-aware loopback PostgreSQL URL only
for this explicit selector. Plain preflight neither opens PostgreSQL nor imports
LangGraph. Child settings and database connection details use stdin, not argv;
strict msgpack is injected into the actual child environment before any LangGraph
import, and child stderr/raw failures are not relayed to CLI output. The parent
bounds the entire A/B interval by the stored deadline and kills/reaps an unfinished
child on timeout. Checkpoints and conservative reservations remain available
for inspection after failures. This selector adds a durable manual path; it does
not retroactively change earlier operator runs recorded as process-local.

## Checkpoint-restart failure investigation (2026-11-15)

| Check | Status | Observed outcome |
| --- | --- | --- |
| Operator's manual checkpoint-restart run | failed | Configuration passed; exit 1 exposed only `probe_failed`. No original exception or process stage was retained in that report |
| Existing metadata inspection | passed | Read-only inspection reached PostgreSQL 16. Both non-template databases on the available local instance had zero `app` tables; no retained checkpoint or attempt rows were available to inspect. This does not establish which database/environment the failed run used |
| Existing focused stub integration, before changes | passed | Exit 0, **1 passed in 2.89s**; A and B each issued one stub GenerateContent request, with one real loopback MCP invocation and one lab GET total |
| Focused integration after diagnostic changes | passed | Exit 0, **3 passed in 7.49s**; successful restart plus injected provider 403 in A and B. Failures preserve the exact model-request stage, omit the private provider-message canary, and retain failed reservations without retry |
| Offline regression | passed | Exit 0, **127 passed, 20 deselected in 1.21s**; includes classification and CLI redaction tests |
| Shared accounting/probe regression | passed | Exit 0, **15 passed in 4.89s** |
| Real-provider diagnostic rerun | not_run | No ADC authentication or real model requests were performed during this investigation |

The manual cause did not reproduce locally. The confirmed diagnostic defect was
loss of error classification at both boundaries: the parent discarded child
output on failure, and preflight replaced every exception with `probe_failed`.
Checkpoint failures now expose only a closed vocabulary of process/stage/error
codes, including PostgreSQL setup, model-client/credential initialization, MCP
discovery, each model request, observation, checkpoint operations, and response
validation. Raw stderr, exception messages, connection strings, provider bodies,
and model history never enter this failure output. Unrecognized child diagnostics
fall back to a fixed code rather than relaying arbitrary child data.

For the failed manual run, configuration is the last confirmed stage; neither
child nor any real outbound provider request can be confirmed from the available
evidence. The local success confirms both child processes and two intercepted
Gemini HTTP transport calls, plus one loopback lab GET. A durable reservation by
itself is not proof of a physical provider send. One bounded operator rerun can
now distinguish setup, A, and B failures without exposing private material.

Exact commands (Python 3.13.18, frozen uv environment; Gemini transports stubbed):

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -s tests/integration/test_checkpoint_restart.py
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q -m offline
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q tests/integration/test_durable_accounting.py tests/integration/test_model_mcp_probe.py tests/integration/test_schema_bridge_probe.py tests/integration/test_structured_output_probe.py
git diff --check
```

Local PostgreSQL inspection initially encountered the sandbox's socket restriction;
authorized local socket access succeeded. Integration runs used authorized local
socket access. Inspection made no writes; the integration fixture used fresh
temporary databases and removed them afterward. No dependencies changed.

## Focused Phase 0 close-out measurements (2026-11-15)

No production code or dependencies changed. Tests reuse `probe_settings`,
`stub_model_client`, the isolated PostgreSQL fixture, and the existing probe CLI.
No cloud authentication, real provider request, billable call, or artifact download
was performed. Python remains 3.13.18 with the frozen `uv.lock` environment.

| Check | Status | Measured result |
| --- | --- | --- |
| Final focused validation/accounting/redaction tests | passed | Exit 0, **19 passed in 1.89s** |
| Existing full offline suite, run once after edits | passed | Exit 0, **127 passed, 37 deselected in 1.22s** |
| Existing full integration suite, run once after edits | passed | Exit 0, **37 passed, 127 deselected in 13.14s** |
| Whitespace check | passed | `git diff --check`, exit 0, no output |
| Live structured-output run | passed | Operator manual run: exit 0, `structured_output=passed`, `grounding=passed`, `model_requests=1`, `tool_invocations=0`, `lab_requests=0`, `accounting=process_local`; Python 3.13.18 |

Focused coverage added:

- Structured reports: valid report, string count, wrong integer count, missing
  required field, extra field, empty summary, malformed JSON, no candidates,
  unexpected function call, and reported token usage beyond the reservation.
  Each makes exactly one stub HTTP request; all invalid cases exit 1 and omit
  report canaries from CLI output. No output-repair request occurs.
- Durable dispatch: exhausted token budget and expired deadline before the first
  send produce zero sends/reservations. A one-request token budget or an injected
  expired saved deadline after a 503 prevents the second send. Terminal 400 sends
  once and records `failed`; an actual awaited transport timeout sends once,
  cancels the transport coroutine, and leaves `unknown`. All consumed allowances
  remain charged. Saved settings configure the short timeout and token ceiling;
  SQL deadline fault injection avoids wall-clock sleeps for expiry tests.
- Existing output sinks: provider response/header, transport URL/credentials,
  and tool URL/header/body/error canaries do not reach CLI stdout, stderr, or
  captured stdlib logs at INFO and above. The tool fault is injected at the lab
  HTTP GET boundary; MCP discovery, dispatch, error conversion and CLI handling
  still run. This does not prove arbitrary secret scrubbing in future artifact,
  trace, or application logging sinks. Existing configuration and child failure
  redaction tests are retained.

The first focused development run was **4 failed, 15 passed in 2.40s** because
new accounting tests supplied empty model contents; the real SDK rejected them
before the stub transport. Supplying the existing synthetic observation fixed
the harness. The accounting-only correction passed **6 tests in 1.09s** before
the final focused run above. No runtime defect was reproduced.

Commands used (integration runs required authorized local socket access):

```bash
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q --tb=short tests/integration/test_structured_output_probe.py tests/integration/test_durable_accounting.py::test_durable_dispatch_boundaries tests/integration/test_probe_redaction.py
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q --tb=short -m offline
UV_OFFLINE=1 UV_CACHE_DIR=/tmp/api-debugger-uv-cache uv run --frozen pytest -q --tb=short -m integration
git diff --check
```

For one manual structured-output run, keep the verified target, ADC and explicit
current pricing from [live-probe.md](live-probe.md). This command uses those
exported target/pricing values, validates one complete allowance before sending,
and caps execution at one model attempt, 17,024 reserved tokens, 60 seconds and
USD 0.50 estimated allowance. Pricing is operator supplied, not a billing cap.
No MCP or lab request is used and no automatic repair/retry is permitted.

```bash
(
  : "${AGENT_MODEL_ID:?export the verified model ID}"
  : "${AGENT_MODEL_API_VERSION:?export the verified API version}"
  : "${GOOGLE_CLOUD_PROJECT:?export the verified project}"
  : "${GOOGLE_CLOUD_LOCATION:?export the verified location}"
  : "${PROBE_INPUT_USD_PER_MILLION:?export current input pricing}"
  : "${PROBE_OUTPUT_USD_PER_MILLION:?export current output pricing}"
  : "${PROBE_PRICING_REVISION:?export the pricing source/revision}"
  export LANGGRAPH_STRICT_MSGPACK=true APP_EXPOSURE_MODE=private ARTIFACT_BACKEND=local
  export MAX_MODEL_TURNS=1 MAX_ATTEMPTS_PER_REQUEST=1 MAX_TOOL_CALLS=1 MAX_TRIALS=1 MAX_LAB_HTTP_REQUESTS=1
  export MAX_RUN_TOKENS=17024 MAX_MODEL_OUTPUT_TOKENS=1024 MAX_ACTIVE_SECONDS=60 MAX_ESTIMATED_RUN_COST=0.50
  export PROBE_REQUEST_TIMEOUT_SECONDS=20 PROBE_INPUT_TOKEN_ALLOWANCE=16000
  uv run --frozen python -m api_debugger.cli preflight --component worker --mode live --live-probe --probe structured-output
)
```

Blockers to deterministic Phase 1: **none**. The agreed Phase 0 exit checks have
passed with the operator's verified live structured-output run. Full agent-driven
diagnosis/repair remains `not_run`, planned Phase 4; deployment image measurements
remain `not_run`, planned Phase 8. Other deferred checks and their phases remain
assigned to their planned phases in the inventory above; none is silently treated
as verified.
