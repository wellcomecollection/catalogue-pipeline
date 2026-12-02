"""Fetches rows of an Iceberg table by key without decoding the whole table."""

from collections.abc import Callable, Iterable, Sequence
from itertools import batched

import polars as pl
import pyarrow as pa
from pyiceberg.expressions import BooleanExpression
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.manifest import DataFile
from pyiceberg.table import ALWAYS_TRUE
from pyiceberg.table import Table as IcebergTable


def latest_row_index(
    rows: pl.DataFrame, key: str, latest_by: Sequence[str]
) -> pl.Series:
    """The index of one row per key: the one sorting highest on the `latest_by`
    columns. Of rows that tie, the first is taken."""
    # Sorted on the narrow columns only: sorting whole rows costs more than
    # gathering them afterwards.
    latest = (
        rows.select(key, *latest_by)
        .with_row_index()
        .sort(latest_by, descending=True, nulls_last=True, maintain_order=True)
        .unique(key, keep="first")
    )
    return latest["index"]


class IcebergTableLookup:
    """Reads rows by key with a filtered polars scan over a snapshot's data files.

    A sizeable set of random keys reads nearly the whole table, since a file has
    only a few row groups and polars skips a row group only when its key range
    holds none of the wanted keys. What polars saves is decoding: it evaluates
    the key filter first and decodes only the pages holding matching rows, where
    a pyiceberg scan decodes every row group and filters afterwards.

    A filtered scan over small files holds far more memory than the rows it
    returns, so the files are scanned a few at a time and each result copied
    out before the next batch.

    Delete files are not applied, so the table must be append-only.
    """

    FILES_PER_SCAN = 20

    def __init__(
        self, files: Sequence[str], key: str, no_rows: pl.DataFrame | None = None
    ) -> None:
        self.files = list(files)
        self.key = key
        # What a fetch returns when there are no files to read.
        self.no_rows = no_rows

    @classmethod
    def for_snapshot(
        cls,
        table: IcebergTable,
        key: str,
        snapshot_id: int | None = None,
        row_filter: BooleanExpression = ALWAYS_TRUE,
        file_filter: Callable[[DataFile], bool] | None = None,
    ) -> "IcebergTableLookup":
        """A lookup over the snapshot's data files that the two filters select.

        The row filter only selects files, by their partition and column ranges.
        """
        if snapshot_id is not None and table.snapshot_by_id(snapshot_id) is None:
            raise ValueError(f"{'.'.join(table.name())} has no snapshot {snapshot_id}")
        files = []
        scan = table.scan(row_filter=row_filter, snapshot_id=snapshot_id)
        for task in scan.plan_files():
            if task.delete_files:
                raise ValueError(f"{'.'.join(table.name())} has delete files")
            if file_filter is None or file_filter(task.file):
                files.append(task.file.file_path.removeprefix("file://"))
        unfiltered = row_filter == ALWAYS_TRUE and file_filter is None
        if not files and unfiltered:
            raise ValueError(f"{'.'.join(table.name())} has no data files")
        schema = schema_to_pyarrow(table.schema())
        no_rows = pl.DataFrame(pa.Table.from_pylist([], schema=schema))
        return cls(files, key, no_rows)

    def fetch(
        self,
        keys: Iterable[str] | None,
        columns: Sequence[str],
        latest_by: Sequence[str] = (),
    ) -> pl.DataFrame:
        """The wanted rows with the given columns, or every row when `keys` is None.

        With `latest_by`, one row per key: the one sorting highest on those columns.
        """
        if not self.files and self.no_rows is not None:
            return self.no_rows.select(columns)
        needed = list(dict.fromkeys([self.key, *columns, *latest_by]))
        wanted = None if keys is None else list(keys)
        rows = pl.concat(
            self._scan(files, needed, wanted)
            for files in batched(self.files, self.FILES_PER_SCAN)
        )
        if latest_by:
            rows = rows[latest_row_index(rows, self.key, latest_by)]
        return rows.select(columns)

    def _scan(
        self, files: Sequence[str], needed: list[str], wanted: list[str] | None
    ) -> pl.DataFrame:
        scan = pl.scan_parquet(list(files)).select(needed)
        if wanted is not None:
            scan = scan.filter(pl.col(self.key).is_in(wanted))
        rows = scan.collect(engine="streaming")
        # Copy out the matching rows so the scan's memory is released.
        return rows.select(pl.all().gather(pl.int_range(pl.len())))
