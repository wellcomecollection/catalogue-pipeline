variable "name" {
  type        = string
  description = "Underscored service name, e.g. `image_inferrer`. Names the state machine (`pipeline-<date>_<name>`); the hyphenated form names the schedule and scheduler role."
}

variable "pipeline_date" {
  type = string
}

variable "comment" {
  type        = string
  description = "Comment on the rendered state machine definition."
}

variable "ecr_repository_name" {
  type        = string
  description = "ECR repository holding the unified pipeline Lambda image the find-work Lambda runs from."
}

variable "find_work_lambda" {
  type = object({
    service_name          = string
    description           = string
    command               = list(string)
    memory_size           = optional(number, 1024)
    timeout               = optional(number, 300)
    environment_variables = optional(map(string), {})
  })
  description = "The work-discovery Lambda: an entrypoint in the unified pipeline image that scans for ids in scope and partitions them to S3."
}

variable "vpc_config" {
  type = object({
    subnet_ids         = list(string)
    security_group_ids = list(string)
  })
}

variable "find_work_read_policy_json" {
  type        = string
  description = "IAM policy for what the find-work Lambda reads: ES credentials, or Iceberg tables for an Iceberg planner."
}

variable "partition_s3_arns" {
  type        = list(string)
  description = "S3 object ARNs the find-work Lambda writes partition files to."
}

variable "max_concurrency" {
  type        = number
  description = "Map MaxConcurrency: the work-in-progress ceiling. Pin to the worker's real capacity (ASG instances, DB connection budget)."
}

variable "worker_state_name" {
  type        = string
  description = "Name of the injected worker state."
}

variable "worker_state" {
  type        = any
  description = "ASL Task state that processes one partition ref, passed without Catch or End (the module appends both)."
}

variable "before_partitions_map" {
  type = object({
    name              = string
    items_key         = string
    max_concurrency   = number
    worker_state_name = string
    worker_state      = any
  })
  default     = null
  description = "Optional Map that runs before the partitions Map, over the partition refs under `items_key` of the find-work output. `worker_state` is an ASL Task state passed without Catch or End (the module appends both). Its failed partitions count towards the failure check."
}

variable "after_partitions_state" {
  type = object({
    name  = string
    state = any
  })
  default     = null
  description = "Optional ASL Task state that runs once every partition has finished, whether or not any failed, passed without Output or Next (the module sets both). If it fails, the execution fails."
}

variable "worker_lambda_arns" {
  type        = list(string)
  default     = []
  description = "Lambda ARNs the state machine invokes, as workers or as the state after the partitions (empty for ECS-based workers)."
}

variable "state_machine_policies" {
  type        = map(string)
  default     = {}
  description = "Extra IAM policy documents to attach to the state machine role (e.g. runTask on the worker's ECS task)."
}

variable "tolerate_partition_failures" {
  type        = bool
  description = "Tolerate failed partitions. Only safe when a later window re-covers the same records; otherwise the execution fails once every partition has finished."
}

variable "schedule" {
  type = object({
    cron    = string
    enabled = bool
  })
  default     = null
  description = "Run on a schedule. Leave null for a state machine started by EventBridge rules or by hand."
}

variable "state_machine_name" {
  type        = string
  default     = null
  description = "Overrides the default `pipeline-<date>_<name>`, for a service adopting the module under an existing name."
}

variable "alarm_name_prefix" {
  type        = string
  default     = null
  description = "Defaults to the hyphenated service name; set only when the alarm naming must differ from it."
}

variable "alarm_topic_arn" {
  type = string
}
