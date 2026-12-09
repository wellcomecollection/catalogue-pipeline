"""Slack summary of FOLIO sync failures for Collection Information.

Failures are grouped by reason and capped in the summary, with links to the
full CSV and HTML report in S3. Posted via AWS Chatbot SNS.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

import boto3
import structlog

from adapters.steps.axiell_folio_sync.failure_report import (
    NEXT_STEP,
    environment_labels,
    failure_csv_key,
    failure_report_key,
    group_failures,
    render_failure_csv,
    render_failure_report,
)
from adapters.steps.axiell_folio_sync.models import SyncErrorEntry
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from clients.chatbot_notifier import ChatbotMessage, ChatbotNotifier

logger = structlog.get_logger(__name__)

MAX_REASONS = 10
MAX_RECORDS_PER_REASON = 10
# ChatbotMessage allows 8,000 characters; leave room for the closing lines.
_MAX_TEXT = 7_000


def _record_label(entry: SyncErrorEntry) -> str:
    """How a record is named in the summary: its object number where it has one."""
    record_id = entry.record_id or entry.source_id
    if entry.object_number:
        return f"{entry.object_number} ({record_id})"
    return record_id


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _console_link(bucket: str, key: str) -> str:
    """A link to an object in the S3 console."""
    return (
        f"https://s3.console.aws.amazon.com/s3/object/{bucket}"
        f"?region=eu-west-1&prefix={quote(key)}"
    )


def _report_link(report: AxiellFolioSyncReport) -> str | None:
    """A link to the run report in the S3 console, or None if none was written."""
    if not report.s3_bucket:
        return None
    key = report.s3_uri.removeprefix(f"s3://{report.s3_bucket}/")
    return _console_link(report.s3_bucket, key)


def _title(report: AxiellFolioSyncReport) -> str:
    return f"Axiell to FOLIO sync: {len(report.errors)} failure(s)"


def _summary_lines(
    report: AxiellFolioSyncReport, slack_group_id: str | None
) -> list[str]:
    """The body of the summary, up to where the full list is pointed to.

    With a Slack user group id, it opens by mentioning that group, so the
    people who fix the records are notified wherever it is posted.
    """
    ordered = group_failures(report.errors)

    changesets = ", ".join(report.changeset_ids[:3]) or "none"
    if len(report.changeset_ids) > 3:
        changesets += f" and {len(report.changeset_ids) - 3} more"
    lines = []
    if slack_group_id:
        lines += [
            f"<!subteam^{slack_group_id}> these records failed to sync to FOLIO.",
            "",
        ]
    axc, folio = environment_labels(report)
    lines += [
        f"*Axiell Collections:* {axc}",
        f"*FOLIO:* {folio}",
        f"*Job:* {report.job_id}",
        f"*Changesets:* {changesets}",
        "",
        f"{_plural(len(report.errors), 'failed record')}, grouped by reason, "
        f"{'is' if len(report.errors) == 1 else 'are'} listed below:",
    ]

    records: list[str] = []
    shown = 0
    for reason, entries in ordered[:MAX_REASONS]:
        block = [f"{reason} ({_plural(len(entries), 'record')})"]
        block += [
            f"- {_record_label(entry)}" for entry in entries[:MAX_RECORDS_PER_REASON]
        ]
        if len(entries) > MAX_RECORDS_PER_REASON:
            block.append(f"- and {len(entries) - MAX_RECORDS_PER_REASON} more")
        if len("\n".join(lines + records + block)) > _MAX_TEXT:
            break
        records += ([""] if records else []) + block
        shown += 1
    if records:
        lines += ["```", *records, "```"]

    if shown < len(ordered):
        hidden = ordered[shown:]
        lines.append(
            f"And {_plural(len(hidden), 'more reason')}, covering "
            f"{_plural(sum(len(entries) for _, entries in hidden), 'record')}."
        )
    return lines


def build_failure_message(
    report: AxiellFolioSyncReport,
    slack_group_id: str | None = None,
    html_report_key: str | None = None,
    csv_report_key: str | None = None,
) -> ChatbotMessage | None:
    """The Chatbot summary for a run's failures, or None if nothing failed.

    With the S3 keys of the HTML page and the CSV of failures, the message
    links to them; without either, it links to the JSON run report instead.
    """
    if not report.errors:
        return None

    lines = _summary_lines(report, slack_group_id)
    axc, _ = environment_labels(report)
    link = _report_link(report)
    html_link, csv_link = (
        _console_link(report.s3_bucket, key) if report.s3_bucket and key else None
        for key in (html_report_key, csv_report_key)
    )
    # Slack's own link syntax, so the words are the link and the long console
    # URL is hidden. The links open in the S3 console, behind an AWS sign-in.
    full_list = [
        f"<{url}|{label}>"
        for url, label in (
            (html_link, "See all the failed records"),
            (csv_link, "Download them as CSV"),
        )
        if url
    ]
    if full_list:
        lines.append(" or ".join(full_list))
    elif link:
        lines.append(f"<{link}|See the run report>")
    else:
        lines.append("No run report was written, so this is the only list.")

    return ChatbotMessage(
        title=_title(report),
        text="\n".join(lines),
        keywords=["axiell-folio-sync", report.source],
        next_steps=[
            NEXT_STEP,
        ],
        thread_id=None,
        summary=None,
        related_resources=[url for url in (html_link, csv_link, link) if url] or None,
        additional_context={
            "job_id": report.job_id,
            "axc_environment": axc,
            "folio_target": report.folio_target,
            "failures": str(len(report.errors)),
        },
        enable_custom_actions=False,
    )


class FailureNotifier:
    """Posts a run's failure summary, and never raises.

    Before posting, it writes the HTML page and the CSV of every failed record
    beside the run report, and the summary links to them. One that cannot be
    written is left out; if neither is written, the summary links to the run
    report instead.

    Dry runs and runs with no failures write and post nothing. Dry runs make no
    writes to report, and production runs are kept dry until production writes
    are switched on. A failure to post is logged
    and swallowed, because an error here would fail the run after its writes,
    and Step Functions would retry the whole changeset.
    """

    def __init__(
        self,
        topic_arn: str,
        sns_client: Any | None = None,
        slack_group_id: str | None = None,
        s3_client: Any | None = None,
    ) -> None:
        self.topic_arn = topic_arn
        self.sns_client = sns_client
        self.slack_group_id = slack_group_id
        self.s3_client = s3_client

    def _write(
        self, report: AxiellFolioSyncReport, key: str, body: bytes, content_type: str
    ) -> str | None:
        """Write one file of failures to S3, returning its key, or None."""
        if not report.s3_bucket:
            return None
        try:
            s3 = self.s3_client or boto3.client("s3")
            s3.put_object(
                Bucket=report.s3_bucket, Key=key, Body=body, ContentType=content_type
            )
        except Exception:
            logger.exception(
                "failure_report_not_written", job_id=report.job_id, key=key
            )
            return None
        return key

    def __call__(self, report: AxiellFolioSyncReport) -> None:
        if report.dry_run or not report.errors:
            return
        try:
            html_report_key = self._write(
                report,
                failure_report_key(report),
                render_failure_report(report).encode("utf-8"),
                "text/html; charset=utf-8",
            )
            csv_report_key = self._write(
                report,
                failure_csv_key(report),
                render_failure_csv(report),
                "text/csv; charset=utf-8",
            )
            message = build_failure_message(
                report, self.slack_group_id, html_report_key, csv_report_key
            )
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
