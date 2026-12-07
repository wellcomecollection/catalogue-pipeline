"""The inference cache of one pipeline date: its versions' rows in the two cache tables."""

from __future__ import annotations

from collections.abc import Mapping

import polars as pl
import structlog
from pyiceberg.exceptions import NoSuchTableError

from inferrer.cache.iceberg import FEATURES_TABLE, IMAGE_PROPERTIES_TABLE
from inferrer.cache.reader import CacheReader
from inferrer.cache.schemata import (
    FEATURES_VERSION_COLUMN,
    IMAGE_PROPERTIES_VERSION_COLUMN,
)
from inferrer.config import ImageInferenceConfig
from inferrer.models import CacheSnapshotIds

logger = structlog.get_logger(__name__)


class InferenceCache:
    """The rows of a pipeline date's feature model and palette encoder version, read
    at one snapshot of each table. A cache whose tables do not exist yet is empty."""

    def __init__(
        self, features: CacheReader | None, image_properties: CacheReader | None
    ) -> None:
        self.features = features
        self.image_properties = image_properties

    @classmethod
    def open(
        cls,
        inference_config: ImageInferenceConfig,
        use_rest_api_table: bool,
        snapshot_ids: CacheSnapshotIds | None = None,
    ) -> InferenceCache:
        """The cache at the given snapshots, or at the tables' current snapshots."""
        try:
            features = FEATURES_TABLE.get_table(use_rest_api_table)
            image_properties = IMAGE_PROPERTIES_TABLE.get_table(use_rest_api_table)
        except NoSuchTableError:
            # A snapshot that was read once must still be readable.
            if snapshot_ids is not None:
                raise
            logger.warning("Inference cache tables do not exist yet")
            return cls(None, None)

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
        if self.features is None or self.image_properties is None:
            return None
        features = self.features.snapshot_reader.snapshot_id
        image_properties = self.image_properties.snapshot_reader.snapshot_id
        if features is None or image_properties is None:
            return None
        return CacheSnapshotIds(features=features, image_properties=image_properties)

    def hits(self, thumbnail_urls: Mapping[str, str | None]) -> set[str]:
        """Ids of the images that have a row in both tables for their thumbnail URL."""
        if self.features is None or self.image_properties is None:
            return set()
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
