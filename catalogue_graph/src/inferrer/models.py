"""Models for the image inference manager and its work-discovery step.

These mirror the Scala `inference_manager` data model and the catalogue
`internal_model` image lifecycle:

    Image[Initial]  --(inferrer)-->  Image[Augmented]

The read model (`InitialImage`) is parsed from the `images-initial` index; the
write path reuses `ingestor.models.augmented.image.AugmentedImage` (which now
carries an optional `state.augmentedTime`) to serialise into `images-augmented`,
rather than maintaining a parallel write model here.
"""

from __future__ import annotations

from pathlib import PurePosixPath

from pydantic import BaseModel

import config
from ingestor.models.augmented.image import BaseImage
from models.events import BasePipelineEvent
from models.find_work import FindWorkEvent as BaseFindWorkEvent
from models.find_work import FindWorkRefsResult as BaseFindWorkRefsResult
from models.find_work import PartitionRef

DEFAULT_PARTITION_SIZE = 300
DEFAULT_COPY_PARTITION_SIZE = 2000


# --- Read model: a document from the `images-initial` index ---------------- #


class InitialImage(BaseImage):
    pass


# --- Step events ----------------------------------------------------------- #


class InferenceManagerEvent(BasePipelineEvent):
    """Input for a single inference task: a partition of image ids to augment.

    Inherits `ids` / `window` / `pipeline_date` / `index_dates` from
    `BasePipelineEvent`; an inference task is normally invoked in `ids` mode with
    a partition produced by the find-work step.
    """


class CacheSnapshotIds(BaseModel):
    """A snapshot of each inference cache table."""

    features: int
    image_properties: int


class CopyFromCacheEvent(BasePipelineEvent):
    """Input for a single copy task: ids of images in one id bucket of the inference
    cache, and the snapshots that hold their rows."""

    cache_snapshot_ids: CacheSnapshotIds


class FindWorkEvent(BaseFindWorkEvent):
    """Input for the work-discovery step: a time window (or ids/full)."""

    partition_size: int = DEFAULT_PARTITION_SIZE
    copy_partition_size: int = DEFAULT_COPY_PARTITION_SIZE

    @property
    def s3_service_prefix_parts(self) -> list[str]:
        return [config.INFERRER_S3_PREFIX, "find_work"]

    def copy_partition_s3_uri(self, index: int) -> str:
        bucket = config.CATALOGUE_GRAPH_S3_BUCKET
        prefix = PurePosixPath(*self.s3_prefix_parts)
        return f"s3://{bucket}/{prefix}/copy-partition-{index}.json"


# --- Step results ---------------------------------------------------------- #


class InferenceManagerResult(BaseModel):
    # Only returned when no image failed. A permanently undownloadable asset is
    # skipped and counted, so processed = augmented + download_failure_count.
    processed: int
    augmented: int
    download_failure_count: int = 0


class FindWorkResult(BaseModel):
    # Images to infer. With the cache in use, these are the cache misses.
    partitions: list[InferenceManagerEvent]
    # Images whose inferred data is copied from the cache.
    copy_partitions: list[CopyFromCacheEvent] = []


class FindWorkRefsResult(BaseFindWorkRefsResult):
    copy_partitions: list[PartitionRef] = []
