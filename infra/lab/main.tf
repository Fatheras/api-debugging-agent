provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  sql_instance_name = coalesce(var.sql_instance_name, "${var.name_prefix}-pg16")
  lab_services = toset([
    "aiplatform.googleapis.com",
    "compute.googleapis.com",
    "container.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
  ])
  ksa_names = {
    api         = "${var.name_prefix}-api"
    mcp         = "${var.name_prefix}-mcp"
    worker      = "${var.name_prefix}-worker"
    db_operator = "${var.name_prefix}-db-operator"
  }
}

resource "google_project_service" "lab_apis" {
  for_each = local.lab_services

  project                    = var.project_id
  service                    = each.value
  disable_on_destroy         = false
  disable_dependent_services = false
}
