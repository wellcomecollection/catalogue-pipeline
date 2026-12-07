"""The run report carries what the FOLIO activity log needs (platform#6837).

Each record's entry holds the FOLIO ids it wrote, the report holds the account
the run used, and the activity log is generated from those alone.
"""

from __future__ import annotations

import csv
import io
from typing import Any

import pytest

from adapters.steps.axiell_folio_sync.mapping import (
    _holdings_id,
    _instance_id,
    _item_id,
)
from adapters.steps.axiell_folio_sync.models import (
    AxiellFolioSyncEvent,
    SyncDeletionEntry,
)
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from adapters.steps.axiell_folio_sync.run_axiell_folio_sync import run_sync
from scripts.axiell_folio_activity_log import write_activity_log
from tests.adapters.steps.axiell_folio_sync.test_axiell_folio_sync import (
    SELECTED,
    FakeRefCache,
    _FakeInventory,
    _row,
    _superseded,
    _SuppressInventory,
)

GUID = "00000000-0000-4000-8000-000000000001"


def _captured_report(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_to_s3(model: Any, s3_uri: str) -> None:
        captured["report"] = model

    monkeypatch.setattr("utils.reporting.pydantic_to_s3_json", fake_to_s3)
    return captured


def test_dry_run_report_records_the_ids_and_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _captured_report(monkeypatch)

    run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        [_row("sel", SELECTED)],
        FakeRefCache(),  # type: ignore[arg-type]
        _FakeInventory(),
        dry_run=True,
        folio_account="sync-user",
        manifest_bucket="bucket-1",
    )

    report: AxiellFolioSyncReport = captured["report"]
    assert report.folio_account == "sync-user"
    [entry] = report.successful
    assert (entry.instance_id, entry.holdings_id, entry.item_id) == (
        _instance_id(GUID),
        _holdings_id(GUID),
        _item_id(GUID),
    )

    log = report.activity_log()
    assert [(line.record_type, line.action, line.folio_id) for line in log] == [
        ("instance", "create", _instance_id(GUID)),
        ("holdings", "create", _holdings_id(GUID)),
        ("item", "create", _item_id(GUID)),
    ]
    assert {line.folio_target for line in log} == {"prod"}
    assert {line.account for line in log} == {"sync-user"}
    assert {line.source_id for line in log} == {"sel"}
    assert {line.timestamp for line in log} == {entry.timestamp}
    # A dry run's log is what the run would have written.
    assert all(line.dry_run for line in log)


def test_cascade_is_logged_child_first_under_the_axiell_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _captured_report(monkeypatch)

    run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        [],
        FakeRefCache(),  # type: ignore[arg-type]
        _SuppressInventory(),
        dry_run=False,
        folio_account="sync-user",
        manifest_bucket="bucket-1",
        deletions=[_superseded(GUID)],
    )

    log = captured["report"].activity_log()
    assert [(line.record_type, line.action, line.folio_id) for line in log] == [
        ("item", "suppress", "/inventory/items#id"),
        ("holdings", "suppress", "/holdings-storage/holdings#id"),
        ("instance", "suppress", "/inventory/instances#id"),
    ]
    assert {line.source_id for line in log} == {f"rec-{GUID}"}
    assert not any(line.dry_run for line in log)


def _report(**deletion: Any) -> AxiellFolioSyncReport:
    return AxiellFolioSyncReport(
        job_id="job-1",
        dry_run=False,
        folio_target="test",
        folio_account="sync-user",
        counts={},
        deletions=[
            SyncDeletionEntry(
                guid=GUID,
                record_id="rec-1",
                changeset_id="cs1",
                reason="superseded",
                timestamp="2026-12-03T10:00:00+00:00",
                **deletion,
            )
        ],
    )


def test_lookups_that_changed_nothing_are_not_logged() -> None:
    report = _report(
        item_action="suppress",
        item_id="item-1",
        holdings_action="already_suppressed",
        holdings_id="holdings-1",
        instance_action="skip",
        instance_id=None,
    )

    assert [line.folio_id for line in report.activity_log()] == ["item-1"]


def test_partial_hard_delete_logs_the_records_it_removed() -> None:
    # The holdings delete failed, so the cascade stopped before the instance.
    report = _report(
        item_action="delete",
        item_id="item-1",
        holdings_action=None,
        instance_action=None,
    )

    assert [(line.action, line.folio_id) for line in report.activity_log()] == [
        ("delete", "item-1")
    ]


def test_reports_written_before_the_ids_still_load() -> None:
    report = AxiellFolioSyncReport.model_validate_json(
        '{"job_id": "job-1", "dry_run": false, "folio_target": "test",'
        ' "counts": {}, "successful": [{"source_id": "sel", "changeset_id": "cs1",'
        ' "instance_action": "update", "holdings_action": "update",'
        ' "item_action": "update", "timestamp": "2026-12-01T00:00:00+00:00"}]}'
    )

    assert report.folio_account is None
    assert report.successful[0].instance_id is None


def test_script_writes_one_csv_line_per_write() -> None:
    report = _report(
        item_action="delete",
        item_id="item-1",
        holdings_action="delete",
        holdings_id="holdings-1",
        instance_action="delete",
        instance_id="instance-1",
    )
    out = io.StringIO()

    assert write_activity_log([report], out) == 3

    rows = list(csv.DictReader(io.StringIO(out.getvalue())))
    assert rows[0] == {
        "timestamp": "2026-12-03T10:00:00+00:00",
        "folio_target": "test",
        "account": "sync-user",
        "action": "delete",
        "record_type": "item",
        "folio_id": "item-1",
        "source_id": "rec-1",
        "changeset_id": "cs1",
        "dry_run": "False",
    }
    assert [row["folio_id"] for row in rows] == ["item-1", "holdings-1", "instance-1"]
