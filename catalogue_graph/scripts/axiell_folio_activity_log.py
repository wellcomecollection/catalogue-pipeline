"""Write the FOLIO activity log for one or more Axiell to FOLIO sync runs.

Each run report in S3 records the FOLIO account the run used and, for every
record, the FOLIO ids it wrote. This turns those reports into one CSV line per
write: date and time, FOLIO instance (prod, test or dev), account, action,
record type, FOLIO record id, and the Axiell record and changeset it came from
(wellcomecollection/platform#6837).

A dry run's report gives the same lines with dry_run set, as the writes it
would have made.

Reports are read from S3 URIs or local paths, and the log is written to stdout
unless --out is given.

Usage:
    AWS_PROFILE=platform-developer uv run python scripts/axiell_folio_activity_log.py \\
        s3://wellcomecollection-axiell-folio-sync-manifests/manifests/axiell_uat/<job_id>.json
    uv run python scripts/axiell_folio_activity_log.py report.json --out activity.csv
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections.abc import Iterable
from typing import TextIO

from adapters.steps.axiell_folio_sync.models import ActivityLogEntry
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport
from utils.aws import pydantic_from_s3_json

FIELDS = list(ActivityLogEntry.model_fields)


def write_activity_log(reports: Iterable[AxiellFolioSyncReport], out: TextIO) -> int:
    """Write the activity log lines of each report as CSV. Returns the line count."""
    writer = csv.DictWriter(out, fieldnames=FIELDS)
    writer.writeheader()
    count = 0
    for report in reports:
        if report.folio_account is None:
            print(
                f"warning: report {report.job_id} predates the account field, "
                "so its lines have no account",
                file=sys.stderr,
            )
        for entry in report.activity_log():
            writer.writerow(entry.model_dump())
            count += 1
    return count


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("reports", nargs="+", help="Run report S3 URIs or paths")
    parser.add_argument("--out", help="CSV file to write (default: stdout)")
    args = parser.parse_args()

    reports = (
        pydantic_from_s3_json(AxiellFolioSyncReport, source) for source in args.reports
    )
    if args.out:
        with open(args.out, "w", newline="") as f:
            count = write_activity_log(reports, f)
    else:
        count = write_activity_log(reports, sys.stdout)
    print(f"{count} activity log line(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
