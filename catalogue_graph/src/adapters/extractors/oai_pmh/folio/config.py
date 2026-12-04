"""Runtime configuration for the FOLIO adapter."""

from __future__ import annotations

import os

from adapters.extractors.oai_pmh.runtime import OAIPMHAdapterConfig
from adapters.utils.iceberg import (
    IcebergTableBuilder,
    LocalIcebergTableConfig,
    RestApiIcebergTableConfig,
)
from adapters.utils.schemata import (
    ADAPTER_STORE_ICEBERG_SCHEMA,
    ADAPTER_STORE_SORT_ORDER,
)
from adapters.utils.window_store import WINDOW_STATUS_SCHEMA

# ---------------------------------------------------------------------------
# AWS account / region context
# ---------------------------------------------------------------------------
AWS_REGION = os.getenv("AWS_REGION", "eu-west-1")
AWS_ACCOUNT_ID = os.getenv("AWS_ACCOUNT_ID")


# ---------------------------------------------------------------------------
# Iceberg catalogue defaults
# ---------------------------------------------------------------------------
S3_TABLES_BUCKET = os.getenv(
    "FOLIO_S3_TABLES_BUCKET", "wellcomecollection-platform-folio-adapter"
)
REST_API_TABLE_NAME = os.getenv("FOLIO_REST_API_TABLE_NAME", "folio_adapter_table")
REST_API_NAMESPACE = os.getenv(
    "FOLIO_REST_API_NAMESPACE", "wellcomecollection_catalogue"
)

WINDOW_STATUS_NAMESPACE = os.getenv(
    "FOLIO_WINDOW_STATUS_NAMESPACE", "folio_window_status"
)
WINDOW_STATUS_TABLE = os.getenv("FOLIO_WINDOW_STATUS_TABLE", "window_status")
WINDOW_STATUS_CATALOG_NAME = os.getenv(
    "FOLIO_WINDOW_STATUS_CATALOG_NAME", "folio_window_status_catalog"
)

# ---------------------------------------------------------------------------
# Local Table Configuration (development/testing)
# ---------------------------------------------------------------------------
LOCAL_TABLE_NAME = os.getenv("FOLIO_LOCAL_TABLE_NAME", "folio_local_table")
LOCAL_NAMESPACE = os.getenv("FOLIO_LOCAL_NAMESPACE", "folio_local")
LOCAL_DB_NAME = os.getenv("FOLIO_LOCAL_DB_NAME", "folio_catalog")
LOCAL_WINDOW_STATUS_TABLE = os.getenv(
    "FOLIO_LOCAL_WINDOW_STATUS_TABLE", WINDOW_STATUS_TABLE
)
LOCAL_WINDOW_STATUS_NAMESPACE = os.getenv(
    "FOLIO_LOCAL_WINDOW_STATUS_NAMESPACE", WINDOW_STATUS_NAMESPACE
)
LOCAL_WINDOW_STATUS_DB_NAME = os.getenv(
    "FOLIO_LOCAL_WINDOW_STATUS_DB_NAME", "folio_window_status"
)
LOCAL_WINDOW_STATUS_CATALOG_NAME = os.getenv(
    "FOLIO_LOCAL_WINDOW_STATUS_CATALOG_NAME", f"{WINDOW_STATUS_CATALOG_NAME}_local"
)

# ---------------------------------------------------------------------------
# OAI-PMH connectivity
# ---------------------------------------------------------------------------
SSM_OAI_TOKEN = os.getenv(
    "FOLIO_SSM_OAI_TOKEN", "/catalogue_pipeline/folio/oai_api_token"
)
SSM_OAI_URL = os.getenv("FOLIO_SSM_OAI_URL", "/catalogue_pipeline/folio/oai_api_url")
# FOLIO-specific: no set spec, uses marc21_withholdings prefix
OAI_SET_SPEC: str | None = os.getenv("FOLIO_OAI_SET_SPEC") or None
OAI_METADATA_PREFIX = os.getenv("FOLIO_OAI_METADATA_PREFIX", "marc21_withholdings")
OAI_HTTP_TIMEOUT = float(os.getenv("FOLIO_OAI_HTTP_TIMEOUT", "10.0"))
OAI_MAX_READ_TIMEOUT = float(os.getenv("FOLIO_OAI_MAX_READ_TIMEOUT", "60.0"))
OAI_MAX_RETRIES = int(os.getenv("FOLIO_OAI_MAX_RETRIES", "1"))
OAI_BACKOFF_FACTOR = float(os.getenv("FOLIO_OAI_BACKOFF_FACTOR", "0.75"))
OAI_BACKOFF_MAX = float(os.getenv("FOLIO_OAI_BACKOFF_MAX", "5.0"))
# Retries for transient failures (empty bodies, transport errors, 5xx); shares
# the backoff ladder configured by FOLIO_OAI_BACKOFF_FACTOR / FOLIO_OAI_BACKOFF_MAX.
OAI_TRANSIENT_RETRIES = int(os.getenv("FOLIO_OAI_TRANSIENT_RETRIES", "3"))


