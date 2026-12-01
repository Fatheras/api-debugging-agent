variable "project_id" {
  description = "Explicit Google Cloud project ID for the ephemeral lab infrastructure."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid explicit Google Cloud project ID."
  }
}

variable "region" {
  description = "Explicit Google Cloud region for GKE Autopilot, VPC subnet, and Cloud SQL."
  type        = string

  validation {
    condition     = can(regex("^[a-z]+-[a-z]+[0-9]+$", var.region))
    error_message = "region must be an explicit Google Cloud region such as us-central1."
  }
}

variable "vertex_location" {
  description = "Explicit Gemini / Vertex AI endpoint location (recorded explicitly; do not infer residency from global)."
  type        = string

  validation {
    condition     = length(trimspace(var.vertex_location)) > 0
    error_message = "vertex_location must be non-empty."
  }
}

variable "artifact_bucket_name" {
  description = "Retained artifact Cloud Storage bucket created by infra/bootstrap."
  type        = string

  validation {
    condition     = can(regex("^[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]$", var.artifact_bucket_name))
    error_message = "artifact_bucket_name must reference a valid existing Cloud Storage bucket."
  }
}

variable "artifact_registry_repository_id" {
  description = "Retained Artifact Registry Docker repository ID created by infra/bootstrap."
  type        = string
  default     = "api-debugger"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,62}$", var.artifact_registry_repository_id))
    error_message = "artifact_registry_repository_id must use lowercase letters, digits, or hyphens."
  }
}

variable "control_plane_authorized_cidrs" {
  description = "Authorized operator CIDRs permitted to reach the GKE control plane for Helm and kubectl port-forward."
  type = list(object({
    cidr_block   = string
    display_name = string
  }))

  validation {
    condition = (
      length(var.control_plane_authorized_cidrs) > 0 &&
      alltrue([
        for entry in var.control_plane_authorized_cidrs :
        can(cidrhost(entry.cidr_block, 0)) &&
        entry.cidr_block != "0.0.0.0/0" &&
        entry.cidr_block != "::/0" &&
        length(trimspace(entry.display_name)) > 0
      ])
    )
    error_message = "Provide at least one specific operator CIDR block; wildcard 0.0.0.0/0 and ::/0 are disallowed."
  }
}

variable "gke_private_endpoint" {
  description = "Disable public control-plane endpoint entirely when running Helm/kubectl from inside the VPC or Cloud VPN."
  type        = bool
  default     = false
}

variable "name_prefix" {
  description = "Resource name prefix for ephemeral lab resources."
  type        = string
  default     = "api-debugger"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,20}$", var.name_prefix))
    error_message = "name_prefix must start with a lowercase letter and use 2-21 lowercase alphanumeric or hyphen characters."
  }
}

variable "kubernetes_namespace" {
  description = "Kubernetes namespace bound to the lab Workload Identity roles."
  type        = string
  default     = "api-debugger"

  validation {
    condition     = can(regex("^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$", var.kubernetes_namespace))
    error_message = "kubernetes_namespace must be a valid DNS label."
  }
}

variable "gke_subnet_cidr" {
  description = "Primary IPv4 CIDR for the private GKE Autopilot subnet."
  type        = string
  default     = "10.20.0.0/20"

  validation {
    condition     = can(cidrhost(var.gke_subnet_cidr, 0))
    error_message = "gke_subnet_cidr must be a valid IPv4 CIDR."
  }
}

variable "pods_secondary_cidr" {
  description = "Secondary IPv4 CIDR for VPC-native GKE pods."
  type        = string
  default     = "10.24.0.0/14"

  validation {
    condition     = can(cidrhost(var.pods_secondary_cidr, 0))
    error_message = "pods_secondary_cidr must be a valid IPv4 CIDR."
  }
}

variable "services_secondary_cidr" {
  description = "Secondary IPv4 CIDR for VPC-native GKE services."
  type        = string
  default     = "10.28.0.0/20"

  validation {
    condition     = can(cidrhost(var.services_secondary_cidr, 0))
    error_message = "services_secondary_cidr must be a valid IPv4 CIDR."
  }
}

variable "master_ipv4_cidr_block" {
  description = "RFC 1918 /28 IPv4 CIDR reserved for the private GKE control plane."
  type        = string
  default     = "172.16.0.0/28"

  validation {
    condition     = can(cidrhost(var.master_ipv4_cidr_block, 0))
    error_message = "master_ipv4_cidr_block must be a valid /28 IPv4 CIDR."
  }
}

variable "psa_prefix_length" {
  description = "Prefix length reserved for Private Services Access VPC peering to Cloud SQL."
  type        = number
  default     = 16

  validation {
    condition     = var.psa_prefix_length >= 16 && var.psa_prefix_length <= 24
    error_message = "psa_prefix_length must be between 16 and 24."
  }
}

variable "sql_instance_name" {
  description = "Optional Cloud SQL PostgreSQL 16 instance name (useful when recreating within the GCP name-reuse cooldown)."
  type        = string
  default     = null
  nullable    = true

  validation {
    condition     = var.sql_instance_name == null ? true : can(regex("^[a-z][a-z0-9-]{1,80}$", var.sql_instance_name))
    error_message = "sql_instance_name must start with a lowercase letter and use lowercase letters, digits, or hyphens."
  }
}

variable "sql_database_name" {
  description = "Application database name inside the Cloud SQL PostgreSQL 16 instance."
  type        = string
  default     = "api_debugger"

  validation {
    condition     = can(regex("^[a-z][a-z0-9_]{1,62}$", var.sql_database_name))
    error_message = "sql_database_name must be a valid lowercase SQL identifier."
  }
}

variable "sql_tier" {
  description = "Cloud SQL machine tier sized for pgvector and single-demo connection pools."
  type        = string
  default     = "db-custom-1-3840"
}

variable "sql_disk_size_gb" {
  description = "Cloud SQL SSD disk size in GiB."
  type        = number
  default     = 20

  validation {
    condition     = var.sql_disk_size_gb >= 10 && floor(var.sql_disk_size_gb) == var.sql_disk_size_gb
    error_message = "sql_disk_size_gb must be an integer >= 10."
  }
}

variable "sql_deletion_protection" {
  description = "Enable Terraform deletion protection on the temporary Cloud SQL instance (keep false for lab teardown)."
  type        = bool
  default     = false
}

variable "gke_deletion_protection" {
  description = "Enable Terraform deletion protection on the temporary GKE cluster (keep false for lab teardown)."
  type        = bool
  default     = false
}

variable "enable_secondary_operator_secret" {
  description = "Create an optional Secret Manager container for APP_SECONDARY_OPERATOR_CREDENTIAL."
  type        = bool
  default     = false
}

variable "labels" {
  description = "Resource labels applied to ephemeral lab resources."
  type        = map(string)
  default = {
    application = "api-debugger"
    managed_by  = "terraform"
    stack       = "lab"
  }
}
