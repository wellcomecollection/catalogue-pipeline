"""Every record a sync run failed to write to FOLIO, as an HTML page and a CSV.

The Slack summary caps what it lists, so it links to these for the rest: the
page to read, the CSV to sort and filter in a spreadsheet. Both are written
beside the JSON run report, under the same manifests/ prefix, so they are
covered by the same write permission and expire with it.
"""

from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from html import escape

from adapters.steps.axiell_folio_sync.failures import is_about_the_record
from adapters.steps.axiell_folio_sync.models import SyncErrorEntry
from adapters.steps.axiell_folio_sync.report import AxiellFolioSyncReport

UNKNOWN_REASON = "Cause not recorded"

# What to do about the failures, in the summary and the page. Collection
# Information fix the records; a failure that is not about the record, such as
# a FOLIO outage, is for the platform team, and editing the record would not
# clear it.
NEXT_STEP = (
    "Each record needs to be fixed in Axiell Collections. "
    "Once it is edited, it will be synced to FOLIO again."
)
PLATFORM_NEXT_STEP = (
    "Failures caused by FOLIO being unavailable or returning a server error, or "
    "by a problem in the sync, are not about individual records and require no "
    "change in Axiell Collections. The platform team will investigate them."
)

# The Axiell Collections system each source harvests, and the FOLIO instance
# each target names, as staff know them.
AXC_ENVIRONMENT = {"axiell": "AxC Prod", "axiell_uat": "AxC UAT"}
FOLIO_ENVIRONMENT = {
    "prod": "FOLIO production",
    "test": "FOLIO test",
    "dev": "FOLIO dev",
}

_STYLE = """
:root { color-scheme: light dark; --fg: #1d1d1f; --bg: #ffffff; --muted: #6e6e73;
  --line: #d2d2d7; --head: #f5f5f7; }
@media (prefers-color-scheme: dark) {
  :root { --fg: #f5f5f7; --bg: #1c1c1e; --muted: #a1a1a6; --line: #3a3a3c;
    --head: #2c2c2e; }
}
body { font: 14px/1.5 -apple-system, "Segoe UI", Helvetica, Arial, sans-serif;
  color: var(--fg); background: var(--bg); margin: 0 auto; padding: 24px 16px;
  max-width: 1200px; }
h1 { font-size: 22px; margin: 0 0 12px; }
h2 { font-size: 17px; margin: 32px 0 8px; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 4px 16px;
  margin: 0 0 16px; }
dt { color: var(--muted); }
dd { margin: 0; }
table { border-collapse: collapse; width: 100%; }
th, td { border-bottom: 1px solid var(--line); padding: 6px 8px;
  text-align: left; vertical-align: top; }
th { background: var(--head); font-weight: 600; }
td.num { text-align: right; }
pre { margin: 0; white-space: pre-wrap; word-break: break-word;
  font: 12px/1.4 ui-monospace, Menlo, Consolas, monospace; }
.wrap { overflow-x: auto; }
"""


def environment_labels(report: AxiellFolioSyncReport) -> tuple[str, str]:
    """The Axiell Collections and FOLIO environments of a run, as staff know them."""
    return (
        AXC_ENVIRONMENT.get(report.source, report.source),
        FOLIO_ENVIRONMENT.get(report.folio_target, report.folio_target),
    )


def group_failures(
    errors: list[SyncErrorEntry],
) -> list[tuple[str, list[SyncErrorEntry]]]:
    """Failures grouped by reason, the most common reason first."""
    groups: dict[str, list[SyncErrorEntry]] = defaultdict(list)
    for entry in errors:
        groups[entry.reason or UNKNOWN_REASON].append(entry)
    return sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))


def next_steps(errors: list[SyncErrorEntry]) -> list[str]:
    """The next steps that apply to these failures, chosen by their reasons."""
    about_the_record = [is_about_the_record(entry.reason) for entry in errors]
    steps = []
    if any(about_the_record):
        steps.append(NEXT_STEP)
    if not all(about_the_record):
        steps.append(PLATFORM_NEXT_STEP)
    return steps


def failure_report_key(report: AxiellFolioSyncReport) -> str:
    """The S3 key of the page, beside the run report's own key."""
    return f"manifests/{report.source}/{report.job_id}.failures.html"


