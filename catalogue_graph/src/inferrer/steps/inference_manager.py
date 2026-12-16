#!/usr/bin/env python
"""Image inference manager (Python port of the Scala `inference_manager`).

Runs as an ECS task launched by the image-inferrer state machine. Given a
partition of image ids, it reads the `Image[Initial]` documents, downloads
the IIIF thumbnail for each, calls the inferrer sidecars over localhost and
computes the palette and aspect ratio itself where the pipeline date is set to,
takes feature vectors from the embedding endpoint where the date is set to,
assembles `InferredData`, and writes `Image[Augmented]` documents to the
`images-augmented` index in batches. With the inference cache in use, it also
stages each batch's cache rows in S3. An image is only written if every
inferrer gives a result. The task fails after writing every batch if any image
failed for a reason other than a missing asset.
"""

from __future__ import annotations

import hashlib
import json
import os
from argparse import ArgumentParser
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass

import structlog
from PIL import Image

from core.sinks import ElasticsearchSink, Sink
from core.source import BaseSource
from inferrer.adapters import call_inferrer
from inferrer.aspect_ratio import aspect_ratio
from inferrer.cache.staging import staging_sinks
from inferrer.config import ImageInferenceConfig
from inferrer.embedding_client import (
    INVALID_VECTOR,
    MAX_IMAGES_PER_REQUEST,
    EmbeddingFailure,
    ImageEmbeddingClient,
    ModelVersionMismatchError,
    endpoint_runtime_client,
)
from inferrer.image_downloader import (
    PermanentImageDownloadError,
    delete_image,
    download_image,
    save_image,
)
from inferrer.models import (
    InferenceManagerEvent,
    InitialImage,
)
from inferrer.palette import palette
from inferrer.reporting import InferenceReport
from inferrer.source import ImagesInitialDocumentSource
from inferrer.transformer import (
    ImageAugmentationTransformer,
    SkipImage,
    build_augmented,
)
from ingestor.models.augmented.image import (
    AugmentedImage,
    InferredData,
)
from utils.argparse import add_pipeline_event_args, validate_es_mode_for_writes
from utils.aws import pydantic_from_s3_json
from utils.elasticsearch import (
    ElasticsearchMode,
    get_client,
    get_images_augmented_index_name,
)
from utils.logger import ExecutionContext, setup_logging
from utils.steps import ecs_handler

logger = structlog.get_logger(__name__)

# Number of images augmented concurrently. It also sets how full the sidecars'
# internal batch queues get.
IMAGE_PARALLELISM = int(os.environ.get("IMAGE_PARALLELISM", "10"))
# Per-request timeout (seconds) for both image download and inferrer calls.
REQUEST_TIMEOUT = float(os.environ.get("INFERRER_REQUEST_TIMEOUT_SECONDS", "30"))
IMAGES_ROOT = os.environ.get("IMAGES_ROOT", "/data")
INFERENCE_CONFIG = ImageInferenceConfig.from_env()


class PoisonedImageError(Exception):
    """Raised when an image cannot be read, or inference would produce an incomplete
    (poisoned) augmented doc.

    The image is not indexed, and the task fails after writing the other images.
    """


def validate_inferred(image_id: str, inferred: InferredData) -> None:
    problems = []
    vector_size = INFERENCE_CONFIG.feature_vector_size
    if len(inferred.features) != vector_size:
        problems.append(
            f"feature vector has {len(inferred.features)} dimensions, "
            f"expected {vector_size}"
        )
    if not inferred.palette_embedding:
        problems.append("palette embedding is empty")
    if inferred.average_color_hex is None:
        problems.append("average colour is missing")
    if inferred.aspect_ratio is None:
        problems.append("aspect ratio is missing")

    if problems:
        raise PoisonedImageError(
            f"Refusing to index poisoned augmented doc for image {image_id}: "
            + "; ".join(problems)
        )


class InferenceFailedError(Exception):
    """Raised after every batch is written, when any image in the partition failed."""


class EmbeddingFailedError(Exception):
    """Raised for an image the embedding endpoint gave no usable vector for."""


@dataclass(frozen=True)
class Thumbnail:
    """An image and the bytes of its downloaded thumbnail."""

    image: InitialImage
    content: bytes

    @property
    def image_id(self) -> str:
        return self.image.state.id()


