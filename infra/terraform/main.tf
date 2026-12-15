# One GCP project per environment (staging, production) with the same configuration: what passes in staging is
# what runs in production. Select it with a tfvars file and a state prefix (infra/README.md).
#
#   Internet -> load balancer (edge.tf: TLS, Cloud Armor, IAP) -> verity-api ----publish---> Pub/Sub
#   GCS raw bucket -> Eventarc --------------------------------> verity-worker <---push-----/
#   both services -> VPC -> Cloud NAT static IP (network.tf) -> MongoDB Atlas (atlas.tf)

data "google_project" "this" {}

locals {
  services = [
    "run.googleapis.com", "aiplatform.googleapis.com", "secretmanager.googleapis.com",
    "artifactregistry.googleapis.com", "eventarc.googleapis.com", "storage.googleapis.com",
    "cloudtrace.googleapis.com", "monitoring.googleapis.com", "logging.googleapis.com",
    "iamcredentials.googleapis.com", "sts.googleapis.com", "pubsub.googleapis.com",
    "billingbudgets.googleapis.com", "compute.googleapis.com", "iap.googleapis.com",
    "ondemandscanning.googleapis.com", "containerscanning.googleapis.com",
  ]

  project_number = data.google_project.this.number
  edge           = var.domain != "" ? 1 : 0

  secret_env = merge(
    { MONGODB_URI = "verity-mongodb-uri", VERITY_API_KEYS = "verity-api-keys" },
    var.gemini_backend == "api" ? { GEMINI_API_KEY = "verity-gemini-api-key" } : {},
  )

  env = {
    ENV                   = "production" # strict configuration checks in every deployed environment
    GOOGLE_CLOUD_PROJECT  = var.project_id
    GOOGLE_CLOUD_LOCATION = var.region
    GEMINI_BACKEND        = var.gemini_backend
    LLM_PROVIDER          = "gemini"
    EMBEDDING_PROVIDER    = "gemini"
    EMBEDDING_CACHE       = "mongo"
    CHECKPOINTER          = "mongodb"
    SHARED_STATE          = "mongo"
    QUEUE_BACKEND         = "pubsub"
    PUBSUB_TOPIC          = google_pubsub_topic.jobs.id
    STAGING_URI           = "gs://${google_storage_bucket.staging.name}"
    RAW_SOURCES_URI       = "gs://${google_storage_bucket.raw.name}"
    OTEL_EXPORTER         = "gcp"
    LOG_FORMAT            = "json"
  }

  api_env = merge(local.env, {
    VERITY_ROLE = "api"
    ADMIN_USERS = join(",", var.admin_users)
    }, var.domain != "" ? {
    IAP_AUDIENCE = "/projects/${local.project_number}/global/backendServices/${google_compute_backend_service.api[0].generated_id}"
  } : {})

  worker_env = merge(local.env, {
    VERITY_ROLE     = "worker"
    WORKER_INVOKERS = google_service_account.events.email
  })
}

resource "google_project_service" "apis" {
  for_each           = toset(local.services)
  service            = each.value
  disable_on_destroy = false
}

# ------------------------------------------------------------------ images
resource "google_artifact_registry_repository" "verity" {
  repository_id = "verity"
  location      = var.region
  format        = "DOCKER"
  docker_config {
    immutable_tags = true # a release tag always means the image that was tested and attested
  }
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 20
    }
  }
  depends_on = [google_project_service.apis]
}

# images are built once, in the production project; staging only pulls them
resource "google_artifact_registry_repository_iam_member" "other_environments" {
  for_each   = toset(var.image_reader_project_numbers)
  repository = google_artifact_registry_repository.verity.name
  location   = var.region
  role       = "roles/artifactregistry.reader"
  member     = "serviceAccount:service-${each.value}@serverless-robot-prod.iam.gserviceaccount.com"
}

# ------------------------------------------------------------------ identities (least privilege)
resource "google_service_account" "api" {
  account_id   = "verity-api"
  display_name = "Verity API (public-facing, no access to raw client files)"
}

resource "google_service_account" "worker" {
  account_id   = "verity-worker"
  display_name = "Verity background worker and batch jobs"
}

resource "google_service_account" "events" {
  account_id   = "verity-events"
  display_name = "Identity Pub/Sub and Eventarc use to call the worker"
}

locals {
  runtime = { api = google_service_account.api.email, worker = google_service_account.worker.email }
  runtime_roles = [
    "roles/aiplatform.user", "roles/cloudtrace.agent", "roles/logging.logWriter", "roles/monitoring.metricWriter",
  ]
}

resource "google_project_iam_member" "runtime" {
  for_each = { for p in setproduct(keys(local.runtime), local.runtime_roles) : "${p[0]}:${p[1]}" => p }
  project  = var.project_id
  role     = each.value[1]
  member   = "serviceAccount:${local.runtime[each.value[0]]}"
}

resource "google_project_iam_member" "events" {
  project = var.project_id
  role    = "roles/eventarc.eventReceiver"
  member  = "serviceAccount:${google_service_account.events.email}"
}

