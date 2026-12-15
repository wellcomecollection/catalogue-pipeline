"""
Tests covering the incremental_update behaviour of the PipelineStore.

incremental_update performs selective updates where only the provided
records are updated or inserted. Records not present in the new data
are left unchanged (not deleted). Timestamp-based conflict resolution
ensures newer data isn't overwritten by older data.
"""

from datetime import UTC, datetime, timedelta

import pyarrow as pa
import pytest
from pyiceberg.table import Table as IcebergTable

from adapters.utils.adapter_store import AdapterStore
from adapters.utils.reconciler_store import ReconcilerStore
from tests.adapters.conftest import (
    adapter_records_to_table,
    reconciler_records_to_table,
)


def test_incremental_update_does_not_delete_missing_records(
    temporary_table: IcebergTable,
) -> None:
    """
    Given an existing table
    When incremental_update includes only a subset of records
    Then missing records are NOT deleted
    """
    # Initial state: 2 records
    temporary_table.append(
        adapter_records_to_table(
            [
                {"id": "eb0001", "content": "hello"},
                {"id": "eb0002", "content": "world"},
            ]
        )
    )

    # Incremental update: only updates eb0001, does not include eb0002
    new_data = adapter_records_to_table(
        [
            {"id": "eb0001", "content": "hello updated"},
        ],
    )

    client = AdapterStore(temporary_table, "test_namespace")
    update = client.incremental_update(new_data)
    assert update is not None

    # Verify eb0002 is still present and not deleted (content is not None)
    all_records = client.get_all_records()
    rows = {row["id"]: row for row in all_records.to_pylist()}

    assert "eb0002" in rows
    assert rows["eb0002"]["content"] == "world"  # Unchanged


def test_incremental_update_with_new_records(temporary_table: IcebergTable) -> None:
    """
    Given an existing table
    When incremental_update includes new records
    Then the new records are inserted
    """
    temporary_table.append(
        adapter_records_to_table(
            [
                {"id": "eb0001", "content": "hello"},
            ]
        )
    )

    new_data = adapter_records_to_table(
        [
            {"id": "eb0002", "content": "world"},
        ],
    )

    client = AdapterStore(temporary_table, "test_namespace")
    update = client.incremental_update(new_data)
    assert update is not None

    all_records = client.get_all_records()
    rows = {row["id"]: row for row in all_records.to_pylist()}

    assert "eb0001" in rows
    assert "eb0002" in rows
    assert rows["eb0002"]["content"] == "world"


def test_incremental_update_mixed(temporary_table: IcebergTable) -> None:
    """
    Given an existing table
    When incremental_update includes both updates and new records
    Then updates are applied and new records are inserted
    """
    temporary_table.append(
        adapter_records_to_table(
            [
                {"id": "eb0001", "content": "hello"},
                {"id": "eb0002", "content": "world"},
            ]
        )
    )

    new_data = adapter_records_to_table(
        [
            {"id": "eb0001", "content": "hello updated"},
            {"id": "eb0003", "content": "new record"},
        ],
    )

    client = AdapterStore(temporary_table, "test_namespace")
    update = client.incremental_update(new_data)
    assert update is not None

    all_records = client.get_all_records()
    rows = {row["id"]: row for row in all_records.to_pylist()}

    assert len(rows) == 3
    assert rows["eb0001"]["content"] == "hello updated"
    assert rows["eb0002"]["content"] == "world"
    assert rows["eb0003"]["content"] == "new record"


def test_incremental_update_does_not_touch_other_namespaces(
    temporary_table: IcebergTable,
) -> None:
    """
    Given a table with data from multiple namespaces
    When incremental_update is applied to one namespace
    Then data in other namespaces is unaffected
    """
    # Add data for another namespace
    other_data = adapter_records_to_table(
        [{"id": "ax0001", "content": "axiell data"}], "axiell_test"
    )
    temporary_table.append(other_data)

    # Add data for ebsco namespace
    ebsco_data = adapter_records_to_table([{"id": "eb0001", "content": "ebsco data"}])
    temporary_table.append(ebsco_data)

    # Update ebsco data
    new_ebsco_data = adapter_records_to_table(
        [{"id": "eb0001", "content": "ebsco updated"}],
    )

    client = AdapterStore(temporary_table, "test_namespace")
    client.incremental_update(new_ebsco_data)

    # Verify axiell data is untouched
    all_records = client.get_all_records()
    rows = {(row["namespace"], row["id"]): row for row in all_records.to_pylist()}

    assert ("axiell_test", "ax0001") in rows
    assert rows[("axiell_test", "ax0001")]["content"] == "axiell data"
    assert rows[("test_namespace", "eb0001")]["content"] == "ebsco updated"


