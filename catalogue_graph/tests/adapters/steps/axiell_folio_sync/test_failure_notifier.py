"""The summary posted to Collection Information, and the three ways it is sent:
uploaded to Slack, or through Chatbot with the S3 files or the run report."""

from __future__ import annotations

import json

import pytest

from adapters.steps.axiell_folio_sync.failure_notifier import (
    MAX_REASONS,
    MAX_RECORDS_PER_REASON,
    MAX_SLACK_TEXT,
    FailureNotifier,
    SlackUpload,
    build_failure_message,
    build_slack_comment,
    load_slack_token,
)
from adapters.steps.axiell_folio_sync.failure_report import (
    NEXT_STEP,
    PLATFORM_NEXT_STEP,
    failure_csv_key,
    failure_report_key,
)
from tests.adapters.steps.axiell_folio_sync.failure_fixtures import (
    FakeS3,
    FakeSlack,
    FakeSns,
    error_entry,
    slack_upload,
    sync_report,
)

CONSOLE = (
    "https://s3.console.aws.amazon.com/s3/object/"
    "wellcomecollection-axiell-folio-sync-manifests?region=eu-west-1"
    "&prefix=manifests/axiell_uat/20261207T1000"
)


# -- the summary --


def test_no_message_when_nothing_failed() -> None:
    assert build_failure_message(sync_report([])) is None


def test_failures_grouped_by_reason_largest_first() -> None:
    message = build_failure_message(
        sync_report(
            [
                error_entry(1, "Missing title (MARC 245$a)", "MS.1"),
                error_entry(2, "Missing normal location (MARC 984$b)", "MS.2"),
                error_entry(3, "Missing normal location (MARC 984$b)"),
                error_entry(4, None),
            ]
        )
    )

    assert message is not None
    assert message.title == "4 failures in the Axiell to FOLIO sync"
    text = message.text
    assert "*Axiell Collections:* AxC UAT" in text
    assert "*FOLIO:* FOLIO test" in text
    assert (
        "*Changesets:* cs1\n\n4 failed records, grouped by reason, are listed below:\n"
        "```\nObject number (Record id)\n\n"
        "Missing normal location (MARC 984$b) (2 records)\n"
    ) in text
    # The records end in a closed code block, before the link.
    assert "- MS.1 (collect:1)\n```\n<https://s3.console.aws.amazon.com/" in text
    assert text.index("Missing normal location (MARC 984$b) (2 records)") < text.index(
        "Missing title (MARC 245$a) (1 record)"
    )
    # Named by object number where the record has one, else by record id.
    assert "- MS.2 (collect:2)" in text
    # A record with no object number still shows the column, as "none".
    assert "- none (collect:3)" in text
    assert "Cause not recorded (1 record)" in text


def test_message_names_the_axiell_and_folio_environments() -> None:
    message = build_failure_message(
        sync_report([error_entry(1, "Reason")], source="axiell", folio_target="prod")
    )

    assert message is not None
    assert "*Axiell Collections:* AxC Prod" in message.text
    assert "*FOLIO:* FOLIO production" in message.text


def test_message_mentions_the_slack_group_when_given() -> None:
    errors = [error_entry(1, "Missing title (MARC 245$a)")]

    mentioned = build_failure_message(sync_report(errors), slack_group_id="S0123ABCD")
    unmentioned = build_failure_message(sync_report(errors))

    assert mentioned is not None and unmentioned is not None
    assert mentioned.text.startswith("<!subteam^S0123ABCD> ")
    assert "subteam" not in unmentioned.text


def test_bulk_failure_is_capped_per_reason_and_by_reason() -> None:
    errors = [
        error_entry(n, "FOLIO refused to create the item (422)") for n in range(50)
    ]
    errors += [error_entry(100 + n, f"Reason {n}") for n in range(MAX_REASONS + 2)]

    message = build_failure_message(sync_report(errors))

    assert message is not None
    text = message.text
    # The large group shows its first records; the other reasons have one each,
    # and only MAX_REASONS reasons are shown in all.
    assert text.count("- none (collect:") == MAX_RECORDS_PER_REASON + MAX_REASONS - 1
    assert f"- and {50 - MAX_RECORDS_PER_REASON} more" in text
    assert "And 3 more reasons, covering 3 records." in text
    assert len(text) <= 8000


@pytest.mark.parametrize(
    ("page", "table", "last_line"),
    [
        (
            True,
            True,
            f"<{CONSOLE}.failures.html|See all the failed records> or "
            f"<{CONSOLE}.failures.csv|Download them as CSV>",
        ),
        (True, False, f"<{CONSOLE}.failures.html|See all the failed records>"),
        (False, True, f"<{CONSOLE}.failures.csv|Download them as CSV>"),
        # Neither file was written, so the full list is the run report.
        (False, False, f"<{CONSOLE}.json|See the run report>"),
    ],
)
def test_message_links_to_the_files_written_or_else_the_run_report(
    page: bool, table: bool, last_line: str
) -> None:
    report = sync_report([error_entry(1, "Reason")])

    message = build_failure_message(
        report,
        html_report_key=failure_report_key(report) if page else None,
        csv_report_key=failure_csv_key(report) if table else None,
    )

    assert message is not None
    assert message.text.splitlines()[-1] == last_line


