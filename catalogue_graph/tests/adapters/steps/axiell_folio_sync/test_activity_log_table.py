"""The activity log table, appended to during the run (platform#6975).

These run against a local sqlite Iceberg catalog, not S3 Tables.
"""

from __future__ import annotations

import io
from collections.abc import Generator
from datetime import UTC, datetime
from typing import Any
from uuid import uuid1

import pyarrow as pa
import pytest
from pyiceberg.exceptions import CommitFailedException
from pyiceberg.table import Table as IcebergTable

from adapters.steps.axiell_folio_sync.activity_log_store import (
    ACTIVITY_LOG_ICEBERG_SCHEMA,
    ACTIVITY_LOG_PARTITION_SPEC,
    ActivityLogWriter,
    activity_log_rows,
    read_activity_log,
)
from adapters.steps.axiell_folio_sync.axiell_folio_sync import activity_log_writer
from adapters.steps.axiell_folio_sync.models import (
    ActivityLogEntry,
    AxiellFolioSyncEvent,
)
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from adapters.steps.axiell_folio_sync.run_axiell_folio_sync import run_sync
from adapters.utils.iceberg import LocalIcebergTableConfig, get_local_table
from scripts.axiell_folio_activity_log import write_activity_log, write_lines
from tests.adapters.steps.axiell_folio_sync.test_activity_log import (
    GUID,
    _captured_report,
    _PartialInventory,
)
from tests.adapters.steps.axiell_folio_sync.test_axiell_folio_sync import (
    SELECTED,
    FakeRefCache,
    _row,
    _superseded,
    _SuppressInventory,
)
from utils.logger import ExecutionContext

FIELDS = list(ActivityLogEntry.model_fields)


@pytest.fixture
def activity_table() -> Generator[IcebergTable, None, None]:
    config = LocalIcebergTableConfig(
        table_name=str(uuid1()),
        namespace="test",
        db_name="test_catalog",
        iceberg_schema=ACTIVITY_LOG_ICEBERG_SCHEMA,
        partition_spec=ACTIVITY_LOG_PARTITION_SPEC,
    )
    table = get_local_table(config)
    try:
        yield table
    finally:
        table.catalog.drop_table(f"test.{config.table_name}")


def _line(source_id: str = "rec-1", folio_id: str = "instance-1") -> ActivityLogEntry:
    return ActivityLogEntry(
        timestamp="2026-12-03T10:00:00.123456+00:00",
        folio_target="test",
        account="sync-user",
        source_id=source_id,
        record_type="instance",
        action="create",
        folio_id=folio_id,
        changeset_id="cs1",
        dry_run=False,
    )


def _writer(table: IcebergTable, **kwargs: Any) -> ActivityLogWriter:
    return ActivityLogWriter(
        lambda: table,
        job_id="job-1",
        source="axiell_uat",
        attempt_id="exec-1/request-1",
        sleep=lambda _: None,
        **kwargs,
    )


def _rows(table: IcebergTable) -> list[dict[str, Any]]:
    table.refresh()
    return sorted(table.scan().to_arrow().to_pylist(), key=lambda row: row["seq"])


def _as_lines(rows: list[dict[str, Any]]) -> list[ActivityLogEntry]:
    return [
        ActivityLogEntry.model_validate(
            {
                **{field: row[field] for field in FIELDS},
                "timestamp": row["timestamp"].isoformat(),
            }
        )
        for row in rows
    ]


# -- the writer --


def test_lines_are_held_until_the_batch_is_full(activity_table: IcebergTable) -> None:
    writer = _writer(activity_table, batch_size=3)

    writer.add([_line(folio_id="a"), _line(folio_id="b")])
    assert _rows(activity_table) == []

    writer.add([_line(folio_id="c")])
    assert [row["folio_id"] for row in _rows(activity_table)] == ["a", "b", "c"]

    writer.add([_line(folio_id="d")])
    writer.close()
    rows = _rows(activity_table)
    assert [row["folio_id"] for row in rows] == ["a", "b", "c", "d"]
    assert [row["seq"] for row in rows] == [0, 1, 2, 3]
    assert len({row["row_id"] for row in rows}) == 4
    assert {row["attempt_id"] for row in rows} == {"exec-1/request-1"}
    assert {(row["job_id"], row["source"]) for row in rows} == {("job-1", "axiell_uat")}


