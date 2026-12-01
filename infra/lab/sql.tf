# Cloud SQL PostgreSQL 16 with private IP only.
# Database roles (db_owner_operator and app_runtime) and passwords are
# provisioned out-of-band directly in Cloud SQL / psql so credential values
# never enter Terraform variables or Terraform state.

resource "google_sql_database_instance" "lab" {
  project             = var.project_id
  name                = local.sql_instance_name
  database_version    = "POSTGRES_16"
  region              = var.region
  deletion_protection = var.sql_deletion_protection

  settings {
    tier              = var.sql_tier
    edition           = "ENTERPRISE"
    availability_type = "ZONAL"
    disk_type         = "PD_SSD"
    disk_size         = var.sql_disk_size_gb
    disk_autoresize   = false
    user_labels       = var.labels

    ip_configuration {
      ipv4_enabled                                  = false
      private_network                               = google_compute_network.lab.id
      enable_private_path_for_google_cloud_services = true
      ssl_mode                                      = "ENCRYPTED_ONLY"
    }

    backup_configuration {
      enabled = true
    }
  }

  depends_on = [
    google_project_service.lab_apis,
    google_service_networking_connection.private_vpc_connection,
  ]
}

resource "google_sql_database" "app" {
  project  = var.project_id
  name     = var.sql_database_name
  instance = google_sql_database_instance.lab.name
}
