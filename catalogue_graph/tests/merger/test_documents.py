"""Reading a group's documents from the table, and the works of each component."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import polars as pl
import pyarrow as pa
import pytest
from pyiceberg.catalog.sql import SqlCatalog
from pyiceberg.table import Table as IcebergTable

from merger.documents import read_documents, take_works
from tests.merger.works import sierra_work

EARLIER = datetime(2026, 11, 1, tzinfo=UTC)
LATER = datetime(2026, 11, 2, tzinfo=UTC)


def _rows(*rows: tuple[str, int, datetime, str]) -> pa.Table:
    return pl.DataFrame(
        list(rows),
        schema={
            "id": pl.Utf8,
            "version": pl.Int64,
            "last_modified": pl.Datetime("us", "UTC"),
            "content": pl.Utf8,
        },
        orient="row",
    ).to_arrow()


def _table(tmp_path: Path, rows: pa.Table) -> IcebergTable:
    catalog = SqlCatalog(
        "test", uri=f"sqlite:///{tmp_path}/catalog.db", warehouse=f"file://{tmp_path}"
    )
    catalog.create_namespace("ns")
    table = catalog.create_table("ns.works", schema=rows.schema)
    table.append(rows)
    return table


def _snapshot_id(table: IcebergTable) -> int:
    snapshot = table.current_snapshot()
    assert snapshot is not None
    return snapshot.snapshot_id


def test_read_documents_maps_each_wanted_work_to_its_current_document(
    tmp_path: Path,
) -> None:
    table = _table(
        tmp_path,
        _rows(
            ("aaaaaaaa", 1, EARLIER, "a v1"),
            ("aaaaaaaa", 2, EARLIER, "a v2"),
            ("bbbbbbbb", 1, LATER, "b v1 late"),
            ("bbbbbbbb", 1, EARLIER, "b v1 early"),
            ("cccccccc", 1, EARLIER, "c unwanted"),
        ),
    )

    found = read_documents(
        table, _snapshot_id(table), {"aaaaaaaa", "bbbbbbbb", "dddddddd"}
    )

    assert found == {"aaaaaaaa": "a v2", "bbbbbbbb": "b v1 late"}


def test_read_documents_reads_the_given_snapshot(tmp_path: Path) -> None:
    table = _table(tmp_path, _rows(("aaaaaaaa", 1, EARLIER, "a v1")))
    first = _snapshot_id(table)
    table.append(_rows(("aaaaaaaa", 2, LATER, "a v2")))

    assert read_documents(table, first, {"aaaaaaaa"}) == {"aaaaaaaa": "a v1"}


def test_read_documents_of_a_snapshot_without_data_files_raises(
    tmp_path: Path,
) -> None:
    table = _table(tmp_path, _rows(("aaaaaaaa", 1, EARLIER, "a v1")))
    table.delete()

    with pytest.raises(ValueError, match="no data files"):
        read_documents(table, _snapshot_id(table), {"aaaaaaaa"})


def test_read_documents_for_no_works_reads_nothing() -> None:
    table = MagicMock()

    assert read_documents(table, 7, set()) == {}
    table.scan.assert_not_called()


def test_take_works_parses_the_works_and_drops_their_documents() -> None:
    a, b, c = sierra_work(), sierra_work(), sierra_work()
    documents = {w.state.canonical_id: w.model_dump_json() for w in (a, b, c)}

    works = take_works(documents, [a.state.canonical_id, b.state.canonical_id])

    assert works == [a, b]
    assert list(documents) == [c.state.canonical_id]


def test_take_works_raises_when_a_work_is_missing() -> None:
    a = sierra_work()
    documents = {a.state.canonical_id: a.model_dump_json()}

    with pytest.raises(ValueError, match="missing from the table: \\['gone'\\]"):
        take_works(documents, [a.state.canonical_id, "gone"])
