"""Run report for the Axiell to Folio sync step.

Publishes per-run operation counts to CloudWatch under the
``catalogue_adapters`` namespace with an ``adapter_type`` dimension,
following the same convention as the other adapter reports, and writes
the full run report (counts plus per-record outcomes) to S3 as a single
JSON document via the shared ``PipelineReport`` machinery.

CloudWatch metrics are suppressed when ``dry_run=True`` (no real writes
happened); the S3 report is still written so dry runs can be validated.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from adapters.steps.axiell_folio_sync.models import (
    WRITE_ACTIONS,
    ActivityLogEntry,
    FolioRecordType,
    FolioTarget,
    SyncDeletionEntry,
    SyncErrorEntry,
    SyncSource,
    SyncSuccessEntry,
)
from utils.reporting import PipelineMetric, PipelineReport

PIPELINE_STEP = "axiell_folio_sync"

# The order each kind of entry writes its records in: an upsert creates parents
# first, and a suppress or delete cascade works from the child up.
_UPSERT_ORDER: tuple[FolioRecordType, ...] = ("instance", "holdings", "item")
_CASCADE_ORDER: tuple[FolioRecordType, ...] = ("item", "holdings", "instance")

type _RecordEntry = SyncSuccessEntry | SyncErrorEntry | SyncDeletionEntry


def activity_lines(
    entry: _RecordEntry,
    *,
    folio_target: FolioTarget,
    account: str | None,
    dry_run: bool,
) -> list[ActivityLogEntry]:
    """The activity log lines for one entry of the run report.

    The run report and the activity log table both build their lines here, so
    they always agree. An upsert lists its writes parent first, then any records
    it rolled back; a suppress or delete cascade lists its writes child first.
    An entry that wrote nothing, such as a mapping failure or a cascade's error
    entry, gives no lines.
    """
    if isinstance(entry, SyncDeletionEntry):
        source_id, order = entry.record_id, _CASCADE_ORDER
    else:
        source_id, order = entry.source_id, _UPSERT_ORDER

    def line(
        record_type: FolioRecordType, action: str, folio_id: str
    ) -> ActivityLogEntry:
        return ActivityLogEntry(
            timestamp=entry.timestamp,
            folio_target=folio_target,
            account=account,
            source_id=source_id,
            record_type=record_type,
            action=action,
            folio_id=folio_id,
            changeset_id=entry.changeset_id,
            dry_run=dry_run,
        )

    lines = []
    for record_type in order:
        action = getattr(entry, f"{record_type}_action")
        folio_id = getattr(entry, f"{record_type}_id")
        if action in WRITE_ACTIONS and folio_id is not None:
            lines.append(line(record_type, action, folio_id))
    if isinstance(entry, SyncErrorEntry):
        lines += [
            line(record.record_type, "delete", record.id)
            for record in entry.rolled_back
        ]
    return lines


class AxiellFolioSyncReport(PipelineReport):
    label: ClassVar[str] = PIPELINE_STEP
    job_id: str
    # The Axiell adapter the run read from. Part of the S3 key, because the live
    # and UAT adapters derive job_id from the same minute-resolution timestamp,
    # so their runs share ids.
    source: SyncSource = "axiell"
    changeset_ids: list[str] = Field(default_factory=list)
    dry_run: bool
    # Ties a stored manifest to the FOLIO instance it describes.
    folio_target: FolioTarget
    # The FOLIO user the run authenticated as, which every write in the run is
    # made by. Null in reports written before it was recorded.
    folio_account: str | None = None
    counts: dict[str, int]
    successful: list[SyncSuccessEntry] = Field(default_factory=list)
    errors: list[SyncErrorEntry] = Field(default_factory=list)
    deletions: list[SyncDeletionEntry] = Field(default_factory=list)
    s3_bucket: str | None = Field(default=None, exclude=True)

    @property
    def publish_to_cloudwatch(self) -> bool:
        return not self.dry_run

    @property
    def metric_namespace(self) -> str:
        return "catalogue_adapters"

    @property
    def metric_dimensions(self) -> dict[str, str]:
        return {"adapter_type": "axiell_folio_sync"}

    @property
    def metrics(self) -> list[PipelineMetric]:
        return [
            PipelineMetric(name="records_created", value=self.counts.get("created", 0)),
            PipelineMetric(name="records_updated", value=self.counts.get("updated", 0)),
            PipelineMetric(
                name="records_suppressed", value=self.counts.get("suppressed", 0)
            ),
            PipelineMetric(name="records_deleted", value=self.counts.get("deleted", 0)),
            PipelineMetric(
                name="deletions_processed", value=self.counts.get("deletions", 0)
            ),
            PipelineMetric(
                name="tombstone_deletions_processed",
                value=self.counts.get("tombstone_deletions", 0),
            ),
            PipelineMetric(name="records_skipped", value=self.counts.get("skipped", 0)),
            PipelineMetric(
                name="records_unflagged", value=self.counts.get("unflagged", 0)
            ),
            PipelineMetric(
                name="records_unflagged_never_synced",
                value=self.counts.get("unflagged_never_synced", 0),
            ),
            PipelineMetric(
                name="records_unflagged_already_suppressed",
                value=self.counts.get("unflagged_already_suppressed", 0),
            ),
            PipelineMetric(
                name="records_unflagged_suppressed",
                value=self.counts.get("unflagged_suppressed", 0),
            ),
            PipelineMetric(
                name="records_tombstoned", value=self.counts.get("tombstone", 0)
            ),
            PipelineMetric(
                name="records_withheld", value=self.counts.get("withheld", 0)
            ),
            PipelineMetric(
                name="records_unmapped_hidden",
                value=self.counts.get("unmapped_hidden", 0),
            ),
            PipelineMetric(
                name="records_unmapped_hide_capped",
                value=self.counts.get("unmapped_hide_capped", 0),
            ),
            PipelineMetric(name="records_failed", value=self.counts.get("failed", 0)),
            # Not a failure: the record synced, but an unclaimable location note
            # was left behind on the item. Alarm-worthy only if it trends up.
            PipelineMetric(
                name="stray_location_notes",
                value=self.counts.get("stray_location_notes", 0),
            ),
            PipelineMetric(name="records_processed", value=self.counts.get("total", 0)),
            # Activity log lines the run wrote to FOLIO but could not append to
            # the activity log table. The run report still holds them.
            PipelineMetric(
                name="activity_log_append_failed",
                value=self.counts.get("activity_log_append_failed", 0),
            ),
        ]

    def activity_log(self) -> list[ActivityLogEntry]:
        """One line per FOLIO record the run wrote, including writes made before
        a failure.

        Lines are grouped: successful upserts, failed upserts (with any rollback
        deletes), then suppressions and deletions. Sort on the timestamp for the
        run's order. Lookups that changed nothing are left out.
        """
        entries: list[_RecordEntry] = [*self.successful, *self.errors, *self.deletions]
        return [
            line
            for entry in entries
            for line in activity_lines(
                entry,
                folio_target=self.folio_target,
                account=self.folio_account,
                dry_run=self.dry_run,
            )
        ]

    @property
    def s3_uri(self) -> str:
        if self.s3_bucket is None:
            raise ValueError("No S3 bucket configured for the sync report")
        # The manifests/ prefix is load-bearing: the bucket's Terraform lifecycle
        # rule expires objects under it after manifest_retention_days.
        return f"s3://{self.s3_bucket}/manifests/{self.source}/{self.job_id}.json"
