# Current local preflight

Use the pinned Python 3.13 environment, installed once with `uv sync --frozen`.
The CLI never automatically loads `.env` and never prints settings, paths, DSNs,
expected/actual role names, driver messages or validation inputs. Configuration
errors contain only field paths/error types; other failures use fixed codes.
Any `failed` check returns exit 1; `not_run` includes its prerequisite and is not
claimed as verified. Defaults need no credentials or network.

```bash
uv run --offline --frozen python -m api_debugger.cli preflight --component lab --mode deterministic
```

Current shared `BaseSettings` fields also support these optional environment
variables for both lab/deterministic and worker/live preflight:

| Setting | Default offline behavior |
| --- | --- |
| `ARTIFACT_DIRECTORY` | Check the configured local directory exists. No directory is created and no write is attempted. |
| `EMBEDDING_ARTIFACT_MANIFEST` | Parse the configured pinned JSON manifest. Require nonempty model/repository, a 40-character revision, and nonempty filename/SHA-256 mappings. Reject extra fields and path traversal. |
| `EMBEDDING_MODEL_PATH` | With a valid manifest, verify all listed local files and SHA-256 hashes without loading a model or importing FastEmbed. Reject files resolving outside that directory. |

Unset optional resources are `not_run`; configured missing/invalid resources are
`failed`. Manifest structure and artifact integrity have separate statuses:
valid JSON metadata never proves cached weights exist. The embedding manifest
is `knowledge/embedding-manifest.json`. Corpus indexing uses a separate typed
manifest and the same artifact integrity checks.

With `--check-dependencies`, preflight additionally checks local directory
read/write access using an automatically removed temporary file, and reads
`CHECKPOINT_DATABASE_URL`. The URL must explicitly select a loopback host and
user (or set `CHECKPOINT_DATABASE_ROLE` for the expected identity). Each connection
uses a three-second connect timeout; each SQL statement uses a three-second
statement timeout. There are no retries, DDL, schema creation, role changes or
grant changes in the checker.

The identity check requires both `current_user` and `session_user` to match the
configured expected role, defaulting to the URL's explicit user. The grant check
requires database `CONNECT`, database `CREATE` (for schema setup), and `CREATEDB`
or superuser status, matching the existing checkpoint test fixture's requirements.
These are **local probe setup grants**, not the future restricted runtime role
policy. The current in-memory lab does not consume a database credential.

For the existing Compose profile (the credentials below are repository examples):

```bash
docker compose up -d --wait postgres
mkdir -p .cache/preflight-artifacts
export ARTIFACT_DIRECTORY=.cache/preflight-artifacts
export EMBEDDING_ARTIFACT_MANIFEST=knowledge/embedding-manifest.json
export CHECKPOINT_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe
uv run --offline --frozen python -m api_debugger.cli preflight --component lab --mode deterministic --check-dependencies
```

No inference runs under that flag, including in worker/live mode. It neither
loads owner/operator settings nor consumes future `DATABASE_URL` or
`LAB_DATABASE_URL` contracts. Missing checkpoint configuration is `not_run`;
a supplied URL that cannot connect/query, an identity mismatch or insufficient
grants is `failed` and exits nonzero.

The same flag can discover the seven local lab tools and the optional
`search_docs` tool with the official MCP client. With `serve-mcp` running and
`MCP_LOCAL_TOKEN` set to the server's
credential, run:

```bash
export MCP_SERVER_URL="http://127.0.0.1:${MCP_PORT:-8765}/mcp"
export MCP_SERVICE_CREDENTIAL="$MCP_LOCAL_TOKEN"
uv run --offline --frozen python -m api_debugger.cli preflight --component lab --mode deterministic --check-dependencies
```

The check allows three seconds for authenticated discovery over loopback
Streamable HTTP. It validates the allowlisted schemas and reports the tool count
and a SHA-256 fingerprint of the original input schemas keyed by tool name.
Missing both settings yields `not_run`. Incomplete configuration, authorization
failure, or an unreachable endpoint yields `failed` with sanitized diagnostics.
Default preflight ignores the MCP settings.

To check cached weights, explicitly provision them using the README's cache
command and set
`EMBEDDING_MODEL_PATH` before preflight; preflight never downloads files. The
automated CLI tests cover matching, missing and corrupted fixture files plus
malformed/unsafe manifests with networking forbidden.

Later checks remain `not_run` with precise prerequisites in the CLI:

- Corpus validation and publication run through the separate
  [local indexing command](local-development.md#index-the-local-documentation-corpus).
- Phase 5 runtime identity/grants: migrations, restricted app/lab roles, and
  the required object grant contract. SQLAlchemy persistence types also need the
  persistence implementation before their type check applies.
- Phase 8 GCS/workload identity: implemented cloud artifact backend and explicit
  identity/connectivity settings.
- Provider/serializer behavior: explicitly authorized bounded live or checkpoint
  probes; offline/dependency success does not establish these capabilities.

The pinned dev tooling includes Pyright. The representative scope covers settings,
lab, local checks, CLI/preflight and the typed MCP/Google SDK bridge:

```bash
uv run --offline --frozen pyright --project pyrightconfig.json
```
