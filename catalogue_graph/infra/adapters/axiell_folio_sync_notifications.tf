# The Axiell to FOLIO sync's failed-records summary goes to Collection
# Information's own Slack channel, as they fix those records in Collections.
# Whole-run failures still alarm in the platform channel (see the sync module's
# cloudwatch.tf). 

# The Wellcome Slack workspace, shared with the platform alert channels.
data "aws_ssm_parameter" "slack_workspace_id" {
  name = "/platform/alert_chatbot/workspace_id"
}

# The channel id, filled in by hand after the first apply.
resource "aws_ssm_parameter" "collection_info_sync_slack_channel_id" {
  name        = "/catalogue_pipeline/axiell-folio-sync/collection_info_slack_channel_id"
  description = "Slack channel id of Collection Information's channel, for the sync's failed-records summary"
  type        = "String"
  value       = "placeholder"

  lifecycle {
    ignore_changes = [value]
  }
}

locals {
  collection_info_sync_channel_id = nonsensitive(
    aws_ssm_parameter.collection_info_sync_slack_channel_id.value
  )
  # Chatbot rejects a channel that does not exist, so the channel is only
  # configured once the parameter holds something shaped like a Slack channel
  # id. Until then, summaries are published to the topic and reach no channel.
  collection_info_sync_channel_set = can(
    regex("^[CG][A-Z0-9]{8,}$", local.collection_info_sync_channel_id)
  )
}

# Warns on every plan and apply until the channel id is set, so the summary
# cannot go unrouted unnoticed.
check "collection_info_sync_channel_id" {
  assert {
    condition     = local.collection_info_sync_channel_set
    error_message = "${aws_ssm_parameter.collection_info_sync_slack_channel_id.name} does not hold a Slack channel id, so the sync's failed-records summary reaches no channel. Set it, then apply again."
  }
}

# Set this Slack app bot token manually after installation. It lets the sync
# upload failed-record CSV and HTML files directly to Slack.
resource "aws_ssm_parameter" "axiell_folio_sync_slack_bot_token" {
  name        = "/catalogue_pipeline/axiell-folio-sync/slack_bot_token"
  description = "Bot token (xoxb-...) of the Slack app that uploads the sync's CSV of failed records"
  type        = "SecureString"
  value       = "placeholder"

  lifecycle {
    ignore_changes = [value]
  }
}

resource "aws_sns_topic" "axiell_folio_sync_failures" {
  name = "axiell-folio-sync-failure-notifications"
}

# Chatbot assumes this role for the channel. The summary is a custom
# notification, which needs no permissions, so the role has none: nobody in
# the channel can run AWS commands through Chatbot.
resource "aws_iam_role" "axiell_folio_sync_failures_chatbot" {
  name = "axiell-folio-sync-failures-chatbot"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect    = "Allow"
        Principal = { Service = "chatbot.amazonaws.com" }
        Action    = "sts:AssumeRole"
      }
    ]
  })
}

resource "aws_chatbot_slack_channel_configuration" "axiell_folio_sync_failures" {
  count = local.collection_info_sync_channel_set ? 1 : 0

  configuration_name = "axiell-folio-sync-failures"
  slack_team_id      = data.aws_ssm_parameter.slack_workspace_id.value
  slack_channel_id   = local.collection_info_sync_channel_id
  iam_role_arn       = aws_iam_role.axiell_folio_sync_failures_chatbot.arn
  sns_topic_arns     = [aws_sns_topic.axiell_folio_sync_failures.arn]

  guardrail_policy_arns = ["arn:aws:iam::aws:policy/ReadOnlyAccess"]
  logging_level         = "INFO"
}
