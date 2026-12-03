from datetime import datetime

from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.schema import Schema
from pyiceberg.table.sorting import SortField, SortOrder
from pyiceberg.transforms import BucketTransform, IdentityTransform
from pyiceberg.types import (
    DoubleType,
    FloatType,
    ListType,
    NestedField,
    StringType,
    TimestamptzType,
)

from core.document import Document
from inferrer.image_downloader import get_thumbnail_url
from ingestor.models.augmented.image import AugmentedImage

# A table keeps the bucket count it was created with.
ID_BUCKET_COUNT = 16
ID_BUCKET_FIELD = "id_bucket"

FEATURES_VERSION_COLUMN = "model_identity"
IMAGE_PROPERTIES_VERSION_COLUMN = "palette_encoder_version"

# The latest row of an image within one version has the highest of these.
CACHE_LATEST_ROW_ORDER = ("inferred_at", "written_at")

# One row per inferred feature vector. The vector length depends on the model.
FEATURES_ICEBERG_SCHEMA = Schema(
    NestedField(field_id=1, name="id", field_type=StringType(), required=True),
    NestedField(
        field_id=2, name="model_identity", field_type=StringType(), required=True
    ),
    NestedField(
        field_id=3,
        name="features",
        field_type=ListType(
            element_id=8, element_type=FloatType(), element_required=True
        ),
        required=True,
    ),
    NestedField(
        field_id=4, name="thumbnail_url", field_type=StringType(), required=True
    ),
    NestedField(
        field_id=5, name="thumbnail_sha256", field_type=StringType(), required=True
    ),
    NestedField(
        field_id=6, name="inferred_at", field_type=TimestamptzType(), required=True
    ),
    NestedField(
        field_id=7, name="written_at", field_type=TimestamptzType(), required=True
    ),
)

# One row per set of properties computed from an image's thumbnail.
IMAGE_PROPERTIES_ICEBERG_SCHEMA = Schema(
    NestedField(field_id=1, name="id", field_type=StringType(), required=True),
    NestedField(
        field_id=2,
        name="palette_encoder_version",
        field_type=StringType(),
        required=True,
    ),
    NestedField(
        field_id=3,
        name="palette_embedding",
        field_type=ListType(
            element_id=10, element_type=FloatType(), element_required=True
        ),
        required=True,
    ),
    NestedField(
        field_id=4, name="average_color_hex", field_type=StringType(), required=True
    ),
    NestedField(
        field_id=5, name="aspect_ratio", field_type=DoubleType(), required=True
    ),
    NestedField(
        field_id=6, name="thumbnail_url", field_type=StringType(), required=True
    ),
    NestedField(
        field_id=7, name="thumbnail_sha256", field_type=StringType(), required=True
    ),
    NestedField(
        field_id=8, name="inferred_at", field_type=TimestamptzType(), required=True
    ),
    NestedField(
        field_id=9, name="written_at", field_type=TimestamptzType(), required=True
    ),
)


def partition_spec(version_column: str) -> PartitionSpec:
    """A spec that partitions by the version column, then by a bucket of the image id."""
    return PartitionSpec(
        PartitionField(
            source_id=2,
            field_id=1000,
            transform=IdentityTransform(),
            name=version_column,
        ),
        PartitionField(
            source_id=1,
            field_id=1001,
            transform=BucketTransform(ID_BUCKET_COUNT),
            name=ID_BUCKET_FIELD,
        ),
    )


FEATURES_PARTITION_SPEC = partition_spec(FEATURES_VERSION_COLUMN)
IMAGE_PROPERTIES_PARTITION_SPEC = partition_spec(IMAGE_PROPERTIES_VERSION_COLUMN)

CACHE_SORT_ORDER = SortOrder(SortField(source_id=1, transform=IdentityTransform()))

_bucket_of = BucketTransform(ID_BUCKET_COUNT).transform(StringType())


def id_bucket(image_id: str) -> int:
    """The bucket of the cache tables that an image id falls in."""
    bucket = _bucket_of(image_id)
    assert bucket is not None
    return bucket


def features_row(document: Document, written_at: datetime, model_identity: str) -> dict:
    """A features table row for one augmented image document."""
    image = AugmentedImage.model_validate(document.body)
    return {
        "id": image.state.canonical_id,
        "model_identity": model_identity,
        "features": image.state.inferred_data.features,
        "thumbnail_url": get_thumbnail_url(image),
        "thumbnail_sha256": image.state.thumbnail_sha256,
        "inferred_at": image.state.inferred_time,
        "written_at": written_at,
    }


def image_properties_row(
    document: Document, written_at: datetime, palette_encoder_version: str
) -> dict:
    """An image properties table row for one augmented image document."""
    image = AugmentedImage.model_validate(document.body)
    inferred_data = image.state.inferred_data
    return {
        "id": image.state.canonical_id,
        "palette_encoder_version": palette_encoder_version,
        "palette_embedding": inferred_data.palette_embedding,
        "average_color_hex": inferred_data.average_color_hex,
        "aspect_ratio": inferred_data.aspect_ratio,
        "thumbnail_url": get_thumbnail_url(image),
        "thumbnail_sha256": image.state.thumbnail_sha256,
        "inferred_at": image.state.inferred_time,
        "written_at": written_at,
    }
