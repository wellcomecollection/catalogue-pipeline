from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import polars as pl
import pyarrow as pa
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table import Table as IcebergTable
from pyiceberg.transforms import IdentityTransform
from pyiceberg.types import NestedField, StringType

from adapters.utils import iceberg_lookup
from adapters.utils.iceberg_lookup import IcebergSnapshotReader

EARLIER = datetime(2026, 11, 1, tzinfo=UTC)
LATER = datetime(2026, 11, 2, tzinfo=UTC)
SCHEMA: dict[str, pl.DataType] = {
    "id": pl.String(),
    "version": pl.Int64(),
    "last_modified": pl.Datetime("us", "UTC"),
    "content": pl.String(),
}


def _catalog(tmp_path: Path) -> SqlCatalog:
    catalog = SqlCatalog(
        "test", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}"
    )
    catalog.create_namespace("ns")
    return catalog


def _rows(rows: list[tuple[str, int, datetime, str]]) -> pa.Table:
    return pl.DataFrame(rows, schema=SCHEMA, orient="row").to_arrow()


@pytest.fixture
def works(tmp_path: Path) -> IcebergSnapshotReader:
    """A table of two data files, with two works written to both."""
    first = _rows(
        [
            ("aaaaaaaa", 1, EARLIER, "a v1"),
            ("bbbbbbbb", 1, EARLIER, "b v1 early"),
            ("cccccccc", 1, EARLIER, "c"),
        ]
    )
    table = _catalog(tmp_path).create_table("ns.works", schema=first.schema)
    table.append(first)
    table.append(
        _rows([("aaaaaaaa", 2, EARLIER, "a v2"), ("bbbbbbbb", 1, LATER, "b v1 late")])
    )
    return IcebergSnapshotReader(table, "id")


def test_read_rows_returns_every_row_of_the_wanted_keys(
    works: IcebergSnapshotReader,
) -> None:
    rows = works.read_rows(columns=("id", "content"), keys=["aaaaaaaa", "dddddddd"])

    assert rows.columns == ["id", "content"]
    assert sorted(rows["content"]) == ["a v1", "a v2"]


def test_read_rows_with_latest_by_keeps_one_row_per_key(
    works: IcebergSnapshotReader,
) -> None:
    rows = works.read_rows(
        columns=("id", "content"),
        keys={"aaaaaaaa", "bbbbbbbb"},
        latest_by=("version", "last_modified"),
    )

    assert dict(zip(rows["id"], rows["content"], strict=True)) == {
        "aaaaaaaa": "a v2",
        "bbbbbbbb": "b v1 late",
    }


def test_read_rows_without_keys_returns_every_row(works: IcebergSnapshotReader) -> None:
    rows = works.read_rows(columns=("id", "content"))

    assert sorted(rows["content"]) == ["a v1", "a v2", "b v1 early", "b v1 late", "c"]


def test_read_rows_without_columns_returns_every_column(
    works: IcebergSnapshotReader,
) -> None:
    rows = works.read_rows(keys=["cccccccc"])

    assert rows.columns == ["id", "version", "last_modified", "content"]
    assert rows.to_dicts() == [
        {"id": "cccccccc", "version": 1, "last_modified": EARLIER, "content": "c"}
    ]


def test_read_rows_of_a_table_without_data_returns_no_rows(tmp_path: Path) -> None:
    arrow = pa.table({"id": ["aaaaaaaa"], "content": ["x"]})
    table = _catalog(tmp_path).create_table("ns.t", schema=arrow.schema)

    rows = IcebergSnapshotReader(table, "id").read_rows(columns=("id", "content"))

    assert rows.columns == ["id", "content"]
    assert rows.is_empty()


def test_read_rows_reads_the_pinned_snapshot(tmp_path: Path) -> None:
    arrow = pa.table({"id": ["aaaaaaaa"], "content": ["first"]})
    table = _catalog(tmp_path).create_table("ns.t", schema=arrow.schema)
    table.append(arrow)
    snapshot = table.current_snapshot()
    assert snapshot is not None
    first = snapshot.snapshot_id
    table.append(pa.table({"id": ["bbbbbbbb"], "content": ["second"]}))

    pinned = IcebergSnapshotReader(table, "id", first).read_rows(("content",))
    latest = IcebergSnapshotReader(table, "id").read_rows(("content",))

    assert pinned["content"].to_list() == ["first"]
    assert sorted(latest["content"]) == ["first", "second"]


