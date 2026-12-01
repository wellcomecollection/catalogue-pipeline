#!/usr/bin/env python
"""Image inference manager (Python port of the Scala `inference_manager`).

Runs as an ECS task launched by the image-inferrer state machine. Given a
partition of image ids, it retrieves the `Image[Initial]` documents, downloads
the IIIF thumbnail for each, calls the three inferrer sidecars over localhost,
assembles `InferredData`, and bulk-writes `Image[Augmented]` documents to the
`images-augmented` index. An image is only indexed if every inferrer responds
(parity with the Scala "must receive all three responses" behaviour).
"""

from __future__ import annotations

import json
import os
from argparse import ArgumentParser
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import structlog
from elasticsearch import Elasticsearch

from inferrer.adapters import FEATURE_VECTOR_SIZE, INFERRERS, call_inferrer
from inferrer.aspect_ratio import aspect_ratio
from inferrer.config import ImageInferenceConfig
from inferrer.image_downloader import (
    ImageDownloadError,
    _TransientImageDownloadError,
    delete_image,
    download_image,
    file_url,
)
from inferrer.models import (
    InferenceManagerEvent,
    InferenceManagerResult,
    InitialImage,
)
from inferrer.palette import palette
from inferrer.reporting import InferenceReport
from ingestor.models.augmented.image import (
    AugmentedImage,
    AugmentedImageState,
    InferredData,
)
from utils.argparse import add_pipeline_event_args, validate_es_mode_for_writes
from utils.aws import pydantic_from_s3_json
from utils.elasticsearch import (
    ElasticsearchMode,
    generate_operations,
    get_client,
    get_images_augmented_index_name,
    get_images_initial_index_name,
    index_es_batch,
    mget_es,
)
from utils.logger import ExecutionContext, setup_logging
from utils.steps import ecs_handler
from utils.timezone import convert_datetime_to_utc_iso

logger = structlog.get_logger(__name__)

# Number of images augmented concurrently; each image fans out to the three
# inferrers, so this also drives how full the sidecars' internal batch queues get.
IMAGE_PARALLELISM = int(os.environ.get("IMAGE_PARALLELISM", "10"))
# Per-request timeout (seconds) for both image download and inferrer calls.
REQUEST_TIMEOUT = float(os.environ.get("INFERRER_REQUEST_TIMEOUT_SECONDS", "30"))
IMAGES_ROOT = os.environ.get("IMAGES_ROOT", "/data")
INFERENCE_CONFIG = ImageInferenceConfig.from_env()


class PoisonedImageError(Exception):
    """Raised when inference would produce an incomplete (poisoned) augmented doc.

    We fail the task rather than indexing a document with empty features, an
    empty palette, or a missing aspect ratio / average colour.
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


def retrieve_initial_images(
    es_client: Elasticsearch, index_name: str, ids: list[str]
) -> list[InitialImage]:
    if not ids:
        return []

    response = mget_es(es_client, index_name, ids)
    images = []
    for doc in response["docs"]:
        if doc.get("found"):
            images.append(InitialImage.model_validate(doc["_source"]))
        else:
            logger.warning(
                "Initial image not found", image_id=doc.get("_id"), index=index_name
            )
    return images


def _build_augmented(image: InitialImage, inferred: InferredData) -> AugmentedImage:
    state = AugmentedImageState(
        canonical_id=image.state.canonical_id,
        source_identifier=image.state.source_identifier,
        inferred_data=inferred,
        augmented_time=convert_datetime_to_utc_iso(datetime.now(UTC)),
    )
    return AugmentedImage(
        state=state,
        source=image.source,
        locations=image.locations,
        version=image.version,
        modified_time=image.modified_time,
    )


def _infer_in_process(image_id: str, path: Path, inferrers: frozenset[str]) -> dict:
    """Compute the named inferrers' data from the downloaded image."""
    if not inferrers:
        return {}
    image_bytes = path.read_bytes()
    result: dict = {}
    try:
        if "aspect_ratio" in inferrers:
            result["aspect_ratio"] = aspect_ratio(image_bytes)
        if "palette" in inferrers:
            result.update(palette(image_bytes))
    # Pillow raises OSError for a truncated image and a subclass for an unknown format.
    except OSError as e:
        raise PoisonedImageError(f"Image {image_id} cannot be opened") from e
    return result


