"""Core sync loop for the Axiell to Folio sync step.

Extracted from ``axiell_folio_sync.py`` for readability. Contains:
- ``run_sync`` — the select → map → upsert loop over adapter rows, which also
  suppresses item-level rows that have lost the harvest flag

OKAPI credential resolution lives in ``folio.okapi.load_okapi_config``.

RFC 090 references below point at the design spec:
https://github.com/wellcomecollection/docs/tree/main/rfcs/090-axiell-folio-sync
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import structlog

from adapters.steps.axiell_folio_sync.activity_log_store import ActivityLogWriter
from adapters.steps.axiell_folio_sync.axiell_adapter_read import TombstonedGuid
from adapters.steps.axiell_folio_sync.failures import (
    EMPTY_CONTENT,
    UNREADABLE_RECORD,
)
from adapters.steps.axiell_folio_sync.folio import FolioInventoryOps, RefCache
from adapters.steps.axiell_folio_sync.mapping import (
    MappingError,
    select_and_build,
    unflagged_guid,
    unmapped_guid,
)
from adapters.steps.axiell_folio_sync.mapping import (
    object_number as read_object_number,
)
from adapters.steps.axiell_folio_sync.models import (
    AxiellFolioSyncEvent,
    AxiellFolioSyncResponse,
    DeletionReason,
    FolioTarget,
    SyncDeletionEntry,
    SyncErrorEntry,
    SyncSuccessEntry,
)
from adapters.steps.axiell_folio_sync.report import (
    AxiellFolioSyncReport,
    activity_lines,
)
from adapters.steps.axiell_folio_sync.results import (
    GuidCascadeResult,
    UpsertError,
    UpsertResult,
)
from adapters.steps.axiell_folio_sync.upsert import (
    delete_by_guid,
    hide_by_guid,
    suppress_by_guid,
    upsert_from_payloads,
)
from adapters.utils.axiell_changeset_reader import SupersededGuid

logger = structlog.get_logger(__name__)

# A harvest fault that drops a mandatory field would otherwise hide every record.
MAX_MISSING_FIELD_HIDES = 50


def utc_now_iso() -> str:
    """Timezone-aware UTC timestamp in ISO 8601."""
    return datetime.now(UTC).isoformat()


# ── sync loop helpers ─────────────────────────────────────────────────────────


def _build_error(
    source_id: str,
    changeset_id: str,
    stage: str,
    error: str | list[dict[str, Any]],
    *,
    reason: str | None,
    record_id: str,
    object_number: str | None = None,
) -> SyncErrorEntry:
    """Construct a per-row error entry for the run report."""
    return SyncErrorEntry(
        source_id=source_id,
        changeset_id=changeset_id,
        stage=stage,
        error=error,
        timestamp=utc_now_iso(),
        reason=reason,
        record_id=record_id,
        object_number=object_number,
    )


def _first_reason(errors: list[UpsertError]) -> str | None:
    """The reason of the error that stopped the write: the first recorded."""
    return next((error.reason for error in errors if error.reason), None)


# Maps an entity action to its plural count key. "suppress" -> "suppressed"
# (not "suppressd"), so this cannot be derived by appending "d".
_ACTION_COUNT_KEY = {
    "create": "created",
    "update": "updated",
    "suppress": "suppressed",
    "delete": "deleted",
}


def _tally_entity_actions(
    result: UpsertResult | GuidCascadeResult, counts: dict[str, int]
) -> None:
    """Increment counts for each entity action in a successful upsert/suppress."""
    for entity in ("instance", "holdings", "item"):
        key = _ACTION_COUNT_KEY.get(getattr(result, entity).action)
        if key:
            counts[key] += 1


def _deletion_targets(
    deletions: list[SupersededGuid], tombstones: list[TombstonedGuid]
) -> list[tuple[SupersededGuid | TombstonedGuid, DeletionReason]]:
    """Superseded GUIDs, then tombstoned GUIDs, each GUID once.

    A GUID can only be actioned once per run, so a tombstone whose GUID is also
    a deletion fact in the same batch is dropped rather than counted twice.
    """
    targets: list[tuple[SupersededGuid | TombstonedGuid, DeletionReason]] = [
        (superseded, "superseded") for superseded in deletions
    ]
    seen = {superseded.guid for superseded in deletions}
    for tombstone in tombstones:
        if tombstone.guid in seen:
            continue
        seen.add(tombstone.guid)
        targets.append((tombstone, "tombstone"))
    return targets


def _run_reconcile_deletions(
    targets: list[tuple[SupersededGuid | TombstonedGuid, DeletionReason]],
    folio: FolioInventoryOps,
    counts: dict[str, int],
    errors_list: list[SyncErrorEntry],
    entries: list[SyncDeletionEntry],
    *,
    dry_run: bool,
    hard_delete: bool,
    content_by_record_id: dict[str, str | None] | None = None,
    after_each: Callable[[], None] = lambda: None,
) -> int:
    """Action each target GUID's FOLIO records (item → holdings → instance).

    ``hard_delete`` selects irreversible DELETE; otherwise the records are
    soft-suppressed (the reversible default). A per-GUID FOLIO failure is recorded
    as an error entry and does not abort the run: the upsert pass has already
    committed, and the reconciler mapping/ES delete are upstream and independent.
    Adds a manifest entry to ``entries`` for every GUID that actioned at least
    one entity (including partial cascades that then errored), and returns the
    count of GUIDs that errored. ``after_each`` is called once each GUID is done.

    ``content_by_record_id`` holds the content of the rows the run read. A
    superseded GUID's record is normally among them, under its new GUID, so a
    failed cascade can still name the record by its object number.
    """
    action_by_guid = delete_by_guid if hard_delete else suppress_by_guid
    stage = "delete" if hard_delete else "suppress"
    error_count = 0

    for target, reason in targets:
        counts["deletions"] += 1
        if reason == "tombstone":
            counts["tombstone_deletions"] += 1
        result = action_by_guid(target.guid, folio, dry_run=dry_run)
        if _record_cascade(
            result,
            record_id=target.record_id,
            object_number=getattr(target, "object_number", None),
            content=(content_by_record_id or {}).get(target.record_id),
            changeset_id=target.changeset_id,
            reason=reason,
            stage=stage,
            counts=counts,
            entries=entries,
            errors_list=errors_list,
        ):
            error_count += 1
        after_each()

    return error_count


def _actioned(result: GuidCascadeResult) -> bool:
    """Whether a cascade found and actioned at least one entity."""
    return any(
        getattr(result, entity).action not in (None, "skip")
        for entity in ("instance", "holdings", "item")
    )


def _already_suppressed(result: GuidCascadeResult) -> bool:
    """Whether a clean cascade found records but had nothing left to suppress.

    True when no entity was written and at least one was already suppressed, so
    the cascade repeated an earlier suppression rather than making a new one.
    """
    actions = [
        getattr(result, entity).action for entity in ("instance", "holdings", "item")
    ]
    return (
        not result.errors
        and "already_suppressed" in actions
        and not any(action in _ACTION_COUNT_KEY for action in actions)
    )


def _record_cascade(
    result: GuidCascadeResult,
    *,
    record_id: str,
    changeset_id: str,
    reason: DeletionReason,
    object_number: str | None = None,
    content: str | None = None,
    stage: str,
    counts: dict[str, int],
    entries: list[SyncDeletionEntry],
    errors_list: list[SyncErrorEntry],
) -> bool:
    """Tally a suppress or delete cascade and add it to the run report.

    Returns whether the cascade errored.
    """
    # Tally and record whatever was actually actioned, even when the cascade
    # later failed: a partial hard-delete may have already removed a child
    # (irreversibly) before erroring on its parent, and that must not vanish
    # from the counts or the manifest. Entities that never ran carry a null
    # action, so nothing is over-counted. A cascade that only found records
    # already suppressed changed nothing, so it is left out of the manifest
    # rather than reading as a fresh suppression.
    _tally_entity_actions(result, counts)
    if not _already_suppressed(result) and any(
        getattr(result, entity).action for entity in ("instance", "holdings", "item")
    ):
        entries.append(
            SyncDeletionEntry(
                guid=result.guid,
                record_id=record_id,
                changeset_id=changeset_id,
                reason=reason,
                instance_action=result.instance.action,
                holdings_action=result.holdings.action,
                item_action=result.item.action,
                timestamp=utc_now_iso(),
                instance_id=result.instance.id,
                holdings_id=result.holdings.id,
                item_id=result.item.id,
            )
        )

    if result.errors:
        errors_list.append(
            _build_error(
                result.guid,
                changeset_id,
                stage,
                [e.model_dump() for e in result.errors],
                reason=_first_reason(result.errors),
                record_id=record_id,
                # Read from the content only now, as it means parsing it again.
                object_number=object_number or read_object_number(content),
            )
        )

    logger.info(
        "reconcile_delete_result",
        mode=stage,
        reason=reason,
        guid=result.guid,
        instance=result.instance.action or "skip",
        holdings=result.holdings.action or "skip",
        item=result.item.action or "skip",
        errors=len(result.errors),
    )
    return bool(result.errors)


class _ActivityFeed:
    """Passes the report entries each record adds to the activity log writer.

    The writer sees exactly the entries the run report gets, and builds its
    lines with the same ``activity_lines``, so the table and the report agree.
    """

    def __init__(
        self,
        writer: ActivityLogWriter | None,
        entry_lists: list[list[Any]],
        *,
        folio_target: FolioTarget,
        account: str | None,
        dry_run: bool,
    ) -> None:
        self._writer = writer
        self._entry_lists = entry_lists
        self._seen = [len(entries) for entries in entry_lists]
        self._folio_target = folio_target
        self._account = account
        self._dry_run = dry_run

    def record_done(self) -> None:
        if self._writer is None:
            return
        lines = []
        for index, entries in enumerate(self._entry_lists):
            for entry in entries[self._seen[index] :]:
                lines += activity_lines(
                    entry,
                    folio_target=self._folio_target,
                    account=self._account,
                    dry_run=self._dry_run,
                )
            self._seen[index] = len(entries)
        self._writer.add(lines)


# ── core ──────────────────────────────────────────────────────────────────────


def run_sync(
    event: AxiellFolioSyncEvent,
    rows: list[dict],
    ref_cache: RefCache,
    folio: FolioInventoryOps,
    *,
    dry_run: bool,
    folio_target: FolioTarget = "prod",
    folio_account: str | None = None,
    manifest_bucket: str | None = None,
    deletions: list[SupersededGuid] | None = None,
    tombstones: list[TombstonedGuid] | None = None,
    hard_delete: bool = False,
    failure_notifier: Callable[[AxiellFolioSyncReport], None] | None = None,
    activity_log: ActivityLogWriter | None = None,
) -> AxiellFolioSyncResponse:
    """Select, map, and upsert pre-read adapter rows to FOLIO.

    An item-level row without the harvest flag is suppressed in FOLIO instead,
    in the same pass, and never hard deleted whatever ``hard_delete`` says: a
    record unticked in Collections comes back when Harvest is ticked again,
    because the upsert clears the suppression on the same derived ids.

    Dependencies (rows, ref cache, FOLIO client) are injected so the loop is
    unit-testable without SSM / Iceberg / FOLIO; ``handler`` builds the real ones.

    ``deletions`` carries the reconciler's superseded GUIDs for this changeset
    batch. They are actioned in a second pass *after* the upsert pass so a record
    re-created and superseded in the same batch is handled in write order; the
    reader has already dropped any GUID reclaimed by a current mapping, so a live
    record is never touched here.

    ``tombstones`` carries the GUIDs of records hard deleted in Collections,
    already checked against the reconciler mappings (see
    ``axiell_adapter_read.tombstoned_guids``). They are actioned in the same
    second pass. ``hard_delete`` selects irreversible DELETE for that pass; the
    default is reversible soft-suppression.

    ``folio_account`` is the FOLIO user the run authenticates as. It goes in the
    report so its activity log names who made each write.

    ``failure_notifier`` is given the finished report, to summarise any failed
    records (see ``failure_notifier.FailureNotifier``). It must not raise.

    ``activity_log`` is given each record's writes as the record finishes, and
    appends them to the activity log table in batches during the run. It is
    closed before the report is built, so the report counts any lines it failed
    to append. It never raises. Dry runs are given none.
    """
    logger.info(
        "axiell_folio_sync start",
        job_id=event.job_id,
        changeset_ids=event.changeset_ids,
        dry_run=dry_run,
    )

    successful: list[SyncSuccessEntry] = []
    errors_list: list[SyncErrorEntry] = []
    unflagged_entries: list[SyncDeletionEntry] = []
    deletion_entries: list[SyncDeletionEntry] = []
    total_successful = 0
    total_errors = 0
    missing_field_hides = 0
    counts: dict[str, int] = {
        "created": 0,
        "updated": 0,
        "suppressed": 0,
        "deleted": 0,
        # Records left untouched: not item-level, or unflagged with nothing in
        # FOLIO to suppress.
        "skipped": 0,
        "tombstone": 0,
        # Tombstoned GUIDs actioned in the second pass, also counted in
        # "deletions".
        "tombstone_deletions": 0,
        "failed": 0,
        "total": 0,
        # GUIDs processed in the second pass: superseded GUIDs (reconciler
        # deletions) and tombstoned GUIDs.
        "deletions": 0,
        # Item-level records without the 980 $a harvest flag. Each costs a
        # suppress lookup on all three FOLIO records. Those that found records
        # count their entities in "suppressed" and the record as successful.
        "unflagged": 0,
        # Unflagged records with nothing in FOLIO, so the lookups found nothing
        # to suppress. Also counted in "skipped".
        "unflagged_never_synced": 0,
        # Unflagged records whose FOLIO records were all already suppressed, by
        # an earlier untick, so nothing was written. Also counted in "skipped".
        "unflagged_already_suppressed": 0,
        # Entities suppressed for unflagged records, also counted in
        # "suppressed". Kept apart so a rise in "suppressed" can be told apart
        # from the superseded and tombstone suppressions of the second pass.
        "unflagged_suppressed": 0,
        # Selected records written hidden from discovery, as Collections asked.
        "withheld": 0,
        # Records hidden from discovery because they failed to map, so stale
        # FOLIO data is not public. Also counted in "failed".
        "unmapped_hidden": 0,
        # Published records with a missing mandatory field left as they were,
        # because the run had already hidden MAX_MISSING_FIELD_HIDES of them.
        "unmapped_hide_capped": 0,
        # Records whose item carried a location note the sync could no longer
        # claim, so a duplicate was left behind. Not an error: nothing failed and
        # nothing was lost, but each one needs reconciling by hand in FOLIO.
        "stray_location_notes": 0,
    }

    activity = _ActivityFeed(
        activity_log,
        [successful, errors_list, unflagged_entries, deletion_entries],
        folio_target=folio_target,
        account=folio_account,
        dry_run=dry_run,
    )

    for row in rows:
        # Hands the previous record's writes to the activity log. Done here
        # rather than at each of the loop's exits; the last record is handed
        # over after the loop.
        activity.record_done()
        source_id = cast(str, row["id"])
        changeset_id = cast(str, row["changeset"])
        counts["total"] += 1

        # A tombstone is never upserted. Its FOLIO records are actioned in the
        # second pass, from ``tombstones``, which holds its GUID once the read
        # step has checked that no other record still holds it.
        if row.get("deleted"):
            counts["tombstone"] += 1
            logger.info("tombstone", source_id=source_id, changeset_id=changeset_id)
            continue

        if not row.get("content"):
            counts["failed"] += 1
            total_errors += 1
            logger.warning("empty_content", source_id=source_id)
            errors_list.append(
                _build_error(
                    source_id,
                    changeset_id,
                    "scan",
                    "empty_content",
                    reason=EMPTY_CONTENT,
                    record_id=source_id,
                )
            )
            continue

        # Record selection + mapping in a single XML parse (RFC 090).
        # Returns None if not selected, raises MappingError on mapping failures,
        # and raises other exceptions on malformed XML.
        try:
            mapped = select_and_build(row["content"], ref_cache)
        except MappingError as exc:
            counts["failed"] += 1
            total_errors += 1
            logger.warning("mapping_error", source_id=source_id, error=str(exc))
            errors_list.append(
                _build_error(
                    source_id,
                    changeset_id,
                    "mapping",
                    str(exc),
                    reason=exc.reason,
                    record_id=source_id,
                    object_number=read_object_number(row["content"]),
                )
            )
            # FOLIO still holds the last good sync, which may now be wrong
            # (closed or withheld since), so it is hidden until the record maps.
            unmapped = unmapped_guid(row["content"])
            if unmapped is not None:
                hide_guid, withheld = unmapped
                if not withheld and missing_field_hides >= MAX_MISSING_FIELD_HIDES:
                    counts["unmapped_hide_capped"] += 1
                    logger.error("unmapped_hide_capped", source_id=source_id)
                    continue
                hidden = hide_by_guid(hide_guid, folio, dry_run=dry_run)
                actions = {
                    getattr(hidden, entity).action
                    for entity in ("instance", "holdings", "item")
                }
                if "suppress" in actions:
                    counts["unmapped_hidden"] += 1
                # Already-hidden records count too, so a retried run cannot hide 50 more.
                if not withheld and actions & {"suppress", "already_suppressed"}:
                    missing_field_hides += 1
                _record_cascade(
                    hidden,
                    record_id=source_id,
                    changeset_id=changeset_id,
                    reason="unmapped",
                    content=row["content"],
                    stage="suppress",
                    counts=counts,
                    entries=unflagged_entries,
                    errors_list=errors_list,
                )
            continue
        except Exception as exc:
            counts["failed"] += 1
            total_errors += 1
            logger.warning("selection_error", source_id=source_id, error=str(exc))
            errors_list.append(
                _build_error(
                    source_id,
                    changeset_id,
                    "selection",
                    str(exc),
                    reason=UNREADABLE_RECORD,
                    record_id=source_id,
                    object_number=read_object_number(row["content"]),
                )
            )
            continue

        if mapped is None:
            # An item-level record without the harvest flag has its FOLIO
            # records suppressed, so unticking Harvest takes it out of FOLIO.
            # The content parsed in select_and_build, so this parse cannot fail.
            guid = unflagged_guid(row["content"])
            if guid is None:
                counts["skipped"] += 1
                logger.info(
                    "skipped_not_selected",
                    source_id=source_id,
                    changeset_id=changeset_id,
                )
                continue

            counts["unflagged"] += 1
            unflagged = suppress_by_guid(guid, folio, dry_run=dry_run)
            if not unflagged.errors and not _actioned(unflagged):
                # Never synced, or already removed: three lookups for nothing,
                # and kept out of the manifest, which would otherwise list every
                # record that has never carried the flag.
                counts["unflagged_never_synced"] += 1
                counts["skipped"] += 1
                logger.info(
                    "skipped_unflagged_never_synced",
                    source_id=source_id,
                    changeset_id=changeset_id,
                )
                continue

            if _already_suppressed(unflagged):
                # Unticked earlier and edited in Collections since: the lookups
                # found the records already suppressed, so there was no write
                # and no manifest entry.
                counts["unflagged_already_suppressed"] += 1
                counts["skipped"] += 1
                logger.info(
                    "skipped_unflagged_already_suppressed",
                    source_id=source_id,
                    changeset_id=changeset_id,
                )
                continue

            counts["unflagged_suppressed"] += sum(
                getattr(unflagged, entity).action == "suppress"
                for entity in ("instance", "holdings", "item")
            )
            if _record_cascade(
                unflagged,
                record_id=source_id,
                changeset_id=changeset_id,
                reason="unflagged",
                content=row["content"],
                stage="suppress",
                counts=counts,
                entries=unflagged_entries,
                errors_list=errors_list,
            ):
                counts["failed"] += 1
                total_errors += 1
            else:
                total_successful += 1
            continue

        result = upsert_from_payloads(
            mapped,
            folio=folio,
            dry_run=dry_run,
            ref_cache=ref_cache,
        )

        if result.errors:
            counts["failed"] += 1
            total_errors += 1
            # Keep the writes made before the failure, for the activity log.
            errors_list.append(
                _build_error(
                    source_id,
                    changeset_id,
                    "upsert",
                    [e.model_dump() for e in result.errors],
                    reason=_first_reason(result.errors),
                    record_id=source_id,
                    object_number=read_object_number(row["content"]),
                ).model_copy(
                    update={
                        "instance_action": result.instance.action,
                        "holdings_action": result.holdings.action,
                        "item_action": result.item.action,
                        "instance_id": result.instance.id,
                        "holdings_id": result.holdings.id,
                        "item_id": result.item.id,
                        "rolled_back": result.rolled_back,
                    }
                )
            )
        else:
            total_successful += 1
            _tally_entity_actions(result, counts)

            successful.append(
                SyncSuccessEntry(
                    source_id=source_id,
                    changeset_id=changeset_id,
                    instance_action=result.instance.action,
                    holdings_action=result.holdings.action,
                    item_action=result.item.action,
                    timestamp=utc_now_iso(),
                    instance_id=result.instance.id,
                    holdings_id=result.holdings.id,
                    item_id=result.item.id,
                    stray_location_notes=result.stray_location_notes,
                    withheld=mapped.meta.withheld,
                )
            )
            if mapped.meta.withheld:
                counts["withheld"] += 1
            if result.stray_location_notes:
                counts["stray_location_notes"] += 1

        logger.info(
            "upsert_result",
            source_id=source_id,
            instance=result.instance.action or "skip",
            holdings=result.holdings.action or "skip",
            item=result.item.action or "skip",
            errors=len(result.errors),
        )

    # ── Pass 2: deletes (superseded GUIDs, then tombstoned GUIDs) ──────────────
    activity.record_done()
    deletion_errors = _run_reconcile_deletions(
        _deletion_targets(deletions or [], tombstones or []),
        folio,
        counts,
        errors_list,
        deletion_entries,
        dry_run=dry_run,
        hard_delete=hard_delete,
        content_by_record_id={cast(str, row["id"]): row.get("content") for row in rows},
        after_each=activity.record_done,
    )
    # Fold both passes into the totals symmetrically: previously only deletion
    # *errors* counted, so total_records (= successful + errors) silently dropped
    # cleanly-actioned deletions. Every processed GUID is either an error or a
    # success, so successes = processed − errors.
    deletion_successes = counts["deletions"] - deletion_errors
    total_successful += deletion_successes
    total_errors += deletion_errors

    if activity_log is not None:
        activity_log.close()
        counts["activity_log_append_failed"] = activity_log.failed_lines

    report = AxiellFolioSyncReport(
        job_id=event.job_id,
        source=event.transformer_type or "axiell",
        changeset_ids=event.changeset_ids,
        dry_run=dry_run,
        folio_target=folio_target,
        folio_account=folio_account,
        counts=counts,
        successful=successful,
        errors=errors_list,
        deletions=unflagged_entries + deletion_entries,
        s3_bucket=manifest_bucket,
        # The S3 report is written even on dry runs (it is how dry runs are
        # validated); only CloudWatch metrics are suppressed.
        publish_to_s3=bool(manifest_bucket),
    )
    report.publish()
    if failure_notifier is not None:
        failure_notifier(report)
    manifest_path = report.s3_uri if manifest_bucket else None

    logger.info(
        "axiell_folio_sync complete",
        job_id=event.job_id,
        total=counts["total"],
        successful=total_successful,
        errors=total_errors,
        deletions=counts["deletions"],
        dry_run=dry_run,
    )

    return AxiellFolioSyncResponse(
        job_id=event.job_id,
        dry_run=dry_run,
        folio_target=folio_target,
        manifest_s3_path=manifest_path,
        counts=counts,
        total_successful=total_successful,
        total_errors=total_errors,
        total_records=total_successful + total_errors,
        total_deletions=counts["deletions"],
    )
