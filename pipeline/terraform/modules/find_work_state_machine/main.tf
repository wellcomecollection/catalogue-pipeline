# A scan-and-fan-out state machine, started on a schedule or by EventBridge rules:
#   FindWork (Lambda: parse the input, find the ids in scope, partition to S3)
#     -> ProcessPartitions (Map: one worker per partition ref, bounded by max_concurrency)
#       -> an optional state that runs once every partition has finished
#
# The find-work Lambda only discovers and slices; the injected worker state
# does the long-running processing, one bounded partition at a time.

module "find_work_lambda" {
  source = "../pipeline_lambda"

  service_name = var.find_work_lambda.service_name
  description  = var.find_work_lambda.description

  pipeline_date       = var.pipeline_date
  ecr_repository_name = var.ecr_repository_name

  image_config = {
    command = var.find_work_lambda.command
  }

  memory_size = var.find_work_lambda.memory_size
  timeout     = var.find_work_lambda.timeout

  environment_variables = var.find_work_lambda.environment_variables

  vpc_config = var.vpc_config
}

# ES credentials or Iceberg tables, depending on where the planner lists ids.
resource "aws_iam_role_policy" "find_work_read" {
  role   = module.find_work_lambda.lambda_role_name
  policy = var.find_work_read_policy_json
}

moved {
  from = aws_iam_role_policy.find_work_secret_read
  to   = aws_iam_role_policy.find_work_read
}

# find_work writes each partition's ids to S3 (pass-by-reference) so the state
# machine Map payload stays small; each worker reads its partition back.
data "aws_iam_policy_document" "find_work_s3_write" {
  statement {
    effect    = "Allow"
    actions   = ["s3:PutObject"]
    resources = var.partition_s3_arns
  }
}

resource "aws_iam_role_policy" "find_work_s3_write" {
  role   = module.find_work_lambda.lambda_role_name
  policy = data.aws_iam_policy_document.find_work_s3_write.json
}
