from datetime import UTC, datetime, timedelta

import pytest

from inferrer.models import CacheSnapshotIds, CommitCacheEvent, CopyFromCacheEvent
from inferrer.steps import commit_cache, copy_from_cache
from inferrer.steps.copy_from_cache import CopyFromCacheFailedError
from tests.inferrer.conftest import CacheTables
from tests.inferrer.factories import (
    WRITTEN,
    append_cache_rows,
    features_cache_row,
    image_properties_cache_row,
    inference_config,
    info_json_url,
    initial_image_doc,
    make_augmented_image,
    stage_cache_rows,
)
from tests.mocks import (
    MockCloudwatchClient,
    MockElasticsearchClient,
    MockSmartOpen,
    mock_es_secrets,
)
from utils.aws import pydantic_to_s3_json

PIPELINE_DATE = "2026-06-01"
CACHE_CONFIG = inference_config(use_cache=True)


class _LambdaContext:
    aws_request_id = "req-abc123"


def _seed_initial_images(*image_ids: str) -> None:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    for image_id in image_ids:
        MockElasticsearchClient.index(
            index=f"images-initial-{PIPELINE_DATE}",
            id=image_id,
            document=initial_image_doc(image_id, info_json_url(image_id)),
        )


def _event(cache_tables: CacheTables, *image_ids: str) -> CopyFromCacheEvent:
    """An event for these images at the current snapshots of the cache tables."""
    features = cache_tables.features.current_snapshot()
    image_properties = cache_tables.image_properties.current_snapshot()
    assert features and image_properties
    return CopyFromCacheEvent(
        pipeline_date=PIPELINE_DATE,
        graph_date=PIPELINE_DATE,
        ids=list(image_ids),
        cache_snapshot_ids=CacheSnapshotIds(
            features=features.snapshot_id,
            image_properties=image_properties.snapshot_id,
        ),
    )


def _copy(event: CopyFromCacheEvent) -> copy_from_cache.CopyFromCacheReport:
    return copy_from_cache.handler(
        event,
        es_mode="private",
        inference_config=CACHE_CONFIG,
        use_rest_api_table=False,
    )


def _indexed() -> dict[str, dict]:
    """The documents written to images-augmented, by id."""
    indexed = {}
    for action in MockElasticsearchClient.inputs:
        assert action["_index"] == f"images-augmented-{PIPELINE_DATE}"
        indexed[action["_id"]] = action["_source"]
    return indexed


def _reported(metric_name: str) -> float:
    """The value of a metric that the step reported once."""
    (metric,) = [
        m
        for m in MockCloudwatchClient.metrics_reported
        if m["metric_name"] == metric_name
    ]
    assert metric["dimensions"]["pipeline_step"] == "inference_cache_copy"
    value: float = metric["value"]
    return value


