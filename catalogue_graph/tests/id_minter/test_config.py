"""Tests for the IdMinterConfig source index name."""

from __future__ import annotations

from id_minter.config import IdMinterConfig


class TestSourceIndexName:
    def test_uses_pipeline_date_by_default(self) -> None:
        cfg = IdMinterConfig(pipeline_date="2025-01-01")
        assert cfg.source_index_name == "works-source-2025-01-01"

    def test_uses_source_index_date_suffix_when_set(self) -> None:
        cfg = IdMinterConfig(
            pipeline_date="2025-01-01",
            source_index_date_suffix="2024-12-01",
        )
        assert cfg.source_index_name == "works-source-2024-12-01"

    def test_respects_custom_source_index_prefix(self) -> None:
        cfg = IdMinterConfig(
            source_index_prefix="custom-source",
            pipeline_date="2025-01-01",
            source_index_date_suffix="2024-06-01",
        )
        assert cfg.source_index_name == "custom-source-2024-06-01"
