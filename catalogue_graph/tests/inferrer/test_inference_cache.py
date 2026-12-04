"""Tests for the inference cache of a pipeline date."""

import pytest
from pyiceberg.exceptions import NoSuchTableError
from pyiceberg.table import Table as IcebergTable

from inferrer.cache.iceberg import FEATURES_TABLE, IMAGE_PROPERTIES_TABLE
from inferrer.cache.inference_cache import InferenceCache
from inferrer.models import CacheSnapshotIds
from tests.inferrer.conftest import CacheTables
from tests.inferrer.factories import (
    append_cache_rows,
    features_cache_row,
    image_properties_cache_row,
    inference_config,
    thumbnail_url,
)

CONFIG = inference_config(use_cache=True)


def _open(snapshot_ids: CacheSnapshotIds | None = None) -> InferenceCache:
    return InferenceCache.open(
        CONFIG, use_rest_api_table=False, snapshot_ids=snapshot_ids
    )


def _urls(*image_ids: str) -> dict[str, str | None]:
    """Each image with the thumbnail URL of its id."""
    return {image_id: thumbnail_url(image_id) for image_id in image_ids}


def _hits(*image_ids: str) -> set[str]:
    return _open().hits(_urls(*image_ids))


def _current_snapshot_ids(cache_tables: CacheTables) -> CacheSnapshotIds:
    features = cache_tables.features.current_snapshot()
    image_properties = cache_tables.image_properties.current_snapshot()
    assert features is not None and image_properties is not None
    return CacheSnapshotIds(
        features=features.snapshot_id, image_properties=image_properties.snapshot_id
    )


def _missing_table(use_rest_api_table: bool) -> IcebergTable:
    raise NoSuchTableError("not created yet")


def test_an_image_with_a_row_in_both_tables_is_a_hit(
    cache_tables: CacheTables,
) -> None:
    cache_tables.cache("a", "b")

    assert _hits("a", "b", "c") == {"a", "b"}


def test_empty_tables_have_no_hits(cache_tables: CacheTables) -> None:
    assert _hits("a", "b") == set()


def test_no_images_have_no_hits(cache_tables: CacheTables) -> None:
    cache_tables.cache("a")

    assert _hits() == set()


def test_an_image_with_a_row_in_one_table_only_is_a_miss(
    cache_tables: CacheTables,
) -> None:
    append_cache_rows(cache_tables.features, features_cache_row("a"))
    append_cache_rows(cache_tables.image_properties, image_properties_cache_row("b"))

    assert _hits("a", "b") == set()


def test_an_image_cached_for_another_thumbnail_url_is_a_miss(
    cache_tables: CacheTables,
) -> None:
    cache_tables.cache("a")
    append_cache_rows(
        cache_tables.features, features_cache_row("b", url=thumbnail_url("old"))
    )
    append_cache_rows(cache_tables.image_properties, image_properties_cache_row("b"))

    assert _hits("a", "b") == {"a"}


def test_only_the_latest_row_of_an_image_is_compared(
    cache_tables: CacheTables,
) -> None:
    cache_tables.cache("a")
    append_cache_rows(
        cache_tables.features,
        features_cache_row("a", url=thumbnail_url("new"), minutes=1),
    )

    assert _hits("a") == set()


def test_an_image_with_no_thumbnail_url_is_a_miss(cache_tables: CacheTables) -> None:
    cache_tables.cache("a")

    assert _open().hits({"a": None}) == set()


def test_rows_of_another_model_identity_are_not_hits(
    cache_tables: CacheTables,
) -> None:
    append_cache_rows(
        cache_tables.features, features_cache_row("a", model_identity="siglip2")
    )
    append_cache_rows(cache_tables.image_properties, image_properties_cache_row("a"))

    assert _hits("a") == set()


def test_rows_of_another_palette_encoder_version_are_not_hits(
    cache_tables: CacheTables,
) -> None:
    append_cache_rows(cache_tables.features, features_cache_row("a"))
    append_cache_rows(
        cache_tables.image_properties,
        image_properties_cache_row("a", palette_encoder_version="palette-v2"),
    )

    assert _hits("a") == set()


def test_the_cache_is_read_at_the_snapshots_it_was_opened_at(
    cache_tables: CacheTables,
) -> None:
    cache_tables.cache("a")
    cache = _open()
    cache_tables.cache("b")

    assert cache.hits(_urls("a", "b")) == {"a"}


def test_snapshot_ids_are_the_snapshots_the_cache_was_opened_at(
    cache_tables: CacheTables,
) -> None:
    cache_tables.cache("a")
    snapshot_ids = _current_snapshot_ids(cache_tables)
    cache = _open()
    cache_tables.cache("b")

    assert cache.snapshot_ids == snapshot_ids


def test_a_cache_opened_at_earlier_snapshots_reads_them(
    cache_tables: CacheTables,
) -> None:
    cache_tables.cache("a")
    snapshot_ids = _current_snapshot_ids(cache_tables)
    cache_tables.cache("b")

    cache = _open(snapshot_ids)

    assert cache.snapshot_ids == snapshot_ids
    assert cache.hits(_urls("a", "b")) == {"a"}


def test_empty_tables_have_no_snapshot_ids(cache_tables: CacheTables) -> None:
    assert _open().snapshot_ids is None


@pytest.mark.parametrize("missing", [FEATURES_TABLE, IMAGE_PROPERTIES_TABLE])
def test_a_cache_whose_table_does_not_exist_is_empty(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch, missing: object
) -> None:
    cache_tables.cache("a")
    monkeypatch.setattr(missing, "get_table", _missing_table)

    cache = _open()

    assert cache.hits(_urls("a")) == set()
    assert cache.snapshot_ids is None


def test_a_cache_opened_at_snapshots_fails_when_a_table_does_not_exist(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_tables.cache("a")
    snapshot_ids = _current_snapshot_ids(cache_tables)
    monkeypatch.setattr(FEATURES_TABLE, "get_table", _missing_table)

    with pytest.raises(NoSuchTableError):
        _open(snapshot_ids)
