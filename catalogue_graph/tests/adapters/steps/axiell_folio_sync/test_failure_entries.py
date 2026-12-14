"""What run_sync records for each failed record (platform#6666): the reason,
the stage, and the record it names by record id and object number."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from adapters.steps.axiell_folio_sync.mapping import object_number
from adapters.steps.axiell_folio_sync.models import AxiellFolioSyncEvent, SyncErrorEntry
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

# The GUID the record moved away from, not the one its row now carries.
SUPERSEDED_GUID = "00000000-0000-4000-8000-000000000099"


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