# ---------------------------------------------------------------------------
# Window harvesting behaviour
# ---------------------------------------------------------------------------
WINDOW_MINUTES = int(os.getenv("FOLIO_WINDOW_MINUTES", "15"))
WINDOW_LOOKBACK_DAYS = int(os.getenv("FOLIO_WINDOW_LOOKBACK_DAYS", "7"))
_MAX_PENDING_WINDOWS_ENV = os.getenv("FOLIO_MAX_PENDING_WINDOWS")
MAX_PENDING_WINDOWS: int | None = (
    int(_MAX_PENDING_WINDOWS_ENV) if _MAX_PENDING_WINDOWS_ENV is not None else None
)

MAX_LAG_MINUTES = int(os.getenv("FOLIO_MAX_LAG_MINUTES", "360"))
AUTO_RETRY_FAILED_WINDOWS = (
    os.getenv("FOLIO_AUTO_RETRY_FAILED_WINDOWS", "true").lower() == "true"
)


# ---------------------------------------------------------------------------
# EventBridge integration
# ---------------------------------------------------------------------------
EVENT_BUS_NAME = os.getenv("FOLIO_EVENT_BUS_NAME", "catalogue-pipeline-events")
TRIGGER_DETAIL_TYPE = os.getenv("FOLIO_TRIGGER_DETAIL_TYPE", "FolioWindowRequested")
LOADER_DETAIL_TYPE = os.getenv("FOLIO_LOADER_DETAIL_TYPE", "FolioWindowLoaded")


# ---------------------------------------------------------------------------
# Chatbot notifications
# ---------------------------------------------------------------------------
CHATBOT_TOPIC_ARN = os.getenv("FOLIO_CHATBOT_TOPIC_ARN")

# ---------------------------------------------------------------------------
# Transform Configuration
# ---------------------------------------------------------------------------
PIPELINE_DATE = os.getenv("PIPELINE_DATE", "dev")
INDEX_DATE = os.getenv("INDEX_DATE", "2026-01-12")  # Use a non-production index for now
ES_INDEX_NAME = os.getenv("ES_INDEX_NAME", "works-source")
ES_API_KEY_NAME = os.getenv("ES_API_KEY_NAME", "transformer_folio")

# ---------------------------------------------------------------------------
# S3 storage
# ---------------------------------------------------------------------------
S3_BUCKET = os.getenv("S3_BUCKET", "wellcomecollection-platform-folio-adapter")
S3_PREFIX = os.getenv("S3_PREFIX", "dev")


# ---------------------------------------------------------------------------
# holdings and Items enrichment
#
# A second Iceberg store, populated from mod-inventory-storage's
# `inventory-hierarchy/items-and-holdings`, holding each instance's raw items and
# holdings record keyed by instance id. It mirrors the adapter-store shape and is
# joined onto the bib store at transform time. See
# https://github.com/wellcomecollection/catalogue-pipeline/pull/3438.
# ---------------------------------------------------------------------------
INVENTORY_NAMESPACE = os.getenv("FOLIO_INVENTORY_STORE_NAMESPACE", "folio-inventory")
INVENTORY_REST_API_TABLE_NAME = os.getenv(
    "FOLIO_INVENTORY_STORE_REST_API_TABLE_NAME", "folio_inventory_table"
)
INVENTORY_LOCAL_TABLE_NAME = os.getenv(
    "FOLIO_INVENTORY_STORE_LOCAL_TABLE_NAME", "folio_inventory_local_table"
)

# mod-inventory-storage connectivity (distinct from the OAI-PMH feed).
SSM_INVENTORY_URL = os.getenv(
    "FOLIO_SSM_INVENTORY_URL", "/catalogue_pipeline/folio/inventory_api_url"
)
# OKAPI login credentials: the enricher authenticates itself (POST /authn/login-with-expiry) and
# refreshes on 401, rather than using a short-lived static token.
SSM_INVENTORY_USERNAME = os.getenv(
    "FOLIO_SSM_INVENTORY_USERNAME", "/catalogue_pipeline/folio/inventory_username"
)
SSM_INVENTORY_PASSWORD = os.getenv(
    "FOLIO_SSM_INVENTORY_PASSWORD", "/catalogue_pipeline/folio/inventory_password"
)
SSM_INVENTORY_TENANT = os.getenv(
    "FOLIO_SSM_INVENTORY_TENANT", "/catalogue_pipeline/folio/inventory_tenant"
)
# Measured in wellcomecollection/platform#6581: under 1s and about 1.3 MB per call.
ENRICH_BATCH_SIZE = int(os.getenv("FOLIO_ENRICH_BATCH_SIZE", "1000"))
ENRICH_SKIP_SUPPRESSED = (
    os.getenv("FOLIO_ENRICH_SKIP_SUPPRESSED", "false").lower() == "true"
)

