output "project_id" {
  description = "Google Cloud project ID holding the retained bootstrap resources."
  value       = var.project_id
}

output "region" {
  description = "Google Cloud region for the retained bootstrap resources."
  value       = var.region
}

output "state_bucket_name" {
  description = "Protected Cloud Storage bucket name for Terraform state."
  value       = google_storage_bucket.terraform_state.name
}

output "state_bucket_url" {
  description = "Protected Cloud Storage bucket gs:// URI for Terraform state."
  value       = google_storage_bucket.terraform_state.url
}

output "artifact_bucket_name" {
  description = "Retained Cloud Storage bucket name for investigation artifacts and exports."
  value       = google_storage_bucket.artifacts.name
}

output "artifact_bucket_url" {
  description = "Retained Cloud Storage bucket gs:// URI for investigation artifacts and exports."
  value       = google_storage_bucket.artifacts.url
}

output "artifact_registry_repository_id" {
  description = "Artifact Registry Docker repository ID."
  value       = google_artifact_registry_repository.app.repository_id
}

output "artifact_registry_url" {
  description = "Artifact Registry Docker repository hostname/path for image pushes and digest pinning."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.app.repository_id}"
}

output "deployer_service_account_email" {
  description = "Deployment service account email (push images and manage remote state via WIF or impersonation)."
  value       = google_service_account.deployer.email
}

output "workload_identity_provider" {
  description = "Optional GitHub Actions Workload Identity Provider resource name, or null when github_repository is unset."
  value       = var.github_repository != null ? google_iam_workload_identity_pool_provider.github[0].name : null
}