def test_reader_rejects_an_unknown_snapshot(tmp_path: Path) -> None:
    arrow = pa.table({"id": ["aaaaaaaa"], "content": ["x"]})
    table = _catalog(tmp_path).create_table("ns.t", schema=arrow.schema)

    with pytest.raises(ValueError, match="no snapshot 123"):
        IcebergSnapshotReader(table, "id", snapshot_id=123)


def test_data_files_of_a_table_without_data_is_empty(tmp_path: Path) -> None:
    arrow = pa.table({"id": ["aaaaaaaa"], "content": ["x"]})
    table = _catalog(tmp_path).create_table("ns.t", schema=arrow.schema)

    assert IcebergSnapshotReader(table, "id").data_files() == []


def _partitioned_table(tmp_path: Path) -> IcebergTable:
    schema = Schema(
        NestedField(1, "id", StringType(), required=False),
        NestedField(2, "kind", StringType(), required=False),
    )
    spec = PartitionSpec(PartitionField(2, 1000, IdentityTransform(), "kind"))
    table = _catalog(tmp_path).create_table("ns.t", schema=schema, partition_spec=spec)
    table.append(
        pa.table({"id": ["aaaaaaaa", "bbbbbbbb", "cccccccc"], "kind": ["x", "y", "z"]})
    )
    return table


def test_read_rows_reads_only_the_wanted_partitions(tmp_path: Path) -> None:
    snapshot = IcebergSnapshotReader(_partitioned_table(tmp_path), "id")

    rows = snapshot.read_rows(("id",), partition={"kind": ["x", "z"]})

    assert len(snapshot.data_files()) == 3
    assert len(snapshot.data_files({"kind": ["x", "z"]})) == 2
    assert sorted(rows["id"]) == ["aaaaaaaa", "cccccccc"]
    assert snapshot.read_rows(("id",), partition={"kind": ["other"]}).is_empty()


def test_data_files_rejects_a_field_the_table_is_not_partitioned_by(
    tmp_path: Path,
) -> None:
    table = _partitioned_table(tmp_path)

    with pytest.raises(ValueError, match="not partitioned by id"):
        IcebergSnapshotReader(table, "id").data_files(partition={"id": ["aaaaaaaa"]})


def test_reader_keeps_the_snapshot_that_was_current(tmp_path: Path) -> None:
    arrow = pa.table({"id": ["aaaaaaaa"], "content": ["first"]})
    table = _catalog(tmp_path).create_table("ns.t", schema=arrow.schema)
    assert IcebergSnapshotReader(table, "id").snapshot_id is None
    table.append(arrow)

    pinned = IcebergSnapshotReader(table, "id")
    table.append(pa.table({"id": ["bbbbbbbb"], "content": ["second"]}))

    assert pinned.snapshot_id is not None
    assert pinned.read_rows(("content",))["content"].to_list() == ["first"]


def test_reader_of_a_table_without_a_snapshot_reads_no_rows_after_an_append(
    tmp_path: Path,
) -> None:
    arrow = pa.table({"id": ["aaaaaaaa"], "content": ["first"]})
    table = _catalog(tmp_path).create_table("ns.t", schema=arrow.schema)
    reader = IcebergSnapshotReader(table, "id")

    table.append(arrow)

    assert reader.data_files() == []
    assert reader.read_rows(("id", "content")).is_empty()


def test_read_rows_reads_every_batch_of_files(
    works: IcebergSnapshotReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(iceberg_lookup, "FILES_PER_SCAN", 1)

    rows = works.read_rows(
        columns=("id", "content"), latest_by=("version", "last_modified")
    )

    assert len(works.data_files()) == 2
    assert dict(zip(rows["id"], rows["content"], strict=True)) == {
        "aaaaaaaa": "a v2",
        "bbbbbbbb": "b v1 late",
        "cccccccc": "c",
    }


def test_reader_rejects_a_table_with_delete_files() -> None:
    task = MagicMock()
    task.delete_files = [MagicMock()]
    table = MagicMock()
    table.name.return_value = ("ns", "t")
    table.scan.return_value.plan_files.return_value = [task]

    with pytest.raises(ValueError, match="ns.t has delete files"):
        IcebergSnapshotReader(table, "id", snapshot_id=1).data_files()
