# Seven-minute webhook demo

Open the [sanitized report](examples/webhook-report.md), the
[event contract](../knowledge/corpus/customer-events.openapi.yaml), and the
[evaluation summary](evaluation.md) before presenting. For a hands-on demo, run `./scripts/demo.sh up` (see the
[local quickstart](../README.md#local-quickstart)) and retrieve the disposable
operator token from `.cache/managed-demo/state.json`. For a fully offline
replay, follow the **Recorded** column using the linked files. The console
steps use the **Stub** (`AGENT_MODE=stub`, scripted transport). The **Live**
entries describe the previously verified Vertex AI run.

| Time | Show in the local console (stub) | Show from the repository (recorded) |
| --- | --- | --- |
| 0:00–0:55 | Open the console, enter the demo credential, and select **Fill webhook demo**. The symptom is “A customer event is missing from the sync.” | Use the [case and symptom](examples/webhook-report.md#case-and-symptom). The saved client ran to completion but consumed a create event while an update was expected. |
| 0:55–1:45 | Leave the event **Unspecified** and select **Start Investigation**. When **Clarification Required** appears, select `customer.updated` and click **Submit Clarification**. | Read the [stub clarification](examples/webhook-report.md#stub-clarification). The event catalog has two valid topics, so the intended behavior must come from the operator. |
| 1:45–3:00 | In the timeline, open **Evidence & Artifacts** and inspect a delivery observation and a document citation. | Show the [observed delivery and v1 citation](examples/webhook-report.md#retrieved-evidence). The delivery read succeeded and returned the configured create topic. That observation points to a subscription mismatch and makes a delivery outage less likely for this run. |
| 3:00–4:25 | Open the review view. Compare the exact `/event_type` diff and the baseline, candidate, healthy regression, and repeat-baseline evidence. | Read the [diff and isolated trial](examples/webhook-report.md#proposed-diff-and-isolated-trial). Point out that only the candidate consumed the intended update on the failing fixture. |
| 4:25–5:35 | Select **Approve & Apply**, then open **Report & Export** once verification finishes. Show the saved revision and post-apply checks. | Show the [recorded approval and verification](examples/webhook-report.md#approval-and-verified-application). The independently executed checks passed on the saved config and the healthy fixture. |
| 5:35–6:25 | Keep the resolved report on screen. | Read the [recorded recovery](#recorded-recovery) below. Distinguish the injected worker stop from the live webhook run. |
| 6:25–7:15 | Close on the report status. | Show the [held-out comparison](evaluation.md#held-out-comparison) and the [later scenario checks](evaluation.md#later-scenario-checks). The two live workflows each missed the held-out target. The successful webhook and restore checks cover individual scenarios. |

## Recorded recovery

In a separate GKE test, the **stub** worker applied the webhook diff and stopped
after the database commit but before its first verification request. The saved
operation showed `applied_pending_verification` with config sequence 2 and
zero verification requests or results. [Termination evidence and outcome](compatibility.md#phase-8-gke-recovery-and-database-restore-2026-12-03)

1. Kubernetes recorded exit code 137 for the exact container that held the
   claim. The operator matched the Pod UID, container ID, and claim time before
   confirming the stop.
2. The replacement worker resumed the same run, thread, job, and operation
   under a new claim. The revision history stayed at sequences 1 and 2, and
   exactly one passing verification was recorded.

The recorded recovery run was `run-79d417c8f90a4d4082f16e60a15bacbd`.
The [runbook](gcp-deployment.md#confirmed-stop-recovery-in-gke) describes the
operator confirmation.

## Managed demo lifecycle and troubleshooting

The managed demo runs in isolated Compose project `api-debugger-managed-demo`
(image `api-debugger:managed-demo`, volume
`api-debugger-managed-demo_checkpoint-postgres`, override `compose.demo.yaml`).
PostgreSQL and MCP stay private on the Compose network; only
`http://127.0.0.1:8000/` is published. It requires Docker Compose v2.24.4+,
Bash, `uv`, `jq`, `curl`, and `flock`. First-run setup downloads Python
dependencies, checksummed embedding files, and Docker base layers; warm runs
verify and reuse local caches and existing database state.

| Command | Behavior |
| --- | --- |
| `./scripts/demo.sh --help` | Print lifecycle usage, prerequisites, and reset scope. |
| `./scripts/demo.sh up` | Validate prerequisites, ownership, and port `8000`; initialize missing DB/role/corpus/seed (`lab-demo`, sequence `1`, `customer.created`); preserve existing compatible state (including repaired sequence `2+`); start MCP, API, and stub worker; verify readiness with bounded deadlines. |
| `./scripts/demo.sh status` | Read-only check usable with no running stack. Never installs packages, builds images, writes files, or starts/stops services. Exit codes: `0` ready, `3` absent, `1` unhealthy/stopped/conflict. |
| `./scripts/demo.sh down` | Stop API then send `SIGTERM` to the worker and wait up to 30s without escalating to `SIGKILL`; warn if queued/claimed jobs remain; remove only owned demo containers and network. Preserves the database volume, `.cache/managed-demo/state.json`, image tag, and embedding cache. |
| `./scripts/demo.sh reset` | **Destructive (demo database only):** verify exclusive ownership, stop API and worker before inspecting `app.jobs` and `app.operations`, refuse active/queued/claimed/recovery/unfinished work, discard idle runs waiting for clarification or review plus completed history, remove only the verified demo volume, and restart from a fresh sequence-1 `customer.created` seed. |

Retrieve the local operator credential safely (never printed automatically by
`up`, `status`, or error messages):

```bash
jq -er '.app_operator_credential' .cache/managed-demo/state.json
```

### What startup checks establish vs. the walkthrough

Startup and `status` checks prove: exclusive demo ownership labels and port
isolation (no published PostgreSQL or MCP host ports), PostgreSQL health and
complete schema, least-privilege `app_runtime` role, active corpus snapshot
matching local state, compatible `lab-demo` seed, authenticated MCP catalog and
pinned snapshot, `GET /health/ready` (`database=passed`, `mcp=passed`),
production HTML referencing a nonempty JavaScript asset under `/assets/`, and a
post-start worker `{"status":"ready","poll_interval":0.2}` event with no
subsequent failure or stop on the current container PID/start time. Startup
checks do **not** create a fake investigation or prove the full clarification,
candidate trial, approval, post-apply verification, or crash-recovery path;
run the console walkthrough above to verify those end to end.

### Common failures and recovery

| Symptom | Cause and recovery |
| --- | --- |
| `Docker daemon is unavailable` / Compose version error | Start Docker (or Docker Desktop with WSL integration) and ensure Compose is v2.24.4+. |
| `Host port 8000 is already in use` | Another process or container owns port `8000`. Identify and stop that unrelated process/container manually; `demo.sh` never terminates unrelated workloads. |
| `Conflicting, foreign, or unlabeled container/volume/network` | A resource using the `api-debugger-managed-demo` name lacks verified ownership labels or mounts the demo volume unexpectedly. Inspect with `docker ps -a`, `docker volume inspect`, and `docker network inspect` before taking manual action. |
| `Existing demo resources were found without ... state.json` | The demo volume or containers exist without matching credentials in `.cache/managed-demo/state.json`. Restore the file or inspect manually; `demo.sh` fails closed rather than rotating credentials over existing data. |
| `Embedding cache integrity check failed` | Files in `.cache/embedding-model` failed SHA-256 verification against `knowledge/embedding-manifest.json`. Do not bypass checks; remove `.cache/embedding-model` manually and rerun `./scripts/demo.sh up` when network access is available. |
| `Reset refused: active or unresolved work remains` | Queued/claimed jobs, recovery errors, applying runs, or unfinished operations exist. Let active runs finish, or for a stopped worker claim follow the [confirmed-stop recovery procedure](local-development.md#recover-a-stopped-local-worker). Interrupted or refused resets leave the database untouched and restore previously running services when safe. |
| `Demo worker did not exit gracefully` | The worker is still finishing an active job during `down`/`reset`. Wait for completion and retry rather than force-killing. |
| Another managed demo lifecycle command is running | A concurrent `up`/`down`/`reset` holds `.cache/managed-demo/lifecycle.lock`. Wait for it to finish and retry. |

To repeat the interactive webhook walkthrough from a fresh broken seed, run
`./scripts/demo.sh reset`. To remove the disposable manual quickstart stack
(`api-debugger-demo`) instead, use `demo down --volumes` only inside that
manual shell session; never run `down --volumes` against
`api-debugger-managed-demo` or any QA Compose project.
