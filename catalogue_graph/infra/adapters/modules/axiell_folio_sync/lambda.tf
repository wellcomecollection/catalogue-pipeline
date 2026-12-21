# The sync runs out of the shared unified_pipeline_lambda image with the
# entrypoint overridden, deployed via the standard terraform-aws-lambda module
# (same convention as the adapter trigger lambdas). CI builds the image from main
# and the catalogue pipeline deploy workflow points this function at the `prod`
# tag, alongside the other adapter lambdas.
module "sync_lambda" {
  source = "git@github.com:wellcomecollection/terraform-aws-lambda?ref=v1.2.0"

  name         = "${var.namespace}-adapter-lambda"
  description  = "Axiell to FOLIO outbound sync (upserts changed records into FOLIO Inventory)"
  package_type = "Image"
  image_uri    = "${var.repository_url}:prod"
  # CI deploys via `update-function-code --publish`; nothing consumes a versioned
  # ARN, so Terraform publishing only causes a perpetual version diff.
  publish = false

  image_config = {
    command = ["adapters.steps.axiell_folio_sync.axiell_folio_sync.lambda_handler"]
  }

  memory_size = var.lambda_memory_mb
  timeout     = var.lambda_timeout_seconds

  # Attached to the VPC only for the dev target. Prod is public SaaS and needs no
  # VPC. See docs/axiell-folio-sync-lambda-dev-instance.md.
  vpc_config = var.folio_dev_target_enabled ? {
    subnet_ids         = var.folio_dev_subnets
    security_group_ids = var.folio_dev_security_group_ids
  } : null

  environment = {
    variables = merge(
      {
        # url/tenant/username/password all come from an SSM SecureString, one
        # per target.
        OKAPI_SECRET_PARAM      = aws_ssm_parameter.okapi_credentials.name
        OKAPI_TEST_SECRET_PARAM = aws_ssm_parameter.okapi_credentials_test.name
        MANIFEST_S3_BUCKET      = aws_s3_bucket.axiell_folio_sync_manifests.bucket
        # Where runs that are not dry append their FOLIO writes as they go.
        ACTIVITY_LOG_TABLE_BUCKET = aws_s3tables_table_bucket.activity_log.name
        # The adapter table is read via AXIELL_CONFIG/AdapterStore, so no
        # Iceberg-specific env vars are needed here.
        DRY_RUN = tostring(local.dry_run_default)
        # Scheduled events carry no hard_delete, so this decides whether a
        # Collections delete removes the FOLIO records or only suppresses them.
        HARD_DELETE = tostring(var.hard_delete_default)
        # Used when an event does not name a target. The event still wins.
        FOLIO_TARGET = local.folio_default_target
      },
      # Set only for the dev target, so a folio_target="dev" run without it fails
      # rather than using the prod credentials.
      var.folio_dev_target_enabled ? {
        OKAPI_DEV_SECRET_PARAM = aws_ssm_parameter.okapi_credentials_dev[0].name
      } : {},
      var.failure_notifications_enabled ? {
        FAILURE_NOTIFICATION_TOPIC_ARN = var.failure_notification_topic_arn
      } : {},
      local.failure_slack_upload_enabled ? {
        FAILURE_SLACK_TOKEN_PARAM = var.failure_slack_token_parameter_name
        FAILURE_SLACK_CHANNEL_ID  = var.failure_slack_channel_id
      } : {},
      var.failure_notification_slack_group_id != null ? {
        FAILURE_NOTIFICATION_SLACK_GROUP_ID = var.failure_notification_slack_group_id
      } : {},
    )
  }
}
