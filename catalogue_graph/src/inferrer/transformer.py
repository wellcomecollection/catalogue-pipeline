"""Augments images-initial documents with inferred data, in batches written to sinks."""

from __future__ import annotations

from collections.abc import Generator, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, datetime

import structlog
from pydantic import ValidationError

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
    """Raised for an image that is left out without being an error. The message
    says why."""


class ImageAugmentationTransformer(BatchTransformer):
    """Augments each batch of images. An image whose augmentation raises
    SkipImage is skipped and counted, and any other failure is recorded as an
    error for that image."""

    batch_size = INFERENCE_BATCH_SIZE

    def __init__(self, source: BaseSource, pool: ThreadPoolExecutor | None = None):
        super().__init__()
        self.source = source
        # Without a pool, the images are augmented one at a time.
        self.pool = pool or ThreadPoolExecutor(max_workers=1)
        self.processed_ids: set[str] = set()
        self.skipped_count = 0

    @property
    def processed_count(self) -> int:
        return len(self.processed_ids)

    def augment(self, image: InitialImage) -> AugmentedImage:
        """The augmented image, for a transformer that augments one image at a time."""
        raise NotImplementedError(
            "Each image transformer must implement `augment` or `augment_batch`."
        )

    def augment_batch(self, images: list[InitialImage]) -> list[Future[AugmentedImage]]:
        """A future for each image, in order, that returns its augmented image or
        raises the reason there is none."""
        return [self.pool.submit(self.augment, image) for image in images]

    def transform(self, raw_nodes: Iterable[dict]) -> Generator[Document]:
        images: dict[str, InitialImage] = {}
        for raw in raw_nodes:
            image_id = raw["state"]["canonicalId"]
            self.processed_ids.add(image_id)
            try:
                images[image_id] = InitialImage.model_validate(raw)
            except ValidationError as e:
                self._failed(image_id, e)

        futures = self.augment_batch(list(images.values()))
        for image_id, future in zip(images, futures, strict=True):
            try:
                document = augmented_document(future.result())
            except SkipImage as e:
                logger.warning("Skipping image", image_id=image_id, reason=str(e))
                self.skipped_count += 1
            except Exception as e:
                self._failed(image_id, e)
            else:
                yield document

    def _failed(self, image_id: str, error: Exception) -> None:
        logger.error(
            "Image could not be augmented", image_id=image_id, error=repr(error)
        )
        self._add_error(error, "augment", image_id)
