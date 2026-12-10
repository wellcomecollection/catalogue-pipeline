"""Failed records are reported by reason and object number (platform#6666).

Covers the reason on each error entry, the record it names, and the summary
posted to Collection Information.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

import httpx
import pytest

from adapters.steps.axiell_folio_sync.failure_notifier import (
    MAX_REASONS,
    MAX_RECORDS_PER_REASON,
    FailureNotifier,
    build_failure_message,
)
from adapters.steps.axiell_folio_sync.failure_report import (
    NEXT_STEP,
    PLATFORM_NEXT_STEP,
    failure_csv_key,
    failure_report_key,
    render_failure_csv,
    render_failure_report,
)
from adapters.steps.axiell_folio_sync.failures import (
    is_about_the_record,
    reason_for_exception,
)
from adapters.steps.axiell_folio_sync.mapping import object_number
from adapters.steps.axiell_folio_sync.models import (
    AxiellFolioSyncEvent,
    FolioTarget,
    SyncErrorEntry,
    SyncSource,
)
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from adapters.steps.axiell_folio_sync.run_axiell_folio_sync import run_sync
from adapters.utils.axiell_changeset_reader import SupersededGuid
from clients.folio_client import FolioHttpError
from tests.adapters.steps.axiell_folio_sync.test_axiell_folio_sync import (
    SELECTED,
    FakeRefCache,
    _FakeInventory,
    _row,
)

OBJECT_NUMBER_035 = (
    "<datafield tag='035'><subfield code='a'>(AltRefNo)MS.8204</subfield></datafield>"
)
WITH_OBJECT_NUMBER = SELECTED.replace("</record>", OBJECT_NUMBER_035 + "</record>")
NO_NORMAL_LOCATION = WITH_OBJECT_NUMBER.replace(
    "<datafield tag='984'><subfield code='b'>NORMAL/PATH</subfield></datafield>", ""
)


# -- the FOLIO error and its reason --


def test_folio_error_keeps_the_one_line_summary_and_folio_messages() -> None:
    body = {"errors": [{"message": "Holdings record does not exist"}]}

    error = FolioHttpError("POST", "/inventory/items", 422, body)

    assert str(error) == f"POST /inventory/items failed: 422 {body}"
    assert (error.method, error.status) == ("POST", 422)
    assert error.messages == ["Holdings record does not exist"]


@pytest.mark.parametrize(
    ("data", "messages"),
    [
        ({"message": "Not found"}, ["Not found"]),
        ("  plain text error  ", ["plain text error"]),
        ({}, []),
        (None, []),
    ],
)
def test_folio_error_reads_each_response_shape(data: Any, messages: list[str]) -> None:
    assert FolioHttpError("GET", "/x", 400, data).messages == messages


def test_reason_names_the_request_and_folio_message_without_record_ids() -> None:
    error = FolioHttpError(
        "PUT",
        "/inventory/items/5ae77cf1-e8ee-56d8-8b4e-d1566033581c",
        422,
        {
            "errors": [
                {"message": "Item 5ae77cf1-e8ee-56d8-8b4e-d1566033581c is checked out"}
            ]
        },
    )

    assert reason_for_exception(error) == (
        "FOLIO refused to update the item (422): Item <id> is checked out"
    )


def test_reason_for_a_server_error_or_network_failure() -> None:
    assert reason_for_exception(
        FolioHttpError("POST", "/holdings-storage/holdings", 503, "busy")
    ) == ("FOLIO server error (503) trying to create the holdings")
    assert (
        reason_for_exception(httpx.ConnectError("refused")) == "Could not reach FOLIO"
    )


# -- error entries --


def _captured_report(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_to_s3(model: Any, s3_uri: str) -> None:
        captured["report"] = model

    monkeypatch.setattr("utils.reporting.pydantic_to_s3_json", fake_to_s3)
    return captured


def test_mapping_failure_records_reason_and_object_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _captured_report(monkeypatch)

    run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        [_row("collect:1", NO_NORMAL_LOCATION)],
        FakeRefCache(),  # type: ignore[arg-type]
        _FakeInventory(),
        dry_run=True,
        manifest_bucket="bucket-1",
    )

    [entry] = captured["report"].errors
    assert entry.stage == "mapping"
    assert entry.reason == "Missing normal location (MARC 984$b)"
    assert (entry.record_id, entry.object_number) == ("collect:1", "MS.8204")


class _RejectingInventory(_FakeInventory):
    """Nothing exists yet, and FOLIO refuses to create the item."""

    def post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        if path == "/inventory/items":
            raise FolioHttpError(
                "POST", path, 422, {"errors": [{"message": "Barcode must be unique"}]}
            )
        return {}

    def delete(self, path: str) -> dict[str, Any]:
        return {}


def test_folio_refusal_records_a_readable_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _captured_report(monkeypatch)

    run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        [_row("collect:1", WITH_OBJECT_NUMBER)],
        FakeRefCache(),  # type: ignore[arg-type]
        _RejectingInventory(),
        dry_run=False,
        manifest_bucket="bucket-1",
    )

    [entry] = captured["report"].errors
    assert entry.stage == "upsert"
    assert entry.reason == (
        "FOLIO refused to create the item (422): Barcode must be unique"
    )
    assert entry.object_number == "MS.8204"


# The GUID the record moved away from, not the one its row now carries.
SUPERSEDED_GUID = "00000000-0000-4000-8000-000000000099"


class _FailingSuppressInventory:
    """Every record for a GUID exists, and FOLIO refuses to update any of them."""

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        list_key = {
            "/inventory/items": "items",
            "/holdings-storage/holdings": "holdingsRecords",
            "/inventory/instances": "instances",
        }.get(path)
        return {list_key: [{"id": f"{path}#id"}]} if list_key else {}

    def post(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        raise AssertionError("suppression must not POST")

    def put(self, path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        raise FolioHttpError("PUT", path, 422, {"errors": [{"message": "Refused"}]})

    def delete(self, path: str) -> dict[str, Any]:
        raise AssertionError("suppression must not hard-delete")


def _superseded_failure(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]
) -> SyncErrorEntry:
    captured = _captured_report(monkeypatch)

    run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        rows,
        FakeRefCache(),  # type: ignore[arg-type]
        _FailingSuppressInventory(),
        dry_run=False,
        manifest_bucket="bucket-1",
        deletions=[
            SupersededGuid(
                fact_id="collect:1/old-guid/cs1",
                record_id="collect:1",
                guid=SUPERSEDED_GUID,
                changeset_id="cs1",
                last_modified=datetime(2026, 1, 1, tzinfo=UTC),
            )
        ],
    )

    # The error for the superseded GUID; the row itself may fail separately.
    [entry] = [e for e in captured["report"].errors if e.source_id == SUPERSEDED_GUID]
    return cast(SyncErrorEntry, entry)


def test_failed_superseded_deletion_names_the_record_from_its_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The record moved to a new GUID in this changeset, so its row was read too.
    entry = _superseded_failure(monkeypatch, [_row("collect:1", NO_NORMAL_LOCATION)])

    assert entry.record_id == "collect:1"
    assert entry.object_number == "MS.8204"


def test_failed_superseded_deletion_without_its_row_has_no_object_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = _superseded_failure(monkeypatch, [])

    assert entry.record_id == "collect:1"
    assert entry.object_number is None


def test_run_sync_hands_the_report_to_the_notifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _captured_report(monkeypatch)
    notified: list[AxiellFolioSyncReport] = []

    run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        [_row("collect:1", NO_NORMAL_LOCATION)],
        FakeRefCache(),  # type: ignore[arg-type]
        _FakeInventory(),
        dry_run=True,
        manifest_bucket="bucket-1",
        failure_notifier=notified.append,
    )

    [report] = notified
    assert len(report.errors) == 1


def test_object_number_never_raises() -> None:
    assert object_number(WITH_OBJECT_NUMBER) == "MS.8204"
    assert object_number(SELECTED) is None
    assert object_number("<record><oops") is None
    assert object_number(None) is None


# -- the summary --


def _error(
    record: int, reason: str | None, number: str | None = None
) -> SyncErrorEntry:
    return SyncErrorEntry(
        source_id=f"collect:{record}",
        changeset_id="cs1",
        stage="mapping",
        error="detail",
        timestamp="2026-12-07T10:00:00+00:00",
        reason=reason,
        record_id=f"collect:{record}",
        object_number=number,
    )


def _report(
    errors: list[SyncErrorEntry],
    *,
    dry_run: bool = False,
    source: SyncSource = "axiell_uat",
    folio_target: FolioTarget = "test",
) -> AxiellFolioSyncReport:
    return AxiellFolioSyncReport(
        job_id="20261207T1000",
        source=source,
        changeset_ids=["cs1"],
        dry_run=dry_run,
        folio_target=folio_target,
        counts={},
        errors=errors,
        s3_bucket="wellcomecollection-axiell-folio-sync-manifests",
    )


def test_no_message_when_nothing_failed() -> None:
    assert build_failure_message(_report([])) is None


def test_failures_grouped_by_reason_largest_first() -> None:
    message = build_failure_message(
        _report(
            [
                _error(1, "Missing title (MARC 245$a)", "MS.1"),
                _error(2, "Missing normal location (MARC 984$b)", "MS.2"),
                _error(3, "Missing normal location (MARC 984$b)"),
                _error(4, None),
            ]
        )
    )

    assert message is not None
    assert message.title == "Axiell to FOLIO sync: 4 failure(s)"
    text = message.text
    assert "*Axiell Collections:* AxC UAT" in text
    assert "*FOLIO:* FOLIO test" in text
    assert (
        "*Changesets:* cs1\n\n4 failed records, grouped by reason, are listed below:\n"
        "```\nMissing normal location (MARC 984$b) (2 records)\n"
    ) in text
    # The records end in a closed code block, before the link.
    assert "- MS.1 (collect:1)\n```\n<https://s3.console.aws.amazon.com/" in text
    assert text.index("Missing normal location (MARC 984$b) (2 records)") < text.index(
        "Missing title (MARC 245$a) (1 record)"
    )
    # Named by object number where the record has one, else by record id.
    assert "- MS.2 (collect:2)" in text
    assert "- collect:3" in text
    assert "Cause not recorded (1 record)" in text
    assert (
        "https://s3.console.aws.amazon.com/s3/object/"
        "wellcomecollection-axiell-folio-sync-manifests?region=eu-west-1"
        "&prefix=manifests/axiell_uat/20261207T1000.json"
    ) in text


def test_message_names_the_axiell_and_folio_environments() -> None:
    message = build_failure_message(
        _report([_error(1, "Reason")], source="axiell", folio_target="prod")
    )

    assert message is not None
    assert "*Axiell Collections:* AxC Prod" in message.text
    assert "*FOLIO:* FOLIO production" in message.text


def test_message_mentions_the_slack_group_when_given() -> None:
    errors = [_error(1, "Missing title (MARC 245$a)")]

    mentioned = build_failure_message(_report(errors), slack_group_id="S0123ABCD")
    unmentioned = build_failure_message(_report(errors))

    assert mentioned is not None and unmentioned is not None
    assert mentioned.text.startswith("<!subteam^S0123ABCD> ")
    assert "subteam" not in unmentioned.text


def test_bulk_failure_is_capped_per_reason_and_by_reason() -> None:
    errors = [_error(n, "FOLIO refused to create the item (422)") for n in range(50)]
    errors += [_error(100 + n, f"Reason {n}") for n in range(MAX_REASONS + 2)]

    message = build_failure_message(_report(errors))

    assert message is not None
    text = message.text
    # The large group shows its first records; the other reasons have one each,
    # and only MAX_REASONS reasons are shown in all.
    assert text.count("- collect:") == MAX_RECORDS_PER_REASON + MAX_REASONS - 1
    assert f"- and {50 - MAX_RECORDS_PER_REASON} more" in text
    assert "And 3 more reasons, covering 3 records." in text
    assert len(text) <= 8000


def test_message_links_to_the_html_report_when_written() -> None:
    report = _report([_error(1, "Reason")])

    with_page = build_failure_message(
        report, html_report_key=failure_report_key(report)
    )
    without_page = build_failure_message(report)

    assert with_page is not None and without_page is not None
    assert (
        "<https://s3.console.aws.amazon.com/s3/object/"
        "wellcomecollection-axiell-folio-sync-manifests?region=eu-west-1"
        "&prefix=manifests/axiell_uat/20261207T1000.failures.html"
        "|See all the failed records>"
    ) in with_page.text
    assert "|See the run report>" not in with_page.text
    assert "|See the run report>" in without_page.text


def test_html_report_lists_every_failed_record_by_reason() -> None:
    errors = [_error(n, "Missing normal location (MARC 984$b)") for n in range(25)]
    errors.append(_error(100, "Bad <title> & more", "MS.100"))
    # The detail is FOLIO's raw response text, the value most likely to hold
    # markup.
    refused = _error(101, "FOLIO refused to create the item (422)")
    refused.error = "<b>refused</b> <script>alert(1)</script>"
    errors.append(refused)

    page = render_failure_report(_report(errors))

    # No cap: every record is listed, unlike the Slack summary.
    assert all(f"<td>collect:{n}</td>" in page for n in range(25))
    assert "Missing normal location (MARC 984$b) (25 records)" in page
    assert "<dt>Axiell Collections</dt><dd>AxC UAT</dd>" in page
    assert "<dt>FOLIO</dt><dd>FOLIO test</dd>" in page
    # Record values are escaped, so a reason cannot break the page.
    assert "Bad &lt;title&gt; &amp; more (1 record)" in page
    assert "<td>MS.100</td>" in page
    assert "<title>" not in page.split("</title>", 1)[1]
    assert (
        "<pre>&lt;b&gt;refused&lt;/b&gt; &lt;script&gt;alert(1)&lt;/script&gt;</pre>"
        in page
    )
    assert "<b>" not in page and "<script>" not in page


def test_message_links_to_the_page_and_the_csv() -> None:
    report = _report([_error(1, "Reason")])

    message = build_failure_message(
        report,
        html_report_key=failure_report_key(report),
        csv_report_key=failure_csv_key(report),
    )

    assert message is not None
    last_line = message.text.splitlines()[-1]
    assert last_line.startswith("<https://s3.console.aws.amazon.com/")
    assert "20261207T1000.failures.html|See all the failed records> or <" in last_line
    assert last_line.endswith("20261207T1000.failures.csv|Download them as CSV>")


@pytest.mark.parametrize(
    ("reasons", "expected"),
    [
        (["Missing title (MARC 245$a)"], [NEXT_STEP]),
        # A FOLIO outage: no record needs editing, so none is asked for.
        (
            [
                "Could not reach FOLIO",
                "FOLIO server error (503) trying to create the item",
                "Unexpected error: error",
                "Mapping configuration error",
            ],
            [PLATFORM_NEXT_STEP],
        ),
        (
            ["Missing title (MARC 245$a)", "Could not reach FOLIO"],
            [NEXT_STEP, PLATFORM_NEXT_STEP],
        ),
        # A FOLIO refusal can be about the record, such as a duplicate barcode.
        (["FOLIO refused to create the item (422): Barcode exists"], [NEXT_STEP]),
        ([None], [NEXT_STEP]),
    ],
)
def test_next_steps_are_chosen_by_reason(
    reasons: list[str | None], expected: list[str]
) -> None:
    errors = [_error(n, reason) for n, reason in enumerate(reasons)]

    message = build_failure_message(_report(errors))
    page = render_failure_report(_report(errors))

    assert message is not None
    assert message.next_steps == expected
    for step in (NEXT_STEP, PLATFORM_NEXT_STEP):
        assert (step in page) == (step in expected)


@pytest.mark.parametrize(
    ("exc", "about_the_record"),
    [
        (httpx.ConnectError("refused"), False),
        (FolioHttpError("POST", "/inventory/items", 503, {}), False),
        (RuntimeError("error"), False),
        (FolioHttpError("POST", "/inventory/items", 422, {}), True),
    ],
)
def test_outage_reasons_are_not_about_the_record(
    exc: BaseException, about_the_record: bool
) -> None:
    # Ties the reasons the sync actually records to the next step chosen.
    assert is_about_the_record(reason_for_exception(exc)) is about_the_record


def test_csv_has_one_row_per_failed_record_grouped_by_reason() -> None:
    errors = [_error(n, "Missing normal location (MARC 984$b)") for n in range(3)]
    errors.append(_error(100, 'Title, with "quotes"', "MS.100"))

    body = render_failure_csv(_report(errors))

    # The byte order mark makes Excel read the file as UTF-8.
    assert body.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
    assert rows[0] == [
        "Reason",
        "Object number",
        "Record",
        "Stage",
        "Changeset",
        "Detail",
        "Time",
    ]
    assert [row[0] for row in rows[1:]] == [
        "Missing normal location (MARC 984$b)",
        "Missing normal location (MARC 984$b)",
        "Missing normal location (MARC 984$b)",
        'Title, with "quotes"',
    ]
    assert rows[4][1:3] == ["MS.100", "collect:100"]


def test_csv_keeps_values_a_spreadsheet_would_run_as_formulas_as_text() -> None:
    error = _error(1, "Reason", "-MS.1")
    error.error = '=HYPERLINK("https://example.org","click")'

    body = render_failure_csv(_report([error]))

    [_, row] = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
    assert row[1] == "'-MS.1"
    assert row[5] == '\'=HYPERLINK("https://example.org","click")'
    # Values that are not formulas are left as they are.
    assert row[0] == "Reason"
    assert row[2] == "collect:1"


class _FakeS3:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.objects: dict[str, dict[str, Any]] = {}

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("S3 unavailable")
        self.objects[kwargs["Key"]] = kwargs
        return {}


class _FakeSns:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.published: list[dict[str, Any]] = []

    def publish(self, **kwargs: Any) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("SNS unavailable")
        self.published.append(kwargs)
        return {"MessageId": "m1", "ResponseMetadata": {"HTTPStatusCode": 200}}


def test_notifier_posts_to_the_topic() -> None:
    sns = _FakeSns()

    FailureNotifier("arn:topic", sns_client=sns, s3_client=_FakeS3())(
        _report([_error(1, "Reason")])
    )

    [published] = sns.published
    assert published["TopicArn"] == "arn:topic"
    payload = json.loads(json.loads(published["Message"])["default"])
    assert payload["content"]["title"] == "Axiell to FOLIO sync: 1 failure(s)"


def test_notifier_mentions_its_slack_group() -> None:
    sns = _FakeSns()

    FailureNotifier(
        "arn:topic", sns_client=sns, slack_group_id="S0123ABCD", s3_client=_FakeS3()
    )(_report([_error(1, "Reason")]))

    [published] = sns.published
    payload = json.loads(json.loads(published["Message"])["default"])
    assert payload["content"]["description"].startswith("<!subteam^S0123ABCD> ")


def test_notifier_skips_dry_runs_and_clean_runs() -> None:
    sns = _FakeSns()
    s3 = _FakeS3()
    notifier = FailureNotifier("arn:topic", sns_client=sns, s3_client=s3)

    notifier(_report([_error(1, "Reason")], dry_run=True))
    notifier(_report([]))

    assert sns.published == []
    assert s3.objects == {}


def test_notifier_writes_the_page_and_csv_and_links_to_them() -> None:
    sns = _FakeSns()
    s3 = _FakeS3()

    FailureNotifier("arn:topic", sns_client=sns, s3_client=s3)(
        _report([_error(1, "Reason")])
    )

    page = s3.objects["manifests/axiell_uat/20261207T1000.failures.html"]
    assert page["Bucket"] == "wellcomecollection-axiell-folio-sync-manifests"
    assert page["ContentType"] == "text/html; charset=utf-8"
    assert b"<td>collect:1</td>" in page["Body"]
    table = s3.objects["manifests/axiell_uat/20261207T1000.failures.csv"]
    assert table["ContentType"] == "text/csv; charset=utf-8"
    assert b"collect:1" in table["Body"]
    [published] = sns.published
    payload = json.loads(json.loads(published["Message"])["default"])
    assert "20261207T1000.failures.html" in payload["content"]["description"]
    assert "20261207T1000.failures.csv" in payload["content"]["description"]


def test_notifier_links_to_the_run_report_if_the_page_is_not_written() -> None:
    sns = _FakeSns()

    FailureNotifier("arn:topic", sns_client=sns, s3_client=_FakeS3(fail=True))(
        _report([_error(1, "Reason")])
    )

    [published] = sns.published
    payload = json.loads(json.loads(published["Message"])["default"])
    assert "|See the run report>" in payload["content"]["description"]


def test_notifier_never_raises() -> None:
    # A raise here would fail the run after its writes, and the retry would
    # rewrite the whole changeset.
    FailureNotifier(
        "arn:topic", sns_client=_FakeSns(fail=True), s3_client=_FakeS3(fail=True)
    )(_report([_error(1, "Reason")]))
