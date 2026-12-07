"""Staged rows that inference tasks write for the commit step to append to the cache tables."""

from functools import partial

from pyiceberg.io.pyarrow import schema_to_pyarrow

import config
from core.sinks import S3ParquetSink
from inferrer.cache.iceberg import FEATURES_SETTINGS, IMAGE_PROPERTIES_SETTINGS
from inferrer.cache.schemata import (
    FEATURES_ICEBERG_SCHEMA,
    IMAGE_PROPERTIES_ICEBERG_SCHEMA,
    features_row,
    image_properties_row,
)
from inferrer.config import ImageInferenceConfig
from models.events import BasePipelineEvent


def staging_key_prefix(event: BasePipelineEvent, table_name: str) -> str:
    """The key prefix of a pipeline date's staged rows for one cache table."""
    return (
        f"graph-{event.graph_date}/pipeline-{event.pipeline_date}"
        f"/{config.INFERRER_S3_PREFIX}/staged/{table_name}"
    )


def staging_s3_prefix(event: BasePipelineEvent, table_name: str) -> str:
    """The S3 URI of that prefix."""
    key_prefix = staging_key_prefix(event, table_name)
    return f"s3://{config.CATALOGUE_GRAPH_S3_BUCKET}/{key_prefix}"


def staging_sinks(
    event: BasePipelineEvent, inference_config: ImageInferenceConfig
) -> list[S3ParquetSink]:
    """A sink for each cache table, writing rows of augmented image documents."""
    return [
        S3ParquetSink(
            staging_s3_prefix(event, FEATURES_SETTINGS["table_name"]),
            schema_to_pyarrow(FEATURES_ICEBERG_SCHEMA),
            partial(features_row, model_identity=inference_config.model_identity),
        ),
        S3ParquetSink(
            staging_s3_prefix(event, IMAGE_PROPERTIES_SETTINGS["table_name"]),
            schema_to_pyarrow(IMAGE_PROPERTIES_ICEBERG_SCHEMA),
            partial(
                image_properties_row,
                palette_encoder_version=inference_config.palette_encoder_version,
            ),
        ),
    ]
