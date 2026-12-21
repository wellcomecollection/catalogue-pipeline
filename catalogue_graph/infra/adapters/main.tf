data "aws_ecr_repository" "unified_pipeline_lambda" {
  name = "uk.ac.wellcome/unified_pipeline_lambda"
}

module "ebsco" {
  source              = "./modules/adapter"
  namespace           = "ebsco"
  s3_bucket_name      = "wellcomecollection-platform-ebsco-adapter"
  schedule_expression = "cron(0 2 * * ? *)" # Daily at 2 AM UTC
  repository_url      = data.aws_ecr_repository.unified_pipeline_lambda.repository_url
  event_bus_name      = aws_cloudwatch_event_bus.event_bus.name
  ecs_cluster_arn     = aws_ecs_cluster.adapters.arn
  subnets             = local.private_subnets
  security_group_ids  = [aws_security_group.adapter_egress.id]
  task_repository_url = data.aws_ecr_repository.unified_pipeline_task.repository_url
}

module "axiell" {
  source                = "./modules/adapter"
  namespace             = "axiell"
  steps_namespace       = "oai_pmh"
  s3_bucket_name        = "wellcomecollection-platform-axiell-adapter"
  schedule_expression   = "rate(15 minutes)"
  schedule_enabled      = true
  repository_url        = data.aws_ecr_repository.unified_pipeline_lambda.repository_url
  event_bus_name        = aws_cloudwatch_event_bus.event_bus.name
  ecs_cluster_arn       = aws_ecs_cluster.adapters.arn
  subnets               = local.private_subnets
  security_group_ids    = [aws_security_group.adapter_egress.id]
  task_repository_url   = data.aws_ecr_repository.unified_pipeline_task.repository_url
  enable_reconciliation = true
}

# The Axiell UAT adapter is added to connect UAT data to the FOLIO test
# instance without touching live data (wellcomecollection/platform#6920). The schedule was turned on once the
# UAT tables were reloaded from a full snapshot and the harvest cursor caught up. Reconciliation
# is on because the FOLIO sync reads its deletion facts and reconciler tables on
# every incremental run, and fails if they are missing.
module "axiell_uat" {
  source                = "./modules/adapter"
  namespace             = "axiell_uat"
  steps_namespace       = "oai_pmh"
  s3_bucket_name        = "wellcomecollection-platform-axiell-uat-adapter"
  schedule_expression   = "rate(15 minutes)"
  schedule_enabled      = true
  repository_url        = data.aws_ecr_repository.unified_pipeline_lambda.repository_url
  event_bus_name        = aws_cloudwatch_event_bus.event_bus.name
  ecs_cluster_arn       = aws_ecs_cluster.adapters.arn
  subnets               = local.private_subnets
  security_group_ids    = [aws_security_group.adapter_egress.id]
  task_repository_url   = data.aws_ecr_repository.unified_pipeline_task.repository_url
  enable_reconciliation = true

  # The module reads its S3 bucket through a data source, which would fail at
  # plan time before the bucket exists.
  depends_on = [
    aws_s3_bucket.axiell_uat_adapter,
    aws_s3tables_table_bucket.axiell_uat_table_bucket,
  ]
}

module "folio" {
  source                 = "./modules/adapter"
  namespace              = "folio"
  steps_namespace        = "oai_pmh"
  s3_bucket_name         = "wellcomecollection-platform-folio-adapter"
  schedule_expression    = "rate(15 minutes)"
  schedule_enabled       = true
  repository_url         = data.aws_ecr_repository.unified_pipeline_lambda.repository_url
  event_bus_name         = aws_cloudwatch_event_bus.event_bus.name
  ecs_cluster_arn        = aws_ecs_cluster.adapters.arn
  subnets                = local.private_subnets
  security_group_ids     = [aws_security_group.adapter_egress.id]
  task_repository_url    = data.aws_ecr_repository.unified_pipeline_task.repository_url
  enable_item_enrichment = true
}

# Event bus to enable communication with the current pipeline
# This is a shared bus intended to be used by all new adapters,
# but there's currently no other users.
resource "aws_cloudwatch_event_bus" "event_bus" {
  name = "catalogue-pipeline-adapter-event-bus"
}