# Iceberg table configs for the inventory store (reusing the adapter-store schema).
INVENTORY_REST_API_ICEBERG_CONFIG = RestApiIcebergTableConfig(
    table_name=INVENTORY_REST_API_TABLE_NAME,
    namespace=REST_API_NAMESPACE,
    iceberg_schema=ADAPTER_STORE_ICEBERG_SCHEMA,
    sort_order=ADAPTER_STORE_SORT_ORDER,
    s3_tables_bucket=S3_TABLES_BUCKET,
    region=AWS_REGION,
    account_id=AWS_ACCOUNT_ID,
)
INVENTORY_LOCAL_ICEBERG_CONFIG = LocalIcebergTableConfig(
    table_name=INVENTORY_LOCAL_TABLE_NAME,
    namespace=LOCAL_NAMESPACE,
    iceberg_schema=ADAPTER_STORE_ICEBERG_SCHEMA,
    sort_order=ADAPTER_STORE_SORT_ORDER,
    db_name=LOCAL_DB_NAME,
)
INVENTORY_TABLE = IcebergTableBuilder(
    local=INVENTORY_LOCAL_ICEBERG_CONFIG, rest_api=INVENTORY_REST_API_ICEBERG_CONFIG
)


# ---------------------------------------------------------------------------
# OAI-PMH Adapter Config (Pydantic model for runtime)
# ---------------------------------------------------------------------------
FOLIO_ADAPTER_CONFIG = OAIPMHAdapterConfig(
    # Identity
    adapter_name="folio",
    adapter_namespace="folio",
    pipeline_step_prefix="folio_adapter",
    # Window harvesting
    window_minutes=WINDOW_MINUTES,
    window_lookback_days=WINDOW_LOOKBACK_DAYS,
    max_lag_minutes=MAX_LAG_MINUTES,
    max_pending_windows=MAX_PENDING_WINDOWS,
    auto_retry_failed_windows=AUTO_RETRY_FAILED_WINDOWS,
    # OAI-PMH
    oai_metadata_prefix=OAI_METADATA_PREFIX,
    oai_set_spec=OAI_SET_SPEC,
    # Notifications
    chatbot_topic_arn=CHATBOT_TOPIC_ARN,
    # Rest API Iceberg tables
    rest_api_iceberg_config=RestApiIcebergTableConfig(
        table_name=REST_API_TABLE_NAME,
        namespace=REST_API_NAMESPACE,
        iceberg_schema=ADAPTER_STORE_ICEBERG_SCHEMA,
        sort_order=ADAPTER_STORE_SORT_ORDER,
        s3_tables_bucket=S3_TABLES_BUCKET,
        region=AWS_REGION,
        account_id=AWS_ACCOUNT_ID,
    ),
    rest_api_window_status_iceberg_config=RestApiIcebergTableConfig(
        table_name=WINDOW_STATUS_TABLE,
        namespace=WINDOW_STATUS_NAMESPACE,
        iceberg_schema=WINDOW_STATUS_SCHEMA,
        s3_tables_bucket=S3_TABLES_BUCKET,
        region=AWS_REGION,
        account_id=AWS_ACCOUNT_ID,
    ),
    # Local Iceberg tables
    local_iceberg_config=LocalIcebergTableConfig(
        table_name=LOCAL_TABLE_NAME,
        namespace=LOCAL_NAMESPACE,
        iceberg_schema=ADAPTER_STORE_ICEBERG_SCHEMA,
        sort_order=ADAPTER_STORE_SORT_ORDER,
        db_name=LOCAL_DB_NAME,
    ),
    local_window_status_iceberg_config=LocalIcebergTableConfig(
        table_name=LOCAL_WINDOW_STATUS_TABLE,
        namespace=LOCAL_WINDOW_STATUS_NAMESPACE,
        iceberg_schema=WINDOW_STATUS_SCHEMA,
        db_name=LOCAL_WINDOW_STATUS_DB_NAME,
    ),
    # Reporting
    report_s3_bucket=S3_BUCKET,
    report_s3_prefix=S3_PREFIX,
)
