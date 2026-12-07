#!/usr/bin/env python
"""Image inference manager (Python port of the Scala `inference_manager`).

Runs as an ECS task launched by the image-inferrer state machine. Given a
partition of image ids, it reads the `Image[Initial]` documents, downloads
the IIIF thumbnail for each, calls the inferrer sidecars over localhost and
computes the palette and aspect ratio itself where the pipeline date is set to,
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
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import structlog
from PIL import Image

from core.sinks import ElasticsearchSink, Sink
from inferrer.adapters import FEATURE_VECTOR_SIZE, call_inferrer
from inferrer.aspect_ratio import aspect_ratio
from inferrer.cache.staging import staging_sinks
from inferrer.config import ImageInferenceConfig
from inferrer.image_downloader import (
    delete_image,
    download_image,
    save_image,
)
from inferrer.models import (
    InferenceManagerEvent,
    InferenceManagerResult,
    InitialImage,
)
from inferrer.palette import palette
from inferrer.reporting import InferenceReport
from inferrer.source import ImagesInitialDocumentSource
from inferrer.transformer import ImageInferenceTransformer
from ingestor.models.augmented.image import (
    AugmentedImage,
    AugmentedImageState,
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
from utils.timezone import convert_datetime_to_utc_iso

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
    if len(inferred.features) != FEATURE_VECTOR_SIZE:
        problems.append(
            f"feature vector has {len(inferred.features)} dimensions, "
            f"expected {FEATURE_VECTOR_SIZE}"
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


def _build_augmented(
    image: InitialImage, inferred: InferredData, thumbnail_sha256: str
) -> AugmentedImage:
    now = datetime.now(UTC)
    state = AugmentedImageState(
        canonical_id=image.state.canonical_id,
        source_identifier=image.state.source_identifier,
        inferred_data=inferred,
        augmented_time=convert_datetime_to_utc_iso(now),
        thumbnail_sha256=thumbnail_sha256,
        inferred_time=now,
    )
    return AugmentedImage(
        state=state,
        source=image.source,
        locations=image.locations,
        version=image.version,
        modified_time=image.modified_time,
    )


def _infer_in_process(image_id: str, image_bytes: bytes) -> dict:
    """Compute the data of the inferrers the manager runs itself from the downloaded image."""
    config = INFERENCE_CONFIG
    result: dict = {}
    try:
        if config.aspect_ratio_in_process:
            result["aspect_ratio"] = aspect_ratio(image_bytes)
        if config.palette_in_process:
            result.update(palette(image_bytes))
    # Pillow raises OSError for a truncated image and a subclass for an unknown format.
    except (OSError, Image.DecompressionBombError) as e:
        raise PoisonedImageError(f"Image {image_id} cannot be read") from e
    return result


def augment_image(image: InitialImage) -> AugmentedImage:
    """Download, infer, and assemble an augmented image.

    Raises if the image cannot be downloaded, any inferrer fails to respond, or
    the result would be a poisoned doc. The downloaded file is always cleaned up.
    """
    image_bytes = download_image(image, REQUEST_TIMEOUT)
    path = save_image(image, image_bytes, IMAGES_ROOT)
    try:
        partial: dict = {"features": [], "palette_embedding": []}
        url = path.as_uri()
        sidecars = INFERENCE_CONFIG.sidecars
        with ThreadPoolExecutor(max_workers=len(sidecars)) as pool:
            for result in pool.map(
                lambda inf: call_inferrer(inf, url, REQUEST_TIMEOUT),
                sidecars,
            ):
                partial.update(result)
        partial.update(_infer_in_process(image.state.id(), image_bytes))
        inferred = InferredData(**partial)
        validate_inferred(image.state.id(), inferred)
        thumbnail_sha256 = hashlib.sha256(image_bytes).hexdigest()
        return _build_augmented(image, inferred, thumbnail_sha256)
    finally:
        delete_image(path, IMAGES_ROOT)


def handler(
    event: InferenceManagerEvent,
    execution_context: ExecutionContext | None = None,
    es_mode: ElasticsearchMode = "private",
) -> InferenceManagerResult:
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
        transformer = ImageInferenceTransformer(source, pool, augment_image)
        result = transformer.stream_to_many(*sinks)[0]

    augmented_count = len(result.accepted_ids) + len(result.superseded_ids)
    failure_count = len(result.errors)
    logger.info(
        "Inference complete",
        processed=transformer.processed_count,
        augmented=augmented_count,
        download_failures=transformer.download_failure_count,
        failures=failure_count,
    )
    InferenceReport(
        pipeline_date=event.pipeline_date,
        augmented_count=augmented_count,
        download_failure_count=transformer.download_failure_count,
        failure_count=failure_count,
    ).publish()

    if failure_count:
        raise InferenceFailedError(
            f"{failure_count} of {transformer.processed_count} images could not be "
            f"augmented, first errors: {result.errors[:5]}"
        )

    return InferenceManagerResult(
        processed=transformer.processed_count,
        augmented=augmented_count,
        download_failure_count=transformer.download_failure_count,
    )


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
