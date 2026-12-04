"""The works_identified Iceberg table that identified works are appended to."""

import os

from adapters.utils.iceberg import (
    IcebergTableBuilder,
    LocalIcebergTableConfig,
    RestApiIcebergTableConfig,
)
from id_minter.schemata import (
    WORKS_IDENTIFIED_ICEBERG_SCHEMA,
    WORKS_IDENTIFIED_SORT_ORDER,
)

AWS_REGION = os.getenv("AWS_REGION", "eu-west-1")
AWS_ACCOUNT_ID = os.getenv("AWS_ACCOUNT_ID")

REST_API_ICEBERG_CONFIG = RestApiIcebergTableConfig(
    table_name=os.getenv("WORKS_IDENTIFIED_TABLE_NAME", "works_identified"),
    namespace=os.getenv("WORKS_IDENTIFIED_NAMESPACE", "wellcomecollection_catalogue"),
    iceberg_schema=WORKS_IDENTIFIED_ICEBERG_SCHEMA,
    sort_order=WORKS_IDENTIFIED_SORT_ORDER,
    s3_tables_bucket=os.getenv(
        "S3_TABLES_BUCKET", "wellcomecollection-platform-catalogue-pipeline"
    ),
    region=AWS_REGION,
    account_id=AWS_ACCOUNT_ID,
)

LOCAL_ICEBERG_CONFIG = LocalIcebergTableConfig(
    table_name=os.getenv("LOCAL_WORKS_IDENTIFIED_TABLE_NAME", "works_identified"),
    namespace=os.getenv("LOCAL_WORKS_IDENTIFIED_NAMESPACE", "matcher"),
    iceberg_schema=WORKS_IDENTIFIED_ICEBERG_SCHEMA,
    sort_order=WORKS_IDENTIFIED_SORT_ORDER,
    db_name=os.getenv("LOCAL_DB_NAME", "matcher_catalog"),
)

WORKS_IDENTIFIED_TABLE = IcebergTableBuilder(
    local=LOCAL_ICEBERG_CONFIG, rest_api=REST_API_ICEBERG_CONFIG
)
