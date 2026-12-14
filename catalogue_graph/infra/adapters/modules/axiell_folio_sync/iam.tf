# The Lambda execution role (and basic-execution logging) is provided by the
# terraform-aws-lambda module; these policies are attached to that role
# (module.sync_lambda.lambda_role), matching the adapter trigger lambdas.

locals {
  s3tables_bucket_arns = [for arn in var.s3_table_bucket_arns : trimsuffix(arn, "/")]
  s3_bucket_arns = [
    for arn in local.s3tables_bucket_arns : "arn:aws:s3:::${split("/", arn)[1]}"
  ]
}

# SSM: read the OKAPI credentials SecureString and decrypt with the default SSM KMS key.
data "aws_kms_alias" "ssm" {
  name = "alias/aws/ssm"
}

data "aws_iam_policy_document" "sync_ssm_read" {
  statement {
    effect  = "Allow"
    actions = ["ssm:GetParameter"]
    resources = concat(
      [
        aws_ssm_parameter.okapi_credentials.arn,
        aws_ssm_parameter.okapi_credentials_test.arn,
      ],
      aws_ssm_parameter.okapi_credentials_dev[*].arn,
      # The Slack bot token, for uploading the failed-records CSV and HTML page.
      local.failure_slack_upload_enabled ? [var.failure_slack_token_parameter_arn] : [],
    )
  }
  statement {
    effect    = "Allow"
    actions   = ["kms:Decrypt"]
    resources = [data.aws_kms_alias.ssm.target_key_arn]
  }
}

resource "aws_iam_role_policy" "sync_ssm_read" {
  name   = "${var.namespace}-adapter-ssm-read"
  role   = module.sync_lambda.lambda_role.name
  policy = data.aws_iam_policy_document.sync_ssm_read.json
}

# CloudWatch: put custom metrics, scoped to the namespace the report actually
# publishes to (AxiellFolioSyncReport.metric_namespace). The condition only bites
# on live runs, because dry runs skip metric publishing entirely.
data "aws_iam_policy_document" "sync_cloudwatch" {
  statement {
    effect    = "Allow"
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = ["catalogue_adapters"]
    }
  }
}

resource "aws_iam_role_policy" "sync_cloudwatch" {
  name   = "${var.namespace}-adapter-cloudwatch"
  role   = module.sync_lambda.lambda_role.name
  policy = data.aws_iam_policy_document.sync_cloudwatch.json
}

# SNS: post the failed-records summary, only when it is enabled.
data "aws_iam_policy_document" "sync_failure_notification" {
  count = var.failure_notifications_enabled ? 1 : 0

  statement {
    effect    = "Allow"
    actions   = ["sns:Publish"]
    resources = [var.failure_notification_topic_arn]
  }
}

resource "aws_iam_role_policy" "sync_failure_notification" {
  count = var.failure_notifications_enabled ? 1 : 0

  name   = "${var.namespace}-adapter-failure-notification"
  role   = module.sync_lambda.lambda_role.name
  policy = data.aws_iam_policy_document.sync_failure_notification[0].json
}

# S3 Tables: read Iceberg metadata and parquet data files from the managed bucket.
data "aws_iam_policy_document" "sync_s3tables" {
  statement {
    effect    = "Allow"
    actions   = ["s3tables:ListBuckets"]
    resources = ["*"]
  }

  statement {
    effect = "Allow"
    actions = [
      "s3tables:GetTableBucket",
      "s3tables:GetTable",
      "s3tables:GetTableMetadata",
      "s3tables:GetTableMetadataLocation",
      "s3tables:GetTableData",
      "s3tables:GetObject",
      "s3tables:ListNamespaces",
      "s3tables:ListTables",
    ]
    resources = concat(
      local.s3tables_bucket_arns,
      [for arn in local.s3tables_bucket_arns : "${arn}/*"],
    )
  }

  # pyiceberg (PyArrow FileIO) reads parquet files directly from the S3-managed bucket.
  statement {
    effect    = "Allow"
    actions   = ["s3:ListBucket"]
    resources = local.s3_bucket_arns
  }

  statement {
    effect    = "Allow"
    actions   = ["s3:GetObject"]
    resources = [for arn in local.s3_bucket_arns : "${arn}/*"]
  }
}

resource "aws_iam_role_policy" "sync_s3tables" {
  name   = "${var.namespace}-adapter-s3tables"
  role   = module.sync_lambda.lambda_role.name
  policy = data.aws_iam_policy_document.sync_s3tables.json
}

# S3: write manifest files to the manifest bucket.
data "aws_iam_policy_document" "sync_s3_manifests" {
  statement {
    effect = "Allow"
    actions = [
      "s3:PutObject",
      "s3:PutObjectTagging",
      "s3:GetObject",
      "s3:GetObjectVersion",
    ]
    resources = [
      "${aws_s3_bucket.axiell_folio_sync_manifests.arn}/manifests/*",
    ]
  }
}

resource "aws_iam_role_policy" "sync_s3_manifests" {
  name   = "${var.namespace}-adapter-s3-manifests"
  role   = module.sync_lambda.lambda_role.name
  policy = data.aws_iam_policy_document.sync_s3_manifests.json
}

# No ECR policy is needed here: the Lambda service pulls the same-account
# unified_pipeline_lambda image at deploy time, not via the execution role
# (matching the adapter trigger lambdas).
