"""Tests for how BatchTransformer reports errors across the transform and write stages."""

from collections.abc import Generator, Iterable
from typing import Any

from core.document import Document
from core.sinks import WriteResult
from core.source import BaseSource
from core.transformer import MAX_ERRORS, BatchTransformer
from tests.mocks import ListSink


class _ListSource(BaseSource):
    def __init__(self, rows: list[str]):
        self.rows = rows

    def stream_raw(self) -> Generator[str]:
        yield from self.rows


class _RowTransformer(BatchTransformer):
    """Rows starting with `bad` fail to transform; every other row becomes one document."""

    def __init__(self, rows: list[str]):
        super().__init__()
        self.source = _ListSource(rows)

    def transform(self, raw_nodes: Iterable[Any]) -> Generator[Document]:
        for row_id in raw_nodes:
            if row_id.startswith("bad"):
                self._add_error(ValueError("no good"), "transform", row_id)
                continue
            yield Document(source_id=row_id, target_id=row_id, body={})


class _RejectingSink:
    """Fails every document it is given."""

    def write(self, documents: list[Document]) -> WriteResult:
        return WriteResult(failed=[(d, {"reason": "rejected"}) for d in documents])


class TestErrors:
    def test_errors_are_capped_across_transform_and_write_stages(self) -> None:
        rows = [f"bad{i}" for i in range(1_500)] + [f"row{i}" for i in range(1_500)]

        result = _RowTransformer(rows).stream_to(_RejectingSink())

        assert len(result.errors) == MAX_ERRORS
        assert [e.stage for e in result.errors[:MAX_ERRORS]] == [
            "transform"
        ] * MAX_ERRORS
        # Every rejected document is still counted, whatever the cap on errors.
        assert len(result.failed_ids) == 1_500

    def test_every_error_is_counted_past_the_cap(self) -> None:
        rows = [f"bad{i}" for i in range(1_500)] + [f"row{i}" for i in range(1_500)]

        result = _RowTransformer(rows).stream_to(_RejectingSink())

        assert result.error_count == 3_000

    def test_a_run_without_errors_counts_none(self) -> None:
        result = _RowTransformer(["row1", "row2"]).stream_to(ListSink())

        assert result.error_count == 0

    def test_transform_errors_reach_every_sink(self) -> None:
        accepting = ListSink()

        accepted, rejected = _RowTransformer(["bad1", "row1"]).stream_to_many(
            accepting, _RejectingSink()
        )

        assert accepted.accepted_ids == ["row1"]
        assert [(e.row_id, e.stage) for e in accepted.errors] == [("bad1", "transform")]
        assert rejected.failed_ids == ["row1"]
        assert [(e.row_id, e.stage) for e in rejected.errors] == [
            ("bad1", "transform"),
            ("row1", "index"),
        ]


class _BatchSink:
    """Accepts every document and keeps the ids of each batch it is given."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    def write(self, documents: list[Document]) -> WriteResult:
        self.batches.append([document.target_id for document in documents])
        return WriteResult(accepted=list(documents))


class _SmallBatchTransformer(_RowTransformer):
    batch_size = 2


class TestBatches:
    def test_a_transformer_writes_batches_of_its_own_batch_size(self) -> None:
        sink = _BatchSink()

        _SmallBatchTransformer(["row1", "row2", "row3"]).stream_to(sink)

        assert sink.batches == [["row1", "row2"], ["row3"]]

    def test_the_default_batch_size_holds_many_rows(self) -> None:
        sink = _BatchSink()

        _RowTransformer(["row1", "row2", "row3"]).stream_to(sink)

        assert sink.batches == [["row1", "row2", "row3"]]
