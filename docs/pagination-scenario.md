# Local synthetic customer scenarios

These are reusable slices of Phase 1, following sections 6 and 19 of the
implementation plan. Persistence and trial orchestration remain future work.
They reuse `CustomerAPI` and `CustomerClient`; no model, database, cloud
credentials, or downloaded embedding model is needed.

From the repository root, install the pinned Python 3.13 environment once with
`uv sync --frozen`. Then reproduce the scenario without external network access:

```bash
uv run --offline --frozen pytest -q -m integration tests/integration/test_pagination.py
```

Loopback socket access is required. The test owns the independent expected IDs
and request targets. It checks the starting configuration imports 2 of 5
customers in one request, the corrected configuration imports all 5 unique
customers in three requests, and reset reproduces both results on the same
server and client, even after fixture data was mutated.

For direct local use, run `uv run --offline --frozen python` and paste:

```python
from api_debugger.lab.customer_client import CustomerClient
from api_debugger.lab.pagination_scenario import PaginationScenario

scenario = PaginationScenario(seed=42, fixture_version="pagination-v1")
with scenario.api.serve() as base_url:
    client = CustomerClient(base_url)
    first = client.import_customers(scenario.config)
    print(len(first), len(scenario.api.request_targets))  # 2, 1
    scenario.config = scenario.config.model_copy(
        update={"continuation_token_field": "next_cursor"}
    )
    complete = client.import_customers(scenario.config)
    print(len(complete), len(scenario.api.request_targets) - 1)  # 5, 3
    evidence = tuple(scenario.api.request_targets)
    scenario.reset()
    assert scenario.api.request_targets == []
    assert client.import_customers(scenario.config) == first
```

`pagination-v1` shuffles five executable customer records with a local seeded
random generator and partitions them into pages of 2, 2, and 1. The same seed,
fixture version, and pinned Python environment reproduce the same pages; other
seeds can vary order. Unsupported fixture versions raise `ValueError`. Keep
seed and version fixed for a reproduction, and bump the fixture version when
changing its generation rules.

`reset()` rebuilds the pages, restores the initial client configuration, and
clears request observations. Copy evidence before resetting. Call it between
imports with no requests in flight; concurrent reset is unsupported. The API
instance and its running server remain usable. The client has no persistent
destination state; each import returns a fresh list.

Setup/reset is a trusted Python control operation, outside HTTP and MCP. The
existing `GET /v1/customers`, `customers`/`next_cursor` JSON fields, cursor
encoding, and error behavior remain unchanged for existing MCP probes. Neither
expected ID sets nor grading metadata are added to HTTP responses or runtime
scenario metadata.

## Versioned HTTP contract

The URL path selects the API version. Both versions read the same executable
fixture pages and preserve customer record values; they differ only in the
response envelope:

| Request | Response shape | Client `records_path` |
| --- | --- | --- |
| `GET /v1/customers` | `{"customers": [{"id": "..."}], "next_cursor": "..."}` | `customers` |
| `GET /v2/customers` | `{"data": {"customers": [{"id": "..."}]}, "next_cursor": "..."}` | `data.customers` |

The version scenario's records also contain string `name` and `status` fields.
No expected totals, grading labels, or expected-value sets are returned. The
original pagination fixture retains its ID-only records and existing version.

Both versions accept only the optional single `cursor` query parameter. Pass
`next_cursor` unchanged, URL encoded; `null` ends pagination. An empty `customers`
array is valid, including with a non-null continuation: the client follows that
cursor even though the page contains no records. A final empty result takes one
request; the tested empty page followed by records takes two requests in either
API version. Pagination settings
stay `continuation_token_field="next_cursor"`, `cursor_parameter="cursor"`,
and a three-request ceiling for the version scenario. Unknown cursors return
400 / `unknown_cursor`; unknown or repeated query parameters return 400 /
`invalid_query`; unsupported version paths return 404 / `unknown_path`. Responses
use JSON, including errors. The v1 behavior consumed by MCP remains unchanged.