def download_thumbnail(image: InitialImage) -> Thumbnail:
    """Download the image's thumbnail. Raises SkipImage if its asset cannot be
    downloaded, and another error if a retry could fix the failure."""
    try:
        content = download_image(image, REQUEST_TIMEOUT)
    except PermanentImageDownloadError as e:
        raise SkipImage(f"Asset cannot be downloaded: {e}") from e
    return Thumbnail(image, content)


@contextmanager
def thumbnail_file(thumbnail: Thumbnail) -> Iterator[str]:
    """The URL of the thumbnail saved as a file, which is deleted afterwards."""
    path = save_image(thumbnail.image, thumbnail.content, IMAGES_ROOT)
    try:
        yield path.as_uri()
    finally:
        delete_image(path, IMAGES_ROOT)


def infer_with_sidecars(thumbnail: Thumbnail) -> dict:
    """The data from the sidecars this pipeline date has, called at the same time."""
    sidecars = INFERENCE_CONFIG.sidecars
    if not sidecars:
        return {}

    inferred: dict = {}
    with (
        thumbnail_file(thumbnail) as url,
        ThreadPoolExecutor(max_workers=len(sidecars)) as pool,
    ):
        for result in pool.map(
            lambda inferrer: call_inferrer(inferrer, url, REQUEST_TIMEOUT), sidecars
        ):
            inferred.update(result)
    return inferred


def infer_in_process(thumbnail: Thumbnail) -> dict:
    """The data of the inferrers the manager runs itself."""
    config = INFERENCE_CONFIG
    inferred: dict = {}
    try:
        if config.aspect_ratio_in_process:
            inferred["aspect_ratio"] = aspect_ratio(thumbnail.content)
        if config.palette_in_process:
            inferred.update(palette(thumbnail.content))
    # Pillow raises OSError for a truncated image and a subclass for an unknown format.
    except (OSError, Image.DecompressionBombError) as e:
        raise PoisonedImageError(f"Image {thumbnail.image_id} cannot be read") from e
    return inferred


Embeddings = dict[str, list[float] | EmbeddingFailure]


class InferenceTransformer(ImageAugmentationTransformer):
    """Infers the data of each image. With an embedding client, the feature
    vectors of a batch come from one request to the endpoint."""

    def __init__(
        self,
        source: BaseSource,
        pool: ThreadPoolExecutor,
        client: ImageEmbeddingClient | None = None,
    ):
        super().__init__(source, pool)
        self.client = client
        if client is not None:
            self.batch_size = MAX_IMAGES_PER_REQUEST

    def augment_batch(self, images: list[InitialImage]) -> list[Future[AugmentedImage]]:
        # Each step is finished before the next is submitted, so that no task
        # in the pool waits for another.
        downloads = [self.pool.submit(download_thumbnail, image) for image in images]
        wait(downloads)

        embeddings = self.pool.submit(self._embed, downloads)
        if isinstance(error := embeddings.exception(), ModelVersionMismatchError):
            # The endpoint changed under this pipeline date, so no image can be embedded.
            raise error

        return [
            self.pool.submit(self._augment, download, embeddings)
            for download in downloads
        ]

    def _embed(self, downloads: list[Future[Thumbnail]]) -> Embeddings:
        """What the endpoint returned for each downloaded thumbnail."""
        if self.client is None:
            return {}
        thumbnails = [
            download.result() for download in downloads if not download.exception()
        ]
        return self.client.embed({t.image_id: t.content for t in thumbnails})

    def _augment(
        self, download: Future[Thumbnail], embeddings: Future[Embeddings]
    ) -> AugmentedImage:
        thumbnail = download.result()
        data = (
            self._features_from_endpoint(thumbnail, embeddings)
            | infer_with_sidecars(thumbnail)
            | infer_in_process(thumbnail)
        )
        inferred = InferredData(**data)
        validate_inferred(thumbnail.image_id, inferred)
        thumbnail_sha256 = hashlib.sha256(thumbnail.content).hexdigest()
        return build_augmented(thumbnail.image, inferred, thumbnail_sha256)

    def _features_from_endpoint(
        self, thumbnail: Thumbnail, embeddings: Future[Embeddings]
    ) -> dict:
        if self.client is None:
            return {}

        embedding = embeddings.result()[thumbnail.image_id]
        if not isinstance(embedding, EmbeddingFailure):
            return {"features": embedding}
        reason = f"{embedding.code}: {embedding.message}"
        if embedding.code == INVALID_VECTOR:
            raise EmbeddingFailedError(reason)
        raise SkipImage(f"Embedding endpoint rejected the image: {reason}")


