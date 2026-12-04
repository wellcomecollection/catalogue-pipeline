data "aws_s3_object" "package" {
  bucket = var.s3_bucket
  key    = var.s3_key
}

module "lambda_function" {
  source = "git@github.com:wellcomecollection/terraform-aws-lambda.git?ref=v1.1.1"

  description = var.description
  name        = var.name

  s3_bucket         = var.s3_bucket
  s3_key            = var.s3_key
  s3_object_version = data.aws_s3_object.package.version_id

  handler = var.module_name == "" ? "${var.name}.main" : "${var.module_name}.main"
  runtime = var.runtime
  timeout = var.timeout

  memory_size = var.memory_size

  vpc_config = var.vpc_config

  dead_letter_config = {
    target_arn = aws_sqs_queue.lambda_dlq.arn
  }

  environment = {
    variables = var.environment_variables
  }
}

resource "aws_cloudwatch_metric_alarm" "lambda_alarm" {
  alarm_name          = "lambda-${var.name}-errors"
  comparison_operator = "GreaterThanOrEqualToThreshold"
  evaluation_periods  = "1"
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = "60"
  statistic           = "Sum"
  threshold           = "1"

  dimensions = {
    FunctionName = var.name
  }

  alarm_description = "[component=catalogue-graph severity=medium] This metric monitors lambda errors for function: ${var.name}"
  alarm_actions     = [var.alarm_topic_arn]

  # Tags from the alert routing ADR (wellcomecollection/docs adr/alert_routing.md)
  tags = {
    "backplane:component"     = "catalogue-graph"
    "github.com/project-slug" = "wellcomecollection/catalogue-pipeline"
    severity                  = "medium"
  }
}
