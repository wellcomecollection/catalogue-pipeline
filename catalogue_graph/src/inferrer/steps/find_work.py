#!/usr/bin/env python
"""Work-discovery step for the image-inferrer state machine.

Runs as a Lambda invoked at the start of each scheduled state-machine execution.
Given a time window (or ids/full scope), it queries the `images-initial` index
for the ids of images modified within the window and partitions them into chunks,
one per downstream inference task (fanned out by the state machine's Map state).

When the pipeline date uses the inference cache, the images whose inferred data
is already cached go into copy partitions, and only the rest are partitioned for
inference.
"""

from __future__ import annotations

import os
import typing
from argparse import ArgumentParser
from collections import defaultdict
from collections.abc import Mapping
from itertools import batched

import structlog
from pyiceberg.exceptions import NoSuchTableError

from core.find_work import (
    normalise_lambda_input,
    plan_partitions,
    write_partitions_to_s3,
)
from core.work_source import WorkSource
from inferrer.cache.inference_cache import InferenceCache
from inferrer.cache.schemata import id_bucket
from inferrer.config import ImageInferenceConfig
from inferrer.models import (
    DEFAULT_PARTITION_SIZE,
    CacheSnapshotIds,
    CopyFromCacheEvent,
    FindWorkEvent,
    FindWorkRefsResult,
    FindWorkResult,
    InferenceManagerEvent,
)
from inferrer.reporting import FindWorkCacheReport
from inferrer.source import ImagesInitialSource, ImagesInitialThumbnailSource
from utils.argparse import add_pipeline_event_args
from utils.elasticsearch import (
    ElasticsearchMode,
    get_client,
)
from utils.logger import ExecutionContext, get_trace_id, setup_logging

logger = structlog.get_logger(__name__)


def _copy_partitions(
    event: FindWorkEvent, hits: set[str], cache_snapshot_ids: CacheSnapshotIds
) -> list[CopyFromCacheEvent]:
    """Copy events for the cached images, each holding ids of one id bucket."""
    ids_by_bucket: dict[int, list[str]] = defaultdict(list)
    for image_id in sorted(hits):
        ids_by_bucket[id_bucket(image_id)].append(image_id)

    partitions = []
    for bucket in sorted(ids_by_bucket):
        for chunk in batched(ids_by_bucket[bucket], event.copy_partition_size):
            partitions.append(
                CopyFromCacheEvent(
                    ids=list(chunk),
                    pipeline_date=event.pipeline_date,
                    index_dates=event.index_dates,
                    graph_date=event.graph_date,
                    cache_snapshot_ids=cache_snapshot_ids,
                )
            )
    return partitions


def _open_cache(
    inference_config: ImageInferenceConfig, use_rest_api_table: bool
) -> InferenceCache | None:
    """The cache at its current snapshots. Returns None if a table does not exist yet."""
    try:
        return InferenceCache.open(inference_config, use_rest_api_table)
    except NoSuchTableError:
        logger.warning("Inference cache tables do not exist yet")
        return None


def _split_by_cache(
    event: FindWorkEvent,
    thumbnail_urls: Mapping[str, str | None],
    inference_config: ImageInferenceConfig,
    use_rest_api_table: bool,
) -> tuple[list[str], list[CopyFromCacheEvent]]:
    """The ids of the images to infer, and copy events for the cached ones."""
    hits: set[str] = set()
    copy_partitions: list[CopyFromCacheEvent] = []
    # An empty window does not read the cache.
    cache = None
    if thumbnail_urls:
        cache = _open_cache(inference_config, use_rest_api_table)
    if cache is not None:
        hits = cache.hits(thumbnail_urls)
        if hits:
            snapshot_ids = cache.snapshot_ids
            # A table with a matching row has a snapshot.
            assert snapshot_ids is not None
            copy_partitions = _copy_partitions(event, hits, snapshot_ids)

    misses = [image_id for image_id in thumbnail_urls if image_id not in hits]
    logger.info(
        "Split images by inference cache",
        cache_hit_count=len(hits),
        cache_miss_count=len(misses),
        copy_partition_count=len(copy_partitions),
    )
    FindWorkCacheReport(
        window=event.window,
        pipeline_date=event.pipeline_date,
        cache_hit_count=len(hits),
        cache_miss_count=len(misses),
    ).publish()
    return misses, copy_partitions


