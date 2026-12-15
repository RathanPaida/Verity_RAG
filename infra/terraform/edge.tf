# The way in for people: HTTPS load balancer -> Cloud Armor -> Identity-Aware Proxy -> verity-api.
# Created when var.domain is set. IAP signs every request with the verified user; the API checks that signature
# (verity/auth.py) and then its own list of who may see which engagement.

resource "google_compute_global_address" "edge" {
  count      = local.edge
  name       = "verity-edge"
  depends_on = [google_project_service.apis]
}

resource "google_compute_managed_ssl_certificate" "edge" {
  count = local.edge
  name  = "verity-edge"
  managed {
    domains = [var.domain]
  }
}

resource "google_compute_region_network_endpoint_group" "api" {
  count                 = local.edge
  name                  = "verity-api"
  region                = var.region
  network_endpoint_type = "SERVERLESS"
  cloud_run {
    service = "verity-api" # by name: the service itself needs this backend's ID for its IAP audience
  }
  depends_on = [google_project_service.apis]
}

resource "google_compute_security_policy" "edge" {
  count       = local.edge
  name        = "verity-edge"
  description = "Per-address throttling in front of sign-in; per-user limits are enforced by the API"

  rule {
    priority = 1000
    action   = "throttle"
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    rate_limit_options {
      conform_action = "allow"
      exceed_action  = "deny(429)"
      enforce_on_key = "IP"
      rate_limit_threshold {
        count        = 600
        interval_sec = 60
      }
    }
  }

  # Preview only: clients upload postmortems and security reviews, which quote attack strings. Read the preview
  # hits in the logs before enforcing any of these.
  dynamic "rule" {
    for_each = { 2000 = "sqli-v33-stable", 2001 = "xss-v33-stable", 2002 = "lfi-v33-stable", 2003 = "rce-v33-stable" }
    content {
      priority = rule.key
      action   = "deny(403)"
      preview  = true
      match {
        expr {
          expression = "evaluatePreconfiguredWaf('${rule.value}', {'sensitivity': 1})"
        }
      }
    }
  }

  rule {
    priority = 2147483647
    action   = "allow"
    match {
      versioned_expr = "SRC_IPS_V1"
      config {
        src_ip_ranges = ["*"]
      }
    }
    description = "default"
  }
}

resource "google_compute_backend_service" "api" {
  count                 = local.edge
  name                  = "verity-api"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  protocol              = "HTTPS"
  security_policy       = google_compute_security_policy.edge[0].id
  backend {
    group = google_compute_region_network_endpoint_group.api[0].id
  }
  iap {
    enabled = true # Google-managed OAuth client
  }
  log_config {
    enable      = true
    sample_rate = 1.0
  }
}

# who may sign in at all; what they see inside is decided per engagement
resource "google_iap_web_backend_service_iam_member" "users" {
  for_each            = local.edge == 1 ? toset(var.iap_members) : toset([])
  web_backend_service = google_compute_backend_service.api[0].name
  role                = "roles/iap.httpsResourceAccessor"
  member              = each.value
}

# IAP calls Cloud Run as its own service agent
resource "google_project_service_identity" "iap" {
  provider = google-beta
  count    = local.edge
  project  = var.project_id
  service  = "iap.googleapis.com"
}

resource "google_cloud_run_v2_service_iam_member" "iap_invoker" {
  count    = local.edge
  name     = google_cloud_run_v2_service.api.name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_project_service_identity.iap[0].email}"
}

resource "google_compute_url_map" "edge" {
  count           = local.edge
  name            = "verity-edge"
  default_service = google_compute_backend_service.api[0].id
}

resource "google_compute_ssl_policy" "edge" {
  count           = local.edge
  name            = "verity-edge"
  profile         = "MODERN"
  min_tls_version = "TLS_1_2"
}

resource "google_compute_target_https_proxy" "edge" {
  count            = local.edge
  name             = "verity-edge"
  url_map          = google_compute_url_map.edge[0].id
  ssl_certificates = [google_compute_managed_ssl_certificate.edge[0].id]
  ssl_policy       = google_compute_ssl_policy.edge[0].id
}

resource "google_compute_global_forwarding_rule" "https" {
  count                 = local.edge
  name                  = "verity-edge-https"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.edge[0].id
  port_range            = "443"
  target                = google_compute_target_https_proxy.edge[0].id
}

# http:// only redirects
resource "google_compute_url_map" "redirect" {
  count = local.edge
  name  = "verity-edge-redirect"
  default_url_redirect {
    https_redirect = true
    strip_query    = false
  }
}

resource "google_compute_target_http_proxy" "redirect" {
  count   = local.edge
  name    = "verity-edge-redirect"
  url_map = google_compute_url_map.redirect[0].id
}

resource "google_compute_global_forwarding_rule" "http" {
  count                 = local.edge
  name                  = "verity-edge-http"
  load_balancing_scheme = "EXTERNAL_MANAGED"
  ip_address            = google_compute_global_address.edge[0].id
  port_range            = "80"
  target                = google_compute_target_http_proxy.redirect[0].id
}
