"""Slack summary of FOLIO sync failures for Collection Information.

Failures are grouped by reason and capped in the summary. With a Slack app's
bot token, the full list is uploaded to the channel as a CSV and an HTML page,
with the summary as their comment, so it opens without an AWS sign-in and
nothing is written to S3. If an upload is tried and fails, the summary is
posted via Chatbot with a link to the run report, and the two files are not written.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import boto3
import structlog

from adapters.steps.axiell_folio_sync.failure_report import (
    environment_labels,
    failure_csv_key,
    failure_report_key,
    failure_title,
    group_failures,
    next_steps,
    render_failure_csv,
    render_failure_report,
)
from adapters.steps.axiell_folio_sync.models import SyncErrorEntry
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from clients.chatbot_notifier import ChatbotMessage, ChatbotNotifier
from clients.slack_file_uploader import SlackFile, SlackFileUploader

logger = structlog.get_logger(__name__)

MAX_REASONS = 10
MAX_RECORDS_PER_REASON = 10
# ChatbotMessage allows 8,000 characters; leave room for the closing lines.
_MAX_TEXT = 7_000
# Slack advises keeping a message under 4,000 characters, and the upload's
# comment is posted as a message.
MAX_SLACK_TEXT = 3_500


_RECORD_COLUMNS = "Object number (Record id)"


def _record_label(entry: SyncErrorEntry) -> str:
    """A record's object number with its record id in brackets, as _RECORD_COLUMNS.

    Staff find a record in Collections by its object number, so it is shown
    first, and as "none" when the record has none rather than left out.
    """
    return f"{entry.object_number or 'none'} ({entry.record_id or entry.source_id})"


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
    return failure_title(report)


def _omitted_notice(hidden: list[tuple[str, list[SyncErrorEntry]]]) -> list[str]:
    """The line naming the reasons left out of the summary, if any were."""
    if not hidden:
        return []
    return [
        f"And {_plural(len(hidden), 'more reason')}, covering "
        f"{_plural(sum(len(entries) for _, entries in hidden), 'record')}."
    ]


def _summary_lines(
    report: AxiellFolioSyncReport, slack_group_id: str | None, max_text: int
) -> list[str]:
    """The body of the summary, up to where the full list is pointed to.

    The lines, joined by newlines, are at most ``max_text`` characters: whole
    reason groups are added while the summary still fits with its code fences
    and the notice of the reasons left out.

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

    def with_records(records: list[str], shown: int) -> list[str]:
        """The summary with these reason groups shown and the rest noted."""
        block = ["```", _RECORD_COLUMNS, "", *records, "```"] if records else []
        return lines + block + _omitted_notice(ordered[shown:])

    records: list[str] = []
    shown = 0
    for reason, entries in ordered[:MAX_REASONS]:
        group = [f"{reason} ({_plural(len(entries), 'record')})"]
        group += [
            f"- {_record_label(entry)}" for entry in entries[:MAX_RECORDS_PER_REASON]
        ]
        if len(entries) > MAX_RECORDS_PER_REASON:
            group.append(f"- and {len(entries) - MAX_RECORDS_PER_REASON} more")
        candidate = records + ([""] if records else []) + group
        if len("\n".join(with_records(candidate, shown + 1))) > max_text:
            break
        records = candidate
        shown += 1
    return with_records(records, shown)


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

    lines = _summary_lines(report, slack_group_id, _MAX_TEXT)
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
        next_steps=next_steps(report.errors),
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


def build_slack_comment(
    report: AxiellFolioSyncReport, slack_group_id: str | None = None
) -> str | None:
    """The summary posted with the uploaded CSV, or None if nothing failed.

    Slack has no separate title or next steps for a file's comment, so both go
    in the text. The next steps are chosen by reason, as in the Chatbot summary.
    """
    if not report.errors:
        return None
    heading = [f"*{_title(report)}*", ""]
    closing = [
        "",
        f"The attached CSV and HTML page list all "
        f"{_plural(len(report.errors), 'failed record')}.",
        *next_steps(report.errors),
    ]
    # The summary gets what is left of the cap once the heading, the closing
    # lines and the two newlines joining them to it are counted.
    budget = MAX_SLACK_TEXT - len("\n".join(heading)) - len("\n".join(closing)) - 2
    summary = _summary_lines(report, slack_group_id, budget)
    return "\n".join(heading + summary + closing)


def _slack_files(report: AxiellFolioSyncReport) -> list[SlackFile]:
    """The CSV and the HTML page of a run's failures, named for the run."""
    name = f"axiell-folio-sync-{report.source}-{report.job_id}-failures"
    title = _title(report)
    return [
        SlackFile(f"{name}.csv", render_failure_csv(report), f"{title} (CSV)"),
        SlackFile(
            f"{name}.html",
            render_failure_report(report).encode("utf-8"),
            f"{title} (HTML)",
        ),
    ]


SLACK_TOKEN_PREFIX = "xoxb-"


def load_slack_token(parameter_name: str, ssm_client: Any | None = None) -> str | None:
    """The bot token from SSM, or None while it still holds its placeholder."""
    ssm = ssm_client or boto3.client("ssm")
    response = ssm.get_parameter(Name=parameter_name, WithDecryption=True)
    token = str(response["Parameter"]["Value"]).strip()
    return token if token.startswith(SLACK_TOKEN_PREFIX) else None


@dataclass
class SlackUpload:
    """Where and how to upload the CSV of failures.

    The token is loaded only when a run has failures to post, so clean runs
    make no SSM call.
    """

    channel_id: str
    load_token: Callable[[], str | None]
    http_client: Any | None = None


class FailureNotifier:
    """Posts a run's failure summary, and never raises.

    With a Slack upload configured and its token set, it uploads the CSV and
    the HTML page of every failed record to the channel, with the summary as
    their comment, and writes nothing to S3. If that upload fails, it posts
    the summary through Chatbot with a link to the run report, which holds
    every failure, and still writes nothing to S3.

    Without a Slack upload, or while its token holds the placeholder, it writes
    the two files beside the run report in S3 and posts the summary through
    Chatbot, linking to them; one that could not be written is left out, and
    if neither was, the summary links to the run report instead.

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
        slack_upload: SlackUpload | None = None,
    ) -> None:
        self.topic_arn = topic_arn
        self.sns_client = sns_client
        self.slack_group_id = slack_group_id
        self.s3_client = s3_client
        self.slack_upload = slack_upload

    def _upload_to_slack(
        self, report: AxiellFolioSyncReport
    ) -> Literal["uploaded", "not_tried", "failed"]:
        """Upload the CSV and the page with the summary, saying how it went.

        "not_tried" means no Slack upload is configured or its token is not set.
        """
        if self.slack_upload is None:
            return "not_tried"
        try:
            token = self.slack_upload.load_token()
            if token is None:
                logger.info("failure_summary_slack_token_not_set", job_id=report.job_id)
                return "not_tried"
            SlackFileUploader(token, self.slack_upload.http_client).upload(
                self.slack_upload.channel_id,
                _slack_files(report),
                comment=build_slack_comment(report, self.slack_group_id),
            )
        except Exception:
            logger.exception("failure_summary_not_uploaded", job_id=report.job_id)
            return "failed"
        logger.info(
            "failure_summary_uploaded",
            job_id=report.job_id,
            failures=len(report.errors),
        )
        return "uploaded"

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
            upload = self._upload_to_slack(report)
            if upload == "uploaded":
                return
            html_report_key = csv_report_key = None
            # The files are for the Chatbot links only while Slack is not set
            # up. After a failed upload the summary links to the run report.
            if upload == "not_tried":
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
