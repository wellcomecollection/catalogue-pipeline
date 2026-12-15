"""The full list of failures: the HTML page, the CSV, and the next steps."""

from __future__ import annotations

import pytest

from adapters.steps.axiell_folio_sync.failure_notifier import build_failure_message
from adapters.steps.axiell_folio_sync.failure_report import (
    NEXT_STEP,
    PLATFORM_NEXT_STEP,
    render_failure_csv,
    render_failure_report,
)
from tests.adapters.steps.axiell_folio_sync.failure_fixtures import (
    csv_rows,
    error_entry,
    sync_report,
)


def test_html_report_lists_every_failed_record_by_reason() -> None:
    errors = [error_entry(n, "Missing normal location (MARC 984$b)") for n in range(25)]
    errors.append(error_entry(100, "Bad <title> & more", "MS.100"))
    # The detail is FOLIO's raw response text, the value most likely to hold
    # markup.
    refused = error_entry(101, "FOLIO refused to create the item (422)")
    refused.error = "<b>refused</b> <script>alert(1)</script>"
    errors.append(refused)

    page = render_failure_report(sync_report(errors))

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


def test_csv_has_one_row_per_failed_record_grouped_by_reason() -> None:
    errors = [error_entry(n, "Missing normal location (MARC 984$b)") for n in range(3)]
    errors.append(error_entry(100, 'Title, with "quotes"', "MS.100"))

    body = render_failure_csv(sync_report(errors))

    # The byte order mark makes Excel read the file as UTF-8.
    assert body.startswith(b"\xef\xbb\xbf")
    rows = csv_rows(body)
    assert rows[0] == [
        "Object number",
        "Record id",
        "Reason",
        "Stage",
        "Changeset",
        "Detail",
        "Time",
    ]
    assert [row[2] for row in rows[1:]] == [
        "Missing normal location (MARC 984$b)",
        "Missing normal location (MARC 984$b)",
        "Missing normal location (MARC 984$b)",
        'Title, with "quotes"',
    ]
    assert rows[4][:2] == ["MS.100", "collect:100"]


def test_csv_keeps_values_a_spreadsheet_would_run_as_formulas_as_text() -> None:
    error = error_entry(1, "Reason", "-MS.1")
    error.error = '=HYPERLINK("https://example.org","click")'

    [_, row] = csv_rows(render_failure_csv(sync_report([error])))

    assert row[0] == "'-MS.1"
    assert row[5] == '\'=HYPERLINK("https://example.org","click")'
    # Values that are not formulas are left as they are.
    assert row[1] == "collect:1"
    assert row[2] == "Reason"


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
    errors = [error_entry(n, reason) for n, reason in enumerate(reasons)]

    message = build_failure_message(sync_report(errors))
    page = render_failure_report(sync_report(errors))

    assert message is not None
    assert message.next_steps == expected
    for step in (NEXT_STEP, PLATFORM_NEXT_STEP):
        assert (step in page) == (step in expected)
