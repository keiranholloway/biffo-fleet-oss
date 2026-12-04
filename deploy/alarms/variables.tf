variable "queue_name" {
  description = "Name of the existing event queue to watch (not a URL)."
  type        = string
}

variable "region" {
  description = "AWS region the queue lives in."
  type        = string
}

variable "notification_email" {
  description = "Email address subscribed to the alarm topic. No default: no address is committed."
  type        = string
}
