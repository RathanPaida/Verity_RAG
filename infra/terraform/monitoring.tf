# SLO-driven alerting (targets in docs/OPERATIONS.md). Created only when alert_email is set.
locals {
  alerting = var.alert_email != "" ? 1 : 0
  channels = google_monitoring_notification_channel.email[*].id
  api_filter = join(" AND ", [
    "resource.type = \"cloud_run_revision\"",
    "resource.labels.service_name = \"${google_cloud_run_v2_service.api.name}\"",
  ])
  services_filter = join(" AND ", [
    "resource.type = \"cloud_run_revision\"",
    "resource.labels.service_name = (\"${google_cloud_run_v2_service.api.name}\" OR \"${google_cloud_run_v2_service.worker.name}\")",
  ])

  # log events that must never happen unnoticed: name -> [event in the JSON logs, what it means]
  events = {
    search_unavailable = [
      "search_unavailable",
      "An Atlas Search index is missing, building or failing. Requests answer 503 instead of scanning the collection. Runbook: docs/OPERATIONS.md#search-unavailable",
    ]
    dependency_unavailable = [
      "dependency_unavailable",
      "MongoDB did not answer. Runbook: docs/OPERATIONS.md#database-unavailable",
    ]
    purge = [
      "purge",
      "A client engagement was deleted. Expected after an offboarding; otherwise check who did it in the audit collection.",
    ]
  }
}

resource "google_monitoring_notification_channel" "email" {
  count        = local.alerting
  display_name = "Verity on-call"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }
}

resource "google_monitoring_alert_policy" "error_rate" {
  count        = local.alerting
  display_name = "Verity API 5xx rate > 5% (10 min)"
  combiner     = "OR"
  conditions {
    display_name = "5xx ratio"
    condition_threshold {
      filter             = "${local.api_filter} AND metric.type = \"run.googleapis.com/request_count\" AND metric.labels.response_code_class = \"5xx\""
      comparison         = "COMPARISON_GT"
      threshold_value    = 0.05
      duration           = "600s"
      denominator_filter = join(" AND ", [local.api_filter, "metric.type = \"run.googleapis.com/request_count\""])
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_RATE"
      }
      denominator_aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_RATE"
      }
    }
  }
  notification_channels = local.channels
  documentation {
    content   = "Runbook: docs/OPERATIONS.md#5xx-spike. Check Logs Explorer for severity>=ERROR grouped by request_id; 502s mean every Gemini model in the fallback chain failed."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "latency" {
  count        = local.alerting
  display_name = "Verity worker p95 latency > 120 s (15 min)"
  combiner     = "OR"
  conditions {
    display_name = "p95 job latency"
    condition_threshold {
      filter          = "resource.type = \"cloud_run_revision\" AND resource.labels.service_name = \"${google_cloud_run_v2_service.worker.name}\" AND metric.type = \"run.googleapis.com/request_latencies\""
      comparison      = "COMPARISON_GT"
      threshold_value = 120000
      duration        = "900s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_PERCENTILE_95"
        cross_series_reducer = "REDUCE_MAX"
      }
    }
  }
  notification_channels = local.channels
  documentation {
    content   = "Runbook: docs/OPERATIONS.md#latency. Usually model rate limiting (429 cooldowns in the logs) or Atlas search latency."
    mime_type = "text/markdown"
  }
}

# jobs wait in the queue when workers are too few, too slow or not starting
resource "google_monitoring_alert_policy" "queue_age" {
  count        = local.alerting
  display_name = "Verity oldest waiting job > 10 min"
  combiner     = "OR"
  conditions {
    display_name = "oldest unacknowledged message"
    condition_threshold {
      filter          = "resource.type = \"pubsub_subscription\" AND resource.labels.subscription_id = \"${google_pubsub_subscription.jobs.name}\" AND metric.type = \"pubsub.googleapis.com/subscription/oldest_unacked_message_age\""
      comparison      = "COMPARISON_GT"
      threshold_value = 600
      duration        = "300s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }
  notification_channels = local.channels
  documentation {
    content   = "Runbook: docs/OPERATIONS.md#job-queue."
    mime_type = "text/markdown"
  }
}

resource "google_monitoring_alert_policy" "dead_letters" {
  count        = local.alerting
  display_name = "Verity job moved to the dead-letter topic"
  combiner     = "OR"
  conditions {
    display_name = "dead letters waiting"
    condition_threshold {
      filter          = "resource.type = \"pubsub_subscription\" AND resource.labels.subscription_id = \"${google_pubsub_subscription.dead_letters.name}\" AND metric.type = \"pubsub.googleapis.com/subscription/num_undelivered_messages\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "60s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }
  notification_channels = local.channels
  documentation {
    content   = "Runbook: docs/OPERATIONS.md#job-queue. Every delivery of this job failed; its document in the `jobs` collection has the last error."
    mime_type = "text/markdown"
  }
}

# ------------------------------------------------------------------ log-based metrics and their alerts
resource "google_logging_metric" "events" {
  for_each = local.events
  name     = "verity/${each.key}"
  filter   = "${local.services_filter} AND jsonPayload.event = \"${each.value[0]}\""
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

resource "google_monitoring_alert_policy" "events" {
  for_each     = local.alerting == 1 ? local.events : {}
  display_name = "Verity ${replace(each.key, "_", " ")}"
  combiner     = "OR"
  conditions {
    display_name = each.key
    condition_threshold {
      filter          = "resource.type = \"cloud_run_revision\" AND metric.type = \"logging.googleapis.com/user/${google_logging_metric.events[each.key].name}\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period     = "60s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
  notification_channels = local.channels
  documentation {
    content   = each.value[1]
    mime_type = "text/markdown"
  }
}

# Answers served by a fallback model (primary quota/overload); spikes precede latency alerts
resource "google_logging_metric" "fallback_served" {
  name   = "verity/llm_fallback_served"
  filter = "${local.services_filter} AND jsonPayload.logger = \"verity.llm\" AND jsonPayload.message =~ \"served by fallback model\""
  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
  }
}

resource "google_billing_budget" "monthly" {
  count           = var.billing_account != "" ? 1 : 0
  billing_account = var.billing_account
  display_name    = "Verity monthly budget (${var.environment})"
  budget_filter {
    projects = ["projects/${local.project_number}"]
  }
  amount {
    specified_amount {
      currency_code = "USD"
      units         = tostring(var.monthly_budget_usd)
    }
  }
  dynamic "threshold_rules" {
    for_each = [0.5, 0.9, 1.0]
    content {
      threshold_percent = threshold_rules.value
    }
  }
}
