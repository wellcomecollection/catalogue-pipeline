from collections.abc import Generator
from dataclasses import dataclass
from uuid import uuid1

import pytest
from pyiceberg.table import Table as IcebergTable

from adapters.utils.iceberg import IcebergTableBuilder, get_local_table
from inferrer.cache.iceberg import FEATURES_TABLE, IMAGE_PROPERTIES_TABLE
from tests.inferrer.factories import (
    append_cache_rows,
    features_cache_row,
    image_properties_cache_row,
)


@dataclass
class CacheTables:
    features: IcebergTable
    image_properties: IcebergTable

    def cache(self, *image_ids: str) -> None:
        """Appends a row for each image to both tables."""
        features_rows = []
        image_properties_rows = []
        for image_id in image_ids:
            features_rows.append(features_cache_row(image_id))
            image_properties_rows.append(image_properties_cache_row(image_id))
        append_cache_rows(self.features, *features_rows)
        append_cache_rows(self.image_properties, *image_properties_rows)


def _create_test_table(builder: IcebergTableBuilder) -> IcebergTable:
    config = builder.local.model_copy(
        update={
            "table_name": str(uuid1()),
            "namespace": "test",
            "db_name": "test_catalog",
        }
    )
    return get_local_table(config, create_if_not_exists=True)


@pytest.fixture
def cache_tables(monkeypatch: pytest.MonkeyPatch) -> Generator[CacheTables]:
    """Empty local cache tables, which the two table builders return."""
    tables = CacheTables(
        features=_create_test_table(FEATURES_TABLE),
        image_properties=_create_test_table(IMAGE_PROPERTIES_TABLE),
    )
    monkeypatch.setattr(
        FEATURES_TABLE, "get_table", lambda *args, **kwargs: tables.features
    )
    monkeypatch.setattr(
        IMAGE_PROPERTIES_TABLE,
        "get_table",
        lambda *args, **kwargs: tables.image_properties,
    )
    try:
        yield tables
    finally:
        for table in (tables.features, tables.image_properties):
            table.catalog.drop_table(table.name())
