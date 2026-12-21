variable "namespace" {
  description = "Namespace applied to all resource names (matches the Lambda function name)"
  type        = string
  default     = "axiell-folio-sync"
}

variable "repository_url" {
  description = "URL of the shared unified_pipeline_lambda ECR image (the sync step ships inside it)"
  type        = string
}

variable "s3_table_bucket_arns" {
  description = "ARNs of the Axiell adapter S3 Tables buckets the sync reads, live and UAT (bucket scope, not table ARNs); used to scope IAM read access"
  type        = list(string)
}

variable "lambda_timeout_seconds" {
  description = "Lambda timeout in seconds; 300 comfortably handles 200-record windows"
  type        = number
  default     = 300
}

variable "lambda_memory_mb" {
  description = "Lambda memory in MB"
  type        = number
  # Loading the RefCache alone peaks near 870 MB against prod, so anything below
  # about 1 GB is OOM-killed before a record is processed.
  default = 2048
}

variable "event_bus_name" {
  description = "Name of the EventBridge event bus publishing axiell.adapter.completed events"
  type        = string
  default     = "catalogue-pipeline-adapter-event-bus"
}

variable "manifest_bucket_name" {
  description = "S3 bucket name for JSON run report storage."
  type        = string
}

variable "activity_log_table_bucket_name" {
  description = "S3 table bucket for the FOLIO activity log table. Its name is also the default in scripts/axiell_folio_activity_log.py"
  type        = string
  default     = "wellcomecollection-axiell-folio-sync-activity-log"
}

variable "manifest_retention_days" {
  description = "Days to retain manifests in S3 before expiration"
  type        = number
  default     = 90
}

variable "dry_run_default" {
  description = "Default dry_run value for the Lambda. Set to false once validated against FOLIO."
  type        = bool
  default     = true
}

variable "hard_delete_default" {
  description = "Default hard_delete value for the Lambda. When true, superseded GUIDs and Collections tombstones delete their FOLIO records; when false, they are suppressed."
  type        = bool
  default     = false
}

# FOLIO dev server target. Enabling it attaches the Lambda to the VPC and adds a
# second OKAPI SecureString, read only by folio_target="dev" runs.
# See docs/axiell-folio-sync-lambda-dev-instance.md.
variable "folio_dev_target_enabled" {
  description = "Attach the Lambda to the FOLIO dev server's subnets and give it a dev OKAPI parameter. A run opts in with folio_target=\"dev\"."
  type        = bool
  default     = false
}

variable "folio_dev_subnets" {
  description = "Private subnets for the sync Lambda's ENIs when folio_dev_target_enabled is true (the catalogue VPC private subnets, where the FOLIO dev server runs)"
  type        = list(string)
  default     = []
}

variable "folio_dev_security_group_ids" {
  description = "Security groups for the sync Lambda's ENIs when folio_dev_target_enabled is true; must be VPC-scoped to the catalogue VPC"
  type        = list(string)
  default     = []
}

# Off removes the live adapter's trigger, so nothing it harvests is synced. The
# UAT adapter's trigger is not affected.
variable "live_sync_enabled" {
  description = "Trigger the sync from the live Axiell adapter's completed events. False stops live syncs; UAT syncs carry on."
  type        = bool
  default     = true
}

# Sets FOLIO_TARGET, and the target the state machine falls back to. Defaults to
# the test environment until production switch-on, so a run that names no target
# cannot write to production.
variable "folio_default_target" {
  description = "FOLIO instance to use when an event does not specify one: \"prod\" (EBSCO SaaS), \"test\" (the EBSCO test environment) or \"dev\" (the sandbox). \"dev\" falls back to \"test\" unless folio_dev_target_enabled is also set. An unrecognised value fails at runtime in resolve_folio_target."
  type        = string
  default     = "test"
}

# Confines the EventBridge trigger to a daily window. Null leaves it enabled all
# the time, which is what production wants. Set it while the scheduled pipeline
# targets the dev sandbox, so the sync does not run against a stopped instance
# overnight. See trigger_window.tf.
variable "trigger_window" {
  description = "Daily window during which the sync trigger is enabled. Null means always enabled."
  type = object({
    start_expression = string
    stop_expression  = string
    timezone         = string
  })
  default = null
}

variable "alarm_topic_arn" {
  description = "SNS topic the state machine alarms notify: the platform chatbot topic"
  type        = string
}

# Off until Collection Information agree a channel. Set it to a Chatbot SNS
# topic to post a summary of the records each run failed to write.
variable "failure_notifications_enabled" {
  description = "Post the failed-records summary to failure_notification_topic_arn. A flag rather than a null check on the ARN, which is unknown at plan time when the topic is created alongside."
  type        = bool
  default     = false
}

variable "failure_notification_topic_arn" {
  description = "Chatbot SNS topic for the failed-records summary. Used only when failure_notifications_enabled is true."
  type        = string
  default     = null
}

variable "failure_notification_slack_group_id" {
  description = "Slack user group id (S...) the failed-records summary mentions. Null mentions no one."
  type        = string
  default     = null
}

variable "failure_slack_token_parameter_name" {
  description = "SSM SecureString holding the Slack app's bot token (xoxb-...)."
  type        = string
  default     = null
}

variable "failure_slack_token_parameter_arn" {
  description = "ARN of failure_slack_token_parameter_name, which the Lambda is allowed to read."
  type        = string
  default     = null
}

variable "failure_slack_channel_id" {
  description = "Slack channel id the failed-records CSV and HTML page are uploaded to. The bot must be invited to it."
  type        = string
  default     = null
}

variable "max_sync_retries" {
  description = "Maximum number of retry attempts for Lambda invocation in the Step Function"
  type        = number
  default     = 3
}
