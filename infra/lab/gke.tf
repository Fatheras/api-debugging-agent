resource "google_service_account" "gke_nodes" {
  project      = var.project_id
  account_id   = "${var.name_prefix}-gke-nodes"
  display_name = "API Debugger GKE Autopilot node identity"
  description  = "Minimal node service account for Artifact Registry pulls and cluster telemetry."

  depends_on = [google_project_service.lab_apis]
}

resource "google_project_iam_member" "gke_nodes_default" {
  project = var.project_id
  role    = "roles/container.defaultNodeServiceAccount"
  member  = google_service_account.gke_nodes.member
}

resource "google_artifact_registry_repository_iam_member" "gke_nodes_ar_reader" {
  project    = var.project_id
  location   = var.region
  repository = var.artifact_registry_repository_id
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.gke_nodes.member
}

data "google_compute_default_service_account" "default" {
  project    = var.project_id
  depends_on = [google_project_service.lab_apis]
}

resource "google_artifact_registry_repository_iam_member" "autopilot_default_node_ar_reader" {
  project    = var.project_id
  location   = var.region
  repository = var.artifact_registry_repository_id
  role       = "roles/artifactregistry.reader"
  member     = data.google_compute_default_service_account.default.member
}

resource "google_container_cluster" "lab" {
  project             = var.project_id
  name                = "${var.name_prefix}-gke"
  location            = var.region
  enable_autopilot    = true
  network             = google_compute_network.lab.id
  subnetwork          = google_compute_subnetwork.gke.id
  deletion_protection = var.gke_deletion_protection
  resource_labels     = var.labels

  release_channel {
    channel = "REGULAR"
  }

  ip_allocation_policy {
    cluster_secondary_range_name  = "pods"
    services_secondary_range_name = "services"
  }

  private_cluster_config {
    enable_private_nodes    = true
    enable_private_endpoint = var.gke_private_endpoint
    master_ipv4_cidr_block  = var.master_ipv4_cidr_block
  }

  master_authorized_networks_config {
    dynamic "cidr_blocks" {
      for_each = var.control_plane_authorized_cidrs
      content {
        cidr_block   = cidr_blocks.value.cidr_block
        display_name = cidr_blocks.value.display_name
      }
    }
  }

  workload_identity_config {
    workload_pool = "${var.project_id}.svc.id.goog"
  }

  # GKE Autopilot manages node provisioning directly (ignoring node_config and
  # rejecting cluster_autoscaling overrides) using the default node SA; node
  # workloads still use dedicated per-component Workload Identity GSAs.
  depends_on = [
    google_project_service.lab_apis,
    google_project_iam_member.gke_nodes_default,
    google_artifact_registry_repository_iam_member.gke_nodes_ar_reader,
    google_artifact_registry_repository_iam_member.autopilot_default_node_ar_reader,
  ]
}
