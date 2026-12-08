"""Tests for the Elasticsearch sink and the sink that writes Parquet files to S3."""

from datetime import UTC, datetime
from typing import cast

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from elasticsearch import Elasticsearch
from freezegun import freeze_time

from core.document import Document
from core.sinks import ElasticsearchSink, S3ParquetSink
from tests.mocks import MockElasticsearchClient, MockSmartOpen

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


def _bulk_error(document_id: str, status: int, error_type: str) -> dict:
    return {
        "index": {"_id": document_id, "status": status, "error": {"type": error_type}}
    }


class TestElasticsearchSink:
    def _sink(self) -> ElasticsearchSink:
        return ElasticsearchSink(
            cast(Elasticsearch, MockElasticsearchClient({}, "")), "test-index"
        )

    def test_a_versioned_document_is_written_with_the_version_guard(self) -> None:
        document = Document(
            source_id="row", target_id="abcd1234", body={"size": 1}, version=5
        )

        result = self._sink().write([document])

        (action,) = MockElasticsearchClient.inputs
        assert action["_index"] == "test-index"
        assert action["_id"] == "abcd1234"
        assert action["_source"] == {"size": 1}
        assert action["_version"] == 5
        assert action["_version_type"] == "external_gte"
        assert result.accepted == [document]

    def test_an_unversioned_document_is_written_without_the_guard(self) -> None:
        self._sink().write([_document("abcd1234")])

        (action,) = MockElasticsearchClient.inputs
        assert "_version" not in action
        assert "_version_type" not in action

    def test_a_version_conflict_is_superseded_and_other_errors_fail(self) -> None:
        stale, broken, fine = _document("stale"), _document("broken"), _document("fine")
        MockElasticsearchClient.bulk_errors = [
            _bulk_error("stale", 409, "version_conflict_engine_exception"),
            _bulk_error("broken", 400, "mapper_parsing_exception"),
        ]

        result = self._sink().write([stale, broken, fine])

        assert result.accepted == [fine]
        assert result.superseded == [stale]
        assert [document for document, _ in result.failed] == [broken]
