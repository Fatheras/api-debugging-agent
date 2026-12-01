variable "project_id" {
  description = "Explicit Google Cloud project ID for the retained bootstrap resources."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid explicit Google Cloud project ID."
  }
}

variable "region" {
  description = "Explicit Google Cloud region for retained state, artifacts, and Artifact Registry."
  type        = string

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be an explicit Google Cloud region such as us-central1."
  }
}

variable "name_prefix" {
  description = "Resource name prefix for bootstrap identities and default bucket names."
  type        = string
  default     = "api-debugger"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name_prefix))
    error_message = "name_prefix must start with a lowercase letter and use 2-21 lowercase alphanumeric or hyphen characters."
  }
}

variable "state_bucket_name" {
  description = "Optional globally unique GCS bucket name for Terraform state. Defaults to <project_id>-<name_prefix>-tfstate."
  type        = string
  default     = null
  nullable    = true

  validation {
    condition     = var.state_bucket_name == null ? true : can(regex("^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$", var.state_bucket_name))
    error_message = "state_bucket_name must be a valid Cloud Storage bucket name when specified."
  }
}

variable "artifact_bucket_name" {
  description = "Optional globally unique GCS bucket name for retained reports and artifacts. Defaults to <project_id>-<name_prefix>-artifacts."
  type        = string
  default     = null
  nullable    = true

  validation {
    condition     = var.artifact_bucket_name == null ? true : can(regex("^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$", var.artifact_bucket_name))
    error_message = "artifact_bucket_name must be a valid Cloud Storage bucket name when specified."
  }
}

variable "artifact_registry_repository_id" {
  description = "Artifact Registry Docker repository ID kept independent from the ephemeral lab."
  type        = string
  default     = "api-debugger"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,62}$", var.artifact_registry_repository_id))
    error_message = "artifact_registry_repository_id must use lowercase letters, digits, or hyphens."
  }
}

variable "state_noncurrent_versions_to_keep" {
  description = "Number of noncurrent Terraform state object versions to retain in the protected state bucket."
  type        = number
  default     = 10

  validation {
    condition     = var.state_noncurrent_versions_to_keep >= 3 && floor(var.state_noncurrent_versions_to_keep) == var.state_noncurrent_versions_to_keep
    error_message = "state_noncurrent_versions_to_keep must be an integer >= 3."
  }
}

variable "github_repository" {
  description = "Optional owner/repo slug to configure GitHub Actions OIDC Workload Identity Federation for the deployer account."
  type        = string
  default     = null
  nullable    = true

  validation {
    condition     = var.github_repository == null ? true : can(regex("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", var.github_repository))
    error_message = "github_repository must be formatted as owner/repo when specified."
  }
}

variable "labels" {
  description = "Resource labels applied to bootstrap resources."
  type        = map(string)
  default = {
    application = "api-debugger"
    managed_by  = "terraform"
    stack       = "bootstrap"
  }
}
