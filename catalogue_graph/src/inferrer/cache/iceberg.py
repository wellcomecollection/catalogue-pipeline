"""The inference cache Iceberg tables, which every pipeline date shares."""

import os
from typing import Any

from adapters.utils.iceberg import (
    IcebergTableBuilder,
    LocalIcebergTableConfig,
    RestApiIcebergTableConfig,
)
from inferrer.cache.schemata import (
    CACHE_SORT_ORDER,
    FEATURES_ICEBERG_SCHEMA,
    FEATURES_PARTITION_SPEC,
    IMAGE_PROPERTIES_ICEBERG_SCHEMA,
    IMAGE_PROPERTIES_PARTITION_SPEC,
)

REST_API_SETTINGS = {
    "namespace": os.getenv("INFERENCE_CACHE_NAMESPACE", "wellcomecollection_catalogue"),
    "s3_tables_bucket": os.getenv(
        "S3_TABLES_BUCKET", "wellcomecollection-platform-catalogue-pipeline"
    ),
    "region": os.getenv("AWS_REGION", "eu-west-1"),
    "account_id": os.getenv("AWS_ACCOUNT_ID"),
}
LOCAL_SETTINGS = {
    "namespace": os.getenv("LOCAL_INFERENCE_CACHE_NAMESPACE", "inference_cache"),
    "db_name": os.getenv("LOCAL_DB_NAME", "inference_cache_catalog"),
}

FEATURES_SETTINGS: dict[str, Any] = {
    "table_name": os.getenv("IMAGE_FEATURES_TABLE_NAME", "image_features"),
    "iceberg_schema": FEATURES_ICEBERG_SCHEMA,
    "partition_spec": FEATURES_PARTITION_SPEC,
    "sort_order": CACHE_SORT_ORDER,
}
IMAGE_PROPERTIES_SETTINGS: dict[str, Any] = {
    "table_name": os.getenv("IMAGE_PROPERTIES_TABLE_NAME", "image_properties"),
    "iceberg_schema": IMAGE_PROPERTIES_ICEBERG_SCHEMA,
    "partition_spec": IMAGE_PROPERTIES_PARTITION_SPEC,
    "sort_order": CACHE_SORT_ORDER,
}

FEATURES_TABLE = IcebergTableBuilder(
    local=LocalIcebergTableConfig.model_validate(FEATURES_SETTINGS | LOCAL_SETTINGS),
    rest_api=RestApiIcebergTableConfig.model_validate(
        FEATURES_SETTINGS | REST_API_SETTINGS
    ),
)

IMAGE_PROPERTIES_TABLE = IcebergTableBuilder(
    local=LocalIcebergTableConfig.model_validate(
        IMAGE_PROPERTIES_SETTINGS | LOCAL_SETTINGS
    ),
    rest_api=RestApiIcebergTableConfig.model_validate(
        IMAGE_PROPERTIES_SETTINGS | REST_API_SETTINGS
    ),
)
