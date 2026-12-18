# Scheduled image inference on the shared find_work_state_machine module:
# FindWork partitions the images modified in the window, and each partition
# runs as an EC2 inference task (runTask.waitForTaskToken). With the inference
# cache in use, images whose inferred data is cached are copied from it first.
#
# This is the sole image inferrer; it replaced the retired SQS-driven Scala
# service. (The unified_pipeline_lambda ECR data source is declared in locals.tf.)

locals {
  # Outer bound on the whole state. Liveness is the heartbeat's job.
  inference_task_token_timeout_seconds = 3 * 60 * 60 # 3 hours

  # These tasks launch on an EC2 capacity provider running at min=0, so they wait
  # far longer than a Fargate task before they can beat. See modules/task_token_timing.
  inference_task_token_heartbeat_seconds = module.task_token_timing.ec2_capacity_provider_heartbeat_seconds

  # Retry transient ECS infrastructure errors only. Application failures (e.g. a
  # poisoned-doc error) are intentionally NOT retried so they surface promptly.
  inference_ecs_retry = [
    # Placement contention: concurrent runTask calls race for instances
    # (`Insufficient CPU available`) or hit an ASG still scaling up, so retry
    # generously (long enough to outlast an in-flight task) rather than abort.
    {
      ErrorEquals     = ["ECS.AmazonECSException"]
      IntervalSeconds = 15
      MaxAttempts     = 12
      BackoffRate     = 2.0
      MaxDelaySeconds = 60
      JitterStrategy  = "FULL"
    },
    {
      # ErrorEquals is an exact, case-sensitive match, so the prefix is ECS., not Ecs.
      ErrorEquals = [
        "ECS.ServerException",
        "ECS.ThrottlingException",
        "ECS.TaskFailedToStartException",
        "ECS.CannotPullContainerErrorException",
        "ECS.ContainerRuntimeTimeoutErrorException",
      ]
      IntervalSeconds = 5
      MaxAttempts     = 3
      BackoffRate     = 2.0
      JitterStrategy  = "FULL"
    }
  ]

  inference_lambda_retry = [
    {
      ErrorEquals = [
        "Lambda.ServiceException",
        "Lambda.AWSLambdaException",
        "Lambda.SdkClientException",
        "Lambda.TooManyRequestsException",
      ]
      IntervalSeconds = 2
      MaxAttempts     = 3
      BackoffRate     = 2.0
    }
  ]
}

module "image_inferrer" {
  source = "../find_work_state_machine"

  name          = "image_inferrer"
  pipeline_date = var.pipeline_date
  comment       = "Find images modified within the window and augment them with inferred data."

  ecr_repository_name = data.aws_ecr_repository.unified_pipeline_lambda.name

  find_work_lambda = {
    service_name = "image-inference-find-work"
    description  = "Finds images needing inference within a time window and partitions them for the image-inferrer state machine."
    command      = ["inferrer.steps.find_work.lambda_handler"]
    memory_size  = 1024
    timeout      = 300 # 5 minutes
    environment_variables = merge(
      {
        PIPELINE_DATE        = var.pipeline_date
        GRAPH_DATE           = var.graph_date
        INDEX_DATE_INITIAL   = var.index_dates.initial
        INDEX_DATE_AUGMENTED = var.index_dates.augmented
        S3_TABLES_BUCKET     = local.infra_critical.catalogue_pipeline_table_bucket_name
      },
      local.image_inference_env_vars,
    )
  }

  vpc_config = {
    subnet_ids = local.network_config.subnets
    security_group_ids = [
      local.network_config.ec_privatelink_security_group_id,
      aws_security_group.egress.id,
    ]
  }

  find_work_read_policy_json = data.aws_iam_policy_document.inference_find_work_read.json

  partition_s3_arns = [
    "arn:aws:s3:::wellcomecollection-catalogue-graph/graph-*/*/inferrer/*"
  ]

  # Matches the inferrer ASG max_instances (local.inference_max_concurrency)
  # so the Map never fans out more tasks than the capacity provider can place.
  max_concurrency = local.inference_max_concurrency

  # A failed partition fails the execution after every partition has run, so
  # that it alarms and the partition can be replayed. An image whose asset
  # cannot be downloaded does not fail its partition. It is skipped, counted
  # and covered by the download_failure_count alarm.
  tolerate_partition_failures = false

