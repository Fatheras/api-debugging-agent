# Private GKE demo deployment and lifecycle

This document covers the reviewable Terraform stacks (`infra/bootstrap/` and
`infra/lab/`) and Helm chart (`deploy/chart/`) prepared after the verified
Compose smoke slice (`build(deploy): package the investigation console and
worker`).

This slice prepares and validates configuration and rendered manifests **before**
cloud provisioning. The default Helm demo renders with the nonbillable Gemini
stub (`values-demo.yaml`, `agent.mode=stub` / `DemoTransport`) and the local
artifact backend (`ARTIFACT_BACKEND=local`), with optional overlays for live
Vertex AI worker mode (`values-live.yaml`, `agent.mode=live`) and persistent GCS
run exports (`values-gcs.yaml`, `ARTIFACT_BACKEND=gcs`).

## Stack separation and inputs

| Stack or chart | Path | Lifecycle | Owns |
| --- | --- | --- | --- |
| Bootstrap Terraform | [`infra/bootstrap/`](../infra/bootstrap/main.tf) | Retained across sessions (`prevent_destroy = true`) | Protected Terraform state bucket, retained artifact/export bucket, immutable Artifact Registry repo, deployer SA (and optional GitHub OIDC WIF) |
| Lab Terraform | [`infra/lab/`](../infra/lab/main.tf) | Ephemeral; destroy and recreate after export | VPC, GKE subnet, PSA peering, private GKE Autopilot cluster, private PostgreSQL 16 Cloud SQL instance and database, scoped Workload Identity SAs, empty Secret Manager containers |
| Helm chart | [`deploy/chart/`](../deploy/chart/Chart.yaml) | Deployed inside namespace (`api-debugger` by default) | Separate owner-credential bootstrap Jobs (`db-migrate`, `docs-index`, `seed-integration`) and private runtime workloads (`api`, `mcp`, single `worker`) |

`project_id` and `region` are required explicit inputs in both Terraform stacks
with no defaults. `infra/lab/` also requires explicit `vertex_location`,
`artifact_bucket_name`, and `control_plane_authorized_cidrs` (wildcard
`0.0.0.0/0` and `::/0` are rejected).

## CI and image release

The [deployment workflow](../.github/workflows/deployment.yml) runs deterministic
preflight, the focused offline tests, shell checks, Terraform validation
without initializing the remote backend, and Helm lint on pull requests and
pushes to `main`. To build a release image, manually dispatch the
workflow on the default branch. It fetches the pinned embedding files and
checks their hashes, builds the `linux/amd64` image, and runs its preflight
with networking disabled.

To publish from GitHub Actions, configure the optional bootstrap
`github_repository` Workload Identity provider for the intended repository and
set these Actions repository variables from the bootstrap outputs:

| Variable | Value |
| --- | --- |
| `GCP_AR_IMAGE` | `artifact_registry_url` followed by `/api-debugger` |
| `GCP_WIF_PROVIDER` | `workload_identity_provider` |
| `GCP_DEPLOYER_SERVICE_ACCOUNT` | `deployer_service_account_email` |

With all three unset, manual dispatch builds and checks the image locally on
the runner. With all three set, the release job obtains a short-lived Google
access token through GitHub OIDC, pushes an immutable tag containing the commit
and workflow run and attempt IDs, then records the registry's
`repository@sha256:...` reference in the job summary. Pull-request jobs run
with repository read access.

From the authorized operator network, pass the summary's repository and
digest as Helm's `image.repository` and `image.digest`. Use the controlled
database Jobs and private cluster rollout below.

## Provisioning sequence (for a later cloud apply)

1. **Apply `infra/bootstrap/`** with explicit `project_id` and `region` in an
   uncommitted `terraform.tfvars`:
   ```bash
   cd infra/bootstrap
   terraform init
   terraform apply
   ```
   Optionally migrate bootstrap state into the protected state bucket using
   `backend.tf.example` and `backend.hcl.example`:
   ```bash
   cp backend.tf.example backend.tf
   cp backend.hcl.example backend.hcl   # set bucket = <state_bucket_name>
   terraform init -migrate-state -backend-config=backend.hcl
   ```