def augment_image(image: InitialImage) -> AugmentedImage:
    """Download, infer, and assemble an augmented image.

    Raises if the image cannot be downloaded, any inferrer fails to respond, or
    the result would be a poisoned doc. The downloaded file is always cleaned up.
    """
    path = download_image(image, IMAGES_ROOT, REQUEST_TIMEOUT)
    try:
        partial: dict = {"features": [], "palette_embedding": []}
        url = file_url(path)
        in_process = INFERENCE_CONFIG.in_process_inferrers
        sidecars = [inf for inf in INFERRERS if inf.name not in in_process]
        with ThreadPoolExecutor(max_workers=len(sidecars)) as pool:
            for result in pool.map(
                lambda inf: call_inferrer(inf, url, REQUEST_TIMEOUT),
                sidecars,
            ):
                partial.update(result)
        partial.update(_infer_in_process(image.state.id(), path, in_process))
        inferred = InferredData(**partial)
        validate_inferred(image.state.id(), inferred)
        return _build_augmented(image, inferred)
    finally:
        delete_image(path, IMAGES_ROOT)


def handler(
    event: InferenceManagerEvent,
    execution_context: ExecutionContext | None = None,
    es_mode: ElasticsearchMode = "private",
) -> InferenceManagerResult:
    setup_logging(execution_context)

    ids = event.ids or []
    logger.info(
        "Received event",
        pipeline_date=event.pipeline_date,
        image_count=len(ids),
    )

    es_client = get_client("inferrer", event.pipeline_date, es_mode)
    initial_index = get_images_initial_index_name(event)
    augmented_index = get_images_augmented_index_name(event)

    images = retrieve_initial_images(es_client, initial_index, ids)

    # All-or-nothing, with one carve-out: an image whose asset permanently fails
    # to download (e.g. a 404) is skipped and counted, since it would otherwise
    # deterministically block every other image in the task on each retry. Any
    # transient download error, inferrer failure, or poisoned doc still fails
    # the whole task. We never index a partial/poisoned batch.
    def augment_or_skip(image: InitialImage) -> AugmentedImage | None:
        try:
            return augment_image(image)
        except _TransientImageDownloadError:
            raise
        except ImageDownloadError as e:
            logger.warning(
                "Skipping image whose asset cannot be downloaded",
                image_id=image.state.canonical_id,
                error=str(e),
            )
            return None

    with ThreadPoolExecutor(max_workers=IMAGE_PARALLELISM) as pool:
        results = list(pool.map(augment_or_skip, images))
    augmented = [a for a in results if a is not None]
    download_failure_count = len(results) - len(augmented)

    for image in augmented:
        if image.state.augmented_time is None:
            raise PoisonedImageError(
                f"augmented_time missing for image {image.get_id()}"
            )

    operations = list(generate_operations(augmented_index, augmented))
    if operations:
        _, es_errors = index_es_batch(es_client, operations)
        if es_errors:
            logger.error(
                "Bulk indexing errors encountered",
                total_errors=len(es_errors),
                first_errors=es_errors[:5],
            )
            raise RuntimeError(f"Bulk indexing failed with {len(es_errors)} error(s)")

    logger.info(
        "Inference complete",
        processed=len(images),
        augmented=len(augmented),
        download_failures=download_failure_count,
    )
    InferenceReport(
        pipeline_date=event.pipeline_date,
        augmented_count=len(augmented),
        download_failure_count=download_failure_count,
    ).publish()
    return InferenceManagerResult(
        processed=len(images),
        augmented=len(augmented),
        download_failure_count=download_failure_count,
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