def test_the_line_reads_back_as_it_was_written(activity_table: IcebergTable) -> None:
    writer = _writer(activity_table)
    writer.add([_line()])
    writer.close()

    assert _as_lines(_rows(activity_table)) == [_line()]


def test_every_record_is_flushed_once_time_is_short(
    activity_table: IcebergTable,
) -> None:
    remaining = {"ms": 120_000}
    writer = _writer(
        activity_table, remaining_ms=lambda: remaining["ms"], flush_margin_ms=30_000
    )

    writer.add([_line(folio_id="a")])
    assert _rows(activity_table) == []

    remaining["ms"] = 20_000
    writer.add([_line(folio_id="b")])
    assert [row["folio_id"] for row in _rows(activity_table)] == ["a", "b"]


def test_a_commit_conflict_is_retried_on_fresh_metadata(
    activity_table: IcebergTable,
) -> None:
    # A second handle on the same table, loaded before another writer commits,
    # holds stale metadata, so its first commit is rejected.
    stale = activity_table.catalog.load_table(activity_table.name())
    activity_table.append(
        activity_log_rows(
            [_line(folio_id="other")],
            job_id="job-2",
            source="axiell",
            attempt_id="exec-2/request-2",
        )
    )
    sleeps: list[float] = []
    writer = ActivityLogWriter(
        lambda: stale,
        job_id="job-1",
        source="axiell_uat",
        attempt_id="exec-1/request-1",
        sleep=sleeps.append,
    )

    writer.add([_line(folio_id="mine")])
    writer.close()

    assert len(sleeps) == 1
    assert (writer.appended_lines, writer.failed_lines) == (1, 0)
    assert sorted(row["folio_id"] for row in _rows(activity_table)) == [
        "mine",
        "other",
    ]


class _AlwaysConflicting:
    def __init__(self) -> None:
        self.attempts = 0

    def append(self, rows: pa.Table) -> None:
        self.attempts += 1
        raise CommitFailedException("another writer committed first")

    def refresh(self) -> None:
        pass


def test_an_append_that_keeps_failing_is_counted_and_does_not_raise() -> None:
    table = _AlwaysConflicting()
    writer = ActivityLogWriter(
        lambda: table,  # type: ignore[arg-type, return-value]
        job_id="job-1",
        source="axiell_uat",
        attempt_id="exec-1/request-1",
        max_attempts=5,
        sleep=lambda _: None,
    )

    writer.add([_line(), _line()])
    writer.close()

    assert table.attempts == 5
    assert (writer.appended_lines, writer.failed_lines) == (0, 2)


def test_a_table_that_cannot_be_loaded_is_counted_and_does_not_raise() -> None:
    def missing() -> IcebergTable:
        raise RuntimeError("no such table")

    writer = ActivityLogWriter(
        missing, job_id="job-1", source="axiell_uat", attempt_id="exec-1/request-1"
    )
    writer.add([_line()])
    writer.close()

    assert writer.failed_lines == 1


def test_a_failed_batch_does_not_renumber_the_next(
    activity_table: IcebergTable,
) -> None:
    loads = {"count": 0}

    def flaky() -> IcebergTable:
        loads["count"] += 1
        if loads["count"] == 1:
            raise RuntimeError("throttled")
        return activity_table

    writer = ActivityLogWriter(
        flaky,
        job_id="job-1",
        source="axiell_uat",
        attempt_id="exec-1/request-1",
        batch_size=1,
    )
    writer.add([_line(folio_id="lost")])
    writer.add([_line(folio_id="kept")])

    assert [(row["folio_id"], row["seq"]) for row in _rows(activity_table)] == [
        ("kept", 1)
    ]


def test_row_ids_repeat_for_a_batch_appended_twice(
    activity_table: IcebergTable,
) -> None:
    rows = activity_log_rows(
        [_line()], job_id="job-1", source="axiell_uat", attempt_id="exec-1/request-1"
    )
    activity_table.append(rows)
    activity_table.append(rows)

    assert len({row["row_id"] for row in _rows(activity_table)}) == 1


