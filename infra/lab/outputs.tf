output "project_id" {
  description = "Google Cloud project ID holding the ephemeral lab."
  value       = var.project_id
}

output "region" {
  description = "Google Cloud region for GKE Autopilot and Cloud SQL."
  value       = var.region
}

output "vertex_location" {
  description = "Explicitly recorded Vertex AI endpoint location."
  value       = var.vertex_location
}

output "kubernetes_namespace" {
  description = "Kubernetes namespace bound to the lab Workload Identity roles."
  value       = var.kubernetes_namespace
}

output "cluster_name" {
  description = "GKE Autopilot cluster name."
  value       = google_container_cluster.lab.name
}

output "cluster_location" {
  description = "GKE Autopilot cluster region."
  value       = google_container_cluster.lab.location
}

output "sql_instance_name" {
  description = "Cloud SQL PostgreSQL 16 instance name."
  value       = google_sql_database_instance.lab.name
}

output "sql_instance_connection_name" {
  description = "Cloud SQL instance connection name passed to the Cloud SQL Auth Proxy sidecar."
  value       = google_sql_database_instance.lab.connection_name
}

output "sql_private_ip" {
  description = "Private IPv4 address allocated to the Cloud SQL instance."
  value       = google_sql_database_instance.lab.private_ip_address
}

output "sql_database_name" {
  description = "Application database name in Cloud SQL."
  value       = google_sql_database.app.name
}

output "service_account_emails" {
  description = "Google Service Account emails mapped to Kubernetes ServiceAccounts via Workload Identity."
  value = {
    api         = google_service_account.api.email
    mcp         = google_service_account.mcp.email
    worker      = google_service_account.worker.email
    db_operator = google_service_account.db_operator.email
    gke_nodes   = google_service_account.gke_nodes.email
  }
}

output "secret_names" {
  description = "Secret Manager secret IDs whose versions must be populated out-of-band before Helm deployment."
  value = {
    app_runtime_database_url          = google_secret_manager_secret.app_runtime_database_url.secret_id
    operator_database_url             = google_secret_manager_secret.operator_database_url.secret_id
    mcp_service_credential            = google_secret_manager_secret.mcp_service_credential.secret_id
    app_operator_credential           = google_secret_manager_secret.app_operator_credential.secret_id
    app_secondary_operator_credential = var.enable_secondary_operator_secret ? google_secret_manager_secret.app_secondary_operator_credential[0].secret_id : null
  }
}

output "artifact_bucket_name" {
  description = "Retained bootstrap artifact bucket granted to the worker and API identities."
  value       = var.artifact_bucket_name
}

output "artifact_registry_url" {
  description = "Retained Artifact Registry Docker URL."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${var.artifact_registry_repository_id}"
}

output "get_credentials_command" {
  description = "Command to configure kubectl for the private GKE Autopilot cluster."
  value       = "gcloud container clusters get-credentials ${google_container_cluster.lab.name} --region ${google_container_cluster.lab.location} --project ${var.project_id}"
}