2. **Apply `infra/lab/`** using the remote state bucket and `bootstrap`
   outputs (`artifact_bucket_name`, `artifact_registry_repository_id`), plus an
   explicit `vertex_location` and `control_plane_authorized_cidrs`:
   ```bash
   cd ../lab
   cp backend.hcl.example backend.hcl   # set bucket = <state_bucket_name>
   terraform init -backend-config=backend.hcl
   terraform apply
   ```

3. **Build and push the single application image by digest** to the retained
   Artifact Registry repository (`linux/amd64` matching standard GKE Autopilot):
   ```bash
   REPO_URL="$(terraform -chdir=infra/bootstrap output -raw artifact_registry_url)"
   gcloud auth configure-docker "${REGION}-docker.pkg.dev"
   docker buildx build --platform linux/amd64 \
     -t "${REPO_URL}/api-debugger:phase8" --push .
   IMAGE_DIGEST="$(gcloud artifacts docker images describe \
     "${REPO_URL}/api-debugger:phase8" \
     --format='value(image_summary.digest)')"
   ```
   Also resolve the pinned digest for `gcr.io/cloud-sql-connectors/cloud-sql-proxy:2.14.2`
   before applying in production/lab.

4. **Create PostgreSQL roles and populate Secret Manager out-of-band** (no
   credential values ever enter Terraform state or Helm values):
   - Because `infra/lab/` provisions Cloud SQL with `ipv4_enabled = false`,
     `db_owner_operator` can be created via Cloud SQL Admin API while
     `CREATE ROLE app_runtime` must connect inside the private VPC via Cloud SQL
     Auth Proxy `--private-ip` (for example, an ephemeral `api-debugger-db-operator`
     Job in GKE):
     ```bash
     gcloud sql users create db_owner_operator \
       --instance="$SQL_INSTANCE_NAME" \
       --password="$(read -rs -p 'Owner DB password: ' p && printf '%s' "$p")"
     ```
   - Create `app_runtime` directly in SQL so it is **not** a member of
     `cloudsqlsuperuser` and has zero DDL/superuser/createdb/createrole privileges:
     ```sql
     CREATE ROLE app_runtime WITH LOGIN PASSWORD '<runtime-password>'
       NOCREATEDB NOSUPERUSER NOCREATEROLE NOINHERIT;
     ```
   - Populate the Secret Manager containers created by `infra/lab/` with
     loopback TCP DSNs (`127.0.0.1:5432`, consumed via each pod's Cloud SQL
     Auth Proxy native sidecar) and distinct bearer tokens:
     - `api-debugger-operator-database-url`:
       `postgresql://db_owner_operator:<owner-pw>@127.0.0.1:5432/api_debugger`
     - `api-debugger-app-runtime-database-url`:
       `postgresql://app_runtime:<runtime-pw>@127.0.0.1:5432/api_debugger`
     - `api-debugger-mcp-service-credential`: random >= 24-char token
     - `api-debugger-app-operator-credential`: distinct random >= 24-char token
   - Materialize the four separated Kubernetes Secrets in namespace
     `api-debugger` from Secret Manager (owner credential isolated into
     `api-debugger-owner-db`):
     - `api-debugger-owner-db` (`OPERATOR_DATABASE_URL`, `CORPUS_DATABASE_URL`)
     - `api-debugger-runtime-db` (`DATABASE_URL`)
     - `api-debugger-mcp-auth` (`MCP_SERVICE_CREDENTIAL`)
     - `api-debugger-operator-auth` (`APP_OPERATOR_CREDENTIAL`)

