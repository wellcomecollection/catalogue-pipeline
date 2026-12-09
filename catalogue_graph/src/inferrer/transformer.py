"""Augments images-initial documents with inferred data, in batches written to sinks."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from functools import partial

import structlog

from core.document import Document
from core.source import BaseSource
from core.transformer import BatchTransformer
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


def augmented_document(image: AugmentedImage) -> Document:
    """An augmented image as written to images-augmented, guarded by its modified time."""
    return Document(
        source_id=image.get_id(),
        target_id=image.get_id(),
        body=image.model_dump(mode="json", exclude_none=True),
        version=version_from_datetime(image.get_modified_time()),
    )


def build_augmented(
    image: InitialImage,
    inferred: InferredData,
    thumbnail_sha256: str,
    inferred_time: datetime | None = None,
) -> AugmentedImage:
    """An initial image with its inferred data, inferred at the given time or now."""
    now = datetime.now(UTC)
    state = AugmentedImageState(
        **dict(image.state),
        inferred_data=inferred,
        augmented_time=convert_datetime_to_utc_iso(now),
        thumbnail_sha256=thumbnail_sha256,
        inferred_time=inferred_time or now,
    )
    return AugmentedImage(**{**dict(image), "state": state})


class SkipImage(Exception):
    """Raised by an augment function for an image that is left out without being
    an error. The message says why."""


class ImageInferenceTransformer(BatchTransformer):
    """Augments each batch of images, in parallel when given a thread pool. An
    image whose augmentation raises SkipImage is skipped and counted, and any
    other failure is recorded as an error for that image."""

    batch_size = INFERENCE_BATCH_SIZE

    def __init__(
        self,
        source: BaseSource,
        augment: Callable[[InitialImage], AugmentedImage],
        pool: ThreadPoolExecutor | None = None,
    ):
        super().__init__()
        self.source = source
        self.augment = augment
        self.pool = pool
        self.processed_ids: set[str] = set()
        self.skipped_count = 0

    @property
    def processed_count(self) -> int:
        return len(self.processed_ids)

    def transform(self, raw_nodes: Iterable[dict]) -> Generator[Document]:
        raw_images = list(raw_nodes)
        self.processed_ids.update(raw["state"]["canonicalId"] for raw in raw_images)
        results = self._results(raw_images)
        for raw_image, result in zip(raw_images, results, strict=True):
            image_id = raw_image["state"]["canonicalId"]
            try:
                document = result()
            except SkipImage as e:
                logger.warning("Skipping image", image_id=image_id, reason=str(e))
                self.skipped_count += 1
            except Exception as e:
                logger.error(
                    "Image could not be augmented", image_id=image_id, error=repr(e)
                )
                self._add_error(e, "augment", image_id)
            else:
                yield document

    def _results(self, raw_images: list[dict]) -> list[Callable[[], Document]]:
        """A call for each image that returns its document or raises. With a
        pool, every image is submitted to it first."""
        if self.pool is None:
            return [partial(self._augment, raw) for raw in raw_images]
        futures = [self.pool.submit(self._augment, raw) for raw in raw_images]
        return [future.result for future in futures]

    def _augment(self, raw_image: dict) -> Document:
        image = self.augment(InitialImage.model_validate(raw_image))
        return augmented_document(image)
