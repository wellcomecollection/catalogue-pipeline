"""The FOLIO activity log table, and the writer that appends to it during a run.

Each line of the activity log is one write to one FOLIO record, in the shape of
``ActivityLogEntry`` (wellcomecollection/platform#6975). The run report holds the
same lines, but only for as long as the report is kept, and a run that times out
writes no report. The table keeps every line with no expiry, and the writer
appends them in batches while the run goes, so a run stopped part way through
still leaves the writes up to its last flush.

The table is append-only. Live and UAT runs, and a run and its retry, can append
at the same time, so a commit that loses the race is retried on fresh metadata.
Each line carries a deterministic ``row_id``, so a batch appended twice (a commit
that succeeded but whose response was lost) is dropped on read rather than
checked for before every write.
"""

from __future__ import annotations

import random
import time
import uuid
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

import pyarrow as pa
import structlog
from pyiceberg.exceptions import CommitFailedException
from pyiceberg.expressions import EqualTo, GreaterThanOrEqual, LessThan
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table import Table as IcebergTable
from pyiceberg.transforms import MonthTransform
from pyiceberg.types import (
    BooleanType,
    LongType,
    NestedField,
    StringType,
    TimestamptzType,
)

from adapters.steps.axiell_folio_sync.models import (
    ActivityLogEntry,
    FolioTarget,
    SyncSource,
)
from adapters.utils.iceberg import (
    IcebergTableBuilder,
    LocalIcebergTableConfig,
    RestApiIcebergTableConfig,
)

logger = structlog.get_logger(__name__)

# The S3 table bucket Terraform creates for the table (modules/axiell_folio_sync).
ACTIVITY_LOG_TABLE_BUCKET = "wellcomecollection-axiell-folio-sync-activity-log"
ACTIVITY_LOG_NAMESPACE = "axiell_folio_sync"
ACTIVITY_LOG_TABLE_NAME = "activity_log"

ACTIVITY_LOG_ICEBERG_SCHEMA = Schema(
    # The ActivityLogEntry fields, in the same order as the CSV columns.
    NestedField(
        field_id=1, name="timestamp", field_type=TimestamptzType(), required=True
    ),
    NestedField(
        field_id=2, name="folio_target", field_type=StringType(), required=True
    ),
    NestedField(field_id=3, name="account", field_type=StringType(), required=False),
    NestedField(field_id=4, name="source_id", field_type=StringType(), required=True),
    NestedField(field_id=5, name="record_type", field_type=StringType(), required=True),
    NestedField(field_id=6, name="action", field_type=StringType(), required=True),
    NestedField(field_id=7, name="folio_id", field_type=StringType(), required=True),
    NestedField(
        field_id=8, name="changeset_id", field_type=StringType(), required=True
    ),
    NestedField(field_id=9, name="dry_run", field_type=BooleanType(), required=True),
    # The run the line came from: the adapter job, and which Axiell adapter.
    NestedField(field_id=10, name="job_id", field_type=StringType(), required=True),
    NestedField(field_id=11, name="source", field_type=StringType(), required=True),
    # One attempt at the run: the Step Functions execution name and the Lambda
    # request id. A retried run writes under a new attempt.
    NestedField(field_id=12, name="attempt_id", field_type=StringType(), required=True),
    # The line's place in its attempt. Lines from one record share a timestamp,
    # so this keeps the order the writes were made in.
    NestedField(field_id=13, name="seq", field_type=LongType(), required=True),
    # uuid5 of attempt_id and seq. A line appended twice has the same row_id.
    NestedField(field_id=14, name="row_id", field_type=StringType(), required=True),
)
ACTIVITY_LOG_ARROW_SCHEMA: pa.Schema = schema_to_pyarrow(ACTIVITY_LOG_ICEBERG_SCHEMA)

# Partitioned by month of the write, which is how the log is read: a time window.
ACTIVITY_LOG_PARTITION_SPEC = PartitionSpec(
    PartitionField(
        source_id=1,
        field_id=1000,
        transform=MonthTransform(),
        name="timestamp_month",
    )
)

_ROW_ID_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "axiell-folio-sync/activity-log")


def activity_log_table_builder(s3_tables_bucket: str) -> IcebergTableBuilder:
    """The activity log table in the given S3 table bucket, or the local catalog."""
    return IcebergTableBuilder(
        local=LocalIcebergTableConfig(
            table_name=ACTIVITY_LOG_TABLE_NAME,
            namespace=ACTIVITY_LOG_NAMESPACE,
            iceberg_schema=ACTIVITY_LOG_ICEBERG_SCHEMA,
            partition_spec=ACTIVITY_LOG_PARTITION_SPEC,
        ),
        rest_api=RestApiIcebergTableConfig(
            table_name=ACTIVITY_LOG_TABLE_NAME,
            namespace=ACTIVITY_LOG_NAMESPACE,
            iceberg_schema=ACTIVITY_LOG_ICEBERG_SCHEMA,
            partition_spec=ACTIVITY_LOG_PARTITION_SPEC,
            s3_tables_bucket=s3_tables_bucket,
        ),
    )


def row_id(attempt_id: str, seq: int) -> str:
    return str(uuid.uuid5(_ROW_ID_NAMESPACE, f"{attempt_id}/{seq}"))