  worker_state_name = "RunInferenceTask"
  worker_state = {
    Type             = "Task"
    Resource         = "arn:aws:states:::ecs:runTask.waitForTaskToken"
    TimeoutSeconds   = local.inference_task_token_timeout_seconds
    HeartbeatSeconds = local.inference_task_token_heartbeat_seconds
    Retry            = local.inference_ecs_retry
    Arguments = {
      Cluster        = aws_ecs_cluster.cluster.arn
      TaskDefinition = module.inference_manager_ecs_task.task_definition_arn
      CapacityProviderStrategy = [
        {
          CapacityProvider = module.inference_capacity_provider.name
          Weight           = 1
        }
      ]
      NetworkConfiguration = {
        AwsvpcConfiguration = {
          AssignPublicIp = "DISABLED"
          Subnets        = local.network_config.subnets
          SecurityGroups = concat(
            local.network_config.ecs_privatelink_security_group_ids,
            [aws_security_group.egress.id],
            # The embedding endpoint is called through an interface endpoint
            local.uses_embedding_endpoint ? [local.infra_critical["sagemaker_runtime_vpce_security_group_id"]] : [],
          )
        }
      }
      Overrides = {
        ContainerOverrides = [
          {
            Name = local.inference_manager_container_name
            Command = [
              "/app/src/inferrer/steps/inference_manager.py",
              "--event", "{% $string($states.input) %}",
              "--task-token", "{% $states.context.Task.Token %}",
            ]
          }
        ]
      }
    }
  }

  # With the cache in use, the images whose inferred data is cached are copied
  # from the cache before the inference tasks run.
  before_partitions_map = var.image_inference.use_cache ? {
    name              = "CopyFromCache"
    items_key         = "copy_partitions"
    max_concurrency   = 5
    worker_state_name = "CopyPartitionFromCache"
    worker_state = {
      Type     = "Task"
      Resource = "arn:aws:states:::lambda:invoke"
      Arguments = {
        FunctionName = module.inference_cache_copy_lambda[0].lambda_arn
        Payload      = "{% $states.input %}"
      }
      # The Map output holds the result of every partition, and a full invoke
      # response for each could pass the 256 KB state limit.
      Output = {}
      Retry = concat(local.inference_lambda_retry, [
        # Timeouts, OOM and crashes. Copying a partition again is idempotent.
        {
          ErrorEquals     = ["Lambda.Unknown", "Sandbox.Timedout"]
          IntervalSeconds = 5
          MaxAttempts     = 1
        }
      ])
    }
  } : null

  # With the cache in use, the rows the tasks staged are appended to the cache
  # tables once every partition has finished.
  after_partitions_state = var.image_inference.use_cache ? {
    name = "CommitToCache"
    state = {
      Type     = "Task"
      Resource = "arn:aws:states:::lambda:invoke"
      Arguments = {
        FunctionName = module.inference_cache_commit_lambda[0].lambda_arn
      }
      Retry = local.inference_lambda_retry
    }
  } : null

  worker_lambda_arns = concat(
    module.inference_cache_copy_lambda[*].lambda_arn,
    module.inference_cache_commit_lambda[*].lambda_arn,
  )

  state_machine_policies = {
    "inference_manager_ecs_task_invoke_policy" = module.inference_manager_ecs_task.invoke_policy_document
  }

  schedule = {
    cron    = "cron(0,15,30,45 * * * ? *)"
    enabled = var.enable_image_inferrer_schedule
  }

  alarm_topic_arn = local.monitoring_infra["chatbot_topic_arn"]
}

# With the cache in use, find work also reads the cache tables and publishes
# its hit and miss counts.
data "aws_iam_policy_document" "inference_find_work_read" {
  source_policy_documents = concat(
    [data.aws_iam_policy_document.inference_manager_pipeline_storage_secret_read.json],
    var.image_inference.use_cache ? [
      data.aws_iam_policy_document.inference_cache_read.json,
      data.aws_iam_policy_document.inference_manager_cloudwatch_write.json,
    ] : [],
  )
}

# Keep pre-module resources updating in place; removable once every stack
# using this module has applied.

moved {
  from = module.inference_find_work_lambda
  to   = module.image_inferrer.module.find_work_lambda
}

moved {
  from = aws_iam_role_policy.inference_find_work_secret_read
  to   = module.image_inferrer.aws_iam_role_policy.find_work_secret_read
}

moved {
  from = aws_iam_role_policy.inference_find_work_s3_write
  to   = module.image_inferrer.aws_iam_role_policy.find_work_s3_write
}

moved {
  from = module.image_inferrer_state_machine
  to   = module.image_inferrer.module.state_machine
}

moved {
  from = module.image_inferrer_state_machine_alarms
  to   = module.image_inferrer.module.state_machine_alarms
}

moved {
  from = aws_scheduler_schedule.image_inferrer_schedule
  to   = module.image_inferrer.aws_scheduler_schedule.schedule
}

moved {
  from = aws_iam_role.run_image_inferrer_role
  to   = module.image_inferrer.aws_iam_role.run_state_machine
}

moved {
  from = aws_iam_role_policy.run_image_inferrer_policy
  to   = module.image_inferrer.aws_iam_role_policy.run_state_machine
}

module "task_token_timing" {
  source = "../task_token_timing"
}
