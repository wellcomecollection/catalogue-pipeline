"""Augments images-initial documents with inferred data, in batches written to sinks."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable
from concurrent.futures import ThreadPoolExecutor

import structlog

from core.document import Document
from core.source import BaseSource
from core.transformer import BatchTransformer
from inferrer.image_downloader import PermanentImageDownloadError
from inferrer.models import InitialImage
from ingestor.models.augmented.image import AugmentedImage
from utils.elasticsearch import version_from_datetime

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
