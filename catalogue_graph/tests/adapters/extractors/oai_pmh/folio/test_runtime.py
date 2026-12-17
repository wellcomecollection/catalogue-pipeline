from __future__ import annotations

from unittest.mock import patch

import httpx

from adapters.extractors.oai_pmh.folio.config import FOLIO_ADAPTER_CONFIG
from adapters.extractors.oai_pmh.folio.runtime import FOLIO_CONFIG, FolioRuntimeConfig
from adapters.extractors.oai_pmh.http_client import OAIPMHHTTPClient
from adapters.extractors.oai_pmh.runtime import OAIPMHAdapterConfig, OAIPMHRuntimeConfig
from adapters.utils.iceberg import LocalIcebergTableConfig, RestApiIcebergTableConfig
from adapters.utils.schemata import ADAPTER_STORE_ICEBERG_SCHEMA
from adapters.utils.window_store import WINDOW_STATUS_SCHEMA


def test_folio_runtime_config_extends_base() -> None:
    assert isinstance(FOLIO_CONFIG, OAIPMHRuntimeConfig)
    assert isinstance(FOLIO_CONFIG, FolioRuntimeConfig)


def test_folio_runtime_config_has_correct_adapter_name() -> None:
    assert FOLIO_CONFIG.config.adapter_name == "folio"
    assert FOLIO_CONFIG.config.adapter_namespace == "folio"


def test_folio_runtime_config_has_correct_metadata_prefix() -> None:
    assert FOLIO_CONFIG.config.oai_metadata_prefix == "marc21_withholdings"


def test_folio_runtime_config_has_no_set_spec_by_default() -> None:
    assert FOLIO_CONFIG.config.oai_set_spec is None


def test_folio_adapter_config_is_frozen() -> None:
    assert FOLIO_ADAPTER_CONFIG.model_config.get("frozen") is True


def test_folio_runtime_build_http_client() -> None:
    with patch(
        "adapters.extractors.oai_pmh.folio.clients._oai_token",
        return_value="test-token",
    ):
        client = FOLIO_CONFIG.build_http_client()

    assert isinstance(client, httpx.Client)
    assert isinstance(client, OAIPMHHTTPClient)
    client.close()


def test_folio_runtime_get_oai_endpoint() -> None:
    expected_url = "https://edge-wellcome.folio.ebsco.com/oai"

    with patch(
        "adapters.extractors.oai_pmh.folio.runtime._oai_endpoint",
        return_value=expected_url,
    ):
        url = FOLIO_CONFIG.get_oai_endpoint()

    assert url == expected_url


def test_folio_runtime_accepts_custom_config() -> None:
    custom_config = OAIPMHAdapterConfig(
        adapter_name="folio-custom",
        adapter_namespace="folio_custom",
        pipeline_step_prefix="folio_custom_adapter",
        window_minutes=30,
        window_lookback_days=14,
        max_lag_minutes=720,
        max_pending_windows=100,
        oai_metadata_prefix="oai_dc",
        oai_set_spec="test-set",
        chatbot_topic_arn=None,
        rest_api_iceberg_config=RestApiIcebergTableConfig(
            table_name="test_table",
            namespace="test_ns",
            iceberg_schema=ADAPTER_STORE_ICEBERG_SCHEMA,
            s3_tables_bucket="test-bucket",
            region="us-east-1",
            account_id="123456789012",
        ),
        rest_api_window_status_iceberg_config=RestApiIcebergTableConfig(
            table_name="window_status",
            namespace="test_window_ns",
            iceberg_schema=WINDOW_STATUS_SCHEMA,
            s3_tables_bucket="test-bucket",
            region="us-east-1",
            account_id="123456789012",
        ),
        local_iceberg_config=LocalIcebergTableConfig(
            table_name="test_local",
            namespace="test_local_ns",
            iceberg_schema=ADAPTER_STORE_ICEBERG_SCHEMA,
            db_name="test_db",
        ),
        local_window_status_iceberg_config=LocalIcebergTableConfig(
            table_name="window_status",
            namespace="test_window_ns",
            iceberg_schema=WINDOW_STATUS_SCHEMA,
            db_name="test_window_db",
        ),
    )

    runtime = FolioRuntimeConfig(custom_config)

    assert runtime.config.adapter_name == "folio-custom"
    assert runtime.config.window_minutes == 30
    assert runtime.config.oai_set_spec == "test-set"


def test_folio_config_singleton_is_consistent() -> None:
    # Access multiple times, should be same instance
    from adapters.extractors.oai_pmh.folio.runtime import (
        FOLIO_CONFIG as config_import_1,
    )
    from adapters.extractors.oai_pmh.folio.runtime import (
        FOLIO_CONFIG as config_import_2,
    )

    assert config_import_1 is config_import_2
    assert config_import_1.config is config_import_2.config


def test_folio_runtime_build_oai_client() -> None:
    from adapters.extractors.oai_pmh.folio import config

    with (
        patch(
            "adapters.extractors.oai_pmh.folio.clients._oai_token",
            return_value="test-token",
        ),
        patch(
            "adapters.extractors.oai_pmh.folio.runtime._oai_endpoint",
            return_value="https://test.folio.com/oai",
        ),
    ):
        oai_client = FOLIO_CONFIG.build_oai_client()

    # Assert the client is configured from the FOLIO constants.
    assert oai_client.base_url == "https://test.folio.com/oai"
    assert oai_client.max_transient_retries == config.OAI_TRANSIENT_RETRIES
    assert oai_client.max_request_retries == max(1, config.OAI_MAX_RETRIES)
    assert oai_client.request_backoff_factor == config.OAI_BACKOFF_FACTOR
    assert oai_client.request_max_backoff == config.OAI_BACKOFF_MAX
    oai_client._client.close()


def test_folio_bib_store_treats_a_newer_datestamp_as_a_change() -> None:
    with patch.object(FolioRuntimeConfig, "build_adapter_table"):
        store = FOLIO_CONFIG.build_adapter_store(use_rest_api_table=False)

    assert store.newer_timestamp_is_change is True
    assert store.namespace == "folio"


def test_axiell_store_compares_content_only() -> None:
    from adapters.extractors.oai_pmh.axiell.runtime import AXIELL_CONFIG

    with patch.object(type(AXIELL_CONFIG), "build_adapter_table"):
        store = AXIELL_CONFIG.build_adapter_store(use_rest_api_table=False)

    assert store.newer_timestamp_is_change is False
