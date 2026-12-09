# Failed, aborted and timed out executions notify the platform channel, like the
# adapters' own state machines. A record that fails to sync does not fail the
# execution (it is listed in the run report instead), so these fire on whole-run
# failures: FOLIO login, the adapter read, or the Lambda timing out.
module "state_machine_alarms" {
  source = "../../../../../pipeline/terraform/modules/state_machine_alarms"

  state_machine_arn = aws_sfn_state_machine.state_machine.arn
  alarm_name_prefix = "${var.namespace}-adapter"

  default_alarm_configuration = {
    alarm_actions = [var.alarm_topic_arn]
  }

  alarm_overrides = {
    failed = {
      alarm_description = "An Axiell to FOLIO sync execution failed. A failed run writes no report, so start from the execution's error and the log group /aws/stepfunctions/${var.namespace}-adapter-pipeline"
    }
  }
}
