# terraform test: builds both environments with mocked providers (no credentials, nothing is created) and checks the
# properties that must not get lost in an edit.

mock_provider "google" {
  mock_data "google_project" {
    defaults = { number = "123456789012" }
  }
  mock_data "google_storage_project_service_account" {
    defaults = { email_address = "gcs@example.iam.gserviceaccount.com" }
  }
  mock_resource "google_service_account" {
    defaults = {
      name  = "projects/verity-x/serviceAccounts/another-account@verity-x.iam.gserviceaccount.com"
      email = "another-account@verity-x.iam.gserviceaccount.com"
    }
  }
  mock_resource "google_compute_address" {
    defaults = { address = "203.0.113.7" }
  }
  override_resource {
    target = google_service_account.events
    values = {
      name  = "projects/verity-x/serviceAccounts/verity-events@verity-x.iam.gserviceaccount.com"
      email = "verity-events@verity-x.iam.gserviceaccount.com"
    }
  }
}
mock_provider "google-beta" {}
mock_provider "mongodbatlas" {}
mock_provider "github" {
  mock_data "github_user" {
    defaults = { id = "1" }
  }
}

run "staging" {
  command = plan
  variables {
    environment         = "staging"
    project_id          = "verity-staging"
    deletion_protection = false
  }
  assert {
    condition     = length(google_compute_global_forwarding_rule.https) == 0 && length(mongodbatlas_advanced_cluster.verity) == 0
    error_message = "staging without a domain must not create a load balancer or a cluster"
  }
  assert {
    condition     = google_cloud_run_v2_service.worker.ingress == "INGRESS_TRAFFIC_INTERNAL_ONLY"
    error_message = "the worker must never be reachable from the internet"
  }
}

run "production" {
  command = apply # still only mocks; makes computed values such as members available to the checks
  variables {
    environment                  = "production"
    project_id                   = "verity-production"
    domain                       = "verity.example.com"
    iap_members                  = ["group:analysts@example.com"]
    admin_users                  = ["lead@example.com"]
    image_reader_project_numbers = ["210987654321"]
    github_reviewers             = ["octocat"]
    atlas_project_id             = "64b7f0000000000000000000"
    billing_account              = "000000-000000-000000"
    alert_email                  = "oncall@example.com"
  }
  assert {
    condition     = google_cloud_run_v2_service.api.ingress == "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
    error_message = "people must not be able to go around the load balancer, IAP and Cloud Armor"
  }
  assert {
    condition     = google_compute_backend_service.api[0].iap[0].enabled
    error_message = "sign-in must be enforced at the load balancer"
  }
  assert {
    condition     = google_cloud_run_v2_service.api.deletion_protection && google_cloud_run_v2_service.worker.deletion_protection
    error_message = "production services must be protected from deletion"
  }
  assert {
    condition     = mongodbatlas_advanced_cluster.verity[0].pit_enabled && mongodbatlas_advanced_cluster.verity[0].backup_enabled
    error_message = "the production database needs point-in-time backups"
  }
  assert {
    condition     = strcontains(google_iam_workload_identity_pool_provider.github.attribute_condition, "refs/tags/v")
    error_message = "only release tags may obtain Google credentials"
  }
  assert {
    condition     = endswith(google_service_account_iam_member.deployer_wif.member, ":environment:production")
    error_message = "deploying requires a job that passed the environment's reviewers"
  }
  assert {
    condition     = google_cloud_run_v2_service_iam_member.worker_invoker.member == "serviceAccount:${google_service_account.events.email}"
    error_message = "only the events identity may call the worker"
  }
  assert {
    condition     = length(google_compute_router_nat.egress.nat_ips) == 1 && mongodbatlas_project_ip_access_list.egress[0].ip_address == google_compute_address.nat.address
    error_message = "the database accepts exactly one address: the NAT's"
  }
}

run "rejects_unknown_environment" {
  command = plan
  variables {
    environment = "prod"
    project_id  = "x"
  }
  expect_failures = [var.environment]
}
