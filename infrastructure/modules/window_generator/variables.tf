variable "source_name" {}

variable "window_length_minutes" {}
variable "trigger_interval_minutes" {}

variable "lambda_error_alarm_arn" {}

variable "infra_bucket" {}

# False stops the schedule, so no windows are sent to the readers
variable "enabled" {
  type    = bool
  default = true
}