def embedding_client() -> ImageEmbeddingClient | None:
    """The client for this pipeline date's embedding endpoint, if it uses one."""
    config = INFERENCE_CONFIG
    if not config.embedding_endpoint_name:
        return None
    return ImageEmbeddingClient(
        endpoint_runtime_client(),
        endpoint_name=config.embedding_endpoint_name,
        model_version=config.model_identity,
        dimensions=config.feature_vector_size,
    )


def handler(
    event: InferenceManagerEvent,
    execution_context: ExecutionContext | None = None,
    es_mode: ElasticsearchMode = "private",
) -> InferenceReport:
    setup_logging(execution_context)

    # A task augments one partition of ids from find work. Without ids, the source
    # would read every image in the event's window, or the whole index.
    if not event.ids:
        raise ValueError(
            "The inference manager only supports ids mode. "
            "Window and full mode are not supported."
        )
    logger.info(
        "Received event",
        pipeline_date=event.pipeline_date,
        image_count=len(event.ids),
    )

    es_client = get_client("inferrer", event.pipeline_date, es_mode)
    source = ImagesInitialDocumentSource(event, es_client)

    sinks: list[Sink] = [
        ElasticsearchSink(es_client, get_images_augmented_index_name(event))
    ]
    if INFERENCE_CONFIG.use_cache:
        sinks.extend(staging_sinks(event, INFERENCE_CONFIG))

    with ThreadPoolExecutor(max_workers=IMAGE_PARALLELISM) as pool:
        transformer = InferenceTransformer(source, pool, embedding_client())
        result = transformer.stream_to_many(*sinks)[0]

    missing_ids = sorted(set(event.ids) - transformer.processed_ids)
    if missing_ids:
        logger.warning("Initial images not found", image_ids=missing_ids)

    report = InferenceReport(
        pipeline_date=event.pipeline_date,
        processed_count=transformer.processed_count,
        augmented_count=len(result.accepted_ids) + len(result.superseded_ids),
        download_failure_count=transformer.skipped_count,
        failure_count=result.error_count,
    )
    logger.info("Inference complete", **report.model_dump(exclude_none=True))
    report.publish()

    if report.failure_count:
        raise InferenceFailedError(
            f"{report.failure_count} of {report.processed_count} images could not be "
            f"augmented, first errors: {result.errors[:5]}"
        )

    return report


def event_validator(raw_input: str) -> InferenceManagerEvent:
    data = json.loads(raw_input)
    # The state machine passes a small S3 ref ({"s3_uri": ...}) written by
    # find_work; resolve it to the full partition event. Fall back to an inline
    # event for local/CLI use.
    if isinstance(data, dict) and "s3_uri" in data:
        return pydantic_from_s3_json(InferenceManagerEvent, data["s3_uri"])
    return InferenceManagerEvent.model_validate(data)


def local_handler(parser: ArgumentParser) -> None:
    add_pipeline_event_args(
        parser,
        {
            "pipeline_date",
            "index_date_initial",
            "index_date_augmented",
            "ids",
            "graph_date",
            "es_mode",
        },
    )
    args = parser.parse_args()
    validate_es_mode_for_writes(parser, args)
    event = InferenceManagerEvent.from_argparser(args)
    handler(event, es_mode=args.es_mode)


if __name__ == "__main__":
    parser: ArgumentParser = ArgumentParser()
    parser.add_argument(
        "--use-cli",
        action="store_true",
        help="Whether to invoke the local CLI handler instead of the ECS handler.",
    )
    cli_args, _ = parser.parse_known_args()

    if cli_args.use_cli:
        local_handler(parser)
    else:
        ecs_handler(
            arg_parser=parser,
            handler=handler,
            event_validator=event_validator,
            pipeline_step="inference_manager",
        )
