variable "name_prefix" {
  description = "Prefix for every resource name (queue, Lambda, role, API, policy)."
  type        = string
}

variable "region" {
  description = "AWS region the ingress is created in."
  type        = string
}

variable "enabled_repos" {
  description = "owner/repo names the forwarder accepts App-level deliveries for. Deliveries for any other repository are dropped at the edge; the consumer re-checks the same list. Empty disables the edge filter (the consumer still refuses non-enabled repos)."
  type        = list(string)
  default     = []
}

variable "bot_logins" {
  description = "Extra bot logins whose comments the edge drops (the App's own [bot] login is always recognised)."
  type        = list(string)
  default     = []
}

variable "dashboard_bucket" {
  description = "Existing S3 bucket the consumer publishes fleet-status.json and fleet-metrics.json to ([aws] dashboard_bucket in config.toml). Empty grants no S3 access; this module creates no bucket."
  type        = string
  default     = ""
  nullable    = false
}

variable "message_retention_seconds" {
  description = "How long an unconsumed delivery stays in the queue."
  type        = number
  default     = 345600
}

variable "intake_label" {
  description = "The `[intake] label` from config.toml, so the forwarder passes on the event that adds it. Empty (default): no intake label."
  type        = string
  default     = ""
}
