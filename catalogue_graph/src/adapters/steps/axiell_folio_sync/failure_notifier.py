"""Slack summary of the records a sync run failed to write to FOLIO.

Collection Information fix these records in Collections, so the summary is
written for them: failures grouped by reason with a count for each, the records
under each reason by object number, and a link to the run report in S3, which
stays the full record. Records listed per reason and reasons listed are capped,
so a bulk failure (a bad mapping change, missing FOLIO reference data) still
produces one readable message.

Posted through an AWS Chatbot SNS topic, following ``adapters/utils/window_notifier.py``.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any
from urllib.parse import quote

import boto3
import structlog

from adapters.steps.axiell_folio_sync.models import SyncErrorEntry
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from clients.chatbot_notifier import ChatbotMessage, ChatbotNotifier

logger = structlog.get_logger(__name__)

MAX_REASONS = 10
MAX_RECORDS_PER_REASON = 10
# ChatbotMessage allows 8,000 characters; leave room for the closing lines.
_MAX_TEXT = 7_000
_UNKNOWN_REASON = "Cause not recorded"


def _record_label(entry: SyncErrorEntry) -> str:
    """How a record is named in the summary: its object number where it has one."""
    record_id = entry.record_id or entry.source_id
    if entry.object_number:
        return f"{entry.object_number} ({record_id})"
    return record_id


def _report_link(report: AxiellFolioSyncReport) -> str | None:
    """A link to the run report in the S3 console, or None if none was written."""
    if not report.s3_bucket:
        return None
    key = report.s3_uri.removeprefix(f"s3://{report.s3_bucket}/")
    return (
        f"https://s3.console.aws.amazon.com/s3/object/{report.s3_bucket}"
        f"?region=eu-west-1&prefix={quote(key)}"
    )


def build_failure_message(
    report: AxiellFolioSyncReport, slack_group_id: str | None = None
) -> ChatbotMessage | None:
    """The summary for a run's failures, or None if nothing failed.

    With a Slack user group id, the message opens by mentioning that group, so
    the people who fix the records are notified wherever it is posted.
    """
    if not report.errors:
        return None

    groups: dict[str, list[SyncErrorEntry]] = defaultdict(list)
    for entry in report.errors:
        groups[entry.reason or _UNKNOWN_REASON].append(entry)
    ordered = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))

    changesets = ", ".join(report.changeset_ids[:3]) or "none"
    if len(report.changeset_ids) > 3:
        changesets += f" and {len(report.changeset_ids) - 3} more"
    lines = []
    if slack_group_id:
        lines += [
            f"<!subteam^{slack_group_id}> these records failed to sync to FOLIO.",
            "",
        ]
    lines += [
        f"*Source:* {report.source} to FOLIO {report.folio_target}",
        f"*Job:* `{report.job_id}`",
        f"*Changesets:* {changesets}",
        "",
    ]

    shown = 0
    for reason, entries in ordered[:MAX_REASONS]:
        block = [f"*{reason}* ({len(entries)})"]
        block += [
            f"- {_record_label(entry)}" for entry in entries[:MAX_RECORDS_PER_REASON]
        ]
        if len(entries) > MAX_RECORDS_PER_REASON:
            block.append(f"- and {len(entries) - MAX_RECORDS_PER_REASON} more")
        if len("\n".join(lines + block)) > _MAX_TEXT:
            break
        lines += block + [""]
        shown += 1

    if shown < len(ordered):
        hidden = ordered[shown:]
        lines.append(
            f"And {len(hidden)} more reason(s), covering "
            f"{sum(len(entries) for _, entries in hidden)} failure(s)."
        )

    link = _report_link(report)
    lines.append(
        f"Full list in the run report: {link}" if link else "No run report was written."
    )

    return ChatbotMessage(
        title=f"Axiell to FOLIO sync: {len(report.errors)} failure(s)",
        text="\n".join(lines),
        keywords=["axiell-folio-sync", report.source],
        next_steps=[
            "Fix each record in Collections. Its next edit syncs it again.",
            "A failure that is not about the record itself, such as FOLIO "
            "refusing every write, is for the platform team.",
        ],
        thread_id=None,
        summary=None,
        related_resources=[link] if link else None,
        additional_context={
            "job_id": report.job_id,
            "folio_target": report.folio_target,
            "failures": str(len(report.errors)),
        },
        enable_custom_actions=False,
    )


class FailureNotifier:
    """Posts a run's failure summary, and never raises.

    Dry runs are not posted: they write nothing, and production runs are kept
    dry until production writes are switched on. A failure to post is logged
    and swallowed, because an error here would fail the run after its writes,
    and Step Functions would retry the whole changeset.
    """

    def __init__(
        self,
        topic_arn: str,
        sns_client: Any | None = None,
        slack_group_id: str | None = None,
    ) -> None:
        self.topic_arn = topic_arn
        self.sns_client = sns_client
        self.slack_group_id = slack_group_id

    def __call__(self, report: AxiellFolioSyncReport) -> None:
        if report.dry_run:
            return
        try:
            message = build_failure_message(report, self.slack_group_id)
            if message is None:
                return
            sns = self.sns_client or boto3.client("sns")
            ChatbotNotifier(sns, self.topic_arn).send_notification(message)
            logger.info(
                "failure_summary_sent",
                job_id=report.job_id,
                failures=len(report.errors),
            )
        except Exception:
            logger.exception("failure_summary_not_sent", job_id=report.job_id)
