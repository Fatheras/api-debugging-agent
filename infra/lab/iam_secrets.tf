# Scoped Workload Identities and Secret Manager secret containers only.
# Secret versions are populated out-of-band via authenticated CLI setup so
# no credential values are stored in Terraform state.

resource "google_service_account" "api" {
  project      = var.project_id
  account_id   = "${var.name_prefix}-api"
  display_name = "API Debugger control API identity"

  depends_on = [google_project_service.lab_apis]
}

resource "google_service_account" "mcp" {
  project      = var.project_id
  account_id   = "${var.name_prefix}-mcp"
  display_name = "API Debugger MCP server identity"

  depends_on = [google_project_service.lab_apis]
}

resource "google_service_account" "worker" {
  project      = var.project_id
  account_id   = "${var.name_prefix}-worker"
  display_name = "API Debugger investigation worker identity"

  depends_on = [google_project_service.lab_apis]
}

resource "google_service_account" "db_operator" {
  project      = var.project_id
  account_id   = "${var.name_prefix}-db-op"
  display_name = "API Debugger migration and seed job identity"

  depends_on = [google_project_service.lab_apis]
}

resource "google_service_account_iam_member" "workload_identity" {
  for_each = {
    api         = { gsa = google_service_account.api.name, ksa = local.ksa_names.api }
    mcp         = { gsa = google_service_account.mcp.name, ksa = local.ksa_names.mcp }
    worker      = { gsa = google_service_account.worker.name, ksa = local.ksa_names.worker }
    db_operator = { gsa = google_service_account.db_operator.name, ksa = local.ksa_names.db_operator }
  }

  service_account_id = each.value.gsa
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${var.project_id}.svc.id.goog[${var.kubernetes_namespace}/${each.value.ksa}]"

  depends_on = [google_container_cluster.lab]
}

resource "google_project_iam_member" "cloudsql_client" {
  for_each = {
    api         = google_service_account.api.member
    mcp         = google_service_account.mcp.member
    worker      = google_service_account.worker.member
    db_operator = google_service_account.db_operator.member
  }

  project = var.project_id
  role    = "roles/cloudsql.client"
  member  = each.value
}

# Inference permissions belong exclusively to the worker identity.
resource "google_project_iam_member" "worker_vertex_user" {
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = google_service_account.worker.member
}

# Persistent artifact access is scoped to the retained bootstrap artifact bucket only.
resource "google_storage_bucket_iam_member" "worker_artifacts" {
  bucket = var.artifact_bucket_name
  role   = "roles/storage.objectUser"
  member = google_service_account.worker.member
}

resource "google_storage_bucket_iam_member" "api_artifacts_reader" {
  bucket = var.artifact_bucket_name
  role   = "roles/storage.objectViewer"
  member = google_service_account.api.member
}

# Secret containers only (no google_secret_manager_secret_version resources).
resource "google_secret_manager_secret" "app_runtime_database_url" {
  project   = var.project_id
  secret_id = "${var.name_prefix}-app-runtime-database-url"
  labels    = var.labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.lab_apis]
}

resource "google_secret_manager_secret" "operator_database_url" {
  project   = var.project_id
  secret_id = "${var.name_prefix}-operator-database-url"
  labels    = var.labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.lab_apis]
}

resource "google_secret_manager_secret" "mcp_service_credential" {
  project   = var.project_id
  secret_id = "${var.name_prefix}-mcp-service-credential"
  labels    = var.labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.lab_apis]
}

resource "google_secret_manager_secret" "app_operator_credential" {
  project   = var.project_id
  secret_id = "${var.name_prefix}-app-operator-credential"
  labels    = var.labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.lab_apis]
}

resource "google_secret_manager_secret" "app_secondary_operator_credential" {
  count = var.enable_secondary_operator_secret ? 1 : 0

  project   = var.project_id
  secret_id = "${var.name_prefix}-app-secondary-operator-credential"
  labels    = var.labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.lab_apis]
}

resource "google_secret_manager_secret_iam_member" "runtime_db_access" {
  for_each = {
    api    = google_service_account.api.member
    mcp    = google_service_account.mcp.member
    worker = google_service_account.worker.member
  }

  project   = var.project_id
  secret_id = google_secret_manager_secret.app_runtime_database_url.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = each.value
}

resource "google_secret_manager_secret_iam_member" "operator_db_access" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.operator_database_url.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.db_operator.member
}

resource "google_secret_manager_secret_iam_member" "mcp_credential_access" {
  for_each = {
    api    = google_service_account.api.member
    mcp    = google_service_account.mcp.member
    worker = google_service_account.worker.member
  }

  project   = var.project_id
  secret_id = google_secret_manager_secret.mcp_service_credential.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = each.value
}

resource "google_secret_manager_secret_iam_member" "operator_credential_access" {
  for_each = {
    api    = google_service_account.api.member
    worker = google_service_account.worker.member
  }

  project   = var.project_id
  secret_id = google_secret_manager_secret.app_operator_credential.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = each.value
}

resource "google_secret_manager_secret_iam_member" "secondary_operator_credential_access" {
  for_each = var.enable_secondary_operator_secret ? {
    api    = google_service_account.api.member
    worker = google_service_account.worker.member
  } : {}

  project   = var.project_id
  secret_id = google_secret_manager_secret.app_secondary_operator_credential[0].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = each.value
}
