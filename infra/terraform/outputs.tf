output "app_url" {
  description = "Where people use Verity (or the private service URL without a domain)"
  value       = var.domain != "" ? "https://${var.domain}" : google_cloud_run_v2_service.api.uri
}

output "dns_record" {
  description = "Create this A record for the domain; the certificate is issued once it resolves"
  value       = var.domain != "" ? "${var.domain} A ${google_compute_global_address.edge[0].address}" : null
}

output "egress_ip" {
  description = "The only address to allow in Atlas (added automatically when atlas_project_id is set)"
  value       = google_compute_address.nat.address
}

output "raw_bucket" {
  value = google_storage_bucket.raw.name
}

output "github_environment_variables" {
  description = "Set these on the GitHub environment named like var.environment"
  value = {
    GCP_PROJECT      = var.project_id
    GCP_REGION       = var.region
    GCP_WIF_PROVIDER = google_iam_workload_identity_pool_provider.github.name
    GCP_DEPLOY_SA    = google_service_account.deployer.email
  }
}

output "github_repository_variables" {
  description = "From the production environment only: set these on the repository (image build)"
  value = {
    REGISTRY              = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.verity.repository_id}"
    BUILD_PROJECT         = var.project_id
    BUILD_WIF_PROVIDER    = google_iam_workload_identity_pool_provider.github.name
    BUILD_SERVICE_ACCOUNT = google_service_account.builder.email
  }
}

output "secrets_to_populate" {
  description = "printf '%s' VALUE | gcloud secrets versions add NAME --data-file=-"
  value       = [for s in google_secret_manager_secret.s : s.secret_id]
}