5. **Run the separate controlled bootstrap Jobs** (`values-bootstrap.yaml`) one
   step at a time (`db-migrate` → `docs-index` → `seed-integration`), passing
   `--set "networkPolicy.cloudSqlCidr=${SQL_PRIVATE_IP}/32"` because PSA peering
   may allocate an IP outside `10.0.0.0/8` (for example in `172.16.0.0/12`):
   ```bash
   gcloud container clusters get-credentials "$CLUSTER_NAME" --region "$REGION" --project "$PROJECT_ID"
   kubectl create namespace api-debugger --dry-run=client -o yaml | kubectl apply -f -

   helm template api-debugger-bootstrap deploy/chart \
     -n api-debugger \
     -f deploy/chart/values-bootstrap.yaml \
     --set "cloud.projectId=$PROJECT_ID" \
     --set "cloud.region=$REGION" \
     --set "cloud.vertexLocation=$VERTEX_LOCATION" \
     --set "image.repository=${REPO_URL}/api-debugger" \
     --set "image.digest=$IMAGE_DIGEST" \
     --set "cloudSql.image.digest=$PROXY_DIGEST" \
     --set "cloudSql.instanceConnectionName=$SQL_CONNECTION_NAME" \
     --set "serviceAccounts.dbOperator.gcpServiceAccount=$DB_OP_GSA" \
     --set "networkPolicy.cloudSqlCidr=${SQL_PRIVATE_IP}/32" \
     > /tmp/bootstrap-jobs.yaml
   ```
   Render and run `db-migrate` first (installs `vector` via `001-vector.sql`,
   runs `db-migrate --include-corpus`, grants DML-only access on schema `app` to
   `app_runtime`, and asserts `app_runtime` cannot execute DDL), wait for
   `Complete`, then render/run `docs-index` and `seed-integration`, and pass
   the printed `snapshot_id` as `app.corpusSnapshotId`.

6. **Deploy runtime workloads** (`values-demo.yaml` for `stub`, or `values-live.yaml` for live Vertex AI):
   ```bash
   helm upgrade --install api-debugger deploy/chart \
     -n api-debugger \
     -f deploy/chart/values-demo.yaml \
     --set "cloud.projectId=$PROJECT_ID" \
     --set "cloud.region=$REGION" \
     --set "cloud.vertexLocation=$VERTEX_LOCATION" \
     --set "image.repository=${REPO_URL}/api-debugger" \
     --set "image.digest=$IMAGE_DIGEST" \
     --set "cloudSql.instanceConnectionName=$SQL_CONNECTION_NAME" \
     --set "serviceAccounts.api.gcpServiceAccount=$API_GSA" \
     --set "serviceAccounts.mcp.gcpServiceAccount=$MCP_GSA" \
     --set "serviceAccounts.worker.gcpServiceAccount=$WORKER_GSA" \
     --set "networkPolicy.cloudSqlCidr=${SQL_PRIVATE_IP}/32"
   ```
   To run the live Vertex AI worker using the verified Phase 6 `profile-45000`
   ceilings, replace `-f deploy/chart/values-demo.yaml` with
   `-f deploy/chart/values-live.yaml` (making sure `cloud.vertexLocation` and
   `agent.live.*` match your target Vertex AI region and pricing revision).
   Keep `api-debugger-owner-db` unused by runtime deployments; delete the
   completed bootstrap Jobs and remove `api-debugger-owner-db` from the runtime
   namespace once bootstrap finishes if desired.

7. **Access the private UI/API via port forwarding**:
   ```bash
   kubectl port-forward -n api-debugger svc/api-debugger-api 8000:8000
   ```
   Open `http://127.0.0.1:8000/` and enter `APP_OPERATOR_CREDENTIAL` (stored in
   React memory only). `api-debugger-mcp` remains strictly internal (`ClusterIP`
   and `NetworkPolicy` allowing only `api` and `worker` pods).

## Worker agent modes (stub vs live Vertex AI)

Backend selection lives strictly in worker deployment configuration (`AGENT_MODE`
in the worker process environment, wired from Helm `agent.mode`):

- `AGENT_MODE=stub` (default in `WorkerEnvironmentSettings` and `values-demo.yaml`):
  runs `DemoTransport` (`model_id=scripted-gemini`) without cloud credentials or
  Vertex AI settings.
- `AGENT_MODE=live` (`values-live.yaml`): runs the live Vertex AI adapter
  (`model_client` with `google-genai`, `pack_content`/`unpack_content` provider
  history serialization, `LocalAttemptLimits` budget admission, and `settle_model`
  usage accounting).

