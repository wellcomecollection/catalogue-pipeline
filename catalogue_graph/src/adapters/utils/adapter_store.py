from datetime import UTC, datetime

import pyarrow as pa
import pyarrow.compute as pc
from pyiceberg.expressions import (
    AlwaysFalse,
    And,
    BooleanExpression,
    EqualTo,
    GreaterThanOrEqual,
    In,
    IsNull,
    Or,
)
from pyiceberg.table import ALWAYS_TRUE
from pyiceberg.table import Table as IcebergTable

from adapters.utils.pipeline_store import PipelineStore, PipelineStoreUpdate
from adapters.utils.schemata import ADAPTER_STORE_ARROW_SCHEMA


class AdapterStore(PipelineStore):
    """Store for adapter content records with incremental updates and snapshot sync."""

    def __init__(
        self,
        table: IcebergTable,
        namespace: str,
        *,
        newer_timestamp_is_change: bool = False,
    ):
        super().__init__(table, namespace)
        # FOLIO advances the datestamp for inventory edits the MARC doesn't show.
        self.newer_timestamp_is_change = newer_timestamp_is_change

    @property
    def schema(self) -> pa.Schema:
        return ADAPTER_STORE_ARROW_SCHEMA

    @property
    def _compare_columns(self) -> list[str]:
        if self.newer_timestamp_is_change:
            return ["content", "last_modified"]
        return ["content"]

    def _find_updates(self, existing_data: pa.Table, new_data: pa.Table) -> pa.Table:
        # A tombstone keeps its content, so a live record returning unchanged
        # differs only in `deleted` and must still be written.
        updates = super()._find_updates(existing_data, new_data)
        deleted = pc.field("deleted")
        deleted_ids = (
            existing_data.filter(deleted == True)  # noqa: E712
            .column("id")
            .combine_chunks()
        )
        live_new = new_data.filter((deleted == False) | deleted.is_null())  # noqa: E712
        revived_ids = live_new.filter(pc.field("id").isin(deleted_ids)).column("id")
        if len(revived_ids) == 0:
            return updates
        update_ids = pa.concat_arrays(
            [
                updates.column("id").combine_chunks(),
                revived_ids.combine_chunks(),
            ]
        )
        return new_data.filter(pc.field("id").isin(update_ids))

    def _transform_incremental_updates(
        self, updates: pa.Table, existing_data: pa.Table
    ) -> pa.Table:
        return self._preserve_content_for_deletions(updates, existing_data)

    def snapshot_sync(self, new_data: pa.Table) -> PipelineStoreUpdate | None:
        """
        Sync the table to match the new snapshot.

        This will insert new records, update changed records, and soft-delete
        records that are no longer present in the snapshot by setting their deleted flag to True.
        """
        now_timestamp = datetime.now(UTC)
        new_data = self._set_last_modified_timestamp(new_data, now_timestamp)
        new_data = self.normalise_table(new_data)

        existing_data = self.get_namespace_records()

        if existing_data.num_rows > 0:
            existing_data = existing_data.sort_by("id")
            new_data = new_data.sort_by("id")

            deletes = self._find_snapshot_deletes(
                existing_data, new_data, self.namespace
            )
            updates = self._find_updates(existing_data, new_data)
            inserts = self._find_inserts(existing_data, new_data)

            changes = pa.concat_tables([deletes, updates]) if deletes else updates
        else:
            inserts = new_data
            changes = None

        # replace last_modified timestamps with current time for snapshot sync
        if changes:
            changes = self._set_last_modified_timestamp(changes, now_timestamp)
        if inserts:
            inserts = self._set_last_modified_timestamp(inserts, now_timestamp)

        return self._commit_changeset(changes, inserts)

    def overwrite_records(self, rows: pa.Table, changeset_id: str) -> list[str]:
        """Overwrite existing rows under ``changeset_id``, keeping last_modified.

        For derived repairs that must travel with an existing changeset, so it
        skips incremental_update's newer-timestamp gate.
        """
        rows = self.normalise_table(rows)
        if rows.num_rows == 0:
            return []
        ids = self._extract_ids(rows)
        if len(set(ids)) != len(ids):
            raise ValueError("overwrite_records was given duplicate ids")
        id_filter = And(EqualTo("namespace", self.namespace), In("id", ids))
        existing = self.table.scan(row_filter=id_filter, selected_fields=("id",))
        # tx.overwrite appends rows its filter doesn't match, so check first.
        missing = set(ids) - set(existing.to_arrow().column("id").to_pylist())
        if missing:
            raise ValueError(
                f"overwrite_records only overwrites existing rows; missing: "
                f"{sorted(missing)}"
            )
        with self.table.transaction() as tx:
            tx.overwrite(
                self._set_changeset_id(rows, changeset_id), overwrite_filter=id_filter
            )
        return ids

    def get_active_namespace_records(
        self,
        snapshot_id: int | None = None,
        *,
        iceberg_filter: BooleanExpression = ALWAYS_TRUE,
    ) -> pa.Table:
        """Return non-deleted records in the store namespace.

        ``iceberg_filter`` is And-ed with the non-deleted filter so callers can scope
        the read (e.g. to a set of ids) while keeping active-only semantics.
        """
        non_deleted_filter = Or(EqualTo("deleted", False), IsNull("deleted"))
        return self.get_namespace_records(
            And(non_deleted_filter, iceberg_filter), snapshot_id
        )

    def changeset_stats(
        self, changeset_ids: list[str] | None = None, snapshot_id: int | None = None
    ) -> pa.Table:
        """Return rows and tombstones per changeset at one snapshot, as columns
        changeset, rows, tombstones.

        Reads only two columns and aggregates in Arrow. With changeset_ids,
        covers the rows `get_records_by_changesets` would read; without, every
        changeset in the namespace (a null changeset comes back as a null key).
        """
        if snapshot_id is None:
            snapshot_id = self.current_snapshot_id()

        row_filter: BooleanExpression = ALWAYS_TRUE
        if changeset_ids is not None:
            changeset_filter = In("changeset", changeset_ids)
            min_last_modified = self._get_min_last_modified(
                changeset_filter, snapshot_id
            )
            if min_last_modified is None:
                row_filter = AlwaysFalse()  # type: ignore[no-untyped-call]
            else:
                row_filter = And(
                    changeset_filter,
                    GreaterThanOrEqual("last_modified", min_last_modified),
                )

        rows = self.table.scan(
            row_filter=And(EqualTo("namespace", self.namespace), row_filter),
            snapshot_id=snapshot_id,
            selected_fields=("changeset", "deleted"),
        ).to_arrow()
        stats = rows.group_by("changeset").aggregate(
            [
                ("changeset", "count", pc.CountOptions(mode="all")),
                # A null deleted flag is a live row; min_count=0 sums those to 0
                ("deleted", "sum", pc.ScalarAggregateOptions(min_count=0)),
            ]
        )
        return stats.rename_columns(
            {"changeset_count": "rows", "deleted_sum": "tombstones"}
        )

    def stream_active_namespace_records(
        self, snapshot_id: int | None = None
    ) -> pa.RecordBatchReader:
        """Stream non-deleted records in the store namespace as record batches."""
        non_deleted_filter = Or(EqualTo("deleted", False), IsNull("deleted"))
        return self.stream_namespace_records(non_deleted_filter, snapshot_id)

    @staticmethod
    def _preserve_content_for_deletions(
        updates: pa.Table, existing_data: pa.Table
    ) -> pa.Table:
        """
        Preserve existing content for records being marked as deleted.

        When a record is marked as deleted (deleted=True) with content=None,
        replace the null content with the existing content from the table.
        This ensures we can replay deletions downstream if needed.

        Args:
            updates: Table of updates to apply (may include deletions)
            existing_data: Table of existing records

        Returns:
            Updated table with preserved content for deletions
        """
        if updates.num_rows == 0:
            return updates

        deleted_col = updates.column("deleted")
        content_col = updates.column("content")

        # Quick check: are there any rows where deleted=True AND content is null?
        needs_fill = pc.and_(
            pc.equal(deleted_col, pa.scalar(True)),
            pc.is_null(content_col),
        )
        if not pc.any(needs_fill).as_py():
            return updates

        # Join to get existing content for the affected rows
        existing_lookup = existing_data.select(["id", "content"]).rename_columns(
            ["id", "existing_content"]
        )
        joined = updates.join(existing_lookup, keys="id")

        # Recompute the mask on the joined table to ensure row alignment.
        # The deleted column can be null for non-deleted rows; treat null as False
        # because PyArrow's and_/if_else propagate nulls (unlike SQL).
        is_deleted = pc.equal(
            pc.fill_null(joined.column("deleted"), pa.scalar(False)),
            pa.scalar(True),
        )
        needs_fill_joined = pc.and_(is_deleted, pc.is_null(joined.column("content")))

        # Fill null content from existing where deleted=True
        existing_content_col = joined.column("existing_content")
        original_content = joined.column("content")
        filled_content = pc.if_else(
            needs_fill_joined, existing_content_col, original_content
        )

        result = joined.set_column(
            joined.schema.get_field_index("content"), "content", filled_content
        )
        return result.select(updates.column_names).cast(updates.schema)

    @staticmethod
    def _find_snapshot_deletes(
        existing_data: pa.Table, new_data: pa.Table, record_namespace: str
    ) -> pa.Table:
        """
        Find records in `existing_data` that are not in `new_data`, and produce a
        pyarrow Table that can be used to update those records by marking them as deleted.
        """
        new_ids = new_data.column("id")
        # Check for records that are not already deleted (deleted is null or False)
        not_deleted = pc.field("deleted").is_null() | (pc.field("deleted") == False)  # noqa: E712
        missing_ids = existing_data.filter(
            ~pc.field("id").isin(new_ids)
            & (pc.field("namespace") == record_namespace)
            & not_deleted
        )

        num_rows = missing_ids.num_rows
        deleted_array = pa.array([True] * num_rows, type=pa.bool_())

        return missing_ids.set_column(
            missing_ids.schema.get_field_index("deleted"), "deleted", deleted_array
        )
