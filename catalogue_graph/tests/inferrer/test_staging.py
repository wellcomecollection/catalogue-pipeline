"""Tests for the cache rows that inference tasks stage in S3."""

from datetime import UTC, datetime

from freezegun import freeze_time
from pyiceberg.io.pyarrow import schema_to_pyarrow

from core.document import Document
from inferrer.adapters import FEATURE_VECTOR_SIZE
from inferrer.cache.inference_cache import InferenceCache
from inferrer.cache.schemata import (
    FEATURES_ICEBERG_SCHEMA,
    IMAGE_PROPERTIES_ICEBERG_SCHEMA,
)
from inferrer.cache.staging import staging_s3_prefix, staging_sinks
from inferrer.config import ImageInferenceConfig
from inferrer.models import InferenceManagerEvent
from inferrer.transformer import augmented_document
from tests.inferrer.conftest import CacheTables
from tests.inferrer.factories import (
    PALETTE_V1,
    VGG16,
    inference_config,
    make_augmented_image,
    staged_files,
    staged_rows,
    thumbnail_url,
)

EVENT = InferenceManagerEvent(pipeline_date="2026-06-01", graph_date="2026-05-01")
CONFIG = inference_config(use_cache=True)
FEATURES_PREFIX = staging_s3_prefix(EVENT, "image_features")
IMAGE_PROPERTIES_PREFIX = staging_s3_prefix(EVENT, "image_properties")

INFERRED_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
WRITTEN_AT = datetime(2026, 12, 1, 12, 5, tzinfo=UTC)


def _document(image_id: str) -> Document:
    return augmented_document(make_augmented_image(image_id, INFERRED_AT))


def _stage(*image_ids: str, config: ImageInferenceConfig = CONFIG) -> None:
    """Writes one batch of the images to the staging sink of each cache table."""
    documents = [_document(image_id) for image_id in image_ids]
    for sink in staging_sinks(EVENT, config):
        sink.write(documents)


def _commit_staged(cache_tables: CacheTables) -> None:
    """Appends every staged file to its cache table."""
    for file in staged_files(FEATURES_PREFIX):
        cache_tables.features.append(file)
    for file in staged_files(IMAGE_PROPERTIES_PREFIX):
        cache_tables.image_properties.append(file)


def _hits(config: ImageInferenceConfig, *image_ids: str) -> set[str]:
    cache = InferenceCache.open(config, use_rest_api_table=False)
    return cache.hits({image_id: thumbnail_url(image_id) for image_id in image_ids})


def test_staged_rows_are_kept_per_graph_date_pipeline_date_and_table() -> None:
    assert FEATURES_PREFIX == (
        "s3://wellcomecollection-catalogue-graph/graph-2026-05-01"
        "/pipeline-2026-06-01/inferrer/staged/image_features"
    )
    assert IMAGE_PROPERTIES_PREFIX == (
        "s3://wellcomecollection-catalogue-graph/graph-2026-05-01"
        "/pipeline-2026-06-01/inferrer/staged/image_properties"
    )


@freeze_time(WRITTEN_AT)
def test_a_features_row_is_staged_for_each_image() -> None:
    _stage("a", "b")

    rows = staged_rows(FEATURES_PREFIX)

    assert [row["id"] for row in rows] == ["a", "b"]
    assert rows[0] == {
        "id": "a",
        "model_identity": VGG16,
        "features": [0.5] * FEATURE_VECTOR_SIZE,
        "thumbnail_url": thumbnail_url("a"),
        "thumbnail_sha256": "sha-a",
        "inferred_at": INFERRED_AT,
        "written_at": WRITTEN_AT,
    }


@freeze_time(WRITTEN_AT)
def test_an_image_properties_row_is_staged_for_each_image() -> None:
    _stage("a", "b")

    rows = staged_rows(IMAGE_PROPERTIES_PREFIX)

    assert [row["id"] for row in rows] == ["a", "b"]
    assert rows[0] == {
        "id": "a",
        "palette_encoder_version": PALETTE_V1,
        "palette_embedding": [0.5, 0.25],
        "average_color_hex": "#aabbcc",
        "aspect_ratio": 1.5,
        "thumbnail_url": thumbnail_url("a"),
        "thumbnail_sha256": "sha-a",
        "inferred_at": INFERRED_AT,
        "written_at": WRITTEN_AT,
    }


def test_rows_are_staged_under_the_versions_of_the_pipeline_date() -> None:
    config = ImageInferenceConfig(
        use_cache=True, model_identity="vit", palette_encoder_version="palette-v2"
    )

    _stage("a", config=config)

    (features_row,) = staged_rows(FEATURES_PREFIX)
    (image_properties_row,) = staged_rows(IMAGE_PROPERTIES_PREFIX)
    assert features_row["model_identity"] == "vit"
    assert image_properties_row["palette_encoder_version"] == "palette-v2"


def test_staged_files_have_the_schemata_of_the_cache_tables() -> None:
    _stage("a")

    (features,) = staged_files(FEATURES_PREFIX)
    (image_properties,) = staged_files(IMAGE_PROPERTIES_PREFIX)
    assert features.schema.equals(schema_to_pyarrow(FEATURES_ICEBERG_SCHEMA))
    assert image_properties.schema.equals(
        schema_to_pyarrow(IMAGE_PROPERTIES_ICEBERG_SCHEMA)
    )


def test_staged_images_are_cache_hits_once_appended_to_the_cache_tables(
    cache_tables: CacheTables,
) -> None:
    _stage("a", "b")
    _stage("c")

    _commit_staged(cache_tables)

    assert _hits(CONFIG, "a", "b", "c", "d") == {"a", "b", "c"}


def test_staged_images_are_not_hits_for_another_model(
    cache_tables: CacheTables,
) -> None:
    _stage("a")

    _commit_staged(cache_tables)

    other_model = ImageInferenceConfig(use_cache=True, model_identity="vit")
    assert _hits(other_model, "a") == set()