`api` (`serve-api`) and `mcp` (`serve-mcp`) keep their existing startup
requirements and do not receive `AGENT_MODE` or Vertex AI variables. Both
`worker` and `runs work-once` validate `WorkerRuntimeSettings` (including
`LiveProbeSettings` and per-request budget admission ceilings) before calling
`claim_job`, leaving queued jobs `queued` if live configuration is incomplete.

When `agent.mode=live`, `deploy/chart/templates/deployment-worker.yaml` injects
these worker-only variables alongside `LANGGRAPH_STRICT_MSGPACK=true`:

- Model target (via Vertex AI ADC / GKE Workload Identity `roles/aiplatform.user`):
  `AGENT_MODEL_ID`, `AGENT_MODEL_API_VERSION`, `GOOGLE_CLOUD_PROJECT`,
  `GOOGLE_CLOUD_LOCATION`.
- Execution & token/cost budgets: `MAX_MODEL_TURNS`, `MAX_TOOL_CALLS`,
  `MAX_TRIALS`, `MAX_LAB_HTTP_REQUESTS`, `MAX_RUN_TOKENS`,
  `MAX_MODEL_OUTPUT_TOKENS`, `MAX_ATTEMPTS_PER_REQUEST`, `MAX_ACTIVE_SECONDS`,
  `MAX_ESTIMATED_RUN_COST`.
- Per-request probe timeout and pricing estimate:
  `PROBE_REQUEST_TIMEOUT_SECONDS`, `PROBE_INPUT_TOKEN_ALLOWANCE`,
  `PROBE_INPUT_USD_PER_MILLION`, `PROBE_OUTPUT_USD_PER_MILLION`,
  `PROBE_PRICING_REVISION`.

Runs submitted through `POST /api/runs` start with `app.runs.agent_backend = NULL`
and bind atomically when claimed by a `stub` or `live` worker. Once bound, a
paused or recovered run (`clarification_required`, `candidate_ready_for_review`,
`runs recover`) persists `app.runs.agent_backend`, `app.runs.model_id`,
`app.investigation_threads.budget`, and `RunContext.agent_backend`, so only a
worker matching the same backend, model ID, and Vertex target (`api_version`,
`project`, `location`) can claim and resume it. Legacy demo runs default to
`stub` (`runs enqueue --demo` pins `agent_backend="stub"`).

## Sanitized GCS exports (`ARTIFACT_BACKEND=gcs`)

`ARTIFACT_BACKEND=local` remains the default in `values.yaml`, `values-demo.yaml`,
and `values-live.yaml`. To enable persistent GCS exports of completed runs,
compose `-f deploy/chart/values-gcs.yaml` (or set `artifacts.backend=gcs` and
explicit `artifacts.bucket` from `infra/bootstrap`'s `artifact_bucket_name`
output). The chart injects `ARTIFACT_BACKEND` and `ARTIFACT_BUCKET` into the
shared runtime ConfigMap consumed by `worker` and `api` via ADC (using
`infra/lab/`'s `roles/storage.objectUser` on `worker` and
`roles/storage.objectViewer` on `api`).

PostgreSQL remains the source of truth for run status, approval, and
verification:

1. **Worker publish & retry:** After a terminal run commits (`diagnosed`,
   `partial`, `resolved_verified`, or `unresolved`), the worker scrubs configured
   credentials/DSNs from the JSON report and every saved evidence item it
   references, then uploads them via create-only (`ifGenerationMatch=0`) GCS
   requests to `runs/<run_ref>/v<report_version>/evidence/<ref>.json` and
   `runs/<run_ref>/v<report_version>/report.json`. On `412` / retry, the worker
   downloads the existing object and verifies exact content match before marking
   `app.run_exports` `completed`. Any upload failure leaves PostgreSQL's
   committed run state untouched and is retryable from saved PostgreSQL state
   via `runs export --run-ref <run_ref>` / `runs export --pending` or worker idle
   polling without re-running apply or verification.
2. **Authorized API readback:** `GET /api/runs/<run_ref>/export` and
   `GET /api/runs/<run_ref>/export/evidence/<reference>` check the operator's
   scope in PostgreSQL first (`NOT_AUTHORIZED` before any GCS access), resolve
   the bucket and object key from server-side `app.runs`/`app.run_exports`
   metadata, verify SHA-256 integrity, and return the sanitized JSON objects.

