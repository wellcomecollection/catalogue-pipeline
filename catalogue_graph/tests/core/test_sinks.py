"""Tests for the sink that writes each batch to a Parquet file in S3."""

from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from freezegun import freeze_time

from core.document import Document
from core.sinks import S3ParquetSink
from tests.mocks import MockSmartOpen

PREFIX = "s3://test-bucket/staged/rows"
FIELDS: list[tuple[str, pa.DataType]] = [
    ("id", pa.string()),
    ("size", pa.int64()),
    ("written_at", pa.timestamp("us", tz="UTC")),
]
SCHEMA = pa.schema(FIELDS)


def _document(row_id: str, size: object = 1) -> Document:
    return Document(source_id=row_id, target_id=row_id, body={"size": size})


def _row(document: Document, written_at: datetime) -> dict:
    return {
        "id": document.target_id,
        "size": document.body["size"],
        "written_at": written_at,
    }


def _sink(s3_prefix: str = PREFIX) -> S3ParquetSink:
    return S3ParquetSink(s3_prefix, SCHEMA, _row)


def _written() -> dict[str, pa.Table]:
    """Each file written to S3, by its URI."""
    return {uri: pq.read_table(path) for uri, path in MockSmartOpen.file_lookup.items()}


class TestS3ParquetSink:
    @freeze_time("2026-12-01 12:00:00")
    def test_a_batch_is_written_as_one_file_of_rows(self) -> None:
        _sink().write([_document("a", 1), _document("b", 2)])

        (file,) = _written().values()
        written_at = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        assert file.to_pylist() == [
            {"id": "a", "size": 1, "written_at": written_at},
            {"id": "b", "size": 2, "written_at": written_at},
        ]

    def test_the_file_has_the_schema_of_the_sink(self) -> None:
        _sink().write([_document("a")])

        (file,) = _written().values()
        assert file.schema.equals(SCHEMA)

    def test_every_document_is_accepted(self) -> None:
        documents = [_document("a"), _document("b")]

        result = _sink().write(documents)

        assert result.accepted == documents
        assert result.superseded == []
        assert result.failed == []

    @pytest.mark.parametrize("s3_prefix", [PREFIX, f"{PREFIX}/"])
    def test_the_file_is_written_directly_under_the_prefix(
        self, s3_prefix: str
    ) -> None:
        _sink(s3_prefix).write([_document("a")])

        (uri,) = _written()
        file_name = uri.removeprefix(f"{PREFIX}/")
        assert "/" not in file_name
        assert file_name.endswith(".parquet")

    def test_each_batch_is_written_to_a_new_file(self) -> None:
        sink = _sink()

        sink.write([_document("a")])
        sink.write([_document("a")])

        assert len(_written()) == 2

    def test_an_empty_batch_writes_no_file(self) -> None:
        result = _sink().write([])

        assert _written() == {}
        assert result.accepted == []

    def test_a_row_that_does_not_fit_the_schema_raises_and_writes_no_file(
        self,
    ) -> None:
        with pytest.raises(pa.ArrowException):
            _sink().write([_document("a"), _document("b", "not a number")])

        assert _written() == {}

    def test_a_failed_upload_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail(table: pa.Table, s3_file_uri: str) -> None:
            raise OSError("access denied")

        monkeypatch.setattr("core.sinks.table_to_s3_parquet", fail)

        with pytest.raises(OSError, match="access denied"):
            _sink().write([_document("a")])
