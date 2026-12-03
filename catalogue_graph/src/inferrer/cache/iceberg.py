"""The inference cache Iceberg tables, which every pipeline date shares."""

import os

from pyiceberg.table import Table as IcebergTable

from adapters.utils.iceberg import (
    IcebergTableConfig,
    LocalIcebergTableConfig,
    RestApiIcebergTableConfig,
    SharedIcebergTableConfig,
    get_local_table,
    get_rest_api_table,
)
from inferrer.cache.schemata import (
    CACHE_SORT_ORDER,
    FEATURES_ICEBERG_SCHEMA,
    FEATURES_PARTITION_SPEC,
    IMAGE_PROPERTIES_ICEBERG_SCHEMA,
    IMAGE_PROPERTIES_PARTITION_SPEC,
)

NAMESPACE = os.getenv("INFERENCE_CACHE_NAMESPACE", "wellcomecollection_catalogue")

REST_API_SETTINGS = {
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

FEATURES_ICEBERG_CONFIG = SharedIcebergTableConfig(
    table_name=os.getenv("IMAGE_FEATURES_TABLE_NAME", "image_features"),
    namespace=NAMESPACE,
    iceberg_schema=FEATURES_ICEBERG_SCHEMA,
    partition_spec=FEATURES_PARTITION_SPEC,
    sort_order=CACHE_SORT_ORDER,
)

FEATURES_REST_API_ICEBERG_CONFIG = RestApiIcebergTableConfig.model_validate(
    dict(FEATURES_ICEBERG_CONFIG) | REST_API_SETTINGS
)

FEATURES_LOCAL_ICEBERG_CONFIG = LocalIcebergTableConfig.model_validate(
    dict(FEATURES_ICEBERG_CONFIG) | LOCAL_SETTINGS
)

IMAGE_PROPERTIES_ICEBERG_CONFIG = SharedIcebergTableConfig(
    table_name=os.getenv("IMAGE_PROPERTIES_TABLE_NAME", "image_properties"),
    namespace=NAMESPACE,
    iceberg_schema=IMAGE_PROPERTIES_ICEBERG_SCHEMA,
    partition_spec=IMAGE_PROPERTIES_PARTITION_SPEC,
    sort_order=CACHE_SORT_ORDER,
)

IMAGE_PROPERTIES_REST_API_ICEBERG_CONFIG = RestApiIcebergTableConfig.model_validate(
    dict(IMAGE_PROPERTIES_ICEBERG_CONFIG) | REST_API_SETTINGS
)

IMAGE_PROPERTIES_LOCAL_ICEBERG_CONFIG = LocalIcebergTableConfig.model_validate(
    dict(IMAGE_PROPERTIES_ICEBERG_CONFIG) | LOCAL_SETTINGS
)


def get_iceberg_table(
    config: IcebergTableConfig, create_if_not_exists: bool = False
) -> IcebergTable:
    if isinstance(config, RestApiIcebergTableConfig):
        return get_rest_api_table(config, create_if_not_exists)

    return get_local_table(config, create_if_not_exists)