# Axiell to Folio outbound sync. Deployed as part of this stack (shares
# terraform/adapters.tfstate). Listens for axiell.adapter.completed and
# axiell_uat.adapter.completed on the shared bus and upserts changed records into
# FOLIO Inventory. Runs the sync handler out of the shared unified_pipeline_lambda
# image, which CI builds from main and the deploy workflow rolls out. OKAPI
# credentials come from SSM at runtime (seeded as a placeholder).
module "axiell_folio_sync" {
  source         = "./modules/axiell_folio_sync"
  namespace      = "axiell-folio-sync"
  repository_url = data.aws_ecr_repository.unified_pipeline_lambda.repository_url
  event_bus_name = aws_cloudwatch_event_bus.event_bus.name
  s3_table_bucket_arns = [
    aws_s3tables_table_bucket.axiell_table_bucket.arn,
    aws_s3tables_table_bucket.axiell_uat_table_bucket.arn,
  ]
  manifest_bucket_name = "wellcomecollection-axiell-folio-sync-manifests"
  # The run reports were the only source of the FOLIO activity log before the
  # activity log table, and are still the only copy of dry runs. Kept at 365
  # days until the table's backfill has been checked against them. S3 counts
  # expiry from each report's creation, so reports already written keep the
  # longer life too.
  manifest_retention_days = 365

  # The FOLIO dev server shares the catalogue VPC, so the ENIs go in the same
  # private subnets as the adapter ECS tasks above. See folio_dev_sandbox.tf.
  folio_dev_target_enabled     = local.folio_dev_target_enabled
  folio_dev_subnets            = local.folio_dev_target_enabled ? local.private_subnets : []
  folio_dev_security_group_ids = [aws_security_group.folio_sync_dev.id]

  # Live adapter syncs are off for now: nothing harvested from the live Axiell
  # system is written to any FOLIO instance. Its trigger is removed, the adapter
  # itself keeps harvesting for the catalogue pipeline, and UAT syncs carry on.
  # Setting this back to true sends live runs to production as dry runs, which
  # read from production and so need its OKAPI credentials.
  live_sync_enabled = false

  # Each Axiell system syncs to its FOLIO counterpart: live to production, UAT
  # to the test environment, where the Lambda holds every UAT run. Production
  # writes are not switched on, so a live run is kept dry twice: DRY_RUN stays
  # true here (the module also forces it while the default target is prod), and
  # the Lambda keeps every prod run dry whatever DRY_RUN or the event say. UAT
  # runs write to test because the state machine passes them dry_run = false.
  folio_default_target = "prod"
  dry_run_default      = true

  # A record hard deleted in Collections is hard deleted in FOLIO too, as agreed
  # with Collection Information (wellcomecollection/platform#6833).
  hard_delete_default = true

  # The Lambda maximum. Records are written one at a time, so the default of
  # 300 leaves too little room for the larger changesets a 15-minute harvest
  # produces. A run that times out is not retried: the execution fails and
  # alarms (see the module's state machine). A bulk change of thousands of
  # records still needs batching, not a longer timeout.
  lambda_timeout_seconds = 900

  # Execution failures notify the platform channel, as the adapters' do.
  alarm_topic_arn = data.terraform_remote_state.monitoring.outputs.chatbot_topic_arn

  # The failed-records summary goes to Collection Information's channel (see
  # axiell_folio_sync_notifications.tf).
  failure_notifications_enabled  = true
  failure_notification_topic_arn = aws_sns_topic.axiell_folio_sync_failures.arn

  # The CSV of failed records is uploaded to the same channel by a Slack app,
  # once its token is set (see axiell_folio_sync_notifications.tf). The channel
  # is passed only once its parameter holds a channel id, which is what turns
  # the upload on.
  failure_slack_token_parameter_name = aws_ssm_parameter.axiell_folio_sync_slack_bot_token.name
  failure_slack_token_parameter_arn  = aws_ssm_parameter.axiell_folio_sync_slack_bot_token.arn
  failure_slack_channel_id = (
    local.collection_info_sync_channel_set ? local.collection_info_sync_channel_id : null
  )
}