def test_a_cached_image_is_written_with_the_data_of_its_cached_rows(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")

    report = _copy(_event(cache_tables, "imgA"))

    assert report.processed_count == 1
    assert report.copied_count == 1
    state = _indexed()["imgA"]["state"]
    assert state["inferredData"] == {
        "features": [0.5] * 8,
        "paletteEmbedding": [0.5, 0.25],
        "averageColorHex": "#aabbcc",
        "aspectRatio": 1.5,
    }
    assert state["thumbnailSha256"] == "sha-imgA"
    assert state["inferredTime"] == "2026-12-01T12:00:00Z"
    assert state["augmentedTime"] is not None


def test_the_rest_of_the_document_is_that_of_the_initial_image(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")

    _copy(_event(cache_tables, "imgA"))

    initial = initial_image_doc("imgA", info_json_url("imgA"))
    document = _indexed()["imgA"]
    assert document["locations"][0]["url"] == info_json_url("imgA")
    assert document["source"]["id"]["canonicalId"] == "work1234"
    assert document["modifiedTime"] == initial["modifiedTime"]
    assert document["state"]["canonicalId"] == "imgA"


def test_every_image_of_the_partition_is_written(cache_tables: CacheTables) -> None:
    # More images than three batches hold.
    image_ids = [f"img{n:03d}" for n in range(170)]
    _seed_initial_images(*image_ids)
    cache_tables.cache(*image_ids)

    report = _copy(_event(cache_tables, *image_ids))

    assert report.copied_count == 170
    assert sorted(_indexed()) == image_ids
    assert _reported("copied_count") == 170
    assert _reported("changed_thumbnail_count") == 0
    assert _reported("failure_count") == 0


def test_rows_are_read_at_the_snapshots_of_the_event(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")
    event = _event(cache_tables, "imgA")
    later_row = features_cache_row("imgA", minutes=5) | {"features": [0.25] * 8}
    append_cache_rows(cache_tables.features, later_row)

    _copy(event)

    features = _indexed()["imgA"]["state"]["inferredData"]["features"]
    assert features == [0.5] * 8


def test_an_event_without_snapshot_ids_is_read_at_the_current_snapshots(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")
    event = _event(cache_tables, "imgA")
    event.cache_snapshot_ids = None
    later_row = features_cache_row("imgA", minutes=5) | {"features": [0.25] * 8}
    append_cache_rows(cache_tables.features, later_row)

    _copy(event)

    features = _indexed()["imgA"]["state"]["inferredData"]["features"]
    assert features == [0.25] * 8


def test_the_latest_row_of_an_image_is_copied(cache_tables: CacheTables) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")
    later_row = features_cache_row("imgA", minutes=5) | {"features": [0.25] * 8}
    append_cache_rows(cache_tables.features, later_row)

    _copy(_event(cache_tables, "imgA"))

    features = _indexed()["imgA"]["state"]["inferredData"]["features"]
    assert features == [0.25] * 8


def test_the_hash_and_inferred_time_are_those_of_the_row_inferred_last(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    append_cache_rows(cache_tables.features, features_cache_row("imgA"))
    later_row = image_properties_cache_row("imgA", minutes=5)
    later_row["thumbnail_sha256"] = "sha-later"
    append_cache_rows(cache_tables.image_properties, later_row)

    _copy(_event(cache_tables, "imgA"))

    state = _indexed()["imgA"]["state"]
    assert state["thumbnailSha256"] == "sha-later"
    expected = (WRITTEN + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    assert state["inferredTime"] == expected


def test_the_hash_and_inferred_time_are_those_of_a_features_row_inferred_last(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    later_row = features_cache_row("imgA", minutes=5)
    later_row["thumbnail_sha256"] = "sha-later"
    append_cache_rows(cache_tables.features, later_row)
    append_cache_rows(cache_tables.image_properties, image_properties_cache_row("imgA"))

    _copy(_event(cache_tables, "imgA"))

    state = _indexed()["imgA"]["state"]
    assert state["thumbnailSha256"] == "sha-later"
    expected = (WRITTEN + timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    assert state["inferredTime"] == expected


def test_data_staged_by_inference_and_committed_is_copied(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    commit_event = CommitCacheEvent(pipeline_date=PIPELINE_DATE, graph_date="dev")
    stage_cache_rows(commit_event, CACHE_CONFIG, "imgA")
    commit_cache.handler(commit_event, use_rest_api_table=False)

    _copy(_event(cache_tables, "imgA"))

    inferred = make_augmented_image("imgA").model_dump(mode="json")["state"]
    state = _indexed()["imgA"]["state"]
    assert state["inferredData"] == inferred["inferredData"]
    assert state["thumbnailSha256"] == inferred["thumbnailSha256"]
    assert state["inferredTime"] == inferred["inferredTime"]


OLD_THUMBNAIL_URL = "https://iiif.test/image/old/default.jpg"


def test_an_image_whose_thumbnail_url_is_not_the_cached_one_is_skipped(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA", "imgB")
    cache_tables.cache("imgA")
    append_cache_rows(
        cache_tables.features, features_cache_row("imgB", OLD_THUMBNAIL_URL)
    )
    append_cache_rows(
        cache_tables.image_properties,
        image_properties_cache_row("imgB", OLD_THUMBNAIL_URL),
    )

    report = _copy(_event(cache_tables, "imgA", "imgB"))

    assert sorted(_indexed()) == ["imgA"]
    assert report.processed_count == 2
    assert report.copied_count == 1
    assert report.changed_thumbnail_count == 1
    assert report.failure_count == 0
    assert _reported("changed_thumbnail_count") == 1


def test_an_image_with_no_iiif_location_is_skipped(cache_tables: CacheTables) -> None:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    document = initial_image_doc("imgA", info_json_url("imgA"))
    document["locations"] = []
    MockElasticsearchClient.index(
        index=f"images-initial-{PIPELINE_DATE}", id="imgA", document=document
    )
    cache_tables.cache("imgA")

    report = _copy(_event(cache_tables, "imgA"))

    assert _indexed() == {}
    assert report.changed_thumbnail_count == 1
    assert report.failure_count == 0


def test_the_step_fails_when_the_features_row_is_of_another_model_identity(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    append_cache_rows(
        cache_tables.features, features_cache_row("imgA", model_identity="other-model")
    )
    append_cache_rows(cache_tables.image_properties, image_properties_cache_row("imgA"))

    with pytest.raises(
        CopyFromCacheFailedError, match="imgA does not have a row in both cache tables"
    ):
        _copy(_event(cache_tables, "imgA"))

    assert _indexed() == {}


def test_the_step_fails_when_the_image_properties_row_is_of_another_encoder_version(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    append_cache_rows(cache_tables.features, features_cache_row("imgA"))
    append_cache_rows(
        cache_tables.image_properties,
        image_properties_cache_row("imgA", palette_encoder_version="palette-v0"),
    )

    with pytest.raises(
        CopyFromCacheFailedError, match="imgA does not have a row in both cache tables"
    ):
        _copy(_event(cache_tables, "imgA"))

    assert _indexed() == {}


def test_rows_of_another_model_identity_are_not_copied(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")
    other_row = features_cache_row("imgA", model_identity="other-model", minutes=5)
    append_cache_rows(cache_tables.features, other_row | {"features": [0.25] * 8})

    _copy(_event(cache_tables, "imgA"))

    features = _indexed()["imgA"]["state"]["inferredData"]["features"]
    assert features == [0.5] * 8


def test_the_step_fails_when_the_rows_of_an_image_are_for_different_thumbnail_urls(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    append_cache_rows(cache_tables.features, features_cache_row("imgA"))
    append_cache_rows(
        cache_tables.image_properties,
        image_properties_cache_row("imgA", OLD_THUMBNAIL_URL),
    )

    with pytest.raises(
        CopyFromCacheFailedError, match="imgA does not have a row in both cache tables"
    ):
        _copy(_event(cache_tables, "imgA"))

    assert _indexed() == {}


@pytest.mark.parametrize("table_name", ["features", "image_properties"])
def test_the_step_fails_after_writing_the_rest_when_an_image_has_no_cached_row(
    cache_tables: CacheTables, table_name: str
) -> None:
    _seed_initial_images("imgA", "imgB")
    cache_tables.cache("imgA")
    # imgB has a row in one table only.
    if table_name == "features":
        append_cache_rows(cache_tables.features, features_cache_row("imgB"))
    else:
        append_cache_rows(
            cache_tables.image_properties, image_properties_cache_row("imgB")
        )

    with pytest.raises(
        CopyFromCacheFailedError, match="imgB does not have a row in both cache tables"
    ):
        _copy(_event(cache_tables, "imgA", "imgB"))

    assert sorted(_indexed()) == ["imgA"]
    assert _reported("copied_count") == 1
    assert _reported("failure_count") == 1


def test_every_failed_image_is_counted_when_there_are_more_than_the_errors_kept(
    cache_tables: CacheTables,
) -> None:
    image_ids = [f"img{n:04d}" for n in range(1_100)]
    _seed_initial_images(*image_ids)
    cache_tables.cache("imgCached")

    with pytest.raises(CopyFromCacheFailedError, match="1100 of 1100 images"):
        _copy(_event(cache_tables, *image_ids))

    assert _reported("failure_count") == 1_100


def test_the_step_fails_when_elasticsearch_rejects_a_document(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA", "imgB")
    cache_tables.cache("imgA", "imgB")
    MockElasticsearchClient.bulk_errors = [
        {"index": {"_id": "imgB", "error": {"type": "mapper_parsing_exception"}}}
    ]

    with pytest.raises(CopyFromCacheFailedError, match="mapper_parsing_exception"):
        _copy(_event(cache_tables, "imgA", "imgB"))

    assert _reported("copied_count") == 1
    assert _reported("failure_count") == 1


def test_a_document_already_at_a_newer_version_counts_as_copied(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA", "imgB")
    cache_tables.cache("imgA", "imgB")
    MockElasticsearchClient.bulk_errors = [
        {
            "index": {
                "_id": "imgB",
                "error": {"type": "version_conflict_engine_exception"},
            }
        }
    ]

    report = _copy(_event(cache_tables, "imgA", "imgB"))

    assert report.copied_count == 2
    assert report.failure_count == 0


def test_documents_are_written_with_the_version_of_their_modified_time(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")

    _copy(_event(cache_tables, "imgA"))

    (action,) = MockElasticsearchClient.inputs
    assert action["_version_type"] == "external_gte"
    modified_time = datetime(2026, 6, 10, 12, 0, tzinfo=UTC)
    assert action["_version"] == int(modified_time.timestamp() * 1000)


def test_an_id_missing_from_the_initial_index_is_warned_about(
    cache_tables: CacheTables, caplog: pytest.LogCaptureFixture
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA", "imgMissing")

    report = _copy(_event(cache_tables, "imgA", "imgMissing"))

    assert report.processed_count == 1
    assert report.copied_count == 1
    assert report.failure_count == 0
    (warning,) = [r for r in caplog.records if "Initial images not found" in r.message]
    assert "imgMissing" in warning.message


def test_an_event_without_ids_is_refused(cache_tables: CacheTables) -> None:
    cache_tables.cache("imgA")
    event = _event(cache_tables, "imgA")
    event.ids = None

    with pytest.raises(ValueError, match="only supports ids mode"):
        _copy(event)


def test_a_snapshot_the_table_does_not_have_is_refused(
    cache_tables: CacheTables,
) -> None:
    _seed_initial_images("imgA")
    cache_tables.cache("imgA")
    event = _event(cache_tables, "imgA")
    assert event.cache_snapshot_ids is not None
    event.cache_snapshot_ids.features = 1

    with pytest.raises(ValueError, match="has no snapshot 1"):
        _copy(event)

    assert _indexed() == {}


def test_lambda_handler_copies_the_partition_its_s3_ref_names(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    for variable, value in {
        "IMAGE_USE_CACHE": "true",
        "IMAGE_MODEL_IDENTITY": CACHE_CONFIG.model_identity,
        "IMAGE_PALETTE_ENCODER_VERSION": CACHE_CONFIG.palette_encoder_version,
    }.items():
        monkeypatch.setenv(variable, value)
    _seed_initial_images("imgA", "imgB")
    cache_tables.cache("imgA", "imgB")
    s3_uri = (
        "s3://wellcomecollection-catalogue-graph/inferrer/test/copy-partition-0.json"
    )
    pydantic_to_s3_json(_event(cache_tables, "imgA", "imgB"), s3_uri)
    assert s3_uri in MockSmartOpen.file_lookup

    result = copy_from_cache.lambda_handler(
        {"s3_uri": s3_uri, "count": 2}, _LambdaContext()
    )

    assert result["copied_count"] == 2
    assert sorted(_indexed()) == ["imgA", "imgB"]