## Confirmed-stop recovery in GKE

The worker deployment enforces `replicas: 1`, `strategy.type: Recreate`, and
`terminationGracePeriodSeconds: 360`. On normal `SIGTERM`, the worker stops
between jobs cleanly and releases its PostgreSQL session advisory lock.

If a worker container exits abruptly while a job is `claimed`, the replacement
worker leaves the claim parked:

1. Inspect the parked run and claim ID:
   ```bash
   kubectl exec -n api-debugger deploy/api-debugger-api -c api -- \
     /app/.venv/bin/python -m api_debugger.cli runs status --run-ref "$RUN_REF"
   ```
2. Match the claim to the old worker using the Pod UID, worker container ID,
   and claim timestamp. Record the matching container's `state.terminated`
   or `lastState.terminated`, including its finished time and exit code.
   ```bash
   kubectl -n api-debugger get pod "$OLD_WORKER_POD" -o json |
     jq '{pod: .metadata.name, uid: .metadata.uid, node: .spec.nodeName,
          worker: (.status.containerStatuses[] | select(.name == "worker") |
            {containerID, state, lastState})}'
   ```
3. After recording termination for the container that held the claim, run
   confirmed-stop recovery:
   ```bash
   kubectl exec -n api-debugger deploy/api-debugger-api -c api -- \
     /app/.venv/bin/python -m api_debugger.cli runs recover \
     --run-ref "$RUN_REF" --claim-id "$CLAIM_ID" --confirm-stopped
   ```

The command records the operator's `--confirm-stopped` attestation and checks
the claim ID and PostgreSQL advisory lock. Claims hold a worker UUID, PID, and
timestamp. Kubernetes PIDs can repeat, and the CLI has no Kubernetes lookup.
Leave the claim parked if you cannot tie it to an exact container with recorded
termination, including when the node is unreachable or the Pod is `Unknown`.

## Back up and verify the lab database

Use the owner credential from Secret Manager with a loopback Cloud SQL Auth
Proxy tunnel and PostgreSQL 16 client tools. Use a restricted backup directory
outside the checkout and lab. This archive contains the database's app data,
including checkpoints and export metadata. The report and evidence objects
live in the retained GCS bucket. The restore commands below omit source
ownership and ACLs so the new owner and runtime role can be set explicitly.

In one terminal, expose the existing API Pod's Cloud SQL proxy on loopback:

```bash
kubectl -n api-debugger port-forward --address 127.0.0.1 deploy/api-debugger-api 15432:5432
```

In another terminal, create a mode-0600 password file for the tunnel. The
following uses the repository's Python environment and keeps the owner DSN
out of the command arguments and terminal output:

```bash
umask 077
BACKUP_DIR="$HOME/.local/state/api-debugger/backups"
mkdir -p "$BACKUP_DIR"
DUMP="$BACKUP_DIR/api-debugger-pg16-$(date +%F).dump"
PGPASSFILE="$(mktemp)"
export PGPASSFILE
trap 'rm -f -- "$PGPASSFILE"' EXIT
gcloud secrets versions access latest --project "$PROJECT_ID" \
  --secret api-debugger-operator-database-url |
  uv run --offline --frozen python -c '
import sys
from psycopg.conninfo import conninfo_to_dict

dsn = conninfo_to_dict(sys.stdin.read().strip())
assert dsn["host"] == "127.0.0.1"
fields = (dsn["host"], "15432", dsn["dbname"], dsn["user"], dsn["password"])
print(":".join(field.replace("\\", "\\\\").replace(":", "\\:") for field in fields))
' > "$PGPASSFILE"

pg_dump --host 127.0.0.1 --port 15432 --username db_owner_operator \
  --dbname api_debugger --format=custom --no-owner --no-privileges --file "$DUMP"
sha256sum "$DUMP"
```

Restore the exact file into a separate disposable PostgreSQL 16 server with
pgvector. This example uses a container with no network or published ports:

