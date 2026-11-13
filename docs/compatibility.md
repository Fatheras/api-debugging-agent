# Phase 0 compatibility record

Observed 2026-11-13 on Linux x86_64. This delivery covers offline bootstrap and
configuration validation only. The complete Phase 0 acceptance gate remains open.
No billable probes, provider calls, or cloud authentication were performed.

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
with network access succeeded. No application probe needed network access.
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
flag is validated, but actual serializer behavior remains untested. Tests use
`offline`; `integration` and `live` markers are registered for future work.

## Remaining section 19 probes

| Probe | Status | Scope still outstanding |
| --- | --- | --- |
| 1. Environment/settings: remaining compatibility | not_run | Other target CPU wheels, container build, PostgreSQL/vector query, Pyright with SQLAlchemy/provider SDK types |
| 2. Google model access | not_run | Authentication, verified model/location/API version, usage availability |
| 3. Native tool loop | not_run | Real MCP/model round trip, provider history persistence and multiple calls |
| 4. Schema bridge | not_run | Installed provider/MCP SDK contracts and failure cases |
| 5. Structured output | not_run | Model report parsing and invalid-output path |
| 6. Checkpoint | not_run | PostgreSQL restart/resume, effective strict msgpack, unsupported type rejection |
| 7. Tiny diagnostic slice | not_run | Actual pagination defect and independent repair verification |
| 8. Embedding smoke | not_run | Pinned CPU artifacts, retrieval, container size, timing and memory |
| 9. Retry/accounting | not_run | Physical attempts, reservations, failure/restart/cancellation boundaries |
| 10. Redaction/context beyond config errors | not_run | Interleaved runs, headers/URLs/tool errors/artifacts/span sinks |
| Dependency probes and local artifact/manifest checks | not_run | Database/MCP/identity connectivity, artifact presence and embedding manifests |

No complete Phase 0 probe is claimed passed merely because modules import.
