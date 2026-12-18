# The EC2 task (Python inference_manager and the inferrer sidecars it calls) that the
# image-inferrer state machine launches via runTask.waitForTaskToken.

data "aws_caller_identity" "current" {}

data "aws_ecr_repository" "unified_pipeline_task" {
  name = "uk.ac.wellcome/unified_pipeline_task"
}

locals {
  inference_manager_container_name = "inference-manager-${var.pipeline_date}"
  secrets_manager_prefix           = "arn:aws:secretsmanager:eu-west-1:${data.aws_caller_identity.current.account_id}:secret"

  feature_inferrer_port      = 3141
  palette_inferrer_port      = 3142
  aspect_ratio_inferrer_port = 3143
  shared_storage_name        = "shared_storage"
  shared_storage_path        = "/data"

  # This is the CPU/memory available on an ECS instance which isn't running
  # any tasks.  You can find it in the ECS console, in the list of
  # capacity providers.
  base_2x_total_cpu = 8192
  base_1x_total_cpu = 4096

  base_2x_total_memory = 14336
  base_1x_total_memory = 7168

  base_manager_memory      = 2048
  base_manager_cpu         = 1024
  base_aspect_ratio_cpu    = 2048
  base_aspect_ratio_memory = 2048
  base_palette_memory      = 2048

  # When we're not reindexing, we halve the size of these tasks, because
  # they won't be getting as many updates.
  total_cpu           = var.reindexing_state.scale_up_tasks ? local.base_2x_total_cpu : local.base_1x_total_cpu
  total_memory        = var.reindexing_state.scale_up_tasks ? local.base_2x_total_memory : local.base_1x_total_memory
  manager_memory      = var.reindexing_state.scale_up_tasks ? local.base_manager_memory : floor(local.base_manager_memory / 2)
  manager_cpu         = var.reindexing_state.scale_up_tasks ? local.base_manager_cpu : floor(local.base_manager_cpu / 2)
  aspect_ratio_cpu    = var.reindexing_state.scale_up_tasks ? local.base_aspect_ratio_cpu : floor(local.base_aspect_ratio_cpu / 2)
  aspect_ratio_memory = var.reindexing_state.scale_up_tasks ? local.base_aspect_ratio_memory : floor(local.base_aspect_ratio_memory / 2)
  # The palette inferrer peaks at ~300 MB while the feature inferrer (VGG-19)
  # was OOM-killed at an even half-share, so the feature inferrer gets the rest.
  palette_inferrer_memory = var.reindexing_state.scale_up_tasks ? local.base_palette_memory : floor(local.base_palette_memory / 2)

  log_router_memory = 50

  inferrer_cpu            = floor(0.5 * (local.total_cpu - local.manager_cpu - local.aspect_ratio_cpu))
  feature_inferrer_memory = local.total_memory - local.manager_memory - local.aspect_ratio_memory - local.palette_inferrer_memory - local.log_router_memory

  # A sidecar's CPU and memory go to the manager when the manager runs its inferrer.
  in_process_sidecars = concat(
    var.image_inference.aspect_ratio_in_process ? ["aspect_ratio_inferrer"] : [],
    var.image_inference.palette_in_process ? ["palette_inferrer"] : [],
  )
  in_process_cpu = sum([
    var.image_inference.aspect_ratio_in_process ? local.aspect_ratio_cpu : 0,
    var.image_inference.palette_in_process ? local.inferrer_cpu : 0,
  ])
  in_process_memory = sum([
    var.image_inference.aspect_ratio_in_process ? local.aspect_ratio_memory : 0,
    var.image_inference.palette_in_process ? local.palette_inferrer_memory : 0,
  ])

  uses_embedding_endpoint = var.image_inference.embedding_endpoint_name != null
  # The task has no sidecar for an inferrer the manager runs itself, or for features
  # that come from the embedding endpoint.
  absent_sidecars = concat(
    local.in_process_sidecars,
    local.uses_embedding_endpoint ? ["feature_inferrer"] : [],
  )

  # Read by both the find work Lambda and the inference manager.
  image_inference_env_vars = merge({
    IMAGE_ASPECT_RATIO_IN_PROCESS = tostring(var.image_inference.aspect_ratio_in_process)
    IMAGE_PALETTE_IN_PROCESS      = tostring(var.image_inference.palette_in_process)
    IMAGE_USE_CACHE               = tostring(var.image_inference.use_cache)
    IMAGE_MODEL_IDENTITY          = var.image_inference.model_identity
    IMAGE_PALETTE_ENCODER_VERSION = var.image_inference.palette_encoder_version
    IMAGE_FEATURE_VECTOR_SIZE     = tostring(var.image_inference.feature_vector_size)
    }, local.uses_embedding_endpoint ? {
    IMAGE_EMBEDDING_ENDPOINT_NAME = var.image_inference.embedding_endpoint_name
  } : {})
}

