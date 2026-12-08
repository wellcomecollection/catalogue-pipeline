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
    SyncErrorEntry,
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


# -- upserts that fail partway --


class _PartialInventory:
    """FOLIO where some records exist, one kind of write fails, and deletes may fail."""

    def __init__(
        self,
        *,
        existing: tuple[str, ...] = (),
        failing_path: str,
        delete_fails: bool = False,
    ) -> None:
        self.existing = existing
        self.failing_path = failing_path
        self.delete_fails = delete_fails
        self.deleted: list[str] = []

    def get(self, path: str, params: Any = None) -> dict[str, Any]:
        list_key = {
            "/inventory/instances": "instances",
            "/holdings-storage/holdings": "holdingsRecords",
            "/inventory/items": "items",
        }[path]
        folio_id = params["query"].split('"')[1]
        return {list_key: [{"id": folio_id}]} if path in self.existing else {}

    def post(self, path: str, payload: Any) -> dict[str, Any]:
        if path == self.failing_path:
            raise RuntimeError(f"POST {path} failed: 422 rejected")
        return {}

    def put(self, path: str, payload: Any) -> dict[str, Any]:
        if path.startswith(self.failing_path):
            raise RuntimeError(f"PUT {path} failed: 422 rejected")
        return {}

    def delete(self, path: str) -> dict[str, Any]:
        if self.delete_fails:
            raise RuntimeError(f"DELETE {path} failed: 500")
        self.deleted.append(path)
        return {}


def _run_partial(
    monkeypatch: pytest.MonkeyPatch, folio: _PartialInventory
) -> tuple[AxiellFolioSyncReport, Any]:
    captured = _captured_report(monkeypatch)
    response = run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        [_row("sel", SELECTED)],
        FakeRefCache(),  # type: ignore[arg-type]
        folio,
        dry_run=False,
        folio_account="sync-user",
        manifest_bucket="bucket-1",
    )
    return captured["report"], response


def test_update_made_before_a_failure_is_logged_but_the_record_still_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The instance exists and is updated; the holdings write then fails. The
    # update is not undone, so it belongs in the activity log.
    report, response = _run_partial(
        monkeypatch,
        _PartialInventory(
            existing=("/inventory/instances",),
            failing_path="/holdings-storage/holdings",
        ),
    )

    assert report.successful == []
    assert response.counts["failed"] == 1
    [error] = report.errors
    assert (error.instance_action, error.instance_id) == ("update", _instance_id(GUID))
    assert error.holdings_action is None
    assert [
        (line.record_type, line.action, line.folio_id) for line in report.activity_log()
    ] == [("instance", "update", _instance_id(GUID))]


def test_records_created_then_rolled_back_are_logged_both_ways(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Nothing exists: the instance and holdings are created, the item create
    # fails, and both are deleted again, holdings first.
    folio = _PartialInventory(failing_path="/inventory/items")

    report, _ = _run_partial(monkeypatch, folio)

    [error] = report.errors
    assert [(r.record_type, r.id) for r in error.rolled_back] == [
        ("holdings", _holdings_id(GUID)),
        ("instance", _instance_id(GUID)),
    ]
    assert [
        (line.record_type, line.action, line.folio_id) for line in report.activity_log()
    ] == [
        ("instance", "create", _instance_id(GUID)),
        ("holdings", "create", _holdings_id(GUID)),
        ("holdings", "delete", _holdings_id(GUID)),
        ("instance", "delete", _instance_id(GUID)),
    ]
    assert {line.source_id for line in report.activity_log()} == {"sel"}


def test_a_rollback_that_fails_is_not_logged_as_a_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report, _ = _run_partial(
        monkeypatch,
        _PartialInventory(failing_path="/inventory/items", delete_fails=True),
    )

    [error] = report.errors
    assert error.rolled_back == []
    # The creates stand, because the deletes did not happen.
    assert [(line.record_type, line.action) for line in report.activity_log()] == [
        ("instance", "create"),
        ("holdings", "create"),
    ]


def test_a_cascade_failure_is_not_logged_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A cascade's partial writes are listed under deletions, so its error entry
    # adds nothing to the activity log.
    report = _report(
        item_action="suppress",
        item_id="item-1",
        holdings_action=None,
        instance_action=None,
    ).model_copy(
        update={
            "errors": [
                SyncErrorEntry(
                    source_id=GUID,
                    changeset_id="cs1",
                    stage="suppress",
                    error=[{"type": "api", "detail": "failed"}],
                    timestamp="2026-12-03T10:00:00+00:00",
                )
            ]
        }
    )

    assert [line.folio_id for line in report.activity_log()] == ["item-1"]