```bash
PG16_IMAGE='pgvector/pgvector@sha256:484e838076e04939d27d3e176e91c86eea96236126023be8d3059761122e579f'
RESTORE_CONTAINER=api-debugger-phase8-restore
RESTORE_DB=api_debugger_phase8_restore
docker run --rm -d --network=none --name "$RESTORE_CONTAINER" \
  -e POSTGRES_HOST_AUTH_METHOD=trust "$PG16_IMAGE"
# Wait for final server startup. The initialization server only accepts a Unix socket.
until docker exec "$RESTORE_CONTAINER" pg_isready -U postgres -h 127.0.0.1; do sleep 1; done
docker exec "$RESTORE_CONTAINER" createdb -U postgres "$RESTORE_DB"
docker exec -i "$RESTORE_CONTAINER" pg_restore -U postgres -d "$RESTORE_DB" \
  --exit-on-error --single-transaction --no-owner --no-privileges < "$DUMP"
docker exec -i "$RESTORE_CONTAINER" psql -X -v ON_ERROR_STOP=1 \
  -U postgres -d "$RESTORE_DB" <<'SQL'
SELECT r.run_ref, r.status, r.resolved_revision, i.config_seq, i.config_revision,
       i.config->>'event_type' AS event_type, t.run_ref AS thread_id,
       (SELECT count(*) FROM app.checkpoints WHERE thread_id=t.run_ref) AS checkpoints,
       (SELECT count(*) FROM app.checkpoint_blobs WHERE thread_id=t.run_ref) AS checkpoint_blobs,
       (SELECT count(*) FROM app.checkpoint_writes WHERE thread_id=t.run_ref) AS checkpoint_writes,
       (SELECT count(*) FROM app.verification_results WHERE run_ref=r.run_ref AND passed) AS verifications
FROM app.runs r JOIN app.integrations i USING (integration_ref)
JOIN app.investigation_threads t USING (run_ref)
WHERE r.run_ref='run-7a182cbe105242a6bc26b2a9078fa52e';
SQL
docker stop "$RESTORE_CONTAINER"
```

Compare the restored rows with the source and retain the dump and its checksum
before tearing down the lab.

## Bootstrap and lab teardown order

**Never run `terraform destroy` on `infra/bootstrap/` during routine teardown.**
Both retained buckets and the Artifact Registry repository have
`prevent_destroy = true`.

To tear down the temporary lab (`infra/lab/`) safely:

1. **Drain runtime activity:** Stop submitting runs in the UI, wait for any
   `running` or `applying` job to finish (or confirm `worker` scaled to `0`
   after finishing its active job).
2. **Export and verify data:** Export required investigation reports/JSON and
   any PostgreSQL database dump (e.g., via Cloud SQL export to the retained
   `artifact_bucket_name` or `pg_dump` over Cloud SQL Auth Proxy) and verify the
   exported files are readable before deleting infrastructure.
3. **Remove Kubernetes workloads first** (so any Kubernetes-managed endpoints
   or resources clean up cleanly before destroying the cluster):
   ```bash
   helm uninstall api-debugger -n api-debugger
   helm uninstall api-debugger-bootstrap -n api-debugger || true
   kubectl delete secret -n api-debugger \
     api-debugger-runtime-db api-debugger-mcp-auth \
     api-debugger-operator-auth api-debugger-owner-db --ignore-not-found
   kubectl delete namespace api-debugger --ignore-not-found
   ```
4. **Review and apply the `infra/lab/` destroy plan** from the repository root.
   Use the project and the state bucket recorded during provisioning:
   ```bash
   scripts/lab-down.sh "$PROJECT_ID" "$STATE_BUCKET"
   scripts/lab-down.sh "$PROJECT_ID" "$STATE_BUCKET" --apply
   ```
   The first invocation previews the destroy plan. The second builds and
   displays a fresh saved plan. Type `destroy <project_id>` to apply that
   exact plan. The script checks the initialized GCS backend, default
   workspace, state project, and resources in the plan. Lab IAM grants on
   retained buckets and Artifact Registry are removed with the lab identities.

   *(If `google_service_networking_connection.private_vpc_connection` hits a
   GCP service-networking eventual-consistency delay immediately after Cloud SQL
   deletion, wait 1–2 minutes and review a fresh plan. A partial destroy can
   clear the project's Terraform output before network removal. If that
   happens, the helper stops at the project check. Inspect the remaining
   `infra/lab` state and the project IDs in a fresh destroy plan before
   proceeding manually.)*
