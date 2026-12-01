"""Tests for the append-only Iceberg write of identified works."""

import json
from unittest.mock import MagicMock

import pytest
from freezegun import freeze_time
from pyiceberg.exceptions import (
    CommitFailedException,
    CommitStateUnknownException,
    ServiceUnavailableError,
)

from core.document import Document
from core.sinks import COMMIT_BACKOFF_MAX_TIME, IcebergSink
from id_minter.schemata import WORKS_IDENTIFIED_ICEBERG_SCHEMA, works_identified_row


def _document(canonical_id: str, version: int = 1727206010000) -> Document:
    body = {
        "type": "Visible",
        "version": 3,
        "state": {
            "canonicalId": canonical_id,
            "sourceIdentifier": {
                "identifierType": {"id": "sierra-system-number"},
                "value": "b1000001",
                "ontologyType": "Work",
            },
            "sourceModifiedTime": "2024-09-24T19:26:50Z",
            "mergeCandidates": [{"id": {"canonicalId": "efgh5678"}}],
        },
        "data": {"title": "Test Work"},
    }
    return Document(
        source_id="Work[sierra-system-number/b1000001]",
        target_id=canonical_id,
        body=body,
        version=version,
    )


def _table(*append_outcomes: Exception | None) -> MagicMock:
    """A table whose append raises or succeeds in the given order."""
    table = MagicMock()
    table.schema.return_value = WORKS_IDENTIFIED_ICEBERG_SCHEMA
    table.append.side_effect = append_outcomes
    return table


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda seconds: None)


class TestWorksIdentifiedSink:
    def test_nothing_to_write(self) -> None:
        table = _table()

        result = IcebergSink(table, works_identified_row).write([])

        assert result.accepted == []
        assert result.failed == []
        table.append.assert_not_called()

    def test_one_row_per_document(self) -> None:
        table = _table(None)
        documents = [
            _document("aaaa0001"),
            _document("aaaa0002", version=1727206010001),
        ]

        result = IcebergSink(table, works_identified_row).write(documents)

        assert result.accepted == documents
        rows = table.append.call_args.args[0]
        assert rows.column("id").to_pylist() == ["aaaa0001", "aaaa0002"]
        assert rows.column("version").to_pylist() == [1727206010000, 1727206010001]
        assert rows.column("merge_candidate_ids").to_pylist() == [
            ["efgh5678"],
            ["efgh5678"],
        ]
        assert json.loads(rows.column("content")[0].as_py()) == documents[0].body
        assert len(set(rows.column("last_modified").to_pylist())) == 1

    @pytest.mark.parametrize(
        "error",
        [
            CommitFailedException("snapshot moved"),
            CommitStateUnknownException("internal error"),
            ServiceUnavailableError("slow down"),
        ],
    )
    def test_retries_a_failed_commit(self, error: Exception) -> None:
        table = _table(error, None)
        documents = [_document("aaaa0001")]

        result = IcebergSink(table, works_identified_row).write(documents)

        assert result.accepted == documents
        assert table.append.call_count == 2
        assert table.refresh.call_count == 2

    def test_other_errors_are_not_retried(self) -> None:
        table = _table(ValueError("bad rows"), None)

        with pytest.raises(ValueError):
            IcebergSink(table, works_identified_row).write([_document("aaaa0001")])

        assert table.append.call_count == 1

    def test_raises_when_the_time_budget_runs_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        table = MagicMock()
        table.schema.return_value = WORKS_IDENTIFIED_ICEBERG_SCHEMA
        table.append.side_effect = CommitFailedException("snapshot moved")
        documents = [_document("aaaa0001"), _document("aaaa0002")]

        sleeps: list[float] = []

        def sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock.tick(seconds)

        with freeze_time() as clock:
            monkeypatch.setattr("time.sleep", sleep)
            with pytest.raises(CommitFailedException):
                IcebergSink(table, works_identified_row).write(documents)

        assert table.append.call_count == len(sleeps) + 1
        assert sum(sleeps) == pytest.approx(COMMIT_BACKOFF_MAX_TIME)
