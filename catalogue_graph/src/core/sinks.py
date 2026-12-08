"""Destinations a transformer streams its batches to."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import uuid4

import backoff
import pyarrow as pa
import structlog
from elasticsearch import Elasticsearch
from pyiceberg.exceptions import (
    CommitFailedException,
    CommitStateUnknownException,
    ServiceUnavailableError,
)
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.table import Table as IcebergTable

from core.document import Document
from utils.aws import table_to_s3_parquet
from utils.elasticsearch import index_es_batch, is_version_conflict

logger = structlog.get_logger(__name__)

# Concurrent writers race on the table commit and the loser retries against the new
# snapshot. The budget covers queuing behind the other writers, well inside a Lambda timeout.
COMMIT_BACKOFF_MAX_TIME = 120
COMMIT_BACKOFF_MAX_INTERVAL = 10
# A retry after a catalog error can append the same rows twice. Readers ignore duplicates.
RETRIED_COMMIT_ERRORS = (
    CommitFailedException,
    CommitStateUnknownException,
    ServiceUnavailableError,
)


@dataclass
class WriteResult:
    accepted: list[Document] = field(default_factory=list)
    # Rejected because the sink already held a newer copy
    superseded: list[Document] = field(default_factory=list)
    failed: list[tuple[Document, Any]] = field(default_factory=list)


class Sink(Protocol):
    def write(self, documents: list[Document]) -> WriteResult: ...


class ElasticsearchSink(Sink):
    """Bulk-indexes documents by id. A document with a version is written with an
    `external_gte` guard, so an older copy never overwrites a newer one."""

    def __init__(self, es_client: Elasticsearch, index_name: str):
        self.es_client = es_client
        self.index_name = index_name

    def write(self, documents: list[Document]) -> WriteResult:
        actions = [self._action(document) for document in documents]
        _, errors = index_es_batch(self.es_client, actions)
        errors_by_id = {error["index"]["_id"]: error for error in errors}

        result = WriteResult()
        for document in documents:
            error = errors_by_id.get(document.target_id)
            if error is None:
                result.accepted.append(document)
            elif is_version_conflict(error):
                result.superseded.append(document)
            else:
                result.failed.append((document, error))
        return result

    def _action(self, document: Document) -> dict[str, Any]:
        action: dict[str, Any] = {
            "_index": self.index_name,
            "_id": document.target_id,
            "_source": document.body,
        }
        if document.version is not None:
            action["_version"] = document.version
            action["_version_type"] = "external_gte"
        return action


class IcebergSink(Sink):
    """Appends one row per document, built by `to_row`. A failed append raises."""

    def __init__(
        self, table: IcebergTable, to_row: Callable[[Document, datetime], dict]
    ):
        self.table = table
        self.to_row = to_row

    def write(self, documents: list[Document]) -> WriteResult:
        if not documents:
            return WriteResult()
        self._append(documents)
        return WriteResult(accepted=list(documents))

    def _append(self, documents: list[Document]) -> None:
        schema = schema_to_pyarrow(self.table.schema())
        rows = _rows(documents, self.to_row, schema)
        append_rows(self.table, rows)
        logger.info("Appended to Iceberg", rows=rows.num_rows)


class S3ParquetSink(Sink):
    """Writes the rows of each batch, built by `to_row`, to a new Parquet file under
    an S3 prefix. A failed write raises."""

    def __init__(
        self,
        s3_prefix: str,
        schema: pa.Schema,
        to_row: Callable[[Document, datetime], dict],
    ):
        self.s3_prefix = s3_prefix.rstrip("/")
        self.schema = schema
        self.to_row = to_row

    def write(self, documents: list[Document]) -> WriteResult:
        if not documents:
            return WriteResult()
        rows = _rows(documents, self.to_row, self.schema)
        s3_uri = f"{self.s3_prefix}/{uuid4()}.parquet"
        table_to_s3_parquet(rows, s3_uri)
        logger.info("Wrote Parquet to S3", rows=rows.num_rows, s3_uri=s3_uri)
        return WriteResult(accepted=list(documents))


def _rows(
    documents: list[Document],
    to_row: Callable[[Document, datetime], dict],
    schema: pa.Schema,
) -> pa.Table:
    written = datetime.now(UTC)
    return pa.Table.from_pylist(
        [to_row(document, written) for document in documents], schema=schema
    )


def _on_commit_backoff(backoff_details: Any) -> None:
    logger.warning(
        "Iceberg commit failed, retrying",
        error=repr(backoff_details["exception"]),
        elapsed_seconds=round(backoff_details["elapsed"]),
        tries=backoff_details["tries"],
    )


@backoff.on_exception(
    backoff.expo,
    RETRIED_COMMIT_ERRORS,
    factor=0.5,
    max_time=COMMIT_BACKOFF_MAX_TIME,
    max_value=COMMIT_BACKOFF_MAX_INTERVAL,
    on_backoff=_on_commit_backoff,
)
def append_rows(table: IcebergTable, rows: pa.Table) -> None:
    """Append in one commit against the table's current snapshot, retrying after a refresh."""
    table.refresh()
    table.append(rows)
