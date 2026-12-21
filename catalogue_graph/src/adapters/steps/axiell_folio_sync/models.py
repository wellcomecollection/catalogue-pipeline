"""Pydantic models for the Axiell to Folio sync step."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

# The FOLIO instances a run can target. This is the single definition: the
# registry mapping each one to its SSM parameter env var (``okapi.py``) is typed
# by it, so adding a target there without adding it here is a type error.
FolioTarget = Literal["prod", "test", "dev"]

FolioRecordType = Literal["instance", "holdings", "item"]

# The Axiell adapter a run reads from: the live system or UAT.
# Arrives as ``transformer_type`` on the adapter's completed event.
SyncSource = Literal["axiell", "axiell_uat"]


class SyncSuccessEntry(BaseModel):
    """One successfully synced record in the run report."""

    source_id: str
    changeset_id: str
    instance_action: str | None
    holdings_action: str | None
    item_action: str | None
    timestamp: str
    # The FOLIO record each action applied to. Null where no record was
    # actioned. Optional so reports written before they were recorded still load.
    instance_id: str | None = None
    holdings_id: str | None = None
    item_id: str | None = None
    # Administrative notes on the item that mention Axiell but no longer carry
    # our label, so a duplicate was left behind. Empty for almost every record;
    # non-empty means someone should reconcile that item by hand.
    stray_location_notes: list[str] = Field(default_factory=list)
    # Written hidden from discovery, because Collections withholds the record.
    withheld: bool = False


class RolledBackRecord(BaseModel):
    """A record an upsert created and then deleted again after a later write failed."""

    record_type: FolioRecordType
    id: str


class SyncErrorEntry(BaseModel):
    """One failed record in the run report, with the stage that failed."""

    source_id: str
    changeset_id: str
    stage: str
    error: str | list[dict[str, Any]]
    timestamp: str
    # The cause without the record's own values, so failures with the same
    # cause group together. Optional so older reports still load.
    reason: str | None = None
    # The Axiell record, and its object number, which is how staff find it in
    # Collections. source_id is the GUID for a suppress or delete.
    record_id: str | None = None
    object_number: str | None = None
    # A failed upsert's writes before the failure, and any records it rolled
    # back. Set only for the upsert stage.
    instance_action: str | None = None
    holdings_action: str | None = None
    item_action: str | None = None
    instance_id: str | None = None
    holdings_id: str | None = None
    item_id: str | None = None
    rolled_back: list[RolledBackRecord] = Field(default_factory=list)


# Why a GUID's FOLIO records were deleted or suppressed: its collectId moved to
# a new GUID (a reconciler deletion fact), the record arrived as an OAI-PMH
# tombstone, or it is item-level without the 980 $a harvest flag. An unflagged
# record is always suppressed, never deleted, so ticking Harvest again restores it.
# "unmapped" is a selected record that failed to map, hidden from discovery.
DeletionReason = Literal["superseded", "tombstone", "unflagged", "unmapped"]


class SyncDeletionEntry(BaseModel):
    """One GUID action (suppress or hard-delete) in the run report."""

    guid: str
    record_id: str
    changeset_id: str
    reason: DeletionReason
    instance_action: str | None
    holdings_action: str | None
    item_action: str | None
    timestamp: str
    # As on SyncSuccessEntry.
    instance_id: str | None = None
    holdings_id: str | None = None
    item_id: str | None = None


# Entity actions that write to FOLIO. "skip" and "already_suppressed" are
# lookups that changed nothing, so they are not activity.
WRITE_ACTIONS = frozenset({"create", "update", "suppress", "delete"})


class ActivityLogEntry(BaseModel):
    """One write to one FOLIO record, as a line of the activity log."""

    timestamp: str
    # The FOLIO instance written to.
    folio_target: FolioTarget
    # The FOLIO user the run authenticated as. Null for reports written before
    # it was recorded.
    account: str | None
    # The Axiell record the write came from.
    source_id: str
    record_type: FolioRecordType
    action: str
    folio_id: str
    changeset_id: str
    # A dry run plans the write without making it, so its log is what the run
    # would have done.
    dry_run: bool


class AxiellFolioSyncEvent(BaseModel):
    """Input to the sync step (the ``detail`` of an axiell.adapter.completed event)."""

    job_id: str
    changeset_ids: list[str] = Field(default_factory=list)
    # Which Axiell adapter's table to read. ``None`` means the live "axiell"
    # adapter. An unknown value fails validation rather than reading the wrong
    # table.
    transformer_type: SyncSource | None = None
    # ``None`` means "fall back to the DRY_RUN env var" (default true). Ignored
    # for prod, which is always a dry run.
    dry_run: bool | None = None
    # ``None`` means "fall back to the HARD_DELETE env var" (default false). When
    # true, superseded GUIDs and tombstones hard-delete FOLIO records instead of
    # suppressing them.
    hard_delete: bool | None = None
    # Which FOLIO instance to write to: "prod" (EBSCO SaaS), "test" (the EBSCO
    # test environment) or "dev" (the folio-dev-server sandbox). ``None`` falls
    # back to the FOLIO_TARGET env var, which itself defaults to "test".
    folio_target: FolioTarget | None = None
    # Dev/smoke-test only: cap records processed when no changeset_ids are given.
    sample_limit: int | None = None
    # The Step Functions execution running the sync, which with the Lambda
    # request id names the attempt in the activity log. Null for local runs.
    execution_name: str | None = None


class AxiellFolioSyncResponse(BaseModel):
    """Output of the sync step."""

    job_id: str
    dry_run: bool
    # The instance actually written to, resolved rather than as requested. This
    # is the caller's confirmation of where a run went: an image too old to know
    # about folio_target omits the field entirely, so a run that silently fell
    # back to another instance shows up in the response rather than only in
    # the logs.
    folio_target: FolioTarget
    manifest_s3_path: str | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    total_successful: int = 0
    total_errors: int = 0
    total_records: int = 0
    total_deletions: int = 0
