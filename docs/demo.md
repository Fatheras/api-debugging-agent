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

## Visual evidence

Sanitized captures from the local **scripted stub** console (`AGENT_MODE=stub`,
`model_id=scripted-gemini`) are published under `docs/assets/demo/`. No
operator credentials, browser storage entries, or local filesystem paths appear
in the captures; the recording script starts capture only after authentication
completes and `#operator-token-input` detaches from the DOM.

| Asset | Dimensions / size | Source run and content |
| --- | --- | --- |
| [`webhook-demo-walkthrough.webm`](assets/demo/webhook-demo-walkthrough.webm) | `1440×900`, `70.8s`, `5 fps`, VP9 silent, `1.85 MB` | Continuous post-auth walkthrough (`run-6b86339c7e6848c1b015eb2de36fd813`, `resolved_verified`, `config_seq 1 → 2`). Click to download or play locally. |
| [`01-clarification.png`](assets/demo/01-clarification.png) | `1440×900`, `168 KB` | Same run paused at `clarification_required` (`customer.created` vs `customer.updated`). |
| [`02-review-proposal.png`](assets/demo/02-review-proposal.png) | `1440×1180`, `253 KB` | Same run at proposal review: diagnosis, exact `/event_type` diff, full receipt `evt-42-created`, and v1 contract excerpt. |
| [`03-trial-legs.png`](assets/demo/03-trial-legs.png) | `1440×900`, `147 KB` | Earlier identical stub walkthrough (`run-3e61c1985ff148deb9174c1b8abad774`), chosen to retain the `Four-Leg Isolated Trial` heading above the aligned four-leg cards and approval buttons. |
| [`04-verified-outcome.png`](assets/demo/04-verified-outcome.png) | `1440×1100`, `198 KB` | `run-6b86339c7e6848c1b015eb2de36fd813` report: `resolved_verified`, `config_seq 1 → 2`, `0.23s` apply + verify duration, and both passing checks. |
| [`05-rejection-outcome.png`](assets/demo/05-rejection-outcome.png) | `1440×900`, `173 KB` | Separate reset run (`run-3b0628416e1d44419e35ab96045a7a19`): `diagnosed` / `proposal_rejected`, `config_seq` unchanged at `1`. |

## Operational evidence

The table below compiles verifiable measurements from committed execution
records and published demo evidence without inventing missing values. Operator
waiting time (approval delay or stop-confirmation attestation) is separated
from agent/worker processing.

