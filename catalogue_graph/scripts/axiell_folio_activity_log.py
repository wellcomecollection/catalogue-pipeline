"""Write the FOLIO activity log of the Axiell to FOLIO sync as CSV.

One CSV line per write: date and time, FOLIO instance (prod, test or dev),
account, action, record type, FOLIO record id, and the Axiell record and
changeset it came from (wellcomecollection/platform#6837).

By default the lines are read from the activity log table, which every run that
writes to FOLIO appends to as it goes (wellcomecollection/platform#6975). A line
appended twice is written once, and lines are in the order the writes were made.
Dry runs are not in the table.

With --reports, the lines are read from run reports instead, given as S3 URIs or
local paths. A dry run's report gives the writes it would have made, with
dry_run set.

The log is written to stdout unless --out is given.

Usage:
    AWS_PROFILE=platform-developer uv run python scripts/axiell_folio_activity_log.py \\
        --from 2026-12-01 --to 2027-01-01 --folio-target test --out activity.csv
    AWS_PROFILE=platform-developer uv run python scripts/axiell_folio_activity_log.py \\
        --reports s3://wellcomecollection-axiell-folio-sync-manifests/manifests/axiell_uat/<job_id>.json
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import TextIO

from adapters.steps.axiell_folio_sync.activity_log_store import (
    ACTIVITY_LOG_TABLE_BUCKET,
    activity_log_table_builder,
    read_activity_log,
)
from adapters.steps.axiell_folio_sync.models import ActivityLogEntry
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from utils.aws import pydantic_from_s3_json

FIELDS = list(ActivityLogEntry.model_fields)


def write_lines(lines: Iterable[ActivityLogEntry], out: TextIO) -> int:
    """Write activity log lines as CSV. Returns the line count."""
    writer = csv.DictWriter(out, fieldnames=FIELDS)
    writer.writeheader()
    count = 0
    for line in lines:
        writer.writerow(line.model_dump())
        count += 1
    return count


def report_lines(
    reports: Iterable[AxiellFolioSyncReport],
) -> Iterable[ActivityLogEntry]:
    for report in reports:
        if report.folio_account is None:
            print(
                f"warning: report {report.job_id} predates the account field, "
                "so its lines have no account",
                file=sys.stderr,
            )
        yield from report.activity_log()


def write_activity_log(reports: Iterable[AxiellFolioSyncReport], out: TextIO) -> int:
    """Write the activity log lines of each report as CSV. Returns the line count."""
    return write_lines(report_lines(reports), out)


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--reports",
        nargs="+",
        metavar="REPORT",
        help="Read run report S3 URIs or paths instead of the table",
    )
    parser.add_argument(
        "--from",
        dest="start",
        type=_utc,
        help="Earliest write to include (ISO date or time, UTC if no offset)",
    )
    parser.add_argument(
        "--to", dest="end", type=_utc, help="Writes before this time (exclusive)"
    )
    parser.add_argument(
        "--folio-target",
        choices=["prod", "test", "dev"],
        help="Only writes to this FOLIO instance",
    )
    parser.add_argument(
        "--table-bucket",
        default=ACTIVITY_LOG_TABLE_BUCKET,
        help="S3 table bucket holding the activity log table",
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Read the table from the local sqlite catalog instead of S3 Tables",
    )
    parser.add_argument("--out", help="CSV file to write (default: stdout)")
    args = parser.parse_args()

    lines: Iterable[ActivityLogEntry]
    if args.reports:
        lines = report_lines(
            pydantic_from_s3_json(AxiellFolioSyncReport, source)
            for source in args.reports
        )
    else:
        table = activity_log_table_builder(args.table_bucket).get_table(
            use_rest_api_table=not args.local
        )
        lines = read_activity_log(
            table, start=args.start, end=args.end, folio_target=args.folio_target
        )

    if args.out:
        with open(args.out, "w", newline="") as f:
            count = write_lines(lines, f)
    else:
        count = write_lines(lines, sys.stdout)
    print(f"{count} activity log line(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