def test_incremental_update_with_newer_timestamp(temporary_table: IcebergTable) -> None:
    """
    Given an existing record with a last_modified timestamp
    When incremental_update has a newer timestamp
    Then the record is updated
    """
    old_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    new_time = datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC)

    temporary_table.append(
        adapter_records_to_table(
            [{"id": "eb0001", "content": "old content", "last_modified": old_time}]
        )
    )

    # Update with newer timestamp
    new_data = adapter_records_to_table(
        [{"id": "eb0001", "content": "new content", "last_modified": new_time}]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(new_data)

    assert result is not None
    assert "eb0001" in result.upserted_record_ids

    # Verify the content was updated
    records = temporary_table.scan().to_arrow()
    row = records.to_pylist()[0]
    assert row["content"] == "new content"
    assert row["last_modified"] == new_time


def test_incremental_update_with_older_timestamp(temporary_table: IcebergTable) -> None:
    """
    Given an existing record with a last_modified timestamp
    When incremental_update has an older timestamp
    Then the record is NOT updated (newer data wins)
    """

    new_time = datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC)
    old_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

    temporary_table.append(
        adapter_records_to_table(
            [{"id": "eb0001", "content": "current content", "last_modified": new_time}]
        )
    )

    # Try to update with older timestamp
    old_data = adapter_records_to_table(
        [{"id": "eb0001", "content": "old content", "last_modified": old_time}]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(old_data)

    # No update should occur
    assert result is None

    # Verify the content was NOT updated
    records = temporary_table.scan().to_arrow()
    row = records.to_pylist()[0]
    assert row["content"] == "current content"
    assert row["last_modified"] == new_time


def test_incremental_update_with_equal_timestamp(temporary_table: IcebergTable) -> None:
    """
    Given an existing record with a last_modified timestamp
    When incremental_update has the same timestamp
    Then the record is NOT updated (no change needed)
    """
    same_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

    temporary_table.append(
        adapter_records_to_table(
            [
                {
                    "id": "eb0001",
                    "content": "original content",
                    "last_modified": same_time,
                }
            ]
        )
    )

    # Try to update with same timestamp but different content
    update_data = adapter_records_to_table(
        [{"id": "eb0001", "content": "modified content", "last_modified": same_time}]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(update_data)

    # No update should occur
    assert result is None

    # Verify the content was NOT updated
    records = temporary_table.scan().to_arrow()
    row = records.to_pylist()[0]
    assert row["content"] == "original content"


def test_incremental_update_newer_timestamp_same_content(
    temporary_table: IcebergTable,
) -> None:
    """
    Given an existing record
    When incremental_update has a newer timestamp but identical content
    Then the record is NOT updated (content-based deduplication)
    """

    base_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    newer_time = base_time + timedelta(days=1)

    temporary_table.append(
        adapter_records_to_table(
            [
                {
                    "id": "eb0002",
                    "content": "the same content",
                    "last_modified": base_time,
                }
            ]
        )
    )

    # Attempt update with newer timestamp but identical content
    update_data = adapter_records_to_table(
        [{"id": "eb0002", "content": "the same content", "last_modified": newer_time}]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(update_data)

    # No update should occur
    assert result is None

    # Verify the content and timestamp were NOT updated
    records = temporary_table.scan().to_arrow()
    row = records.to_pylist()[0]
    assert row["content"] == "the same content"
    assert row["last_modified"] == base_time


@pytest.mark.parametrize(
    ("offset", "updated"),
    [(timedelta(days=1), True), (timedelta(0), False), (timedelta(days=-1), False)],
)
def test_incremental_update_newer_timestamp_is_change(
    temporary_table: IcebergTable, offset: timedelta, updated: bool
) -> None:
    """
    Given a store that treats a newer timestamp as a change
    When incremental_update has identical content
    Then the record is updated only if its timestamp is newer
    """
    base_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    temporary_table.append(
        adapter_records_to_table(
            [{"id": "eb0003", "content": "same", "last_modified": base_time}]
        )
    )

    client = AdapterStore(
        temporary_table, "test_namespace", newer_timestamp_is_change=True
    )
    result = client.incremental_update(
        adapter_records_to_table(
            [{"id": "eb0003", "content": "same", "last_modified": base_time + offset}]
        )
    )

    row = temporary_table.scan().to_arrow().to_pylist()[0]
    if updated:
        assert result is not None
        assert result.updated_record_ids == ["eb0003"]
        assert row["last_modified"] == base_time + offset
        assert row["changeset"] == result.changeset_id
    else:
        assert result is None
        assert row["last_modified"] == base_time


def test_incremental_update_restores_a_deleted_record_with_unchanged_content(
    temporary_table: IcebergTable,
) -> None:
    """
    Given a soft-deleted record, which keeps its content
    When incremental_update brings it back live with the same content
    Then the record is updated and live again
    """
    base_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    temporary_table.append(
        adapter_records_to_table(
            [
                {
                    "id": "eb0004",
                    "content": "kept",
                    "last_modified": base_time,
                    "deleted": True,
                }
            ]
        )
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(
        adapter_records_to_table(
            [
                {
                    "id": "eb0004",
                    "content": "kept",
                    "last_modified": base_time + timedelta(days=1),
                    "deleted": False,
                }
            ]
        )
    )

    assert result is not None
    assert result.updated_record_ids == ["eb0004"]
    row = temporary_table.scan().to_arrow().to_pylist()[0]
    assert row["deleted"] is False


def test_incremental_update_mixed_timestamps(temporary_table: IcebergTable) -> None:
    """
    Given multiple existing records with various timestamps
    When incremental_update includes records with newer, older, and equal timestamps
    Then only records with newer timestamps and different content are updated
    """
    time_old = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    time_current = datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC)

    temporary_table.append(
        adapter_records_to_table(
            [
                {"id": "eb0001", "content": "record 1 old", "last_modified": time_old},
                {
                    "id": "eb0002",
                    "content": "record 2 current",
                    "last_modified": time_current,
                },
                {
                    "id": "eb0003",
                    "content": "record 3 current",
                    "last_modified": time_current,
                },
            ]
        )
    )

    # Update with mixed timestamps
    update_data = adapter_records_to_table(
        [
            {
                "id": "eb0001",
                "content": "record 1 NEW",
                "last_modified": time_current,
            },  # Newer - SHOULD update
            {
                "id": "eb0002",
                "content": "record 2 OLD",
                "last_modified": time_old,
            },  # Older - should NOT update
            {
                "id": "eb0003",
                "content": "record 3 SAME",
                "last_modified": time_current,
            },  # Same - should NOT update
        ]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(update_data)

    assert result is not None
    # Only eb0001 should be updated
    assert set(result.upserted_record_ids) == {"eb0001"}

    # Verify the correct records were updated
    records = temporary_table.scan().to_arrow().sort_by("id")
    rows = {row["id"]: row for row in records.to_pylist()}

    assert rows["eb0001"]["content"] == "record 1 NEW"
    assert rows["eb0001"]["last_modified"] == time_current

    assert rows["eb0002"]["content"] == "record 2 current"  # NOT updated
    assert rows["eb0002"]["last_modified"] == time_current

    assert rows["eb0003"]["content"] == "record 3 current"  # NOT updated
    assert rows["eb0003"]["last_modified"] == time_current


def test_incremental_update_with_new_record_with_timestamp(
    temporary_table: IcebergTable,
) -> None:
    """
    Given an empty table
    When incremental_update includes a new record with a timestamp
    Then the record is inserted with its timestamp preserved
    """
    new_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)

    new_data = adapter_records_to_table(
        [{"id": "eb0001", "content": "new record", "last_modified": new_time}]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(new_data)

    assert result is not None
    assert "eb0001" in result.upserted_record_ids

    # Verify the record was inserted with timestamp
    records = temporary_table.scan().to_arrow()
    row = records.to_pylist()[0]
    assert row["content"] == "new record"
    assert row["last_modified"] == new_time


def test_incremental_update_null_timestamp_on_timestamped_record(
    temporary_table: IcebergTable,
) -> None:
    """
    Given an existing record with a last_modified timestamp
    When incremental_update has null timestamp
    Then the update is rejected (can't downgrade to null)
    """
    # Initial data
    temporary_table.append(
        adapter_records_to_table(
            [
                {"id": "eb0001", "content": "hello"},
            ]
        )
    )

    # Incremental update without last_modified column
    new_data = adapter_records_to_table(
        [
            {"id": "eb0001", "content": "updated", "last_modified": None},
        ]
    )

    client = AdapterStore(temporary_table, "test_namespace")

    with pytest.raises(ValueError):
        client.incremental_update(new_data)

    # Verify the content was NOT updated
    records = temporary_table.scan().to_arrow()
    row = records.to_pylist()[0]
    assert row["content"] == "hello"


def test_incremental_update_raises_on_non_castable_schema(
    temporary_table: IcebergTable,
) -> None:
    """incremental_update should fail fast if the adapter hands us a table with the wrong schema."""
    # Missing the required 'deleted' field from ADAPTER_STORE_ARROW_SCHEMA.
    bad_fields: list[pa.Field] = [
        pa.field("namespace", pa.string(), nullable=False),
        pa.field("id", pa.string(), nullable=False),
        pa.field("content", pa.string(), nullable=True),
        pa.field("last_modified", pa.timestamp("us", "UTC"), nullable=True),
    ]
    bad_schema = pa.schema(bad_fields)

    bad_table = pa.Table.from_pylist(
        [
            {
                "namespace": "test_namespace",
                "id": "eb0001",
                "content": "hello",
                "last_modified": datetime.now(UTC),
            }
        ],
        schema=bad_schema,
    )

    client = AdapterStore(temporary_table, "test_namespace")
    with pytest.raises(
        ValueError,
        match=r"Target schema's field names are not matching the table's field names",
    ):
        client.incremental_update(bad_table)


def test_incremental_update_preserves_content_on_deletion(
    temporary_table: IcebergTable,
) -> None:
    """
    Given an existing record with content
    When incremental_update marks it as deleted with content=None
    Then the existing content is preserved and deleted=True is set
    """
    old_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    new_time = datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC)

    # Initial record with content
    temporary_table.append(
        adapter_records_to_table(
            [{"id": "eb0001", "content": "original content", "last_modified": old_time}]
        )
    )

    # Mark as deleted with content=None (simulating OAI-PMH deletion)
    deletion_data = adapter_records_to_table(
        [{"id": "eb0001", "content": None, "last_modified": new_time, "deleted": True}]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(deletion_data)

    assert result is not None
    assert "eb0001" in result.upserted_record_ids

    # Verify the content was preserved and deleted flag is set
    records = temporary_table.scan().to_arrow()
    row = records.to_pylist()[0]
    assert row["content"] == "original content"  # Content preserved!
    assert row["deleted"] is True
    assert row["last_modified"] == new_time


def test_incremental_update_preserves_content_mixed_deletes_and_updates(
    temporary_table: IcebergTable,
) -> None:
    """
    Given multiple existing records with content
    When an incremental_update batch contains a mix of deletions (content=None)
    and regular updates (content set), then only the deleted rows get their
    content back-filled from existing data — non-deleted rows keep their new
    content unchanged.

    This catches row-misalignment bugs where an Arrow join reorders rows
    and a boolean mask computed before the join is applied to the wrong rows.
    """
    old_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    new_time = datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC)

    # Seed several existing records with distinct content
    temporary_table.append(
        adapter_records_to_table(
            [
                {"id": "rec-A", "content": "content-A", "last_modified": old_time},
                {"id": "rec-B", "content": "content-B", "last_modified": old_time},
                {"id": "rec-C", "content": "content-C", "last_modified": old_time},
                {"id": "rec-D", "content": "content-D", "last_modified": old_time},
            ]
        )
    )

    # Batch: rec-A updated, rec-B deleted, rec-C updated, rec-D deleted
    update_data = adapter_records_to_table(
        [
            {"id": "rec-A", "content": "new-A", "last_modified": new_time},
            {
                "id": "rec-B",
                "content": None,
                "last_modified": new_time,
                "deleted": True,
            },
            {"id": "rec-C", "content": "new-C", "last_modified": new_time},
            {
                "id": "rec-D",
                "content": None,
                "last_modified": new_time,
                "deleted": True,
            },
        ]
    )

    client = AdapterStore(temporary_table, "test_namespace")
    result = client.incremental_update(update_data)

    assert result is not None
    rows = {r["id"]: r for r in temporary_table.scan().to_arrow().to_pylist()}

    # Updated records keep their new content
    assert rows["rec-A"]["content"] == "new-A"
    assert rows["rec-A"]["deleted"] is not True
    assert rows["rec-C"]["content"] == "new-C"
    assert rows["rec-C"]["deleted"] is not True

    # Deleted records have original content preserved
    assert rows["rec-B"]["content"] == "content-B"
    assert rows["rec-B"]["deleted"] is True
    assert rows["rec-D"]["content"] == "content-D"
    assert rows["rec-D"]["deleted"] is True


def test_reconciler_incremental_update_inserts_and_updates(
    reconciler_temporary_table: IcebergTable,
) -> None:
    old_time = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    new_time = datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC)

    # Reconciler store with existing records
    reconciler_temporary_table.append(
        reconciler_records_to_table(
            [
                {"id": "rec001", "guid": "aaa-111", "last_modified": old_time},
                {"id": "rec002", "guid": "bbb-222", "last_modified": old_time},
            ]
        )
    )

    # Update one of the records and insert another one
    new_data = reconciler_records_to_table(
        [
            {"id": "rec001", "guid": "aaa-updated", "last_modified": new_time},
            {"id": "rec003", "guid": "ccc-333", "last_modified": new_time},
        ]
    )

    client = ReconcilerStore(reconciler_temporary_table, "test_namespace")
    result = client.incremental_update(new_data)

    assert result is not None
    assert set(result.upserted_record_ids) == {"rec001", "rec003"}

    all_records = client.get_all_records()
    rows = {row["id"]: row for row in all_records.to_pylist()}

    assert len(rows) == 3
    assert rows["rec001"]["guid"] == "aaa-updated"
    assert rows["rec002"]["guid"] == "bbb-222"  # Unchanged
    assert rows["rec003"]["guid"] == "ccc-333"


def test_reconciler_incremental_update_skips_older_and_identical(
    reconciler_temporary_table: IcebergTable,
) -> None:
    time_old = datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC)
    time_current = datetime(2025, 1, 2, 12, 0, 0, tzinfo=UTC)

    # Reconciler store with existing records
    reconciler_temporary_table.append(
        reconciler_records_to_table(
            [
                {"id": "rec001", "guid": "aaa-111", "last_modified": time_current},
                {"id": "rec002", "guid": "bbb-222", "last_modified": time_current},
            ]
        )
    )

    update_data = reconciler_records_to_table(
        [
            # Older timestamp - should NOT update
            {"id": "rec001", "guid": "aaa-old", "last_modified": time_old},
            # Same guid, newer timestamp - should NOT update (no content change)
            {
                "id": "rec002",
                "guid": "bbb-222",
                "last_modified": time_current + timedelta(days=1),
            },
        ]
    )

    client = ReconcilerStore(reconciler_temporary_table, "test_namespace")
    result = client.incremental_update(update_data)

    assert result is None

    all_records = client.get_all_records()
    rows = {row["id"]: row for row in all_records.to_pylist()}

    assert rows["rec001"]["guid"] == "aaa-111"
    assert rows["rec002"]["guid"] == "bbb-222"
