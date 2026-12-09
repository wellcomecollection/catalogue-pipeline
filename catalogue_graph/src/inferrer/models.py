"""Models for the image inference manager and its find-work step."""

from __future__ import annotations

from pathlib import PurePosixPath

from pydantic import AwareDatetime, BaseModel

import config
from ingestor.models.augmented.image import BaseImage, InferredData
from models.events import BasePipelineEvent
from models.find_work import FindWorkEvent as BaseFindWorkEvent
from models.find_work import FindWorkRefsResult as BaseFindWorkRefsResult
from models.find_work import PartitionRef

DEFAULT_PARTITION_SIZE = 300
DEFAULT_COPY_PARTITION_SIZE = 2000


class InitialImage(BaseImage):
    """A document of the images-initial index."""


class InferenceManagerEvent(BasePipelineEvent):
    """A partition of image ids for one inference task to augment."""


class CacheSnapshotIds(BaseModel):
    """A snapshot of each inference cache table."""

    features: int
    image_properties: int


class CachedInference(BaseModel):
    """The inferred data the cache holds for one image, with the thumbnail it was
    inferred from."""

    inferred_data: InferredData
    thumbnail_url: str
    thumbnail_sha256: str
    inferred_time: AwareDatetime


class CopyFromCacheEvent(BasePipelineEvent):
    """A partition of cached image ids for one copy task to augment from the cache."""

    # The snapshots find work read. Without them, the tables' current snapshots are read.
    cache_snapshot_ids: CacheSnapshotIds | None = None


class CommitCacheEvent(BasePipelineEvent):
    """The pipeline date whose staged rows a commit step appends to the cache."""


class FindWorkEvent(BaseFindWorkEvent):
    """The images for a find-work run to partition: a time window, ids or all of them."""

    partition_size: int = DEFAULT_PARTITION_SIZE
    copy_partition_size: int = DEFAULT_COPY_PARTITION_SIZE

    @property
    def s3_service_prefix_parts(self) -> list[str]:
        return [config.INFERRER_S3_PREFIX, "find_work"]

    def copy_partition_s3_uri(self, index: int) -> str:
        bucket = config.CATALOGUE_GRAPH_S3_BUCKET
        prefix = PurePosixPath(*self.s3_prefix_parts)
        return f"s3://{bucket}/{prefix}/copy-partition-{index}.json"


class FindWorkResult(BaseModel):
    # Images to infer. With the cache in use, these are the cache misses.
    partitions: list[InferenceManagerEvent]
    # Images whose inferred data is copied from the cache.
    copy_partitions: list[CopyFromCacheEvent] = []


class FindWorkRefsResult(BaseFindWorkRefsResult):
    copy_partitions: list[PartitionRef] = []