# -- the run --


def _run(
    monkeypatch: pytest.MonkeyPatch,
    table: IcebergTable,
    folio: Any,
    rows: list[dict[str, Any]],
    **kwargs: Any,
) -> tuple[AxiellFolioSyncReport, ActivityLogWriter]:
    captured = _captured_report(monkeypatch)
    writer = _writer(table)
    run_sync(
        AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
        rows,
        FakeRefCache(),  # type: ignore[arg-type]
        folio,
        dry_run=False,
        folio_target="test",
        folio_account="sync-user",
        manifest_bucket="bucket-1",
        activity_log=writer,
        **kwargs,
    )
    return captured["report"], writer


@pytest.mark.parametrize(
    ("folio", "rows", "deletions"),
    [
        pytest.param(
            _PartialInventory(failing_path="/never"),
            [_row("sel", SELECTED)],
            [],
            id="created",
        ),
        pytest.param(
            _PartialInventory(failing_path="/inventory/items"),
            [_row("sel", SELECTED)],
            [],
            id="created-then-rolled-back",
        ),
        pytest.param(
            _SuppressInventory(), [], [_superseded(GUID)], id="superseded-cascade"
        ),
    ],
)
def test_the_table_holds_the_lines_of_the_report(
    monkeypatch: pytest.MonkeyPatch,
    activity_table: IcebergTable,
    folio: Any,
    rows: list[dict[str, Any]],
    deletions: list[Any],
) -> None:
    report, writer = _run(monkeypatch, activity_table, folio, rows, deletions=deletions)

    assert report.activity_log()
    assert _as_lines(_rows(activity_table)) == report.activity_log()
    assert report.counts["activity_log_append_failed"] == 0


class _Killed(BaseException):
    """Stands in for the Lambda being stopped, which no handler catches."""


class _InventoryKilledOnRecord(_PartialInventory):
    def __init__(self, record: int) -> None:
        super().__init__(failing_path="/never")
        self.record = record
        self.instance_posts = 0

    def post(self, path: str, payload: Any) -> dict[str, Any]:
        if path == "/inventory/instances":
            self.instance_posts += 1
            if self.instance_posts == self.record:
                raise _Killed()
        return super().post(path, payload)


def _selected(n: int) -> dict[str, Any]:
    guid = f"00000000-0000-4000-8000-00000000000{n}"
    return _row(f"sel-{n}", SELECTED.replace(GUID, guid))


def test_a_run_stopped_part_way_keeps_the_writes_up_to_its_last_flush(
    monkeypatch: pytest.MonkeyPatch, activity_table: IcebergTable
) -> None:
    # Time is short from the start, so each record is flushed as the next one
    # begins. The run is stopped while writing the third.
    _captured_report(monkeypatch)
    writer = _writer(activity_table, remaining_ms=lambda: 1_000)

    with pytest.raises(_Killed):
        run_sync(
            AxiellFolioSyncEvent(job_id="job-1", changeset_ids=["cs1"]),
            [_selected(1), _selected(2), _selected(3)],
            FakeRefCache(),  # type: ignore[arg-type]
            _InventoryKilledOnRecord(3),
            dry_run=False,
            folio_account="sync-user",
            manifest_bucket="bucket-1",
            activity_log=writer,
        )

    rows = _rows(activity_table)
    assert [row["source_id"] for row in rows] == ["sel-1"] * 3 + ["sel-2"] * 3


# -- reading the table --


def _append(
    table: IcebergTable, lines: list[ActivityLogEntry], attempt_id: str
) -> None:
    table.append(
        activity_log_rows(
            lines, job_id="job-1", source="axiell_uat", attempt_id=attempt_id
        )
    )


def _at(timestamp: str, folio_id: str, folio_target: Any = "test") -> ActivityLogEntry:
    return _line(folio_id=folio_id).model_copy(
        update={"timestamp": timestamp, "folio_target": folio_target}
    )


