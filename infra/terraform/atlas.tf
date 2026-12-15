# MongoDB Atlas, created when var.atlas_project_id is set. Credentials for the provider come from the environment
# (MONGODB_ATLAS_PUBLIC_KEY / MONGODB_ATLAS_PRIVATE_KEY).
#
# The database user is created by hand (infra/README.md): its password would otherwise end up in the Terraform
# state, and this configuration keeps all secret values out of it.

locals {
  atlas = var.atlas_project_id != "" ? 1 : 0
}

resource "mongodbatlas_advanced_cluster" "verity" {
  count          = local.atlas
  project_id     = var.atlas_project_id
  name           = "verity-${var.environment}"
  cluster_type   = "REPLICASET"
  backup_enabled = true
  pit_enabled    = true # restore to any minute of the window below, not only to a snapshot

  termination_protection_enabled = var.deletion_protection

  replication_specs = [{
    region_configs = [{
      provider_name = "GCP"
      region_name   = var.atlas_region
      priority      = 7
      electable_specs = {
        instance_size = var.atlas_instance_size
        node_count    = 3 # three zones: survives the loss of one without data loss
      }
      auto_scaling = {
        disk_gb_enabled = true
      }
    }]
  }]
}

resource "mongodbatlas_cloud_backup_schedule" "verity" {
  count        = local.atlas
  project_id   = var.atlas_project_id
  cluster_name = mongodbatlas_advanced_cluster.verity[0].name

  restore_window_days = 7 # point-in-time window

  policy_item_daily {
    frequency_interval = 1
    retention_unit     = "days"
    retention_value    = 14
  }
  policy_item_weekly {
    frequency_interval = 7
    retention_unit     = "weeks"
    retention_value    = 8
  }
}

# the only address that may connect: this project's NAT
resource "mongodbatlas_project_ip_access_list" "egress" {
  count      = local.atlas
  project_id = var.atlas_project_id
  ip_address = google_compute_address.nat.address
  comment    = "Verity Cloud Run egress (${var.environment})"
}
