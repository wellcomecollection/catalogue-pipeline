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

type _RecordEntry = SyncSuccessEntry | SyncDeletionEntry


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
        ]

    def activity_log(self) -> list[ActivityLogEntry]:
        """One line per FOLIO record the run wrote.

        Upserted records come first, then suppressed and deleted ones, each in
        the order its records were written. Each line carries its record's
        timestamp, so sorting on it gives the run's order across the two. A
        cascade that errored partway still lists the records it actioned.
        Lookups that changed nothing ("skip", "already_suppressed") are left out.
        """
        entries: list[tuple[_RecordEntry, str, tuple[FolioRecordType, ...]]] = [
            (entry, entry.source_id, _UPSERT_ORDER) for entry in self.successful
        ]
        entries += [
            (entry, entry.record_id, _CASCADE_ORDER) for entry in self.deletions
        ]
        log = []
        for entry, source_id, order in entries:
            for record_type in order:
                action = getattr(entry, f"{record_type}_action")
                folio_id = getattr(entry, f"{record_type}_id")
                if action not in WRITE_ACTIONS or folio_id is None:
                    continue
                log.append(
                    ActivityLogEntry(
                        timestamp=entry.timestamp,
                        folio_target=self.folio_target,
                        account=self.folio_account,
                        action=action,
                        record_type=record_type,
                        folio_id=folio_id,
                        source_id=source_id,
                        changeset_id=entry.changeset_id,
                        dry_run=self.dry_run,
                    )
                )
        return log

    @property
    def s3_uri(self) -> str:
        if self.s3_bucket is None:
            raise ValueError("No S3 bucket configured for the sync report")
        # The manifests/ prefix is load-bearing: the bucket's Terraform lifecycle
        # rule expires objects under it after manifest_retention_days.
        return f"s3://{self.s3_bucket}/manifests/{self.source}/{self.job_id}.json"