def activity_log_rows(
    lines: Iterable[ActivityLogEntry],
    *,
    job_id: str,
    source: SyncSource,
    attempt_id: str,
    first_seq: int = 0,
) -> pa.Table:
    """The table rows for a run's lines, numbered from ``first_seq``."""
    rows: list[dict[str, Any]] = []
    for seq, line in enumerate(lines, start=first_seq):
        rows.append(
            {
                **line.model_dump(),
                "timestamp": datetime.fromisoformat(line.timestamp),
                "job_id": job_id,
                "source": source,
                "attempt_id": attempt_id,
                "seq": seq,
                "row_id": row_id(attempt_id, seq),
            }
        )
    return pa.Table.from_pylist(rows, schema=ACTIVITY_LOG_ARROW_SCHEMA)


def append_with_retry(
    table: IcebergTable,
    rows: pa.Table,
    *,
    max_attempts: int = 5,
    base_delay_seconds: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Append rows, retrying on fresh metadata when another writer committed first.

    A commit that loses the race raises ``CommitFailedException``. The table is
    reloaded and the append tried again after a jittered backoff, up to
    ``max_attempts`` in all. Any other error, or the last conflict, is raised.
    """
    for attempt in range(1, max_attempts + 1):
        try:
            table.append(rows)
            return
        except CommitFailedException:
            if attempt == max_attempts:
                raise
            logger.info("activity_log_commit_conflict", attempt=attempt)
            table.refresh()
            sleep(random.uniform(0, base_delay_seconds * 2**attempt))


class ActivityLogWriter:
    """Buffers a run's activity log lines and appends them to the table.

    Lines are flushed every ``batch_size`` lines, after each record once the
    Lambda's remaining time is below ``flush_margin_ms``, and on ``close``. A
    run killed at the Lambda limit loses only the lines since its last flush.

    The writer never raises. A failed append is logged and its lines are counted
    in ``failed_lines``, and the run carries on: failing it after its FOLIO
    writes would make Step Functions rewrite the whole changeset. The table is
    loaded on the first flush, so a run that writes nothing never touches it,
    and a table that cannot be loaded is counted the same way.
    """

    def __init__(
        self,
        load_table: Callable[[], IcebergTable],
        *,
        job_id: str,
        source: SyncSource,
        attempt_id: str,
        remaining_ms: Callable[[], int] | None = None,
        batch_size: int = 100,
        flush_margin_ms: int = 30_000,
        max_attempts: int = 5,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._load_table = load_table
        self._table: IcebergTable | None = None
        self.job_id = job_id
        self.source = source
        self.attempt_id = attempt_id
        self._remaining_ms = remaining_ms
        self._batch_size = batch_size
        self._flush_margin_ms = flush_margin_ms
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._buffer: list[ActivityLogEntry] = []
        self._next_seq = 0
        self.appended_lines = 0
        self.failed_lines = 0
        self._closed = False

    def add(self, lines: Iterable[ActivityLogEntry]) -> None:
        """Take one record's lines, flushing if the batch is full or time is short."""
        self._buffer.extend(lines)
        if len(self._buffer) >= self._batch_size or self._time_is_short():
            self.flush()

    def flush(self) -> None:
        if not self._buffer:
            return
        lines, self._buffer = self._buffer, []
        rows = activity_log_rows(
            lines,
            job_id=self.job_id,
            source=self.source,
            attempt_id=self.attempt_id,
            first_seq=self._next_seq,
        )
        # Numbered whether or not the append works, so a line's row_id never
        # depends on whether an earlier batch failed.
        self._next_seq += len(lines)
        try:
            if self._table is None:
                self._table = self._load_table()
            append_with_retry(
                self._table,
                rows,
                max_attempts=self._max_attempts,
                sleep=self._sleep,
            )
        except Exception as exc:
            self.failed_lines += len(lines)
            logger.error(
                "activity_log_append_failed",
                job_id=self.job_id,
                attempt_id=self.attempt_id,
                lines=len(lines),
                error=str(exc),
            )
            return
        self.appended_lines += len(lines)

    def close(self) -> None:
        """Flush what is left. Safe to call again, as the handler does on an error."""
        self.flush()
        if self._closed:
            return
        self._closed = True
        logger.info(
            "activity_log_closed",
            job_id=self.job_id,
            attempt_id=self.attempt_id,
            appended=self.appended_lines,
            failed=self.failed_lines,
        )

    def _time_is_short(self) -> bool:
        return (
            self._remaining_ms is not None
            and self._remaining_ms() < self._flush_margin_ms
        )


def read_activity_log(
    table: IcebergTable,
    *,
    start: datetime | None = None,
    end: datetime | None = None,
    folio_target: FolioTarget | None = None,
) -> list[ActivityLogEntry]:
    """The lines written from ``start`` up to ``end``, in the order they were made.

    A line appended twice, by a commit whose response was lost, is kept once.
    Lines are sorted on their timestamp, then on their place in their attempt,
    because the lines of one record share a timestamp.
    """
    scan = table.scan()
    if start is not None:
        scan = scan.filter(GreaterThanOrEqual("timestamp", start.isoformat()))
    if end is not None:
        scan = scan.filter(LessThan("timestamp", end.isoformat()))
    if folio_target is not None:
        scan = scan.filter(EqualTo("folio_target", folio_target))

    rows = scan.to_arrow().to_pylist()
    unique = {row["row_id"]: row for row in rows}.values()
    ordered = sorted(
        unique, key=lambda row: (row["timestamp"], row["attempt_id"], row["seq"])
    )
    return [
        ActivityLogEntry.model_validate(
            {
                **{field: row[field] for field in ActivityLogEntry.model_fields},
                "timestamp": row["timestamp"].isoformat(),
            }
        )
        for row in ordered
    ]
