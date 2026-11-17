# Local synthetic pagination scenario

This is the first reusable slice of Phase 1, following sections 6 and 19 of the
implementation plan. Other fault families, persistence, and trial orchestration
remain future work. It reuses `CustomerAPI` and `CustomerClient`; no model,
database, cloud credentials, or downloaded embedding model is needed.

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