5. **Verify the lab state and resources:** Check `terraform -chdir=infra/lab
   state list`, GKE and Cloud SQL, and any leftover VPC, peering, address, disk,
   forwarding rule, or snapshot. Cloud SQL permits reusing a deleted instance
   name. [Cloud SQL deletion behavior](https://docs.cloud.google.com/sql/docs/postgres/delete-instance)

Retained after lab teardown:
- Protected Terraform state bucket (`<project_id>-api-debugger-tfstate`)
- Retained artifacts/exports bucket (`<project_id>-api-debugger-artifacts`)
- Artifact Registry Docker repository (`api-debugger`)
- Deployment identity (`api-debugger-deployer`) and optional GitHub OIDC WIF

Only destroy `infra/bootstrap/` when permanently retiring the project, after
explicitly archiving/removing retained bucket contents and disabling
`prevent_destroy` intentionally.

## Recreate the lab and restore a verified dump

1. Reuse the retained bootstrap outputs and the existing `infra/lab/backend.hcl`
   and `terraform.tfvars`. Save and review a plan for the current remote
   state, then apply the reviewed plan. A partial teardown can leave the VPC,
   private service access peering, and API entries available for reuse.
   ```bash
   terraform -chdir=infra/lab init -backend-config=backend.hcl
   terraform -chdir=infra/lab plan -out="$RECREATE_PLAN"
   terraform -chdir=infra/lab show -no-color "$RECREATE_PLAN"
   # Apply after reviewing the saved plan.
   terraform -chdir=infra/lab apply "$RECREATE_PLAN"
   ```
2. Refresh kubeconfig from the new cluster, recreate the owner and runtime
   PostgreSQL users, and repopulate Secret Manager versions and Kubernetes
   Secrets as in the provisioning sequence. Use the in-VPC DB operator Pod
   from role setup with its Cloud SQL Auth Proxy listening on port 5432 and
   targeting the new instance with `--private-ip`. Forward the proxy with
   `kubectl -n api-debugger port-forward --address 127.0.0.1 pod/"$DB_OPERATOR_POD" 15432:5432`.
   Recreate `PGPASSFILE` from the new owner credential, verify the saved
   checksum, and restore into the empty target database as the owner:
   ```bash
   pg_restore --host 127.0.0.1 --port 15432 --username db_owner_operator \
     --dbname api_debugger --exit-on-error --single-transaction \
     --no-owner --no-privileges "$DUMP"
   ```
3. Run the `db-migrate` Job with `-f deploy/chart/values-restore.yaml` and the
   cloud, image, service account, and network settings from the bootstrap
   example. This profile reapplies migrations and the restricted
   `app_runtime` grants. Deploy with the restored corpus snapshot and
   integration rows. Use the original digest or a version verified compatible
   with the restored schema, set
   `app.corpusSnapshotId` to the restored snapshot ID, and point the GCS overlay
   at the retained artifact bucket.
4. Before submitting new jobs, compare the restored run, revision, and
   checkpoints with the verified restore, then confirm authorized report and
   evidence readback through the recreated API.

## Remaining cloud acceptance work (Phase 8 cloud gate)

The [compatibility log](compatibility.md#phase-8-private-gke-live-vertex-and-gcs-smoke-2026-12-02)
records the private live webhook smoke, GCS upload and authorized readback,
and the subsequent [restart, recovery, and backup checks](compatibility.md#phase-8-gke-recovery-and-database-restore-2026-12-03).
The [teardown and recreate record](compatibility.md#phase-8-teardown-verification-and-recreate-2026-12-03)
covers the manual teardown, retained resources, and recreated lab. In-cluster
GCS retry after an injected upload failure and seeded scenarios beyond the
webhook case were outside these live checks.
