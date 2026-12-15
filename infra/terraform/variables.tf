variable "project_id" {
  description = "GCP project that hosts this environment (one project per environment)"
  type        = string
}

variable "environment" {
  description = "Name of the GitHub environment that deploys here; also used in resource descriptions"
  type        = string
  validation {
    condition     = contains(["staging", "production"], var.environment)
    error_message = "environment must be staging or production."
  }
}

variable "region" {
  description = "Region for Cloud Run, Artifact Registry and the buckets (co-locate with Atlas)"
  type        = string
  default     = "us-central1"
}

variable "image" {
  description = "Initial container image; CI/CD rolls out new revisions after that"
  type        = string
  default     = "us-docker.pkg.dev/cloudrun/container/hello"
}

variable "deletion_protection" {
  description = "Refuse to destroy services, jobs and the database. Turn off only to tear an environment down"
  type        = bool
  default     = true
}

# ------------------------------------------------------------------ access for people
variable "domain" {
  description = "Host name of the web app. Creates the load balancer with Identity-Aware Proxy; empty = private service"
  type        = string
  default     = ""
}

variable "iap_members" {
  description = "Who may sign in, e.g. [\"group:analysts@example.com\"]. Access to engagements is granted in the app"
  type        = list(string)
  default     = []
}

variable "admin_users" {
  description = "Emails with access to every engagement; they create engagements and assign owners"
  type        = list(string)
  default     = []
}

# ------------------------------------------------------------------ CI/CD
variable "github_repository" {
  description = "owner/repo allowed to deploy through Workload Identity Federation"
  type        = string
  default     = "RathanPaida/Verity_RAG"
}

variable "github_reviewers" {
  description = "GitHub logins that must approve a deployment to this environment; empty = configure it by hand"
  type        = list(string)
  default     = []
}

variable "image_reader_project_numbers" {
  description = "Project numbers of other environments that run images from this project's registry"
  type        = list(string)
  default     = []
}

# ------------------------------------------------------------------ application
variable "gemini_backend" {
  description = "vertex (service-account auth) or api (Gemini API key from Secret Manager)"
  type        = string
  default     = "vertex"
  validation {
    condition     = contains(["vertex", "api"], var.gemini_backend)
    error_message = "gemini_backend must be vertex or api."
  }
}

variable "min_instances" {
  description = "Warm API instances (0 = scale to zero; 1 removes cold starts)"
  type        = number
  default     = 0
}

variable "max_instances" {
  description = "API instance ceiling"
  type        = number
  default     = 5
}

variable "worker_max_instances" {
  description = "Worker instance ceiling; times 4 = jobs running at once, which bounds model spend per minute"
  type        = number
  default     = 5
}

# ------------------------------------------------------------------ MongoDB Atlas
variable "atlas_project_id" {
  description = "Atlas project to create the cluster in; empty = an existing cluster is managed elsewhere"
  type        = string
  default     = ""
}

variable "atlas_region" {
  description = "Atlas name of the GCP region (us-central1 = CENTRAL_US, europe-west1 = WESTERN_EUROPE)"
  type        = string
  default     = "CENTRAL_US"
}

variable "atlas_instance_size" {
  description = "Dedicated tier. M10 is the smallest with point-in-time backups"
  type        = string
  default     = "M10"
}

# ------------------------------------------------------------------ alerts
variable "alert_email" {
  description = "Cloud Monitoring alert recipient; empty disables alerting"
  type        = string
  default     = ""
}

variable "billing_account" {
  description = "Billing account ID for the budget alert; empty disables the budget"
  type        = string
  default     = ""
}

variable "monthly_budget_usd" {
  description = "Monthly budget that triggers alerts at 50/90/100 percent"
  type        = number
  default     = 20
}
