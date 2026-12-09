variable "topic_arn" {
  type = string
}

variable "topic_publish_policy" {
  type = string
}

variable "lambda_error_alarm_arn" {
  type = string
}

variable "infra_bucket" {
  type = string
}

# False stops the daily run, which sends windows to the holdings reader
variable "enabled" {
  type = bool
}
