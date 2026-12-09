"""The inference cache of one pipeline date: its versions' rows in the two cache tables."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

import polars as pl

from inferrer.cache.iceberg import FEATURES_TABLE, IMAGE_PROPERTIES_TABLE
from inferrer.cache.reader import CacheReader
from inferrer.cache.schemata import (
    FEATURES_VERSION_COLUMN,
    IMAGE_PROPERTIES_VERSION_COLUMN,
)
from inferrer.config import ImageInferenceConfig
from inferrer.models import CachedInference, CacheSnapshotIds
from ingestor.models.augmented.image import InferredData


class InferenceCache:
    """The rows of a pipeline date's feature model and palette encoder version, read
    at one snapshot of each table."""

    def __init__(self, features: CacheReader, image_properties: CacheReader) -> None:
        self.features = features
        self.image_properties = image_properties

    @classmethod
    def open(
        cls,
        inference_config: ImageInferenceConfig,
        use_rest_api_table: bool,
        snapshot_ids: CacheSnapshotIds | None = None,
    ) -> InferenceCache:
        """The cache at the given snapshots, or at the tables' current snapshots.
        Raises NoSuchTableError if either table does not exist."""
        features = FEATURES_TABLE.get_table(use_rest_api_table)
        image_properties = IMAGE_PROPERTIES_TABLE.get_table(use_rest_api_table)
        return cls(
            CacheReader(
                features,
                FEATURES_VERSION_COLUMN,
                inference_config.model_identity,
                snapshot_ids.features if snapshot_ids else None,
            ),
            CacheReader(
                image_properties,
                IMAGE_PROPERTIES_VERSION_COLUMN,
                inference_config.palette_encoder_version,
                snapshot_ids.image_properties if snapshot_ids else None,
            ),
        )

    @property
    def snapshot_ids(self) -> CacheSnapshotIds | None:
        """The snapshots the cache is read at. Returns None while either table has none."""
        features = self.features.snapshot_reader.snapshot_id
        image_properties = self.image_properties.snapshot_reader.snapshot_id
        if features is None or image_properties is None:
            return None
        return CacheSnapshotIds(features=features, image_properties=image_properties)

    def hits(self, thumbnail_urls: Mapping[str, str | None]) -> set[str]:
        """Ids of the images that have a row in both tables for their thumbnail URL."""
        images = pl.DataFrame(
            {
                "id": list(thumbnail_urls),
                "thumbnail_url": list(thumbnail_urls.values()),
            },
            schema={"id": pl.String, "thumbnail_url": pl.String},
        )
        for reader in (self.features, self.image_properties):
            if images.is_empty():
                break
            images = images.join(
                reader.read_keys(images["id"]), on=["id", "thumbnail_url"], how="semi"
            )
        return set(images["id"])

    def read(self, ids: Iterable[str]) -> dict[str, CachedInference]:
        """The cached data of each of these images that has a row in both tables
        for the same thumbnail URL. The thumbnail hash and inferred time are those
        of the row inferred last."""
        image_ids = list(ids)
        features_rows = self.features.read_rows(image_ids)
        image_properties_rows = self.image_properties.read_rows(image_ids)
        features_by_id = features_rows.rows_by_key("id", named=True, unique=True)
        image_properties_by_id = image_properties_rows.rows_by_key(
            "id", named=True, unique=True
        )

        cached = {}
        for image_id, features in features_by_id.items():
            image_properties = image_properties_by_id.get(image_id)
            if image_properties is None:
                continue
            if features["thumbnail_url"] != image_properties["thumbnail_url"]:
                continue
            latest = max(features, image_properties, key=lambda row: row["inferred_at"])
            cached[image_id] = CachedInference(
                # The model takes its fields from the two rows by column name.
                inferred_data=InferredData.model_validate(features | image_properties),
                thumbnail_url=latest["thumbnail_url"],
                thumbnail_sha256=latest["thumbnail_sha256"],
                inferred_time=latest["inferred_at"],
            )
        return cached