`PaginationConfig` defaults to `api_version="v1"` and
`records_path="customers"`. Versions are restricted to `v1` and `v2`. Record
selectors are dot-separated object keys, bounded to 128 characters, with no
array indexing or executable expressions. A missing selector raises
`ValueError("customer records path missing")`; a selected value that is not an
array of objects also raises `ValueError`. Neither case publishes a partial
import. The existing missing-continuation-field behavior remains end-of-results.

## API version mismatch reproduction

Run the version scenario and pagination regression together using real loopback
HTTP, without credentials or external network:

```bash
uv run --offline --frozen pytest -q tests/integration/test_api_version.py tests/integration/test_pagination.py
```

`VersionScenario(seed=42, fixture_version="customer-contract-v1")` reuses
`pagination-v1`'s seeded ordering, three pages and cursor tokens, and materializes
customer names/statuses. Its starting client requests v2 with the v1 selector
`customers`. This fails on the first response, leaving its isolated output empty.
Change only `records_path` to `data.customers`: the same requested version and
pagination settings import all five records in three requests. The test owns
independent expected IDs and values and checks uniqueness, a healthy v1 import,
HTTP envelope/error behavior, and reset replay.

For direct use, import `VersionScenario` from
`api_debugger.lab.version_scenario` and use it like `PaginationScenario` above.
Construct the repair with
`scenario.config.model_copy(update={"records_path": "data.customers"})`.
Each import has a fresh local result list; there is no shared destination table.
Reset between trials restores data, starting configuration and observations on
the same API instance. Save request evidence first and keep the seed and fixture
version fixed. Reset is a trusted Python operation with no requests in flight,
never an HTTP endpoint or MCP tool. Unsupported fixture versions are rejected.

## Event subscriptions and delivery

The synthetic lab supports two event types. `GET /v1/event-types` returns
`{"event_types": [{"name": "...", "description": "..."}, ...]}` with:

| Event type | Meaning and consumer behavior |
| --- | --- |
| `customer.created` | A new customer. Insert its full `data` record into the local customer output. |
| `customer.updated` | An existing customer changed. Replace its local record with the full `data` record; fail if its ID was absent from the imported snapshot. |

`POST /v1/subscriptions` accepts exactly `{"event_type": "customer.updated"}`
(or `customer.created`) and returns 201 with
`{"id": "sub-1", "event_type": "customer.updated"}`. Each accepted request
creates a distinct subscription. Unknown event types return 400 /
`unknown_event_type`; validity does not establish that a topic matches the
integration's intended behavior.

`POST /v1/event-deliveries` accepts exactly `{"subscription_id": "sub-1"}`
and returns 200 with a filtered batch:

```json
{
  "events": [
    {"id": "event-id", "type": "customer.updated",
     "data": {"id": "customer-id", "name": "New name", "status": "active"}}
  ],
  "receipts": [
    {"id": "delivery-sub-1-event-id", "subscription_id": "sub-1",
     "event_id": "event-id", "status": "delivered"}
  ]
}
```

Only events matching the subscription are delivered, in seeded fixture order.
Each event is delivered once per subscription; another poll returns empty arrays.
Receipts are recorded by the server before sending the batch, and report delivery,
not application acknowledgement. The client separately records consumed event
IDs after applying their data. Unknown subscriptions return 404 /
`unknown_subscription`. This is deterministic in-memory polling, not a webhook
service; retries, lost-response recovery and durable acknowledgement remain
future work.

These POST routes require a JSON object, `Content-Type: application/json`, and
a body of 1–4096 bytes. Missing, extra or incorrectly typed fields and malformed
JSON return 400 / `invalid_body`. Event routes reject query parameters with 400 /
`invalid_query`; unknown routes return 404 / `unknown_path`. GET catalog and POST
subscription/delivery routes use v1 only. Existing customer GET routes and MCP
observations retain their HTTP contract.

## Event mismatch reproduction

With the pinned Python 3.13 environment installed, run all three scenarios using
real loopback HTTP without external network access or credentials:

```bash
uv run --offline --frozen pytest -q tests/integration/test_event_subscription.py tests/integration/test_pagination.py tests/integration/test_api_version.py
```

`EventScenario(seed=42, fixture_version="customer-events-v1")` in
`api_debugger.lab.event_scenario` reuses the version scenario's seeded snapshot
and pagination. It seeds one customer update and a creation event for a different
customer. Event IDs are derived from the seed. The starting subscription is the
valid `customer.created`; that event is delivered and consumed while the target
customer keeps its original name. Changing only `event_type` to
`customer.updated` delivers the update and changes the target name, with the
unrelated event excluded. The test fixture independently owns the expected
records, event IDs and delivery receipts and asserts exact filtering.

For direct Python use:

```python
from api_debugger.lab.customer_client import CustomerClient
from api_debugger.lab.event_scenario import EventScenario

scenario = EventScenario(seed=42, fixture_version="customer-events-v1")
with scenario.api.serve() as base_url:
    client = CustomerClient(base_url)
    wrong = client.sync_customer_events(scenario.config)
    corrected = scenario.config.model_copy(update={"event_type": "customer.updated"})
    scenario.reset()
    correct = client.sync_customer_events(corrected)
    print(wrong.consumed_event_ids, correct.consumed_event_ids)
```

Each sync imports a fresh customer snapshot through the existing HTTP pagination
client, creates a subscription and polls one batch. `EventSyncResult` contains
the isolated customer output, received events, delivery receipts and consumed
event IDs. Applying events never mutates the server's starting snapshot or a
prior run's output. Reset between runs with no requests in flight restores pages,
events, starting subscription configuration, subscription numbering, receipts and
request observations on the same API instance. Keep seed/fixture version fixed,
copy evidence before reset, and do not expose this trusted Python operation as
an agent tool. Unsupported fixture versions are rejected. No gold expected
results, intent labels or grading metadata are added to runtime responses.

## Read-only MCP observations

From Bash, start the service using the frozen environment. The official Python
client discovers the tools, runs a customer-list probe and a baseline trial,
and reads the evidence for each. The bearer token stays in the environment.

```bash
export MCP_LOCAL_TOKEN="$(uv run --offline --frozen python -c 'import secrets; print(secrets.token_urlsafe(32))')"
uv run --offline --frozen python -m api_debugger.cli serve-mcp &
mcp_pid=$!
for attempt in {1..50}; do
    curl -s --max-time 1 "http://127.0.0.1:${MCP_PORT:-8765}/mcp" >/dev/null && break
    sleep 0.1
done
uv run --offline --frozen python - <<'PY'
import asyncio
import os

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

async def diagnose():
    url = f"http://127.0.0.1:{os.getenv('MCP_PORT', '8765')}/mcp"
    headers = {"Authorization": "Bearer " + os.environ["MCP_LOCAL_TOKEN"]}
    async with httpx.AsyncClient(headers=headers, trust_env=False) as http:
        async with streamable_http_client(url, http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = [tool.name for tool in (await session.list_tools()).tools]
                print(names)
                result = await session.call_tool("get_integration_context", {"integration_ref": "lab-demo"})
                print(result.structuredContent)
                steps = [
                    ("probe_api", {"operation": "list_customers"}),
                    ("run_client_trial", {"mode": "baseline"}),
                ]
                if "search_docs" in names:
                    steps.append(("search_docs", {
                        "query": "Where are the customer records in the response?", "api_version": "v2",
                    }))
                for tool, arguments in steps:
                    result = await session.call_tool(tool, arguments)
                    if result.isError:
                        raise RuntimeError(result.structuredContent["data"]["code"])
                    evidence = await session.call_tool(
                        "read_evidence", {"evidence_ref": result.structuredContent["evidence_refs"][0]},
                    )
                    print(evidence.structuredContent["data"]["excerpt"])

asyncio.run(diagnose())
PY
kill "$mcp_pid"
```