module "inference_manager_ecs_task" {
  source    = "../inferrer_ecs_task"
  task_name = local.inference_manager_container_name

  manager_image  = "${data.aws_ecr_repository.unified_pipeline_task.repository_url}:env.${var.pipeline_date}"
  manager_cpu    = local.manager_cpu + local.in_process_cpu
  manager_memory = local.manager_memory + local.in_process_memory

  manager_env_vars = merge({
    FEATURE_INFERRER_HOST      = "localhost"
    FEATURE_INFERRER_PORT      = local.feature_inferrer_port
    PALETTE_INFERRER_HOST      = "localhost"
    PALETTE_INFERRER_PORT      = local.palette_inferrer_port
    ASPECT_RATIO_INFERRER_HOST = "localhost"
    ASPECT_RATIO_INFERRER_PORT = local.aspect_ratio_inferrer_port
    IMAGES_ROOT                = local.shared_storage_path
  }, local.image_inference_env_vars)

  manager_mount_points = [
    {
      containerPath = local.shared_storage_path
      sourceVolume  = local.shared_storage_name
    }
  ]

  volumes = [
    {
      name      = local.shared_storage_name
      host_path = null
    }
  ]

  apps = { for name, app in {
    feature_inferrer = {
      image           = local.feature_inferrer_image
      cpu             = local.inferrer_cpu
      memory          = local.feature_inferrer_memory
      env_vars        = { PORT = local.feature_inferrer_port }
      secret_env_vars = {}
      mount_points = [
        { containerPath = local.shared_storage_path, sourceVolume = local.shared_storage_name }
      ]
      healthcheck = {
        command     = ["CMD-SHELL", "curl -f http://localhost:${local.feature_inferrer_port}/healthcheck"]
        interval    = 30
        retries     = 3
        startPeriod = 30
        timeout     = 5
      }
    }
    palette_inferrer = {
      image           = local.palette_inferrer_image
      cpu             = local.inferrer_cpu
      memory          = local.palette_inferrer_memory
      env_vars        = { PORT = local.palette_inferrer_port }
      secret_env_vars = {}
      mount_points = [
        { containerPath = local.shared_storage_path, sourceVolume = local.shared_storage_name }
      ]
      healthcheck = {
        command     = ["CMD-SHELL", "curl -f http://localhost:${local.palette_inferrer_port}/healthcheck"]
        interval    = 30
        retries     = 3
        startPeriod = 30
        timeout     = 5
      }
    }
    aspect_ratio_inferrer = {
      image           = local.aspect_ratio_inferrer_image
      cpu             = local.aspect_ratio_cpu
      memory          = local.aspect_ratio_memory
      env_vars        = { PORT = local.aspect_ratio_inferrer_port }
      secret_env_vars = {}
      mount_points = [
        { containerPath = local.shared_storage_path, sourceVolume = local.shared_storage_name }
      ]
      healthcheck = {
        command     = ["CMD-SHELL", "curl -f http://localhost:${local.aspect_ratio_inferrer_port}/healthcheck"]
        interval    = 30
        retries     = 3
        startPeriod = 30
        timeout     = 5
      }
    }
  } : name => app if !contains(local.absent_sidecars, name) }
}

# Allow the task to report success/failure back to the state machine.
data "aws_iam_policy_document" "inference_manager_task_token" {
  statement {
    effect  = "Allow"
    actions = ["states:SendTaskSuccess", "states:SendTaskFailure", "states:SendTaskHeartbeat"]
    resources = [
      module.image_inferrer.state_machine_arn,
    ]
  }
}

resource "aws_iam_role_policy" "inference_manager_task_token" {
  role   = module.inference_manager_ecs_task.task_role_name
  policy = data.aws_iam_policy_document.inference_manager_task_token.json
}

# The Python manager reads ES credentials from Secrets Manager at runtime
# (catalogue_graph `get_secret`), so the task role needs read access to the
# pipeline-storage secrets (the Scala manager used injected env vars instead).
data "aws_iam_policy_document" "inference_manager_pipeline_storage_secret_read" {
  statement {
    effect  = "Allow"
    actions = ["secretsmanager:GetSecretValue"]
    resources = [
      "${local.secrets_manager_prefix}:elasticsearch/pipeline_storage_${var.pipeline_date}/*",
    ]
  }
}

