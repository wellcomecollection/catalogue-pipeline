"""Augments images-initial documents with inferred data, in batches written to sinks."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import polars as pl
import structlog

from core.document import Document
from core.source import BaseSource
from core.transformer import BatchTransformer
from inferrer.image_downloader import PermanentImageDownloadError, get_thumbnail_url
from inferrer.models import InitialImage
from ingestor.models.augmented.image import (
    AugmentedImage,
    AugmentedImageState,
    InferredData,
)
from utils.elasticsearch import version_from_datetime
from utils.timezone import convert_datetime_to_utc_iso

logger = structlog.get_logger(__name__)

# Small, so that a task that is killed loses the inference of few images.
INFERENCE_BATCH_SIZE = 50
# Bounds the feature vectors held as Python lists at one time.
COPY_BATCH_SIZE = 200


def augmented_document(image: AugmentedImage) -> Document:
    """An augmented image as written to images-augmented, guarded by its modified time."""
    return Document(
        source_id=image.get_id(),
        target_id=image.get_id(),
        body=image.model_dump(mode="json", exclude_none=True),
        version=version_from_datetime(image.get_modified_time()),
    )


class ImageInferenceTransformer(BatchTransformer):
    """Augments each batch of images in parallel on a thread pool. An image whose
    asset cannot be downloaded is skipped and counted, and any other failure is
    recorded as an error for that image."""

    batch_size = INFERENCE_BATCH_SIZE

    def __init__(
        self,
        source: BaseSource,
        pool: ThreadPoolExecutor,
        augment: Callable[[InitialImage], AugmentedImage],
    ):
        super().__init__()
        self.source = source
        self.pool = pool
        self.augment = augment
        self.processed_ids: set[str] = set()
        self.download_failure_count = 0

    @property
    def processed_count(self) -> int:
        return len(self.processed_ids)

    def transform(self, raw_nodes: Iterable[dict]) -> Generator[Document]:
        raw_images = list(raw_nodes)
        self.processed_ids.update(raw["state"]["canonicalId"] for raw in raw_images)
        futures = [self.pool.submit(self._augment, raw) for raw in raw_images]
        for raw_image, future in zip(raw_images, futures, strict=True):
            image_id = raw_image["state"]["canonicalId"]
            try:
                document = future.result()
            except PermanentImageDownloadError as e:
                logger.warning(
                    "Skipping image whose asset cannot be downloaded",
                    image_id=image_id,
                    error=str(e),
                )
                self.download_failure_count += 1
            except Exception as e:
                logger.error(
                    "Image could not be augmented", image_id=image_id, error=repr(e)
                )
                self._add_error(e, "augment", image_id)
            else:
                yield document

    def _augment(self, raw_image: dict) -> Document:
        image = self.augment(InitialImage.model_validate(raw_image))
        return augmented_document(image)


class CachedRows:
    """The rows of one cache table for a set of images, looked up by image id."""

    def __init__(self, rows: pl.DataFrame) -> None:
        self.rows = rows
        self.index_by_id = {
            image_id: index for index, image_id in enumerate(rows["id"])
        }

    def get(self, image_id: str) -> dict | None:
        index = self.index_by_id.get(image_id)
        if index is None:
            return None
        return self.rows.row(index, named=True)


class MissingCachedRowError(Exception):
    """Raised for an image that a cache table has no row for."""


class CopyFromCacheTransformer(BatchTransformer):
    """Augments each image with the data of its cached rows. An image whose
    thumbnail URL is not the one its rows were inferred from is skipped and
    counted, and an image without a row in both tables is recorded as an error."""

    batch_size = COPY_BATCH_SIZE

    def __init__(
        self, source: BaseSource, features: CachedRows, image_properties: CachedRows
    ):
        super().__init__()
        self.source = source
        self.features = features
        self.image_properties = image_properties
        self.processed_ids: set[str] = set()
        self.changed_thumbnail_count = 0

    @property
    def processed_count(self) -> int:
        return len(self.processed_ids)

    def transform(self, raw_nodes: Iterable[dict]) -> Generator[Document]:
        for raw_image in raw_nodes:
            image = InitialImage.model_validate(raw_image)
            image_id = image.state.id()
            self.processed_ids.add(image_id)

            features = self.features.get(image_id)
            image_properties = self.image_properties.get(image_id)
            if features is None or image_properties is None:
                logger.error("Image has no cached rows", image_id=image_id)
                error = MissingCachedRowError(f"Image {image_id} has no cached rows")
                self._add_error(error, "copy", image_id)
                continue

            thumbnail_url = get_thumbnail_url(image)
            cached_urls = {features["thumbnail_url"], image_properties["thumbnail_url"]}
            if cached_urls != {thumbnail_url}:
                # The image changed after find work ran. The window that holds
                # the change selects it again, as a cache miss.
                logger.warning(
                    "Skipping image whose thumbnail URL is not the cached one",
                    image_id=image_id,
                    thumbnail_url=thumbnail_url,
                )
                self.changed_thumbnail_count += 1
                continue

            yield augmented_document(_from_cache(image, features, image_properties))


def _from_cache(
    image: InitialImage, features: dict, image_properties: dict
) -> AugmentedImage:
    """An augmented image holding the data of its two cached rows. The thumbnail
    hash and inferred time are those of the row inferred last."""
    latest = max(features, image_properties, key=lambda row: row["inferred_at"])
    inferred = InferredData(
        features=features["features"],
        palette_embedding=image_properties["palette_embedding"],
        average_color_hex=image_properties["average_color_hex"],
        aspect_ratio=image_properties["aspect_ratio"],
    )
    state = AugmentedImageState(
        **dict(image.state),
        inferred_data=inferred,
        augmented_time=convert_datetime_to_utc_iso(datetime.now(UTC)),
        thumbnail_sha256=latest["thumbnail_sha256"],
        inferred_time=latest["inferred_at"],
    )
    return AugmentedImage(**{**dict(image), "state": state})
