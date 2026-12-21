"""Load the activity log of past Axiell to FOLIO sync runs into its table.

A one-off for wellcomecollection/platform#6975. Before the table existed, the
run reports under manifests/ in the sync's manifest bucket were the only copy of
the activity log. This reads each report, builds its lines with the same
``activity_log()`` the CSV used, and appends them to the table.

- Dry-run reports are skipped, as the sync appends no dry runs.
- Reports written before platform#6837 hold no FOLIO ids, so give no lines.
- Only lines before --before are loaded. Set it to when the sync started
  appending to the table, so runs since then are not loaded twice.
- Each report's lines go in under the attempt ``backfill/<source>/<job_id>``,
  so a second backfill gives the same row ids, and its repeats are dropped
  when the table is read.

--create-table creates the table (namespace and partitioning included) if it
does not exist yet. The sync Lambda cannot create it.

Usage:
    AWS_PROFILE=platform-developer uv run python scripts/backfill_axiell_folio_activity_log.py \\
        --before 2026-12-20T00:00:00+00:00 --dry-run
    AWS_PROFILE=platform-developer uv run python scripts/backfill_axiell_folio_activity_log.py \\
        --before 2026-12-20T00:00:00+00:00 --create-table
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from datetime import datetime

import boto3

from adapters.steps.axiell_folio_sync.activity_log_store import (
    ACTIVITY_LOG_TABLE_BUCKET,
    activity_log_rows,
    activity_log_table_builder,
    append_with_retry,
)
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from utils.aws import pydantic_from_s3_json

MANIFEST_BUCKET = "wellcomecollection-axiell-folio-sync-manifests"


def report_keys(bucket: str) -> Iterator[str]:
    """Run report keys. The failure pages beside them are .html and .csv."""
    paginator = boto3.client("s3").get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix="manifests/"):
        for item in page.get("Contents", []):
            key = item["Key"]
            if key.endswith(".json"):
                yield key


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--before",
        type=datetime.fromisoformat,
        required=True,
        help="Load only writes before this time, with its offset",
    )
    parser.add_argument("--manifest-bucket", default=MANIFEST_BUCKET)
    parser.add_argument("--table-bucket", default=ACTIVITY_LOG_TABLE_BUCKET)
    parser.add_argument(
        "--create-table",
        action="store_true",
        help="Create the table if it does not exist",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Count the lines without appending them",
    )
    args = parser.parse_args()
    if args.before.tzinfo is None:
        parser.error("--before needs a UTC offset, such as +00:00")

    table = (
        None
        if args.dry_run
        else activity_log_table_builder(args.table_bucket).get_table(
            use_rest_api_table=True, create_if_not_exists=args.create_table
        )
    )

    reports = loaded = skipped_dry = 0
    for key in report_keys(args.manifest_bucket):
        report = pydantic_from_s3_json(
            AxiellFolioSyncReport, f"s3://{args.manifest_bucket}/{key}"
        )
        reports += 1
        if report.dry_run:
            skipped_dry += 1
            continue
        lines = [
            line
            for line in report.activity_log()
            if datetime.fromisoformat(line.timestamp) < args.before
        ]
        if not lines:
            continue
        loaded += len(lines)
        print(f"{key}: {len(lines)} line(s)", file=sys.stderr)
        if table is not None:
            append_with_retry(
                table,
                activity_log_rows(
                    lines,
                    job_id=report.job_id,
                    source=report.source,
                    attempt_id=f"backfill/{report.source}/{report.job_id}",
                ),
            )

    verb = "would load" if args.dry_run else "loaded"
    print(
        f"{reports} report(s), {skipped_dry} dry run(s) skipped, "
        f"{verb} {loaded} line(s)",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
