#!/usr/bin/env python
"""Copy step of the image-inferrer state machine.

Runs as a Lambda, once for each copy partition from find work. A partition
holds the ids of images whose inferred data is in the inference cache.

For each image, the step combines its `images-initial` document with its cached
data and writes the result to `images-augmented`.

An image whose thumbnail URL has changed since find work ran is skipped. The
step fails if any image has no cached data or cannot be indexed.
"""

from __future__ import annotations

import typing
from argparse import ArgumentParser
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

import structlog

from core.sinks import ElasticsearchSink
from core.source import BaseSource
from inferrer.cache.inference_cache import InferenceCache
from inferrer.config import ImageInferenceConfig
from inferrer.image_downloader import get_thumbnail_url
from inferrer.models import CachedInference, CopyFromCacheEvent, InitialImage
from inferrer.reporting import CopyFromCacheReport
from inferrer.source import ImagesInitialDocumentSource
from inferrer.transformer import (
    ImageAugmentationTransformer,
    SkipImage,
    build_augmented,
)
from ingestor.models.augmented.image import AugmentedImage
from utils.argparse import add_pipeline_event_args, validate_es_mode_for_writes
from utils.aws import pydantic_from_s3_json
from utils.elasticsearch import (
    ElasticsearchMode,
    get_client,
    get_images_augmented_index_name,
)
from utils.logger import ExecutionContext, get_trace_id, setup_logging

logger = structlog.get_logger(__name__)


class CopyFromCacheFailedError(Exception):
    """Raised after every batch is written, when any image in the partition failed."""


class MissingCachedRowError(Exception):
    """Raised for an image without a row in both cache tables for the same thumbnail URL."""


def augment_from_cache(
    image: InitialImage, cached: Mapping[str, CachedInference]
) -> AugmentedImage:
    """An initial image with its cached inferred data. Raises SkipImage if the
    image's thumbnail URL is not the one the data was inferred from."""
    image_id = image.state.id()
    inference = cached.get(image_id)
    if inference is None:
        raise MissingCachedRowError(
            f"Image {image_id} does not have a row in both cache tables "
            "for the same thumbnail URL"
        )
    # The image changed after find work ran. The window that holds the change
    # selects it again, as a cache miss.
    if inference.thumbnail_url != get_thumbnail_url(image):
        raise SkipImage(f"Thumbnail URL is not the cached {inference.thumbnail_url}")
    return build_augmented(
        image,
        inference.inferred_data,
        inference.thumbnail_sha256,
        inference.inferred_time,
    )


class CacheCopyTransformer(ImageAugmentationTransformer):
    """Augments each image with its cached inferred data."""

    def __init__(
        self,
        source: BaseSource,
        pool: ThreadPoolExecutor,
        cached: Mapping[str, CachedInference],
    ):
        super().__init__(source, pool)
        self.cached = cached

    def augment(self, image: InitialImage) -> AugmentedImage:
        return augment_from_cache(image, self.cached)


def handler(
    event: CopyFromCacheEvent,
    execution_context: ExecutionContext | None = None,
    es_mode: ElasticsearchMode = "private",
    inference_config: ImageInferenceConfig | None = None,
    use_rest_api_table: bool = True,
) -> CopyFromCacheReport:
    setup_logging(execution_context)
    if inference_config is None:
        inference_config = ImageInferenceConfig.from_env()

    # Without ids, the source would read every image in the event's window, or
    # the whole index.
    if not event.ids:
        raise ValueError(
            "The copy step only supports ids mode. "
            "Window and full mode are not supported."
        )
    logger.info(
        "Received event",
        pipeline_date=event.pipeline_date,
        image_count=len(event.ids),
    )

    cache = InferenceCache.open(
        inference_config, use_rest_api_table, event.cache_snapshot_ids
    )
    cached = cache.read(event.ids)

    es_client = get_client("inferrer", event.pipeline_date, es_mode)
    source = ImagesInitialDocumentSource(event, es_client)
    sink = ElasticsearchSink(es_client, get_images_augmented_index_name(event))

    # A copy only reads its cached rows, so the images are copied one at a time.
    with ThreadPoolExecutor(max_workers=1) as pool:
        transformer = CacheCopyTransformer(source, pool, cached)
        result = transformer.stream_to(sink)

    missing_ids = sorted(set(event.ids) - transformer.processed_ids)
    if missing_ids:
        logger.warning("Initial images not found", image_ids=missing_ids)

    report = CopyFromCacheReport(
        pipeline_date=event.pipeline_date,
        processed_count=transformer.processed_count,
        copied_count=len(result.accepted_ids) + len(result.superseded_ids),
        changed_thumbnail_count=transformer.skipped_count,
        failure_count=result.error_count,
    )
    logger.info("Copy from cache complete", **report.model_dump(exclude_none=True))
    report.publish()

    if report.failure_count:
        raise CopyFromCacheFailedError(
            f"{report.failure_count} of {report.processed_count} images could not be "
            f"copied from the cache, first errors: {result.errors[:5]}"
        )

    return report


def lambda_handler(event: dict, context: typing.Any) -> dict[str, typing.Any]:
    # The state machine passes the S3 ref of a copy partition that find work wrote.
    parsed_event = pydantic_from_s3_json(CopyFromCacheEvent, event["s3_uri"])
    execution_context = ExecutionContext(
        trace_id=get_trace_id(context),
        pipeline_step="inference_cache_copy",
    )
    return handler(parsed_event, execution_context).model_dump(mode="json")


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
    parser.add_argument(
        "--use-rest-api-table",
        action="store_true",
        help="Read the inference cache from S3 Tables, not the local catalogue.",
    )
    args = parser.parse_args()
    validate_es_mode_for_writes(parser, args)

    event = CopyFromCacheEvent.from_argparser(args)
    result = handler(
        event, es_mode=args.es_mode, use_rest_api_table=args.use_rest_api_table
    )
    print(result.model_dump_json())


if __name__ == "__main__":
    main_parser: ArgumentParser = ArgumentParser()
    local_handler(main_parser)
