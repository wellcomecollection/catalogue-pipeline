"""Augments images-initial documents with inferred data, in batches written to sinks."""

from __future__ import annotations

import json
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor

import structlog

from core.document import Document
from core.source import BaseSource
from core.transformer import BatchTransformer
from inferrer.image_downloader import ImageDownloadError, _TransientImageDownloadError
from inferrer.models import InitialImage
from ingestor.models.augmented.image import AugmentedImage
from utils.elasticsearch import version_from_datetime

logger = structlog.get_logger(__name__)

# Small, so that a task that fails has written most of what it finished.
INFERENCE_BATCH_SIZE = 50


def augmented_document(image: AugmentedImage) -> Document:
    """An augmented image as written to images-augmented, guarded by its modified time."""
    return Document(
        source_id=image.get_id(),
        target_id=image.get_id(),
        body=json.loads(image.model_dump_json(exclude_none=True)),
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
        self.processed_count = 0
        self.download_failure_count = 0

    def transform(self, raw_nodes: Iterable[dict]) -> Generator[Document]:
        raw_images = list(raw_nodes)
        self.processed_count += len(raw_images)
        outcomes = self.pool.map(self._try_augment, raw_images)
        for raw_image, outcome in zip(raw_images, outcomes, strict=True):
            image_id = raw_image["state"]["canonicalId"]
            if isinstance(outcome, AugmentedImage):
                yield augmented_document(outcome)
            elif isinstance(outcome, ImageDownloadError) and not isinstance(
                outcome, _TransientImageDownloadError
            ):
                logger.warning(
                    "Skipping image whose asset cannot be downloaded",
                    image_id=image_id,
                    error=str(outcome),
                )
                self.download_failure_count += 1
            else:
                logger.error(
                    "Image could not be augmented",
                    image_id=image_id,
                    error=repr(outcome),
                )
                self._add_error(outcome, "augment", image_id)

    def _try_augment(self, raw_image: dict) -> AugmentedImage | Exception:
        try:
            return self.augment(InitialImage.model_validate(raw_image))
        except Exception as e:
            return e