def test_slack_comment_carries_the_title_summary_and_next_step() -> None:
    comment = build_slack_comment(
        sync_report([error_entry(1, "Missing title (MARC 245$a)", "MS.1")])
    )

    assert comment is not None
    assert comment.startswith("*1 failure in the Axiell to FOLIO sync*\n")
    assert "*Axiell Collections:* AxC UAT" in comment
    assert "- MS.1 (collect:1)" in comment
    assert "The attached CSV and HTML page list all 1 failed record." in comment
    assert comment.endswith("Once it is edited, it will be synced to FOLIO again.")
    assert build_slack_comment(sync_report([])) is None


@pytest.mark.parametrize("slack_group_id", [None, "S0123ABCD"])
def test_slack_comment_stays_within_its_cap_with_every_section(
    slack_group_id: str | None,
) -> None:
    # Long reasons and object numbers, more reasons than are shown, and both
    # next steps: the summary alone would use the whole budget, so the title,
    # the attachment line and the next steps must still fit around it.
    errors = [
        error_entry(
            reason * 100 + n,
            f"FOLIO refused to create the item (422): {'x' * 150} {reason}"
            if reason
            else "Could not reach FOLIO",
            f"MS.{'9' * 30}.{n}",
        )
        for reason in range(MAX_REASONS + 5)
        for n in range(MAX_RECORDS_PER_REASON + 3)
    ]

    comment = build_slack_comment(sync_report(errors), slack_group_id)

    assert comment is not None
    assert len(comment) <= MAX_SLACK_TEXT
    # Whole sections, with the code block closed and the omitted reasons noted.
    assert comment.startswith(f"*{len(errors)} failures in the Axiell to FOLIO sync*")
    assert comment.count("```") == 2
    assert "more reasons, covering" in comment
    assert f"The attached CSV and HTML page list all {len(errors)} failed records." in (
        comment
    )
    assert comment.endswith(PLATFORM_NEXT_STEP)
    assert NEXT_STEP in comment


def test_slack_comment_for_an_outage_does_not_ask_for_record_fixes() -> None:
    comment = build_slack_comment(
        sync_report([error_entry(1, "Could not reach FOLIO")])
    )

    assert comment is not None
    assert comment.endswith(PLATFORM_NEXT_STEP)
    assert NEXT_STEP not in comment


# -- through Chatbot, with the files in S3 --


def test_notifier_posts_to_the_topic() -> None:
    sns = FakeSns()

    FailureNotifier("arn:topic", sns_client=sns, s3_client=FakeS3())(
        sync_report([error_entry(1, "Reason")])
    )

    assert sns.published[0]["TopicArn"] == "arn:topic"
    assert sns.content()["title"] == "1 failure in the Axiell to FOLIO sync"


def test_notifier_mentions_its_slack_group() -> None:
    sns = FakeSns()

    FailureNotifier(
        "arn:topic", sns_client=sns, slack_group_id="S0123ABCD", s3_client=FakeS3()
    )(sync_report([error_entry(1, "Reason")]))

    assert sns.content()["description"].startswith("<!subteam^S0123ABCD> ")


def test_notifier_skips_dry_runs_and_clean_runs() -> None:
    sns, s3 = FakeSns(), FakeS3()
    notifier = FailureNotifier("arn:topic", sns_client=sns, s3_client=s3)

    notifier(sync_report([error_entry(1, "Reason")], dry_run=True))
    notifier(sync_report([]))

    assert sns.published == []
    assert s3.objects == {}


def test_notifier_writes_the_page_and_csv_and_links_to_them() -> None:
    sns, s3 = FakeSns(), FakeS3()

    FailureNotifier("arn:topic", sns_client=sns, s3_client=s3)(
        sync_report([error_entry(1, "Reason")])
    )

    page = s3.objects["manifests/axiell_uat/20261207T1000.failures.html"]
    assert page["Bucket"] == "wellcomecollection-axiell-folio-sync-manifests"
    assert page["ContentType"] == "text/html; charset=utf-8"
    assert b"<td>collect:1</td>" in page["Body"]
    table = s3.objects["manifests/axiell_uat/20261207T1000.failures.csv"]
    assert table["ContentType"] == "text/csv; charset=utf-8"
    assert b"collect:1" in table["Body"]
    description = sns.content()["description"]
    assert "20261207T1000.failures.html" in description
    assert "20261207T1000.failures.csv" in description


