"""Finds which images already have their inferred data in the inference cache."""

from collections.abc import Mapping
from dataclasses import dataclass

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

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class CacheReaders:
    features: CacheReader
    image_properties: CacheReader


def open_cache_readers(
    inference_config: ImageInferenceConfig, use_rest_api_table: bool
) -> CacheReaders | None:
    """Readers of the two cache tables at their current snapshots, for the versions
    the pipeline date uses. Returns None while either table does not exist."""
    assert inference_config.model_identity is not None
    assert inference_config.palette_encoder_version is not None
    try:
        features = FEATURES_TABLE.get_table(use_rest_api_table)
        image_properties = IMAGE_PROPERTIES_TABLE.get_table(use_rest_api_table)
    except NoSuchTableError:
        logger.warning("Inference cache tables do not exist yet")
        return None
    return CacheReaders(
        features=CacheReader(
            features, FEATURES_VERSION_COLUMN, inference_config.model_identity
        ),
        image_properties=CacheReader(
            image_properties,
            IMAGE_PROPERTIES_VERSION_COLUMN,
            inference_config.palette_encoder_version,
        ),
    )


def find_cache_hits(
    thumbnail_urls: Mapping[str, str | None], readers: CacheReaders
) -> set[str]:
    """Ids of the images that have a row in both tables for their thumbnail URL."""
    images = pl.DataFrame(
        {"id": list(thumbnail_urls), "thumbnail_url": list(thumbnail_urls.values())},
        schema={"id": pl.String, "thumbnail_url": pl.String},
    )
    for reader in (readers.features, readers.image_properties):
        cached = reader.read_keys()
        images = images.join(cached, on=["id", "thumbnail_url"], how="semi")
    return set(images["id"])
