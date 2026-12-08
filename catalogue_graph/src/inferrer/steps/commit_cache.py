#!/usr/bin/env python
"""Commit step of the image-inferrer state machine.

Runs as a Lambda once every inference task of an execution has finished. It
appends the rows the tasks staged in S3 to the inference cache tables, in groups
of files, and deletes each group's files once its rows are committed. Files that
could not be committed or deleted stay in S3 for the next run, and the step fails
after trying every group.
"""

from __future__ import annotations

import os
import typing
from argparse import ArgumentParser, Namespace
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pyarrow as pa
import structlog
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.table import Table as IcebergTable

import config
from core.sinks import append_rows
from inferrer.cache.iceberg import (
    FEATURES_SETTINGS,
    FEATURES_TABLE,
    IMAGE_PROPERTIES_SETTINGS,
    IMAGE_PROPERTIES_TABLE,
)
from inferrer.cache.staging import staging_key_prefix
from inferrer.models import CommitCacheEvent
from inferrer.reporting import CommitCacheReport
from utils.argparse import add_pipeline_event_args
from utils.aws import delete_s3_keys, list_s3_objects, table_from_s3_parquet
from utils.logger import ExecutionContext, get_trace_id, setup_logging

logger = structlog.get_logger(__name__)

# The Parquet size of the staged files appended in one commit. Appending a group
# of this size takes up to 1.5 GB of memory.
GROUP_MAX_BYTES = 128 * 1024 * 1024
READ_PARALLELISM = 8


class CacheCommitFailedError(Exception):
    """Raised after every group is tried, when any staged file is still in S3."""


class StagedRowsCommitter:
    """Appends the rows staged under a key prefix to a cache table, in groups of
    files, and deletes the files of each group it appended. The counts hold the
    outcome of every group committed so far."""

    def __init__(self, table: IcebergTable, bucket: str, key_prefix: str) -> None:
        self.table = table
        self.table_name = table.name()[-1]
        self.schema = schema_to_pyarrow(table.schema())

        self.bucket = bucket
        self.key_prefix = key_prefix

        self.committed_row_count = 0
        self.committed_file_count = 0
        # Staged files left in S3 because they could not be read, appended or deleted.
        self.failed_file_count = 0

    def commit(self) -> None:
        """Commit all staged files."""
        staged_files = list_s3_objects(self.bucket, f"{self.key_prefix}/")
        for group in self._groups(staged_files):
            files = self._read(group)
            if files:
                self._append(files)

        logger.info(
            "Committed staged rows",
            table_name=self.table_name,
            staged_file_count=len(staged_files),
            committed_row_count=self.committed_row_count,
            committed_file_count=self.committed_file_count,
            failed_file_count=self.failed_file_count,
        )

    @staticmethod
    def _groups(staged_files: list[dict]) -> Iterator[list[str]]:
        """The keys of the staged files, in groups of at most GROUP_MAX_BYTES.
        A larger file is a group of its own."""
        group: list[str] = []
        group_bytes = 0
        for staged_file in staged_files:
            if group and group_bytes + staged_file["Size"] > GROUP_MAX_BYTES:
                yield group
                group = []
                group_bytes = 0
            group.append(staged_file["Key"])
            group_bytes += staged_file["Size"]
        if group:
            yield group

    def _read(self, keys: list[str]) -> dict[str, pa.Table]:
        """The rows of each of these staged files that can be appended, by key."""
        with ThreadPoolExecutor(max_workers=READ_PARALLELISM) as pool:
            futures = [pool.submit(self._read_file, key) for key in keys]

        files = {}
        for key, future in zip(keys, futures, strict=True):
            try:
                rows = future.result()
            except Exception:
                logger.exception("Staged file cannot be read", key=key)
                self.failed_file_count += 1
                continue
            if rows is not None:
                files[key] = rows
        return files

    def _read_file(self, key: str) -> pa.Table | None:
        """The rows of a staged file. Returns None for a file that no longer exists."""
        try:
            rows = table_from_s3_parquet(f"s3://{self.bucket}/{key}")
        except OSError:
            # Another execution's commit step may have committed and deleted the
            # file. Any other S3 error leaves it listed.
            if self._exists(key):
                raise
            logger.warning("Staged file no longer exists", key=key)
            return None
        return rows.cast(self.schema)

    def _exists(self, key: str) -> bool:
        listed_keys = [
            s3_object["Key"] for s3_object in list_s3_objects(self.bucket, key)
        ]
        return key in listed_keys

    def _append(self, files: dict[str, pa.Table]) -> None:
        """Append the rows of these staged files in one commit and delete the files."""
        try:
            rows = pa.concat_tables(files.values())
            append_rows(self.table, rows)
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

        # The next run appends the rows of a file left in S3 again. Readers take
        # the latest row of each image.
        try:
            error_codes = delete_s3_keys(self.bucket, list(files))
        except Exception:
            logger.exception(
                "Committed staged files could not be deleted",
                table_name=self.table_name,
                file_count=len(files),
            )
            self.failed_file_count += len(files)
            return

        if error_codes:
            logger.error(
                "Committed staged files could not be deleted",
                table_name=self.table_name,
                file_count=len(error_codes),
                error_codes=error_codes,
            )
            self.failed_file_count += len(error_codes)


def handler(
    event: CommitCacheEvent,
    execution_context: ExecutionContext | None = None,
    use_rest_api_table: bool = True,
) -> CommitCacheReport:
    setup_logging(execution_context)

    committers = [
        StagedRowsCommitter(
            FEATURES_TABLE.get_table(use_rest_api_table, create_if_not_exists=True),
            config.CATALOGUE_GRAPH_S3_BUCKET,
            staging_key_prefix(event, FEATURES_SETTINGS["table_name"]),
        ),
        StagedRowsCommitter(
            IMAGE_PROPERTIES_TABLE.get_table(
                use_rest_api_table, create_if_not_exists=True
            ),
            config.CATALOGUE_GRAPH_S3_BUCKET,
            staging_key_prefix(event, IMAGE_PROPERTIES_SETTINGS["table_name"]),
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
            f"{report.failed_file_count} staged files could not be committed to the "
            "inference cache, or deleted once committed. They are still in S3."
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


def environment_error(args: Namespace) -> str | None:
    """Why the combination of arguments is not allowed, if it is not."""
    dev_rows = args.pipeline_date == "dev"
    if dev_rows and args.use_rest_api_table:
        return "Rows staged by a dev run cannot be committed to the S3 Tables cache."
    if not dev_rows and not args.use_rest_api_table:
        return (
            "A pipeline's staged rows cannot be committed to the local catalogue, as "
            "the step deletes them from S3 and they would never reach the cache."
        )
    return None


def local_handler(parser: ArgumentParser) -> None:
    add_pipeline_event_args(parser, {"pipeline_date", "graph_date"})
    parser.add_argument(
        "--use-rest-api-table",
        action="store_true",
        help="Commit to the S3 Tables cache, not the local catalogue.",
    )
    args = parser.parse_args()
    if error := environment_error(args):
        parser.error(error)

    event = CommitCacheEvent.from_argparser(args)
    result = handler(event, use_rest_api_table=args.use_rest_api_table)
    print(result.model_dump_json())


if __name__ == "__main__":
    main_parser: ArgumentParser = ArgumentParser()
    local_handler(main_parser)