resource "aws_iam_role_policy" "inference_manager_secret_read" {
  role   = module.inference_manager_ecs_task.task_role_name
  policy = data.aws_iam_policy_document.inference_manager_pipeline_storage_secret_read.json
}

# The ARN of the role in the Machine Learning account that may call the image embedding
# endpoints. The parameter is created by hand, to keep that account's id out of this repo.
data "aws_ssm_parameter" "image_embedder_invoke_role_arn" {
  count = local.uses_embedding_endpoint ? 1 : 0
  name  = "/catalogue_pipeline/image_embedder/invoke_role_arn"
}

# The task reads the ARN and calls the endpoint as that role.
data "aws_iam_policy_document" "inference_manager_image_embedder_invoke" {
  count = local.uses_embedding_endpoint ? 1 : 0

  statement {
    effect    = "Allow"
    actions   = ["ssm:GetParameter"]
    resources = [data.aws_ssm_parameter.image_embedder_invoke_role_arn[0].arn]
  }

  statement {
    effect    = "Allow"
    actions   = ["sts:AssumeRole"]
    resources = [data.aws_ssm_parameter.image_embedder_invoke_role_arn[0].value]
  }
}

resource "aws_iam_role_policy" "inference_manager_image_embedder_invoke" {
  count  = local.uses_embedding_endpoint ? 1 : 0
  role   = module.inference_manager_ecs_task.task_role_name
  policy = data.aws_iam_policy_document.inference_manager_image_embedder_invoke[0].json
}

# Each task reads its partition (image ids written by find_work) from S3.
data "aws_iam_policy_document" "inference_manager_s3_read" {
  statement {
    effect  = "Allow"
    actions = ["s3:GetObject"]
    resources = [
      "arn:aws:s3:::wellcomecollection-catalogue-graph/graph-*/*/inferrer/*"
    ]
  }
}

resource "aws_iam_role_policy" "inference_manager_s3_read" {
  role   = module.inference_manager_ecs_task.task_role_name
  policy = data.aws_iam_policy_document.inference_manager_s3_read.json
}

# With the cache in use, each task stages its cache rows in S3 for the commit step.
data "aws_iam_policy_document" "inference_manager_staging_write" {
  statement {
    effect = "Allow"
    # The files are written by multipart upload, which a failed write aborts.
    actions = ["s3:PutObject", "s3:AbortMultipartUpload"]
    resources = [
      "arn:aws:s3:::wellcomecollection-catalogue-graph/graph-*/pipeline-${var.pipeline_date}/inferrer/staged/*"
    ]
  }
}

resource "aws_iam_role_policy" "inference_manager_staging_write" {
  count  = var.image_inference.use_cache ? 1 : 0
  role   = module.inference_manager_ecs_task.task_role_name
  policy = data.aws_iam_policy_document.inference_manager_staging_write.json
}

# The task publishes augmented_count, download_failure_count and failure_count metrics.
data "aws_iam_policy_document" "inference_manager_cloudwatch_write" {
  statement {
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]

    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["catalogue_graph_pipeline"]
    }
  }
}

resource "aws_iam_role_policy" "inference_manager_cloudwatch_write" {
  role   = module.inference_manager_ecs_task.task_role_name
  policy = data.aws_iam_policy_document.inference_manager_cloudwatch_write.json
}

# Skipped downloads succeed the task, so the state machine alarm cannot see
# them; alarm on the metric instead.
resource "aws_cloudwatch_metric_alarm" "image_inferrer_download_failures" {
  alarm_name          = "image-inferrer-download-failures-${var.pipeline_date}"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "download_failure_count"
  namespace           = "catalogue_graph_pipeline"
  period              = 300
  statistic           = "Sum"
  threshold           = 0
  alarm_description   = "[component=catalogue-graph severity=medium] The image inferrer skipped images whose assets permanently failed to download"

  dimensions = {
    pipeline_date = var.pipeline_date
    pipeline_step = "inference_manager"
  }

  alarm_actions = [local.monitoring_infra["chatbot_topic_arn"]]

  tags = {
    "backplane:component"     = "catalogue-graph"
    "github.com/project-slug" = "wellcomecollection/catalogue-pipeline"
    severity                  = "medium"
  }
}