`MCP_PORT` defaults to 8765 on IPv4 loopback. The required
`MCP_LOCAL_TOKEN` grants access to `lab-demo` (seed 42). A distinct optional
`MCP_SECONDARY_TOKEN` starts a second run and grants access to `lab-secondary`
(seed 43). Tokens use 24 to 256 letters, digits, underscores or hyphens.
Each restart captures fresh observations from real lab HTTP and client event
consumption. Integration context lists the available request and delivery
references.

`query_requests` accepts an inclusive `start` and exclusive `end` as
timezone-aware ISO 8601 timestamps, with a maximum range of 31 days. Optional
filters select a route category and an HTTP status family (`2xx`–`5xx`).
The default page size is 20 and the maximum is 50. Pass `next_cursor` back
with the same filters, range and limit to continue within that scope and
server process. An empty page returns `status: ok` with an empty
`data.requests` array. Unknown and out-of-scope evidence references both
return the tool error `NOT_FOUND`.

`probe_api` sends one customer-list GET to the saved API version. An optional
`cursor` selects a page and is limited to 128 characters. The response contains
HTTP status and page metadata. The tool records a returned HTTP 4xx as evidence
and uses the saved request timeout.

`run_client_trial` accepts `{"mode": "baseline"}`. Each call runs the saved
configuration in a fresh fixture with the existing pagination cap and request
timeout. The result reports observed request and customer counts, delivery,
and consumption. The seeded event run completes and consumes the creation
event, reproducing the subscription behavior described above.

`read_evidence` accepts references from the startup observations, probes,
and trials. It returns a sanitized JSON text excerpt with an `offset` and
`total_bytes`. Set `max_bytes` to 1–8192 and pass back `next_offset` as
`offset` when `truncated` is true. Evidence is held in memory for the life
of the server. Each scope can hold 256 evidence records. At that limit, new
diagnostics return `RATE_LIMITED` and existing evidence remains readable.

The Gemini bridge in `api_debugger.schema_bridge` uses an authenticated
`open_mcp_session`. Call `discover_tools` once with `LAB_TOOLS` and
`optional=OPTIONAL_LAB_TOOLS`, then reuse
the catalog's declarations and record its `schema_fingerprint`. For a model
turn with tool calls, `dispatch_turn` returns the original provider content
followed by a single content item containing the ordered function responses.

### Search the corpus

Export `CORPUS_READ_DATABASE_URL` from the
[local corpus setup](local-development.md#search-and-evaluate-the-corpus) before running
the MCP example above. This enables `search_docs`. Without the reader setting,
the server exposes the seven lab tools. The process pins the active snapshot at
startup, or uses the snapshot selected by `CORPUS_SNAPSHOT_ID`.

The tool accepts a query of at most 512 characters and an optional
`api_version` of `v1` or `v2`. With no version hint, each returned excerpt
identifies its own API version. Each credential has a trusted scope list
configured through `MCP_PRIMARY_CORPUS_SCOPES` or `MCP_SECONDARY_CORPUS_SCOPES`
as a JSON array. Both default to `["public"]`. The tool returns up to five
excerpts, each at most 1,536 UTF-8 bytes. Their stored chunk IDs can be passed to
`read_evidence` with the same credential.

### MCP Inspector

With `serve-mcp` running, use the Inspector CLI to discover the catalog and call
`get_integration_context`. Set the placeholder to the same local credential
the server uses.

```bash
export MCP_LOCAL_TOKEN='<same-local-credential>'
mcp_url="http://127.0.0.1:${MCP_PORT:-8765}/mcp"
npm exec --yes --package=@modelcontextprotocol/inspector@2.16.0 -- \
    mcp-inspector --cli "$mcp_url" --transport http --header "Authorization: Bearer $MCP_LOCAL_TOKEN" \
    --quiet --format json --method tools/list
npm exec --yes --package=@modelcontextprotocol/inspector@2.16.0 -- \
    mcp-inspector --cli "$mcp_url" --transport http --header "Authorization: Bearer $MCP_LOCAL_TOKEN" \
    --quiet --format json --method tools/call --tool-name get_integration_context \
    --tool-arg integration_ref=lab-demo
```