# ------------------------------------------------------------------ secrets (values are added out of band)
resource "google_secret_manager_secret" "s" {
  for_each  = toset(values(local.secret_env))
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "runtime" {
  for_each = {
    for p in setproduct(keys(local.runtime), values(local.secret_env)) : "${p[0]}:${p[1]}" => p
  }
  secret_id = google_secret_manager_secret.s[each.value[1]].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${local.runtime[each.value[0]]}"
}

# ------------------------------------------------------------------ buckets
resource "google_storage_bucket" "raw" {
  name                        = "${var.project_id}-verity-raw"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  versioning {
    enabled = true
  }
  lifecycle_rule {
    condition {
      num_newer_versions = 5
    }
    action {
      type = "Delete"
    }
  }
}

# uploads wait here until the worker has ingested them
resource "google_storage_bucket" "staging" {
  name                        = "${var.project_id}-verity-staging"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  soft_delete_policy {
    retention_duration_seconds = 0
  }
  lifecycle_rule {
    condition {
      age = 1
    }
    action {
      type = "Delete"
    }
  }
}

resource "google_storage_bucket_iam_member" "access" {
  for_each = {
    api_staging    = [google_storage_bucket.staging.name, google_service_account.api.email]
    worker_staging = [google_storage_bucket.staging.name, google_service_account.worker.email]
    worker_raw     = [google_storage_bucket.raw.name, google_service_account.worker.email] # delete: purging a client
  }
  bucket = each.value[0]
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${each.value[1]}"
}

# ------------------------------------------------------------------ job queue
resource "google_pubsub_topic" "jobs" {
  name       = "verity-jobs"
  depends_on = [google_project_service.apis]
}

resource "google_pubsub_topic" "dead_letters" {
  name       = "verity-jobs-dead-letters"
  depends_on = [google_project_service.apis]
}

# keeps dead letters readable for a week; the alert in monitoring.tf fires on the first one
resource "google_pubsub_subscription" "dead_letters" {
  name                       = "verity-jobs-dead-letters"
  topic                      = google_pubsub_topic.dead_letters.id
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = ""
  }
}

resource "google_pubsub_subscription" "jobs" {
  name                 = "verity-jobs-worker"
  topic                = google_pubsub_topic.jobs.id
  ack_deadline_seconds = 600 # the maximum; JOB_TIMEOUT_S stays below it
  push_config {
    push_endpoint = "${google_cloud_run_v2_service.worker.uri}/tasks/jobs"
    oidc_token {
      service_account_email = google_service_account.events.email
      audience              = google_cloud_run_v2_service.worker.uri
    }
  }
  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "600s"
  }
  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.dead_letters.id
    max_delivery_attempts = 10 # more than JOB_MAX_ATTEMPTS: a delivery may only find another worker's lease
  }
  expiration_policy {
    ttl = ""
  }
  depends_on = [google_cloud_run_v2_service_iam_member.worker_invoker]
}

resource "google_pubsub_topic_iam_member" "publishers" {
  for_each = local.runtime
  topic    = google_pubsub_topic.jobs.id
  role     = "roles/pubsub.publisher"
  member   = "serviceAccount:${each.value}"
}

locals {
  pubsub_agent = "serviceAccount:service-${local.project_number}@gcp-sa-pubsub.iam.gserviceaccount.com"
}

# Pub/Sub itself moves exhausted messages and signs the push tokens
resource "google_pubsub_topic_iam_member" "dead_letter_publisher" {
  topic  = google_pubsub_topic.dead_letters.id
  role   = "roles/pubsub.publisher"
  member = local.pubsub_agent
}

resource "google_pubsub_subscription_iam_member" "dead_letter_subscriber" {
  subscription = google_pubsub_subscription.jobs.name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_agent
}

resource "google_service_account_iam_member" "pubsub_signs_as_events" {
  service_account_id = google_service_account.events.name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = local.pubsub_agent
}

# ------------------------------------------------------------------ API service (people)
resource "google_cloud_run_v2_service" "api" {
  name     = "verity-api"
  location = var.region
  # With a domain only the load balancer can reach it, so nobody can go around IAP and Cloud Armor. Without one
  # (staging) it stays private: callers need run.invoker on top of an API key.
  ingress             = var.domain != "" ? "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER" : "INGRESS_TRAFFIC_ALL"
  deletion_protection = var.deletion_protection

  template {
    service_account                  = google_service_account.api.email
    timeout                          = "300s"
    max_instance_request_concurrency = 40
    scaling {
      min_instance_count = var.min_instances
      max_instance_count = var.max_instances
    }
    vpc_access {
      network_interfaces {
        network    = google_compute_network.vpc.name
        subnetwork = google_compute_subnetwork.run.name
      }
      egress = "ALL_TRAFFIC"
    }
    containers {
      image = var.image
      resources {
        limits            = { cpu = "1", memory = "1Gi" }
        startup_cpu_boost = true
      }
      dynamic "env" {
        for_each = local.api_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.s[env.value].secret_id
              version = "latest"
            }
          }
        }
      }
      startup_probe {
        http_get {
          path = "/readyz"
        }
        period_seconds    = 5
        failure_threshold = 24
      }
      liveness_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds = 30
      }
    }
  }

  lifecycle {
    # CI/CD owns image rollouts and traffic splits; Terraform owns everything else
    ignore_changes = [template[0].containers[0].image, template[0].revision, traffic, client, client_version]
  }
  depends_on = [google_secret_manager_secret_iam_member.runtime, google_project_iam_member.runtime]
}

