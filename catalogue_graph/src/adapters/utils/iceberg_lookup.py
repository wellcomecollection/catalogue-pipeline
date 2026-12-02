"""Reads rows of an append-only Iceberg table from its data files."""

from collections.abc import Collection, Iterable, Mapping, Sequence
from functools import cached_property
from itertools import batched
from typing import Any

import polars as pl
import pyarrow as pa
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.manifest import DataFile
from pyiceberg.table import Table as IcebergTable

# A filtered scan over small files holds far more memory than the rows it
# returns, so the files are scanned a few at a time.
FILES_PER_SCAN = 20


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


class IcebergSnapshotReader:
    """Reads the rows of an append-only Iceberg table as they were at one snapshot.

    The snapshot is the one given, or the table's current one when the reader is
    created. Rows appended afterwards are not read. A reader of a table that has no
    snapshot yet reads no rows.

    Rows are read from the data files with polars, which applies the key filter
    first and decodes only the pages holding matching rows. A pyiceberg scan
    decodes every row group and filters afterwards. A large set of scattered keys
    still reads nearly every file, because polars skips a row group only when none
    of the keys fall in its key range. Delete files are not applied.
    """

    def __init__(
        self, table: IcebergTable, key_column: str, snapshot_id: int | None = None
    ) -> None:
        if snapshot_id is None:
            snapshot = table.current_snapshot()
            snapshot_id = snapshot.snapshot_id if snapshot else None
        elif table.snapshot_by_id(snapshot_id) is None:
            raise ValueError(f"{'.'.join(table.name())} has no snapshot {snapshot_id}")
        self.table = table
        self.key_column = key_column
        # None while the table has no snapshot.
        self.snapshot_id = snapshot_id

    def data_files(
        self, partition: Mapping[str, Collection[Any]] | None = None
    ) -> list[str]:
        """Paths of the snapshot's data files.

        With `partition`, only the files whose value of each named partition field is
        among the values given for it.
        """
        paths = []
        for file in self._files:
            if self._in_partition(file, partition or {}):
                paths.append(file.file_path.removeprefix("file://"))
        return paths

    @cached_property
    def _files(self) -> list[DataFile]:
        """The snapshot's data files, listed once."""
        if self.snapshot_id is None:
            return []
        files = []
        for task in self.table.scan(snapshot_id=self.snapshot_id).plan_files():
            if task.delete_files:
                raise ValueError(f"{'.'.join(self.table.name())} has delete files")
            files.append(task.file)
        return files

    def _in_partition(
        self, file: DataFile, partition: Mapping[str, Collection[Any]]
    ) -> bool:
        spec = self.table.specs()[file.spec_id]
        field_names = [field.name for field in spec.fields]
        for name, values in partition.items():
            if name not in field_names:
                raise ValueError(
                    f"{'.'.join(self.table.name())} is not partitioned by {name}"
                )
            if file.partition[field_names.index(name)] not in values:
                return False
        return True

    def read_rows(
        self,
        columns: Sequence[str] | None = None,
        keys: Iterable[str] | None = None,
        latest_by: Sequence[str] = (),
        partition: Mapping[str, Collection[Any]] | None = None,
    ) -> pl.DataFrame:
        """The snapshot's rows, with the given columns or all, of the given keys or all.

        With `latest_by`, one row per key: the one sorting highest on those columns.
        With `partition`, only the rows of the data files in those partitions.
        """
        if columns is None:
            columns = [field.name for field in self.table.schema().fields]
        files = self.data_files(partition)
        if not files:
            schema = schema_to_pyarrow(self.table.schema())
            return pl.DataFrame(pa.Table.from_pylist([], schema=schema)).select(columns)
        scan_columns = list(dict.fromkeys([self.key_column, *columns, *latest_by]))
        scan_keys = None if keys is None else list(keys)
        rows = pl.concat(
            self._scan(batch, scan_columns, scan_keys)
            for batch in batched(files, FILES_PER_SCAN)
        )
        if latest_by:
            rows = rows[latest_row_index(rows, self.key_column, latest_by)]
        return rows.select(columns)

    def _scan(
        self, files: Sequence[str], columns: list[str], keys: list[str] | None
    ) -> pl.DataFrame:
        scan = pl.scan_parquet(list(files)).select(columns)
        if keys is not None:
            scan = scan.filter(pl.col(self.key_column).is_in(keys))
        rows = scan.collect(engine="streaming")
        # Copy out the matching rows so the scan's memory is released.
        return rows.select(pl.all().gather(pl.int_range(pl.len())))
