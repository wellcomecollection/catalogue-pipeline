"""
The create/update write path: turn a MappedPayloads into FOLIO records.

``upsert_from_payloads`` enforces the write order Instance → Holdings → Item,
soft-suppresses the item for deleted records, and best-effort rolls back any
records it created if a later step fails. It is the counterpart to the
guid-cascade reconciler in ``reconcile.py`` (which removes records instead).
"""

from __future__ import annotations

import structlog

from ..failures import reason_for_exception
from ..folio import FolioInventoryOps, RefCache
from ..mapping import MappedPayloads
from ..models import RolledBackRecord
from ..results import EntityResult, UpsertError, UpsertResult
from .entities import (
    _best_effort_delete,
    _resolve_item_note_types,
    _suppress_entity,
    _upsert_entity,
)

logger = structlog.get_logger(__name__)


def upsert_from_payloads(
    mapped: MappedPayloads,
    folio: FolioInventoryOps,
    *,
    ref_cache: RefCache | None = None,
    dry_run: bool = False,
) -> UpsertResult:
    """
    Upsert a record using the output of mapping.select_and_build().

    Args:
        mapped:   MappedPayloads model with instance, holdings, item, meta.
        folio:   Authenticated Inventory operations client.
        ref_cache: RefCache instance for resolving note types (optional).
        dry_run:  If True, plan without writing.
    """
    meta = mapped.meta
    source_id: str = meta.source_id
    deleted: bool = meta.deleted

    result = UpsertResult(
        source_id=source_id,
        mapping_version=meta.mapping_version,
    )

    created_instance_id: str | None = None
    created_holdings_id: str | None = None

    # Every id, and each parent link (holdings.instanceId,
    # item.holdingsRecordId), is derived from the AxC GUID by the builders, so
    # nothing here depends on what an earlier step returned, dry run included.
    try:
        # ── Instance ────────────────────────────────────────────────────────
        action, instance_id = _upsert_entity(
            folio,
            search_path="/inventory/instances",
            list_key="instances",
            write_path_prefix="/inventory/instances",
            folio_id=mapped.instance.id,
            payload=mapped.instance.model_dump(exclude_none=True),
            dry_run=dry_run,
        )
        result.instance = EntityResult(action=action, id=instance_id)
        if action == "create" and not dry_run:
            created_instance_id = instance_id

        # ── Holdings ────────────────────────────────────────────────────────
        action, holdings_id = _upsert_entity(
            folio,
            search_path="/holdings-storage/holdings",
            list_key="holdingsRecords",
            write_path_prefix="/holdings-storage/holdings",
            folio_id=mapped.holdings.id,
            payload=mapped.holdings.model_dump(exclude_none=True),
            dry_run=dry_run,
        )
        result.holdings = EntityResult(action=action, id=holdings_id)
        if action == "create" and not dry_run:
            created_holdings_id = holdings_id

        # ── Item ────────────────────────────────────────────────────────────
        if deleted:
            result.item = _suppress_entity(
                folio,
                search_path="/inventory/items",
                list_key="items",
                write_path_prefix="/inventory/items",
                folio_id=mapped.item.id,
                dry_run=dry_run,
            )
        else:
            item_payload = mapped.item.model_dump(exclude_none=True)
            # Resolve item note types if ref_cache is available
            if ref_cache:
                item_payload = _resolve_item_note_types(item_payload, ref_cache)
            action, item_id = _upsert_entity(
                folio,
                search_path="/inventory/items",
                list_key="items",
                write_path_prefix="/inventory/items",
                folio_id=mapped.item.id,
                payload=item_payload,
                dry_run=dry_run,
                stray_notes=result.stray_location_notes,
                owned_statistical_codes=frozenset(meta.access_statistical_code_ids),
                owned_item_note_types=frozenset(meta.item_note_type_ids),
            )
            result.item = EntityResult(action=action, id=item_id)

    except Exception as exc:
        if not dry_run:
            # Child first, as FOLIO refuses to delete a parent still referenced.
            # Each delete that succeeds is reported, so the activity log shows
            # the record was created and removed again.
            if created_holdings_id and _best_effort_delete(
                folio,
                path=f"/holdings-storage/holdings/{created_holdings_id}",
                source_id=source_id,
                entity="holdings",
            ):
                result.rolled_back.append(
                    RolledBackRecord(record_type="holdings", id=created_holdings_id)
                )
            if created_instance_id and _best_effort_delete(
                folio,
                path=f"/inventory/instances/{created_instance_id}",
                source_id=source_id,
                entity="instance",
            ):
                result.rolled_back.append(
                    RolledBackRecord(record_type="instance", id=created_instance_id)
                )

        result.errors.append(
            UpsertError(type="api", detail=str(exc), reason=reason_for_exception(exc))
        )
        logger.error("api_error", source_id=source_id, error=str(exc), exc_info=True)

    return result
