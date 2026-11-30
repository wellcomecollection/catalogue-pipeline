variable "pipeline_date" {
  // namespace for the pipeline services
  type = string
}

variable "graph_date" {
  type        = string
  description = "Graph date identifying the Neptune cluster for this pipeline run."
}

variable "rds_id_minter" {
  type        = string
  description = "Id_minter RDS cluster to use for this pipeline."
}

variable "min_capacity" {
  type    = number
  default = 0
}

variable "max_capacity" {
  type        = number
  default     = 12
  description = "The max capacity of every ECS service will be less than or equal to this value"
}

variable "reindexing_state" {
  type = object({
    listen_to_reindexer = bool
    scale_up_tasks      = bool
    scale_up_matcher_db = bool
  })
}

variable "release_label" {
  type = string
}


variable "elastic" {
  description = "Outputs from the elastic module (indices, API keys, connection details)."
  type        = any
}

variable "ami_id" {
  type        = string
  description = "AMI to use for the ECS EC2 cluster host"
}

variable "index_dates" {
  type = object({
    source     = string
    identified = string
    merged     = string
    initial    = string
    augmented  = string
    works      = string
    concepts   = string
    images     = string
  })
}

variable "enable_graph_pipeline_schedule" {
  type        = bool
  default     = true
  description = "Whether the scheduled graph-pipeline state machines are enabled. Set to false as a kill-switch to pause all graph pipeline scheduling, e.g. during an incident."
}

variable "enable_image_inferrer_schedule" {
  type        = bool
  default     = true
  description = "Whether the scheduled image-inferrer state machine is enabled. Set to false as a kill-switch to pause scheduled inference, e.g. during an incident or a large reindex."
}

variable "enable_adapter_transformer_trigger" {
  type        = bool
  default     = false
  description = "Whether the EventBridge rule that starts the transformer on <adapter>.adapter.completed events is enabled."
}

variable "enable_folio_transformer" {
  type        = bool
  default     = false
  description = "Whether FOLIO adapter and reindex events start this pipeline's transformer. Only the FOLIO environment sets it, so FOLIO works stay out of production."
}

variable "axiell_collection_path_source" {
  type        = string
  default     = "refno"
  description = "Where the Axiell transformer builds the collection path from: \"refno\" (Calm RefNo) or \"part_of\" (the parent link exported as MARC 982)."

  validation {
    condition     = contains(["refno", "part_of"], var.axiell_collection_path_source)
    error_message = "axiell_collection_path_source must be \"refno\" or \"part_of\"."
  }
}

variable "disable_calm_transformer_topic_subscriptions" {
  type        = bool
  default     = false
  description = "When true, the calm transformer does not subscribe its input queue to adapter topics in everyday mode."
}

variable "disable_sierra_transformer_topic_subscriptions" {
  type        = bool
  default     = false
  description = "When true, the sierra transformer does not subscribe its input queue to the Sierra adapter topics or the reindex topic. Changes made meanwhile are not replayed when this is turned off; they need a reindex or redrive from the VHS."
}

variable "enable_id_minter_schedule" {
  type        = bool
  default     = false
  description = "Whether the id-minter sweep schedule and its id-generator id-pool top-up schedule are enabled."
}

variable "enable_experimental_merger" {
  type        = bool
  default     = false
  description = "Whether the id-minter also appends each work it mints to the experimental works_identified Iceberg table, and the batch merger matches and merges from that table after each id-minter execution."
}

variable "batch_merger_index_date" {
  type        = string
  default     = null
  description = "The date of the works-denormalised and images-initial indices the batch merger writes to. Set with the elastic_indices variable of the same name."
}

variable "image_inferrer_max_concurrency" {
  type        = number
  default     = 10
  description = <<-EOT
    Single source of truth for image-inference parallelism (when not reindexing). Drives BOTH the
    inferrer EC2 capacity provider's `max_instances` AND the state machine Map's `MaxConcurrency`, so
    the Map can never fan out more concurrent tasks than the ASG can place. Each task fills one
    c5.xlarge (~4096 CPU), so one instance == one task and the two values stay equal. The ASG scales
    to 0 when idle, so this is only a ceiling, not a running cost. (During a full reindex,
    `reindexing_state.scale_up_tasks` overrides both to the larger fixed size.)
  EOT
}

variable "image_inference" {
  type = object({
    feature_source      = optional(string, "sidecar")
    feature_vector_size = optional(number, 4096)
    model_identity      = optional(string, "vgg16")
    use_cache           = optional(bool, false)
  })
  default     = {}
  description = <<-EOT
    How this pipeline date infers image features. `feature_source` is "sidecar" (the VGG16 feature
    inferrer in the task) or "endpoint" (the shared embedding endpoint). `feature_vector_size` is the
    length a feature vector must have to be indexed. `model_identity` names the model the vectors come
    from, and vectors from two identities must never share an index. `use_cache` makes the state
    machine read and write the inference cache.
  EOT

  validation {
    condition     = contains(["sidecar", "endpoint"], var.image_inference.feature_source)
    error_message = "image_inference.feature_source must be \"sidecar\" or \"endpoint\"."
  }

  validation {
    condition = var.image_inference.feature_source != "sidecar" || (
      var.image_inference.feature_vector_size == 4096 && var.image_inference.model_identity == "vgg16"
    )
    error_message = "The sidecar serves VGG16 only, so it needs feature_vector_size 4096 and model_identity \"vgg16\"."
  }

  validation {
    condition     = var.image_inference.feature_source != "endpoint" || var.image_inference.model_identity != "vgg16"
    error_message = "The endpoint feature source needs the model_identity of the model it serves."
  }
}

variable "elastic_vpce_security_group_id" {
  type        = string
  default     = null
  description = "Security group of the Elasticsearch interface endpoint; null uses the hosted PrivateLink group. Set for a serverless project."
}

variable "merger_batch_indexing" {
  type        = bool
  default     = false
  description = "Have the merger index each batch in one call; see the batch_indexing variable of the merger service."
}
