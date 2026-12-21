# The FOLIO activity log: one row per FOLIO write, appended by the sync during
# each run that is not dry (wellcomecollection/platform#6975). A table bucket of
# its own, because the sync only reads the adapter table buckets and its log
# does not belong in them. Nothing in it expires.
#
# The table itself (axiell_folio_sync.activity_log, partitioned by month) is
# created once by scripts/backfill_axiell_folio_activity_log.py --create-table,
# so the Lambda needs no rights to create tables.
resource "aws_s3tables_table_bucket" "activity_log" {
  name = var.activity_log_table_bucket_name
  encryption_configuration = {
    sse_algorithm = "AES256"
    kms_key_arn   = null
  }
}

resource "aws_s3tables_namespace" "activity_log" {
  namespace        = "axiell_folio_sync"
  table_bucket_arn = aws_s3tables_table_bucket.activity_log.arn
}

# S3 Tables: append to the tables in the activity log bucket.
data "aws_iam_policy_document" "sync_activity_log" {
  statement {
    effect = "Allow"
    actions = [
      "s3tables:GetTableBucket",
      "s3tables:GetNamespace",
      "s3tables:ListNamespaces",
      "s3tables:ListTables",
    ]
    resources = [
      aws_s3tables_table_bucket.activity_log.arn,
      "${aws_s3tables_table_bucket.activity_log.arn}/*",
    ]
  }

  statement {
    effect = "Allow"
    actions = [
      "s3tables:GetTable",
      "s3tables:GetTableMetadataLocation",
      "s3tables:GetTableData",
      "s3tables:PutTableData",
      "s3tables:UpdateTableMetadataLocation",
    ]
    resources = ["${aws_s3tables_table_bucket.activity_log.arn}/table/*"]
  }
}

resource "aws_iam_role_policy" "sync_activity_log" {
  name   = "${var.namespace}-adapter-activity-log"
  role   = module.sync_lambda.lambda_role.name
  policy = data.aws_iam_policy_document.sync_activity_log.json
}

# A run that cannot append its writes carries on, so that Step Functions does
# not rewrite the whole changeset, and its lines are left only in the run
# report. This alarm is how anyone finds out.
resource "aws_cloudwatch_metric_alarm" "activity_log_append_failed" {
  alarm_name        = "${var.namespace}-activity-log-append-failed"
  alarm_description = "An Axiell to FOLIO sync run could not append its writes to the activity log table. The lines are still in the run report under manifests/ in ${var.manifest_bucket_name}; look for activity_log_append_failed in the Lambda's logs"

  namespace   = "catalogue_adapters"
  metric_name = "activity_log_append_failed"
  dimensions = {
    adapter_type  = "axiell_folio_sync"
    pipeline_step = "axiell_folio_sync"
  }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  comparison_operator = "GreaterThanThreshold"
  threshold           = 0
  treat_missing_data  = "notBreaching"

  alarm_actions = [var.alarm_topic_arn]
}