def test_a_batch_appended_twice_is_read_once(activity_table: IcebergTable) -> None:
    _append(activity_table, [_line(folio_id="a"), _line(folio_id="b")], "exec-1/r")
    _append(activity_table, [_line(folio_id="a"), _line(folio_id="b")], "exec-1/r")

    assert [line.folio_id for line in read_activity_log(activity_table)] == ["a", "b"]


def test_a_retried_run_is_read_as_two_attempts(activity_table: IcebergTable) -> None:
    # The retry's writes are real, so they are kept alongside the first attempt's.
    _append(activity_table, [_line(folio_id="a")], "exec-1/request-1")
    _append(activity_table, [_line(folio_id="a")], "exec-1/request-2")

    assert len(read_activity_log(activity_table)) == 2


def test_lines_are_read_in_the_order_they_were_written(
    activity_table: IcebergTable,
) -> None:
    # Appended out of order, and the lines of one record share a timestamp.
    _append(
        activity_table,
        [_at("2026-12-03T10:00:05+00:00", "later")],
        "exec-2/r",
    )
    _append(
        activity_table,
        [
            _at("2026-12-03T10:00:00+00:00", "instance"),
            _at("2026-12-03T10:00:00+00:00", "holdings"),
            _at("2026-12-03T10:00:00+00:00", "item"),
        ],
        "exec-1/r",
    )

    assert [line.folio_id for line in read_activity_log(activity_table)] == [
        "instance",
        "holdings",
        "item",
        "later",
    ]


def test_the_window_and_target_select_the_lines(activity_table: IcebergTable) -> None:
    _append(
        activity_table,
        [
            _at("2026-11-30T23:59:59+00:00", "november"),
            _at("2026-12-01T00:00:00+00:00", "december"),
            _at("2026-12-15T00:00:00+00:00", "december-prod", folio_target="prod"),
            _at("2027-01-01T00:00:00+00:00", "january"),
        ],
        "exec-1/r",
    )

    lines = read_activity_log(
        activity_table,
        start=datetime(2026, 12, 1, tzinfo=UTC),
        end=datetime(2027, 1, 1, tzinfo=UTC),
        folio_target="test",
    )

    assert [line.folio_id for line in lines] == ["december"]


def test_the_csv_from_the_table_matches_the_csv_from_the_report(
    monkeypatch: pytest.MonkeyPatch, activity_table: IcebergTable
) -> None:
    report, _ = _run(
        monkeypatch,
        activity_table,
        _PartialInventory(failing_path="/inventory/items"),
        [_row("sel", SELECTED)],
    )
    from_report, from_table = io.StringIO(), io.StringIO()

    write_activity_log([report], from_report)
    write_lines(read_activity_log(activity_table), from_table)

    assert from_table.getvalue() == from_report.getvalue()
    assert from_table.getvalue().count("\n") == 5


# -- which runs get a writer --


@pytest.fixture
def table_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACTIVITY_LOG_TABLE_BUCKET", "activity-bucket")


def _writer_for(dry_run: bool, **kwargs: Any) -> ActivityLogWriter | None:
    return activity_log_writer(
        AxiellFolioSyncEvent(job_id="job-1", **kwargs),
        source="axiell_uat",
        dry_run=dry_run,
        use_rest_api_table=True,
        execution_context=ExecutionContext(trace_id="request-1", pipeline_step="x"),
        lambda_context=None,
    )


@pytest.mark.usefixtures("table_bucket")
def test_a_dry_run_appends_nothing() -> None:
    assert _writer_for(dry_run=True) is None


def test_a_run_without_a_table_bucket_appends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ACTIVITY_LOG_TABLE_BUCKET", raising=False)
    assert _writer_for(dry_run=False) is None


@pytest.mark.usefixtures("table_bucket")
def test_the_attempt_is_the_execution_and_the_request() -> None:
    writer = _writer_for(dry_run=False, execution_name="exec-1")
    assert writer is not None
    assert writer.attempt_id == "exec-1/request-1"

    without_execution = _writer_for(dry_run=False)
    assert without_execution is not None
    assert without_execution.attempt_id == "job-1/request-1"
