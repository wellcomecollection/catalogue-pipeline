#!/usr/bin/env python
"""Commit step of the image-inferrer state machine.

Runs as a Lambda once every inference task of an execution has finished. It
appends the rows the tasks staged in S3 to the inference cache tables, in groups
of files, and deletes each group's files once its rows are committed. Files that
could not be committed stay in S3 for the next run, and the step fails after
trying every group.
"""

from __future__ import annotations

import os
import typing
from argparse import ArgumentParser
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pyarrow as pa
import smart_open
import structlog
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.table import Table as IcebergTable

from core.sinks import append_rows
from inferrer.cache.iceberg import (
    FEATURES_SETTINGS,
    FEATURES_TABLE,
    IMAGE_PROPERTIES_SETTINGS,
    IMAGE_PROPERTIES_TABLE,
)
from inferrer.cache.staging import staging_s3_prefix
from inferrer.models import CommitCacheEvent
from inferrer.reporting import CommitCacheReport
from utils.argparse import add_pipeline_event_args
from utils.aws import delete_s3_keys, list_s3_objects, table_from_s3_parquet
from utils.logger import ExecutionContext, get_trace_id, setup_logging

logger = structlog.get_logger(__name__)

# The Parquet size of the staged files appended in one commit. Vectors barely
# compress, so a group takes about this much memory once read.
GROUP_MAX_BYTES = 128 * 1024 * 1024
READ_PARALLELISM = 8


class CacheCommitFailedError(Exception):
    """Raised after every group is tried, when any staged file could not be committed."""


class StagedRowsCommitter:
    """Appends the rows staged under an S3 prefix to a cache table, in groups of
    files, and deletes the files of each group it appended. The counts hold the
    outcome of every group committed so far."""

    def __init__(self, table: IcebergTable, s3_prefix: str) -> None:
        self.table = table
        self.table_name = table.name()[-1]
        self.schema = schema_to_pyarrow(table.schema())

        prefix = smart_open.parse_uri(f"{s3_prefix.rstrip('/')}/")
        self.bucket: str = prefix.bucket_id
        self.key_prefix: str = prefix.key_id

        self.committed_row_count = 0
        self.committed_file_count = 0
        # Staged files left in S3 because they could not be read or appended.
        self.failed_file_count = 0

    def commit(self) -> None:
        """Commit all staged files."""
        s3_objects = list_s3_objects(self.bucket, self.key_prefix)
        for keys in self._groups(s3_objects):
            self._commit_group(keys)

        logger.info(
            "Committed staged rows",
            table_name=self.table_name,
            staged_file_count=len(s3_objects),
            committed_row_count=self.committed_row_count,
            committed_file_count=self.committed_file_count,
            failed_file_count=self.failed_file_count,
        )

    @staticmethod
    def _groups(s3_objects: list[dict]) -> Iterator[list[str]]:
        """The keys of the staged files, in groups of at most GROUP_MAX_BYTES.
        A larger file is a group of its own."""
        group: list[str] = []
        group_bytes = 0
        for s3_object in s3_objects:
            if group and group_bytes + s3_object["Size"] > GROUP_MAX_BYTES:
                yield group
                group = []
                group_bytes = 0
            group.append(s3_object["Key"])
            group_bytes += s3_object["Size"]
        if group:
            yield group

    def _commit_group(self, keys: list[str]) -> None:
        files = self._read_group(keys)
        if not files:
            return

        try:
            rows = pa.concat_tables(files.values())
            append_rows(self.table, rows)
            # If the delete fails, the next run appends the rows again. Readers
            # take the latest row of each image.
            delete_s3_keys(self.bucket, list(files))
        except Exception:
            logger.exception(
                "Staged files could not be committed",
                table_name=self.table_name,
                file_count=len(files),
            )
            self.failed_file_count += len(files)
            return

        self.committed_row_count += rows.num_rows
        self.committed_file_count += len(files)

    def _read_group(self, keys: list[str]) -> dict[str, pa.Table]:
        """The rows of each file of a group that can be committed, by key."""
        with ThreadPoolExecutor(max_workers=READ_PARALLELISM) as pool:
            futures = [pool.submit(self._read_file, key) for key in keys]

        files = {}
        for key, future in zip(keys, futures, strict=True):
            try:
                rows = future.result()
            # Pyarrow raises a ValueError for a file that is not Parquet, and for
            # rows that do not have the columns of the table.
            except ValueError:
                logger.exception("Staged file cannot be read", key=key)
                self.failed_file_count += 1
                continue
            if rows is not None:
                files[key] = rows
        return files

    def _read_file(self, key: str) -> pa.Table | None:
        """The rows of a staged file. Returns None for a file that no longer exists."""
        s3_uri = f"s3://{self.bucket}/{key}"
        try:
            rows = table_from_s3_parquet(s3_uri)
        # Another execution's commit step may have committed and deleted the file.
        # The mocked smart_open raises KeyError.
        except (OSError, KeyError) as e:
            logger.warning("Staged file not found", s3_uri=s3_uri, error=str(e))
            return None
        return rows.cast(self.schema)


def handler(
    event: CommitCacheEvent,
    execution_context: ExecutionContext | None = None,
    use_rest_api_table: bool = True,
) -> CommitCacheReport:
    setup_logging(execution_context)

    committers = [
        StagedRowsCommitter(
            FEATURES_TABLE.get_table(use_rest_api_table, create_if_not_exists=True),
            staging_s3_prefix(event, FEATURES_SETTINGS["table_name"]),
        ),
        StagedRowsCommitter(
            IMAGE_PROPERTIES_TABLE.get_table(
                use_rest_api_table, create_if_not_exists=True
            ),
            staging_s3_prefix(event, IMAGE_PROPERTIES_SETTINGS["table_name"]),
        ),
    ]
    for committer in committers:
        committer.commit()

    report = CommitCacheReport(
        pipeline_date=event.pipeline_date,
        committed_row_count=sum(c.committed_row_count for c in committers),
        committed_file_count=sum(c.committed_file_count for c in committers),
        failed_file_count=sum(c.failed_file_count for c in committers),
    )
    report.publish()

    if report.failed_file_count:
        raise CacheCommitFailedError(
            f"{report.failed_file_count} staged files could not be committed "
            "to the inference cache. They are still in S3."
        )

    return report


def lambda_handler(event: dict, context: typing.Any) -> dict[str, typing.Any]:
    # The step commits whatever is staged for its pipeline date, so it takes
    # nothing from the invocation.
    parsed_event = CommitCacheEvent(
        pipeline_date=os.environ["PIPELINE_DATE"],
        graph_date=os.environ["GRAPH_DATE"],
    )
    execution_context = ExecutionContext(
        trace_id=get_trace_id(context),
        pipeline_step="inference_cache_commit",
    )
    return handler(parsed_event, execution_context).model_dump(mode="json")


def local_handler(parser: ArgumentParser) -> None:
    add_pipeline_event_args(parser, {"pipeline_date", "graph_date"})
    parser.add_argument(
        "--use-rest-api-table",
        action="store_true",
        help="Commit to the S3 Tables cache, not the local catalogue.",
    )
    args = parser.parse_args()
    event = CommitCacheEvent.from_argparser(args)
    result = handler(event, use_rest_api_table=args.use_rest_api_table)
    print(result.model_dump_json())


if __name__ == "__main__":
    main_parser: ArgumentParser = ArgumentParser()
    local_handler(main_parser)
