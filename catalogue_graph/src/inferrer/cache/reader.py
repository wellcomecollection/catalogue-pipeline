"""Reads the latest cached row of each image from an inference cache table."""

from collections.abc import Collection, Iterable, Sequence
from typing import Any

import polars as pl
from pyiceberg.table import Table as IcebergTable

from adapters.utils.iceberg_lookup import IcebergSnapshotReader
from inferrer.cache.schemata import (
    CACHE_LATEST_ROW_ORDER,
    ID_BUCKET_FIELD,
    id_bucket,
    partition_spec,
)

KEY_COLUMNS = ("id", "thumbnail_url", "written_at")


class CacheReader:
    """Reads the latest row of each image in one version of a cache table at one snapshot."""

    def __init__(
        self,
        table: IcebergTable,
        version_column: str,
        version: str,
        snapshot_id: int | None = None,
    ) -> None:
        expected_spec = partition_spec(version_column)
        if not table.spec().compatible_with(expected_spec):
            raise ValueError(
                f"{'.'.join(table.name())} does not have the partition spec "
                f"of an inference cache table: {expected_spec}"
            )
        self.table = table
        self.version_column = version_column
        self.version = version
        self.snapshot_reader = IcebergSnapshotReader(table, "id", snapshot_id)

    def read_keys(self, ids: Iterable[str] | None = None) -> pl.DataFrame:
        """The id, thumbnail URL and written time of the given images, or of all images."""
        if ids is None:
            return self._read(columns=KEY_COLUMNS)
        return self._read_ids(ids, columns=KEY_COLUMNS)

    def read_rows(self, ids: Iterable[str]) -> pl.DataFrame:
        """The whole row of each of these images that has one."""
        return self._read_ids(ids)

    def read_bucket(self, bucket: int) -> pl.DataFrame:
        """The whole row of every image in one id bucket."""
        return self._read(buckets={bucket})

    def _read_ids(
        self, ids: Iterable[str], columns: Sequence[str] | None = None
    ) -> pl.DataFrame:
        image_ids = list(ids)
        buckets = {id_bucket(image_id) for image_id in image_ids}
        return self._read(columns=columns, ids=image_ids, buckets=buckets)

    def _read(
        self,
        columns: Sequence[str] | None = None,
        ids: list[str] | None = None,
        buckets: set[int] | None = None,
    ) -> pl.DataFrame:
        partition: dict[str, Collection[Any]] = {self.version_column: [self.version]}
        if buckets is not None:
            partition[ID_BUCKET_FIELD] = buckets
        return self.snapshot_reader.read_rows(
            columns=columns,
            keys=ids,
            latest_by=CACHE_LATEST_ROW_ORDER,
            partition=partition,
        )
