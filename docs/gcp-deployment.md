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
   may allocate an IP outside `10.0.0.0/8` (for example `172.18.0.3`):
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

If a worker pod exits abruptly (`SIGKILL`, OOM, or node eviction) while a job is
`claimed`, the replacement pod leaves the claim parked:

1. Verify at the Kubernetes control-plane level that the old worker Pod is
   **completely deleted/terminated** (never `Terminating`, `Unknown`, or
   node-unreachable):
   ```bash
   kubectl get pods -n api-debugger -l app.kubernetes.io/component=worker -o wide
   ```
2. Inspect the parked run and claim ID:
   ```bash
   kubectl exec -n api-debugger deploy/api-debugger-api -c api -- \
     /app/.venv/bin/python -m api_debugger.cli runs status --run-ref "$RUN_REF"
   ```
3. Only after confirming the old Pod no longer exists, run confirmed-stop
   recovery:
   ```bash
   kubectl exec -n api-debugger deploy/api-debugger-api -c api -- \
     /app/.venv/bin/python -m api_debugger.cli runs recover \
     --run-ref "$RUN_REF" --claim-id "$CLAIM_ID" --confirm-stopped
   ```

**GKE manual recovery limitation:** Unlike local host execution where the parent
shell reaps the worker PID directly, container PIDs (`worker_pid`) inside
separate Kubernetes Pods are isolated per-Pod and commonly repeat (`PID 1`).
Matching `worker_pid` alone cannot prove the old Pod stopped; the operator must
confirm Pod removal/termination in Kubernetes before passing
`--confirm-stopped`. If a node is unreachable or a Pod is stuck `Unknown`, leave
the claim parked.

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
4. **Destroy `infra/lab/`** (Cloud SQL, GKE Autopilot, PSA peering, VPC, lab SAs,
   and Secret Manager containers):
   ```bash
   cd infra/lab
   terraform destroy
   ```
   *(If `google_service_networking_connection.private_vpc_connection` hits a
   GCP service-networking eventual-consistency delay immediately after Cloud SQL
   deletion, wait 1–2 minutes and re-run `terraform destroy`.)*
5. **Verify no stray billable lab resources remain:** Check for leftover disks,
   static addresses, forwarding rules/load balancers, or snapshots outside the
   retained `infra/bootstrap/` buckets and Artifact Registry repository. Note
   that Cloud SQL instance names may remain reserved for up to 7 days after
   deletion; override `sql_instance_name` on rapid lab recreate.

Retained after lab teardown:
- Protected Terraform state bucket (`<project_id>-api-debugger-tfstate`)
- Retained artifacts/exports bucket (`<project_id>-api-debugger-artifacts`)
- Artifact Registry Docker repository (`api-debugger`)
- Deployment identity (`api-debugger-deployer`) and optional GitHub OIDC WIF

Only destroy `infra/bootstrap/` when permanently retiring the project, after
explicitly archiving/removing retained bucket contents and disabling
`prevent_destroy` intentionally.

## Remaining cloud acceptance work (Phase 8 cloud gate)

The Helm chart defaults to the Gemini stub (`values-demo.yaml`) and
`ARTIFACT_BACKEND=local`, with opt-in `values-live.yaml` (`agent.mode=live`)
and `values-gcs.yaml` (`artifacts.backend=gcs`). Before closing the Phase 8 cloud
gate in [implementation-plan.md](implementation-plan.md#phase-8-cloud-gate), the
following cloud verification items remain:

1. **In-cluster Vertex AI Workload Identity & network egress:** Run the
   `agent.mode=live` worker (`values-live.yaml`) inside GKE Autopilot using the
   `worker` Workload Identity (`roles/aiplatform.user`) and verify
   `NetworkPolicy` HTTPS egress (`443`) to the Vertex AI endpoint.
2. **In-cluster GCS artifact upload and API readback (`ARTIFACT_BACKEND=gcs`):**
   Deploy with `-f deploy/chart/values-gcs.yaml` and the retained
   `artifact_bucket_name`, then verify in GKE that the `worker` Workload
   Identity (`roles/storage.objectUser`) uploads completed run reports/evidence,
   retries cleanly without overwriting, and the `api` Workload Identity
   (`roles/storage.objectViewer`) serves authorized readback through
   `/api/runs/<run_ref>/export` and `/api/runs/<run_ref>/export/evidence/<ref>`
   (plus `preflight --check-dependencies` bucket access).
3. **Live GKE Autopilot provisioning and runtime checks:**
   - Provision `infra/bootstrap/` and `infra/lab/`, populate SQL roles and
     Secret Manager versions, build/push the image digest, and run `db-migrate`,
     `docs-index`, and `seed-integration` against Cloud SQL PostgreSQL 16.
   - Verify `vector` extension availability, `app_runtime` non-DDL role isolation,
     Cloud SQL Auth Proxy loopback TCP connectivity, and `NetworkPolicy`
     behavior on Dataplane V2 (DNS, GKE Metadata Server `169.254.169.254:988`,
     Cloud SQL proxy `:3307`, HTTPS `:443`, internal MCP `:8765`).
   - Run the seeded scenarios end-to-end in GKE via `kubectl port-forward`.
   - Exercise confirmed-stop recovery after an abrupt worker Pod termination in
     GKE, plus full lab teardown, recreate, and database restore.
