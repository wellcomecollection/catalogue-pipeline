locals {
  state_machine_definition = jsonencode({
    QueryLanguage = "JSONata"
    Comment       = "Axiell to Folio sync: invoke the sync Lambda on adapter completion"
    StartAt       = "Run sync"
    States = {
      "Run sync" = {
        Type     = "Task"
        Resource = "arn:aws:states:::lambda:invoke"
        Arguments = {
          FunctionName = module.sync_lambda.lambda.arn
          # Every field the sync step accepts is mapped through. Anything left
          # out is dropped silently, because Pydantic ignores unknown keys.
          Payload = {
            changeset_ids    = "{% $states.input.detail.changeset_ids %}"
            job_id           = "{% $states.input.detail.job_id %}"
            transformer_type = "{% $exists($states.input.detail.transformer_type) ? $states.input.detail.transformer_type : null %}"
            sample_limit     = "{% $exists($states.input.detail.sample_limit) ? $states.input.detail.sample_limit : null %}"
            # A UAT run (transformer_type "axiell_uat") is passed false, so it
            # writes to the test environment, where the Lambda holds it. Any
            # other run is passed null when the event sets nothing, so the
            # Lambda's DRY_RUN env var (from dry_run_default, kept true) applies.
            # A live run is therefore dry by DRY_RUN as well as by the Lambda's
            # prod check, and stays dry if that check is removed at production
            # switch-on until dry_run_default is changed too.
            dry_run     = "{% $exists($states.input.detail.dry_run) ? $states.input.detail.dry_run : ($states.input.detail.transformer_type = 'axiell_uat' ? false : null) %}"
            hard_delete = "{% $exists($states.input.detail.hard_delete) ? $states.input.detail.hard_delete : null %}"
            # Baked in at apply time rather than read from the Lambda's
            # FOLIO_TARGET, so scheduled runs keep their target even if that env
            # var is changed out of band for hand-driven testing. folio_default_target
            # is the live adapter's target; a run from the UAT adapter
            # (transformer_type "axiell_uat") falls back to "test", and the
            # Lambda holds it there whatever this says.
            folio_target = "{% $exists($states.input.detail.folio_target) ? $states.input.detail.folio_target : ($states.input.detail.transformer_type = 'axiell_uat' ? 'test' : '${local.folio_default_target}') %}"
            # With the Lambda request id, names the attempt in the activity log,
            # so a retry is told apart from the first attempt.
            execution_name = "{% $states.context.Execution.Name %}"
          }
        }
        Output = "{% $states.result.Payload %}"
        Next   = "Success"
        Retry = [
          # A run that hits the Lambda timeout is not retried. Each attempt
          # starts the changeset from the beginning and rewrites the same
          # leading records, so a retry only times out again. Retriers are
          # matched in order, and States.TaskFailed below would otherwise catch
          # it. The execution fails instead. Remove this once large changesets
          # are batched.
          {
            ErrorEquals = ["Sandbox.Timedout"]
            MaxAttempts = 0
          },
          {
            ErrorEquals = [
              "Lambda.ServiceException",
              "Lambda.AWSLambdaException",
              "Lambda.SdkClientException",
              "States.TaskFailed",
            ]
            IntervalSeconds = 2
            MaxAttempts     = var.max_sync_retries
            BackoffRate     = 2.0
          }
        ]
      }
      Success = {
        Type = "Succeed"
      }
    }
  })
}

# IAM role for the state machine
resource "aws_iam_role" "state_machine_role" {
  name = "${var.namespace}-adapter-state-machine-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action    = "sts:AssumeRole"
        Effect    = "Allow"
        Principal = { Service = "states.amazonaws.com" }
      }
    ]
  })
}

data "aws_iam_policy_document" "state_machine" {
  statement {
    effect    = "Allow"
    actions   = ["lambda:InvokeFunction"]
    resources = [module.sync_lambda.lambda.arn, "${module.sync_lambda.lambda.arn}:*"]
  }

  # Log delivery actions operate at the account/service level — must be "*".
  statement {
    effect = "Allow"
    actions = [
      "logs:CreateLogDelivery",
      "logs:GetLogDelivery",
      "logs:UpdateLogDelivery",
      "logs:DeleteLogDelivery",
      "logs:ListLogDeliveries",
      "logs:PutResourcePolicy",
      "logs:DescribeResourcePolicies",
      "logs:DescribeLogGroups",
    ]
    resources = ["*"]
  }

  statement {
    effect    = "Allow"
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = [aws_cloudwatch_log_group.state_machine.arn, "${aws_cloudwatch_log_group.state_machine.arn}:*"]
  }
}

resource "aws_iam_role_policy" "state_machine" {
  name   = "${var.namespace}-adapter-state-machine"
  role   = aws_iam_role.state_machine_role.id
  policy = data.aws_iam_policy_document.state_machine.json
}

# A run that fails or times out writes no report to S3, because the report is
# published when the run finishes, so this log group is the only record of it.
# The Lambda's own logs are forwarded to Elastic and kept a day in CloudWatch.
# 30 days leaves room to notice a failure after a quiet spell.
resource "aws_cloudwatch_log_group" "state_machine" {
  name              = "/aws/stepfunctions/${var.namespace}-adapter-pipeline"
  retention_in_days = 30
}

resource "aws_sfn_state_machine" "state_machine" {
  name       = "${var.namespace}-adapter"
  role_arn   = aws_iam_role.state_machine_role.arn
  definition = local.state_machine_definition

  logging_configuration {
    log_destination        = "${aws_cloudwatch_log_group.state_machine.arn}:*"
    include_execution_data = true
    level                  = "ERROR"
  }
}