def failure_csv_key(report: AxiellFolioSyncReport) -> str:
    """The S3 key of the CSV, beside the run report's own key."""
    return f"manifests/{report.source}/{report.job_id}.failures.csv"


def _detail(entry: SyncErrorEntry) -> str:
    if isinstance(entry.error, str):
        return entry.error
    return json.dumps(entry.error, indent=1)


def _records_word(count: int) -> str:
    return f"{count} record{'' if count == 1 else 's'}"


def failure_title(report: AxiellFolioSyncReport) -> str:
    """The heading of the summary, the uploaded files and the page."""
    count = len(report.errors)
    return f"{count} failure{'' if count == 1 else 's'} in the Axiell to FOLIO sync"


def render_failure_report(report: AxiellFolioSyncReport) -> str:
    """The page, as a complete HTML document."""
    axc, folio = environment_labels(report)
    ordered = group_failures(report.errors)
    title = failure_title(report)

    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{escape(title)}</title><style>{_STYLE}</style></head><body>",
        f"<h1>{escape(title)}</h1>",
        "<dl>",
        f"<dt>Axiell Collections</dt><dd>{escape(axc)}</dd>",
        f"<dt>FOLIO</dt><dd>{escape(folio)}</dd>",
        f"<dt>Job</dt><dd>{escape(report.job_id)}</dd>",
        "<dt>Changesets</dt>"
        f"<dd>{escape(', '.join(report.changeset_ids) or 'none')}</dd>",
        "</dl>",
        *(f"<p>{escape(step)}</p>" for step in next_steps(report.errors)),
        '<h2>Reasons</h2><div class="wrap"><table>',
        "<tr><th>Reason</th><th>Records</th></tr>",
    ]
    for index, (reason, entries) in enumerate(ordered):
        parts.append(
            f'<tr><td><a href="#reason-{index}">{escape(reason)}</a></td>'
            f'<td class="num">{len(entries)}</td></tr>'
        )
    parts.append("</table></div>")

    for index, (reason, entries) in enumerate(ordered):
        parts += [
            f'<h2 id="reason-{index}">{escape(reason)} '
            f"({_records_word(len(entries))})</h2>",
            '<div class="wrap"><table>',
            "<tr><th>Object number</th><th>Record</th><th>Stage</th>"
            "<th>Changeset</th><th>Detail</th><th>Time</th></tr>",
        ]
        for entry in entries:
            parts.append(
                f"<tr><td>{escape(entry.object_number or '')}</td>"
                f"<td>{escape(entry.record_id or entry.source_id)}</td>"
                f"<td>{escape(entry.stage)}</td>"
                f"<td>{escape(entry.changeset_id)}</td>"
                f"<td><pre>{escape(_detail(entry))}</pre></td>"
                f"<td>{escape(entry.timestamp)}</td></tr>"
            )
        parts.append("</table></div>")

    parts.append("</body></html>")
    return "\n".join(parts)


# Staff find a record in Collections by its object number, so the record's
# identifiers come first.
_CSV_COLUMNS = [
    "Object number",
    "Record id",
    "Reason",
    "Stage",
    "Changeset",
    "Detail",
    "Time",
]


# Spreadsheets read a cell starting with one of these as a formula. The detail
# and the object number come from the record or from FOLIO, so a value such as
# "=HYPERLINK(...)" would otherwise run when the CSV is opened.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _cell(value: str) -> str:
    """The value, kept as text if a spreadsheet would read it as a formula."""
    return f"'{value}" if value.startswith(_FORMULA_PREFIXES) else value


def render_failure_csv(report: AxiellFolioSyncReport) -> bytes:
    """The CSV, one row per failed record, ordered as on the page.

    Encoded with a byte order mark, so Excel reads it as UTF-8 rather than
    garbling non-ASCII titles and locations. A value a spreadsheet would read
    as a formula is prefixed with an apostrophe, so it shows as text.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(_CSV_COLUMNS)
    for reason, entries in group_failures(report.errors):
        for entry in entries:
            row = [
                entry.object_number or "",
                entry.record_id or entry.source_id,
                reason,
                entry.stage,
                entry.changeset_id,
                _detail(entry),
                entry.timestamp,
            ]
            writer.writerow([_cell(value) for value in row])
    return buffer.getvalue().encode("utf-8-sig")