# ------------------------------------------------------------------ worker service (Pub/Sub and Eventarc only)
resource "google_cloud_run_v2_service" "worker" {
  name                = "verity-worker"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_ONLY" # includes Pub/Sub and Eventarc of this project
  deletion_protection = var.deletion_protection

  template {
    service_account                  = google_service_account.worker.email
    timeout                          = "600s"
    max_instance_request_concurrency = 4 # jobs are long and hold documents in memory
    scaling {
      min_instance_count = 0
      max_instance_count = var.worker_max_instances
    }
    vpc_access {
      network_interfaces {
        network    = google_compute_network.vpc.name
        subnetwork = google_compute_subnetwork.run.name
      }
      egress = "ALL_TRAFFIC"
    }
    containers {
      image = var.image
      resources {
        limits            = { cpu = "2", memory = "2Gi" }
        startup_cpu_boost = true
      }
      env {
        name  = "WEB_CONCURRENCY"
        value = "1"
      }
      dynamic "env" {
        for_each = local.worker_env
        content {
          name  = env.key
          value = env.value
        }
      }
      dynamic "env" {
        for_each = local.secret_env
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.s[env.value].secret_id
              version = "latest"
            }
          }
        }
      }
      startup_probe {
        http_get {
          path = "/readyz"
        }
        period_seconds    = 5
        failure_threshold = 24
      }
      liveness_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds = 30
      }
    }
  }

  lifecycle {
    ignore_changes = [template[0].containers[0].image, template[0].revision, traffic, client, client_version]
  }
  depends_on = [google_secret_manager_secret_iam_member.runtime, google_project_iam_member.runtime]
}

resource "google_cloud_run_v2_service_iam_member" "worker_invoker" {
  name     = google_cloud_run_v2_service.worker.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.events.email}"
}

# ------------------------------------------------------------------ event-driven ingestion
data "google_storage_project_service_account" "gcs" {}

resource "google_project_iam_member" "gcs_pubsub" {
  project = var.project_id
  role    = "roles/pubsub.publisher"
  member  = "serviceAccount:${data.google_storage_project_service_account.gcs.email_address}"
}

resource "google_eventarc_trigger" "gcs_ingest" {
  name            = "verity-gcs-ingest"
  location        = var.region
  service_account = google_service_account.events.email
  matching_criteria {
    attribute = "type"
    value     = "google.cloud.storage.object.v1.finalized"
  }
  matching_criteria {
    attribute = "bucket"
    value     = google_storage_bucket.raw.name
  }
  destination {
    cloud_run_service {
      service = google_cloud_run_v2_service.worker.name
      region  = var.region
      path    = "/events/gcs"
    }
  }
  depends_on = [
    google_project_iam_member.gcs_pubsub, google_project_iam_member.events,
    google_cloud_run_v2_service_iam_member.worker_invoker,
  ]
}

# ------------------------------------------------------------------ batch jobs
# setup   create or update database indexes; the deploy pipeline runs it before every rollout
# ingest  backfill: gcloud run jobs execute verity-ingest --args=-m,scripts.ingest,gs://BUCKET/ENG,--engagement,ENG
# eval    golden set against real models and Atlas, in an engagement of its own
locals {
  jobs = {
    setup  = { args = ["-m", "scripts.setup_db"], timeout = "1800s" }
    ingest = { args = ["-m", "scripts.ingest", "--help"], timeout = "3600s" }
    eval = {
      args    = ["-m", "eval.run_eval", "--engagement", "eval-golden", "--ingest", "data/sample", "--agent", "--judge"]
      timeout = "7200s"
    }
  }
}

resource "google_cloud_run_v2_job" "batch" {
  for_each            = local.jobs
  name                = "verity-${each.key}"
  location            = var.region
  deletion_protection = var.deletion_protection
  template {
    template {
      service_account = google_service_account.worker.email
      timeout         = each.value.timeout
      max_retries     = 1
      vpc_access {
        network_interfaces {
          network    = google_compute_network.vpc.name
          subnetwork = google_compute_subnetwork.run.name
        }
        egress = "ALL_TRAFFIC"
      }
      containers {
        image   = var.image
        command = ["python"]
        args    = each.value.args
        resources {
          limits = { cpu = "1", memory = "2Gi" }
        }
        dynamic "env" {
          for_each = local.worker_env
          content {
            name  = env.key
            value = env.value
          }
        }
        dynamic "env" {
          for_each = local.secret_env
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.s[env.value].secret_id
                version = "latest"
              }
            }
          }
        }
      }
    }
  }
  lifecycle {
    ignore_changes = [template[0].template[0].containers[0].image, client, client_version]
  }
  depends_on = [google_secret_manager_secret_iam_member.runtime]
}
