"""Reads the latest cached row of each image from an inference cache table."""

from collections.abc import Iterable
from dataclasses import dataclass

import polars as pl
from pyiceberg.expressions import EqualTo
from pyiceberg.manifest import DataFile
from pyiceberg.table import Table as IcebergTable
from pyiceberg.transforms import BucketTransform

from adapters.utils.iceberg_lookup import IcebergTableLookup
from inferrer.cache.schemata import (
    CACHE_LATEST_ROW_ORDER,
    FEATURES_VERSION_COLUMN,
    ID_BUCKET_COUNT,
    ID_BUCKET_FIELD,
    IMAGE_PROPERTIES_VERSION_COLUMN,
    id_bucket,
)

KEY_COLUMNS = ("id", "thumbnail_url", "written_at")


@dataclass(frozen=True)
class CacheReader:
    """Reads the latest row of each image in one version of a cache table at one snapshot."""

    table: IcebergTable
    version_column: str
    version: str
    # None while the table has no snapshot.
    snapshot_id: int | None

    def read_keys(self) -> pl.DataFrame:
        """The id, thumbnail URL and written time of every image."""
        return self._lookup().fetch(None, KEY_COLUMNS, CACHE_LATEST_ROW_ORDER)

    def read_rows(self, ids: Iterable[str]) -> pl.DataFrame:
        """The whole row of each of these images that has one."""
        wanted = list(ids)
        buckets = {id_bucket(image_id) for image_id in wanted}
        lookup = self._lookup(buckets)
        return lookup.fetch(wanted, self._columns(), CACHE_LATEST_ROW_ORDER)

    def read_bucket(self, bucket: int) -> pl.DataFrame:
        """The whole row of every image in one id bucket."""
        lookup = self._lookup({bucket})
        return lookup.fetch(None, self._columns(), CACHE_LATEST_ROW_ORDER)

    def _lookup(self, buckets: set[int] | None = None) -> IcebergTableLookup:
        """A lookup over the version's files, of the given id buckets or of all."""

        def in_buckets(file: DataFile) -> bool:
            return buckets is None or self._file_bucket(file) in buckets

        return IcebergTableLookup.for_snapshot(
            self.table,
            key="id",
            snapshot_id=self.snapshot_id,
            row_filter=EqualTo(self.version_column, self.version),
            file_filter=in_buckets,
        )

    def _columns(self) -> list[str]:
        return [field.name for field in self.table.schema().fields]

    def _file_bucket(self, file: DataFile) -> int:
        spec = self.table.specs()[file.spec_id]
        for position, field in enumerate(spec.fields):
            if field.name == ID_BUCKET_FIELD and field.transform == BucketTransform(
                ID_BUCKET_COUNT
            ):
                bucket: int = file.partition[position]
                return bucket
        raise ValueError(
            f"{file.file_path} is not partitioned into {ID_BUCKET_COUNT} id buckets"
        )


def features_reader(
    table: IcebergTable, model_identity: str, snapshot_id: int | None = None
) -> CacheReader:
    """A reader of one model identity's rows at the given snapshot, or the current one."""
    return _reader(table, FEATURES_VERSION_COLUMN, model_identity, snapshot_id)


def image_properties_reader(
    table: IcebergTable, palette_encoder_version: str, snapshot_id: int | None = None
) -> CacheReader:
    """A reader of one palette encoder version's rows at the given snapshot, or the current one."""
    return _reader(
        table, IMAGE_PROPERTIES_VERSION_COLUMN, palette_encoder_version, snapshot_id
    )


def _reader(
    table: IcebergTable, version_column: str, version: str, snapshot_id: int | None
) -> CacheReader:
    if snapshot_id is None:
        snapshot = table.current_snapshot()
        snapshot_id = snapshot.snapshot_id if snapshot else None
    return CacheReader(table, version_column, version, snapshot_id)