def handler(
    event: FindWorkEvent,
    execution_context: ExecutionContext | None = None,
    es_mode: ElasticsearchMode = "private",
    inference_config: ImageInferenceConfig | None = None,
    use_rest_api_table: bool = True,
) -> FindWorkResult:
    setup_logging(execution_context)
    if inference_config is None:
        inference_config = ImageInferenceConfig.from_env()

    es_client = get_client("inferrer", event.pipeline_date, es_mode)

    copy_partitions: list[CopyFromCacheEvent] = []
    if inference_config.use_cache:
        thumbnail_source = ImagesInitialThumbnailSource(event, es_client)
        thumbnail_urls = dict(thumbnail_source.stream_raw())
        ids, copy_partitions = _split_by_cache(
            event, thumbnail_urls, inference_config, use_rest_api_table
        )
    else:
        source: WorkSource = ImagesInitialSource(event, es_client)
        ids = list(source.stream_ids())
    partitions = plan_partitions(
        ids,
        event.partition_size,
        lambda chunk, _: InferenceManagerEvent(
            ids=chunk,
            pipeline_date=event.pipeline_date,
            index_dates=event.index_dates,
            graph_date=event.graph_date,
        ),
    )

    logger.info(
        "Found work",
        mode=event.mode_label,
        image_count=len(ids),
        partition_count=len(partitions),
        partition_size=event.partition_size,
    )
    return FindWorkResult(partitions=partitions, copy_partitions=copy_partitions)


def lambda_handler(event: dict, context: typing.Any) -> dict[str, typing.Any]:
    # Scope comes from the invocation (scheduled_time or replay input); the
    # deployment-identity fields come from the environment.
    parsed_event = FindWorkEvent(
        **normalise_lambda_input(
            event,
            defaults={
                "pipeline_date": os.environ.get("PIPELINE_DATE"),
                "graph_date": os.environ.get("GRAPH_DATE"),
                "index_dates": {
                    "initial": os.environ.get("INDEX_DATE_INITIAL"),
                    "augmented": os.environ.get("INDEX_DATE_AUGMENTED"),
                },
            },
        )
    )
    execution_context = ExecutionContext(
        trace_id=get_trace_id(context),
        pipeline_step="inference_find_work",
    )
    result = handler(parsed_event, execution_context)

    # Hand the partitions off via S3 (pass-by-reference) so the Map's inline
    # payload stays small regardless of how many images the window matched.
    refs = write_partitions_to_s3(
        result.partitions,
        [len(p.ids or []) for p in result.partitions],
        parsed_event.partition_s3_uri,
    )
    copy_refs = []
    if result.copy_partitions:
        copy_refs = write_partitions_to_s3(
            result.copy_partitions,
            [len(p.ids or []) for p in result.copy_partitions],
            parsed_event.copy_partition_s3_uri,
        )
    return FindWorkRefsResult(partitions=refs, copy_partitions=copy_refs).model_dump(
        mode="json"
    )


def local_handler(parser: ArgumentParser) -> None:
    add_pipeline_event_args(
        parser,
        {
            "pipeline_date",
            "index_date_initial",
            "index_date_augmented",
            "window",
            "ids",
            "graph_date",
            "es_mode",
        },
    )
    parser.add_argument(
        "--partition-size",
        type=int,
        default=DEFAULT_PARTITION_SIZE,
        help="Number of image ids per downstream inference task.",
    )
    parser.add_argument(
        "--use-rest-api-table",
        action="store_true",
        help="Read the inference cache from S3 Tables, not the local catalogue.",
    )
    args = parser.parse_args()
    event = FindWorkEvent.from_argparser(args)
    result = handler(
        event, es_mode=args.es_mode, use_rest_api_table=args.use_rest_api_table
    )
    print(result.model_dump_json())


if __name__ == "__main__":
    main_parser: ArgumentParser = ArgumentParser()
    local_handler(main_parser)