def test_notifier_links_to_the_run_report_if_the_page_is_not_written() -> None:
    sns = FakeSns()

    FailureNotifier("arn:topic", sns_client=sns, s3_client=FakeS3(fail=True))(
        sync_report([error_entry(1, "Reason")])
    )

    assert "|See the run report>" in sns.content()["description"]


def test_notifier_never_raises() -> None:
    # A raise here would fail the run after its writes, and the retry would
    # rewrite the whole changeset.
    FailureNotifier(
        "arn:topic", sns_client=FakeSns(fail=True), s3_client=FakeS3(fail=True)
    )(sync_report([error_entry(1, "Reason")]))


# -- uploaded to Slack --


def test_notifier_uploads_both_files_to_slack_and_writes_nothing_to_s3() -> None:
    sns, s3, slack = FakeSns(), FakeS3(), FakeSlack()

    FailureNotifier(
        "arn:topic", sns_client=sns, s3_client=s3, slack_upload=slack_upload(slack)
    )(sync_report([error_entry(1, "Reason", "MS.1")]))

    assert sns.published == []
    assert s3.objects == {}
    csv_ticket, csv_upload, html_ticket, html_upload, complete = slack.requests
    assert csv_ticket.headers["Authorization"] == "Bearer xoxb-test"
    name = b"filename=axiell-folio-sync-axiell_uat-20261207T1000-failures"
    assert name + b".csv" in csv_ticket.content
    assert name + b".html" in html_ticket.content
    assert b"MS.1" in csv_upload.content
    assert b"<td>MS.1</td>" in html_upload.content
    # Both files are posted together, as one message carrying the summary.
    body = json.loads(complete.content)
    assert body["channel_id"] == "C0TEST"
    assert body["files"] == [
        {"id": "F1", "title": "1 failure in the Axiell to FOLIO sync (CSV)"},
        {"id": "F2", "title": "1 failure in the Axiell to FOLIO sync (HTML)"},
    ]
    assert (
        "The attached CSV and HTML page list all 1 failed record."
        in body["initial_comment"]
    )


def test_notifier_uses_s3_and_chatbot_while_the_token_is_a_placeholder() -> None:
    sns, s3, slack = FakeSns(), FakeS3(), FakeSlack()

    FailureNotifier(
        "arn:topic",
        sns_client=sns,
        s3_client=s3,
        slack_upload=slack_upload(slack, token=None),
    )(sync_report([error_entry(1, "Reason")]))

    assert slack.requests == []
    assert sorted(s3.objects) == [
        "manifests/axiell_uat/20261207T1000.failures.csv",
        "manifests/axiell_uat/20261207T1000.failures.html",
    ]
    assert len(sns.published) == 1


def test_notifier_falls_back_to_s3_and_chatbot_if_the_upload_fails() -> None:
    # not_in_channel is what Slack returns when the bot was never invited.
    sns, s3, slack = FakeSns(), FakeS3(), FakeSlack(fail_with="not_in_channel")

    FailureNotifier(
        "arn:topic", sns_client=sns, s3_client=s3, slack_upload=slack_upload(slack)
    )(sync_report([error_entry(1, "Reason")]))

    # Slack holds nothing, so the files go to S3 and the Chatbot summary links
    # them, as it does while Slack is not set up.
    assert len(slack.requests) == 5
    assert sorted(s3.objects) == [
        "manifests/axiell_uat/20261207T1000.failures.csv",
        "manifests/axiell_uat/20261207T1000.failures.html",
    ]
    description = sns.content()["description"]
    assert "See all the failed records" in description
    assert "Download them as CSV" in description


def test_notifier_falls_back_to_s3_and_chatbot_if_the_token_cannot_be_read() -> None:
    sns, s3, slack = FakeSns(), FakeS3(), FakeSlack()

    def unreadable() -> str | None:
        raise RuntimeError("SSM unavailable")

    FailureNotifier(
        "arn:topic",
        sns_client=sns,
        s3_client=s3,
        slack_upload=SlackUpload("C0TEST", unreadable, http_client=slack.client()),
    )(sync_report([error_entry(1, "Reason")]))

    assert slack.requests == []
    assert len(s3.objects) == 2
    assert "Download them as CSV" in sns.content()["description"]


class _FakeSsm:
    def __init__(self, value: str) -> None:
        self.value = value

    def get_parameter(self, **kwargs: object) -> dict[str, object]:
        assert kwargs == {"Name": "/token", "WithDecryption": True}
        return {"Parameter": {"Value": self.value}}


def test_slack_token_is_none_while_the_parameter_holds_its_placeholder() -> None:
    assert load_slack_token("/token", _FakeSsm("placeholder")) is None
    assert load_slack_token("/token", _FakeSsm(" xoxb-real\n")) == "xoxb-real"
