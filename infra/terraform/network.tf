# Egress with one fixed address. Cloud Run has no static IP of its own, which usually ends with 0.0.0.0/0 on the
# Atlas access list, i.e. a database open to the whole internet behind a password. With Cloud NAT the list holds
# exactly one address (atlas.tf adds it).
#
# Private Service Connect would keep the traffic off the public internet altogether. It needs an Atlas dedicated
# cluster on GCP and its own endpoints; docs/OPERATIONS.md describes when to move to it.

resource "google_compute_network" "vpc" {
  name                    = "verity"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "run" {
  name                     = "verity-run"
  region                   = var.region
  network                  = google_compute_network.vpc.id
  ip_cidr_range            = "10.10.0.0/24" # direct VPC egress uses up to two addresses per instance
  private_ip_google_access = true           # Vertex AI, Pub/Sub, GCS without passing the NAT
}

resource "google_compute_address" "nat" {
  name       = "verity-egress"
  region     = var.region
  depends_on = [google_project_service.apis]
}

resource "google_compute_router" "egress" {
  name    = "verity-egress"
  region  = var.region
  network = google_compute_network.vpc.id
}

resource "google_compute_router_nat" "egress" {
  name                               = "verity-egress"
  router                             = google_compute_router.egress.name
  region                             = var.region
  nat_ip_allocate_option             = "MANUAL_ONLY"
  nat_ips                            = [google_compute_address.nat.self_link]
  source_subnetwork_ip_ranges_to_nat = "LIST_OF_SUBNETWORKS"
  subnetwork {
    name                    = google_compute_subnetwork.run.id
    source_ip_ranges_to_nat = ["ALL_IP_RANGES"]
  }
  log_config {
    enable = true
    filter = "ERRORS_ONLY"
  }
}

# Nothing inside the VPC accepts connections
resource "google_compute_firewall" "deny_ingress" {
  name          = "verity-deny-ingress"
  network       = google_compute_network.vpc.id
  direction     = "INGRESS"
  priority      = 65000
  source_ranges = ["0.0.0.0/0"]
  deny {
    protocol = "all"
  }
}
