locals {
  slug = replace(var.name, "_", "-")

  lambda_retry = [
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

  worker_states = merge(
    { (var.worker_state_name) = var.worker_state },
    var.before_partitions_map == null ? {} : {
      (var.before_partitions_map.worker_state_name) = var.before_partitions_map.worker_state
    },
  )

  # State names are unique across the whole definition, so the Map that runs
  # before has its own name for the state that records a failure.
  failure_state_names = {
    for name in keys(local.worker_states) :
    name => name == var.worker_state_name ? "RecordPartitionFailure" : "Record${name}Failure"
  }

  # The inline processor of each Map, by the name of its worker state.
  item_processors = {
    for name, worker_state in local.worker_states : name => {
      ProcessorConfig = { Mode = "INLINE" }
      StartAt         = name
      States = {
        (name) = merge(worker_state, {
          # Record a failed partition (ref + truncated error) and keep the Map running.
          Catch = [
            {
              ErrorEquals = ["States.ALL"]
              Output      = "{% {'partition_failed': true, 's3_uri': $states.input.s3_uri, 'error': $substring($string($states.errorOutput), 0, 1000)} %}"
              Next        = local.failure_state_names[name]
            }
          ]
          End = true
        })
        (local.failure_state_names[name]) = {
          Type = "Pass"
          End  = true
        }
      }
    }
  }

  # Aggregate counts plus the failure records only: keeping every success
  # output would let the Map output grow with partition count towards the
  # 256 KB state limit.
  partition_count        = "$count($states.result)"
  failed_partition_count = "$count($states.result[partition_failed = true])"
  failed_partitions      = "[$states.result[partition_failed = true]]"
  map_summary            = "{'partition_count': ${local.partition_count}, 'failed_partition_count': ${local.failed_partition_count}, 'failed_partitions': ${local.failed_partitions}}"

  # The same summary, with the partitions of the Map that ran before added in.
  combined_summary = "{'partition_count': ${local.partition_count} + $beforePartitions.partition_count, 'failed_partition_count': ${local.failed_partition_count} + $beforePartitions.failed_partition_count, 'failed_partitions': $append($beforePartitions.failed_partitions, ${local.failed_partitions})}"

  # Keeps its summary in a variable and hands the find-work output on to
  # ProcessPartitions.
  before_partitions_states = {
    for before in var.before_partitions_map == null ? [] : [var.before_partitions_map] :
    before.name => {
      Type           = "Map"
      Items          = "{% $states.input.${before.items_key} %}"
      MaxConcurrency = before.max_concurrency
      ItemProcessor  = local.item_processors[before.worker_state_name]
      Assign         = { beforePartitions = "{% ${local.map_summary} %}" }
      Output         = "{% $states.input %}"
      Next           = "ProcessPartitions"
    }
  }

  process_partitions = {
    Type           = "Map"
    Items          = "{% $states.input.partitions %}"
    MaxConcurrency = var.max_concurrency
    ItemProcessor  = local.item_processors[var.worker_state_name]
    Output         = var.before_partitions_map == null ? "{% ${local.map_summary} %}" : "{% ${local.combined_summary} %}"
    Next           = var.after_partitions_state == null ? "CheckPartitionFailures" : var.after_partitions_state.name
  }

  # Runs between the partitions Map and the failure check, and hands the Map output on to the check.
  after_partitions_states = {
    for after in var.after_partitions_state == null ? [] : [var.after_partitions_state] :
    after.name => merge(after.state, {
      Output = "{% $states.input %}"
      Next   = "CheckPartitionFailures"
    })
  }

  # Fail only after every partition has run, so a replay covers just the failed
  # partitions. When tolerated, the Choice is constant-false so the shape stays identical.
  failure_check_states = {
    CheckPartitionFailures = {
      Type = "Choice"
      Choices = [
        {
          Condition = var.tolerate_partition_failures ? "{% false %}" : "{% $states.input.failed_partition_count > 0 %}"
          Next      = "FailPartitions"
        }
      ]
      Default = "Succeeded"
    }
    FailPartitions = {
      Type  = "Fail"
      Error = "PartitionsFailed"
      Cause = "{% $string($states.input.failed_partition_count) & ' of ' & $string($states.input.partition_count) & ' partitions failed; failed_partitions in the Map output has each ref and error' %}"
    }
    Succeeded = {
      Type = "Succeed"
    }
  }

  # The raw invocation payload (scheduled_time, or replay input) goes straight
  # to the find-work Lambda, which owns all input normalisation and guards.
  state_machine_definition = jsonencode({
    QueryLanguage = "JSONata"
    Comment       = var.comment
    StartAt       = "FindWork"
    States = merge(
      {
        FindWork = {
          Type     = "Task"
          Resource = "arn:aws:states:::lambda:invoke"
          Arguments = {
            FunctionName = module.find_work_lambda.lambda_arn
            Payload      = "{% $states.input %}"
          }
          Output = "{% $states.result.Payload %}"
          Retry  = local.lambda_retry
          Next   = var.before_partitions_map == null ? "ProcessPartitions" : var.before_partitions_map.name
        }
        ProcessPartitions = local.process_partitions
      },
      local.before_partitions_states,
      local.after_partitions_states,
      local.failure_check_states
    )
  })
}

module "state_machine" {
  source = "../state_machine"

  name                     = coalesce(var.state_machine_name, "pipeline-${var.pipeline_date}_${var.name}")
  state_machine_definition = local.state_machine_definition

  invokable_lambda_arns = concat([module.find_work_lambda.lambda_arn], var.worker_lambda_arns)

  policies_to_attach = var.state_machine_policies
}

module "state_machine_alarms" {
  source = "../state_machine_alarms"

  state_machine_arn = module.state_machine.state_machine_arn
  alarm_name_prefix = coalesce(var.alarm_name_prefix, local.slug)
  alarm_name_suffix = "-${var.pipeline_date}"

  default_alarm_configuration = {
    alarm_actions = [var.alarm_topic_arn]
  }
}