| Field | Live GKE webhook (`resolved_verified`, Dec 2, 2026) | GKE post-commit recovery (`resolved_verified`, Dec 3, 2026) | Published stub console walkthrough (`resolved_verified`, Dec 30, 2026) |
| --- | --- | --- | --- |
| Run ref | `run-7a182cbe105242a6bc26b2a9078fa52e` | `run-79d417c8f90a4d4082f16e60a15bacbd` | `run-6b86339c7e6848c1b015eb2de36fd813` |
| Backend / model | Live Vertex AI (`gemini-3.8-flash`) | Scripted stub (one-shot fault Job) | Scripted stub (`scripted-gemini`) |
| Queue wait | Unavailable | Unavailable | Unavailable |
| Investigation duration | Unavailable | Unavailable | Unavailable |
| Apply + verify duration | Unavailable | Unavailable | `0.23s` (recorded `applied_at → completed_at` interval) |
| Worker claims / attempts | Unavailable | 2 claims (initial `exit 137`, replacement completion) | Unavailable |
| Operator wait / recovery gap | Unavailable | `~3m15s` termination (`01:09:07Z`) to stop confirmation (`01:12:21.95Z`); replacement processing duration unavailable | Operator review wait excluded from `apply + verify` |
| Model / MCP usage | 6 Vertex turns (`27,186` tokens, `$0.02603850` charged), 11 MCP calls | Unavailable (stub fault test focused on post-apply recovery) | 4 model attempts, 3 MCP calls (`$0.2125` stub estimate) |
| HTTP request usage | 18 trial HTTP, 8 verification HTTP | 0 verification HTTP before stop; 8 verification HTTP on recovery | 18 trial HTTP, 8 verification HTTP |
| Config / outcome | `config_seq 1 → 2`, 1 operation, 1 verification, GCS `v3` export (`13` evidence objects) | `config_seq 1 → 2`, 1 operation, 1 verification, 1 recovery record | `config_seq 1 → 2`, 1 operation, 1 verification |
| Source record | [webhook-report.md](examples/webhook-report.md), [compatibility.md](compatibility.md#phase-8-private-gke-live-vertex-and-gcs-smoke-2026-12-02) | [compatibility.md](compatibility.md#phase-8-gke-recovery-and-database-restore-2026-12-03) | [`04-verified-outcome.png`](assets/demo/04-verified-outcome.png) |

**Measurement boundaries.** `applied_at → completed_at` is the recorded
operation timestamp interval rather than exact transaction commit timing. The
GKE recovery interval measures elapsed wall time between recorded container
termination (`exit 137`) and operator stop confirmation; it is human
attestation delay rather than worker recovery latency.

**Distinguishing worker states, verification failures, and recovery errors:**

- **Running or slow worker:** `app.jobs` shows `claimed` with an active worker
  process or container; leave it running rather than invoking recovery.
- **Confirmed stopped worker:** `app.jobs` remains `claimed` and external exit
  evidence matches the exact PID/container/UID and claim time; run
  `runs recover --confirm-stopped` to requeue the same job. A `claimed` row
  alone does not prove a stalled worker.
- **Failed verification:** the worker finished the job and persisted a failed
  verification outcome. If a compare-and-swap confirms the applied revision is
  still current, the prior configuration is restored as a new revision
  (`verification_failed_restored`); if another edit landed first (including
  when verification passed after a concurrent change), rollback is skipped and
  the operation ends as `verification_failed_needs_attention`.
- **Ambiguous mutation requiring recovery:** inconsistent or missing mutation
  records during recovery park the job with `recovery_required` and
  `recovery_error` for manual inspection instead of automatically re-applying
  or rolling back.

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

## Browser end-to-end verification and rehearsal

Automated browser checks exercise the **production-built React console** served
by the actual local FastAPI server, worker, MCP service, and PostgreSQL inside
`api-debugger-managed-demo` (`AGENT_MODE=stub`, `ARTIFACT_BACKEND=local`). They
remain separate from `./scripts/verify.sh offline`, which requires no browser,
Docker daemon, cloud credentials, or network access.

### Prerequisites (one-time setup)

- Node.js 24, `pnpm` 12.23.0, and a running managed demo (`./scripts/demo.sh up`)
- Build the frontend when checking source changes (`pnpm --dir web build`;
  `./scripts/demo.sh reset` rebuilds `api-debugger:managed-demo` from the
  current tree)
- Install frozen frontend dependencies and Chromium:

```bash
pnpm --dir web install --frozen-lockfile
pnpm --dir web exec playwright install chromium
```

On Ubuntu 24.04 / WSL hosts missing Chromium shared libraries (`libnspr4.so`,
`libnss3.so`, `libnssutil3.so`, `libsmime3.so`, or `libasound.so.2`), install
the narrow system packages explicitly once:

```bash
sudo apt-get update && sudo apt-get install -y libnspr4 libnss3 libasound2t64
```

Alternatively, install the full Playwright Chromium system dependency set
directly using the local Playwright binary (without running `pnpm` under
`sudo`):

```bash
sudo ./web/node_modules/.bin/playwright install-deps chromium
```

Do not modify Docker Desktop or WSL settings automatically when diagnosing a
missing library or stopped daemon.

### Test commands and reset safety

All Playwright projects run serialized (`workers: 1`, `retries: 0`) against
strict loopback `http://127.0.0.1:8000/` with `trace`, `screenshot`, and
`video` disabled by default. Every mutating test verifies managed-demo
ownership labels, port isolation, `AGENT_MODE=stub`, `ARTIFACT_BACKEND=local`,
worker readiness, and zero active/queued/claimed jobs before resetting or
creating investigations.

```bash
# Typecheck production frontend and browser tests separately (strict)
pnpm --dir web typecheck
pnpm --dir web typecheck:e2e

# Discover all browser tests without contacting Docker or the browser
pnpm --dir web test:e2e:list

# Safe default: non-destructive smoke check (does NOT reset or delete history)
pnpm --dir web test:e2e

# Full suite: explicitly enables isolated managed-demo reset (E2E_ALLOW_RESET=1)
pnpm --dir web test:e2e:reset

# Shared verification entry points (validates E2E_ALLOW_RESET=1 and Chromium first,
# runs typecheck:e2e and recorder regression tests, then runs test:e2e:reset)
E2E_ALLOW_RESET=1 ./scripts/verify.sh browser
E2E_ALLOW_RESET=1 CHECKPOINT_DATABASE_URL=postgresql://checkpoint:checkpoint-local@127.0.0.1:55432/checkpoint_probe ./scripts/verify.sh all

# Optional: capture private diagnostic screenshots under ignored .cache/browser-evidence/
E2E_CAPTURE_SCREENSHOTS=1 pnpm --dir web test:e2e:reset
```

The `acceptance` and `async-regressions` projects refuse to run without
`E2E_ALLOW_RESET=1`, so an ordinary Playwright invocation never destroys
existing investigation history, QA databases on port `55432`, or unrelated
Docker resources.

| Project | Coverage |
| --- | --- |
| `smoke` | Loopback target, ownership, scripted mode, worker readiness, auth shell, keyboard navigation, and responsive checks (`1366×768` and `1440×900`). |
| `acceptance` | Full approval flow (`config_seq 1 → 2`, 1 operation, 1 verification, canonical JSON and Markdown export, reload and fresh-context persistence), rejection flow (`diagnosed` / `proposal_rejected`, `config_seq 1`, 0 operations/verifications, deduplicated terminal Markdown export), and reset + repeat approval with fresh generated IDs. |
| `async-regressions` | Controlled Playwright route delays verifying stale start, clarification, and approval/rejection responses cannot corrupt a new session, clear a new credential, repopulate history, or leak stale conflicts after switching runs or returning to a prior run. |

Raw diagnostic screenshots, downloads, and test output stay under ignored
`.cache/browser-evidence/` (also excluded in `.dockerignore`). Playwright
`1.66` matcher failures attach ARIA snapshots containing password input values
inside `error-context.md`; `web/playwright.config.ts` sets
`PLAYWRIGHT_NO_COPY_PROMPT=1` to disable fallback page snapshots, and
`unlockConsole()` uses `waitFor()` instead of `expect()` matchers while the
credential input is mounted and scrubs the input on failure. Inspect generated
artifacts before sharing to confirm no operator credentials appear.

### Browser test troubleshooting

| Symptom | Cause and recovery |
| --- | --- |
| `libnspr4.so: cannot open shared object file` | Ubuntu/WSL Chromium shared libraries are missing. Install `libnspr4 libnss3 libasound2t64` or run `sudo ./web/node_modules/.bin/playwright install-deps chromium`. |
| `Refusing destructive managed-demo reset without E2E_ALLOW_RESET=1` | An `acceptance` or `async-regressions` test was invoked without opting into reset. Use `pnpm --dir web test:e2e` for non-destructive checks or `pnpm --dir web test:e2e:reset` to reset only `api-debugger-managed-demo`. |
| `Managed demo is not ready` / `worker_ready_event_missing` | Start or inspect the managed stack with `./scripts/demo.sh up` and `./scripts/demo.sh status`. |
| `Refusing reset: active work detected` | Let queued/claimed work finish before retrying, or follow the [confirmed-stop recovery procedure](local-development.md#recover-a-stopped-local-worker) for a stopped worker claim. |
| `Refusing non-managed-demo target URL` | `E2E_BASE_URL` must be `http://127.0.0.1:8000`. Do not point browser reset tests at remote hosts or QA stacks. |
