import pytest
from pyiceberg.exceptions import NoSuchTableError
from pyiceberg.table import Table as IcebergTable

from inferrer.cache.iceberg import FEATURES_TABLE, IMAGE_PROPERTIES_TABLE
from inferrer.cache.schemata import id_bucket
from inferrer.models import (
    DEFAULT_COPY_PARTITION_SIZE,
    DEFAULT_PARTITION_SIZE,
    CacheSnapshotIds,
    CopyFromCacheEvent,
    FindWorkEvent,
    InferenceManagerEvent,
)
from inferrer.steps import find_work
from models.events import PipelineIndexDates
from tests.inferrer.conftest import CacheTables
from tests.inferrer.factories import (
    PALETTE_V1,
    VGG16,
    inference_config,
    info_json_url,
    initial_image_doc,
)
from tests.mocks import (
    MockCloudwatchClient,
    MockElasticsearchClient,
    mock_es_secrets,
)
from utils.aws import pydantic_from_s3_json
from utils.elasticsearch import get_images_initial_index_name


class _LambdaContext:
    aws_request_id = "req-abc123"


PIPELINE_DATE = "2026-06-01"


def test_source_index_defaults_to_pipeline_date() -> None:
    event = FindWorkEvent(pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE)
    assert get_images_initial_index_name(event) == f"images-initial-{PIPELINE_DATE}"


def test_source_index_uses_index_dates_initial_when_set() -> None:
    event = FindWorkEvent(
        pipeline_date=PIPELINE_DATE,
        graph_date=PIPELINE_DATE,
        index_dates=PipelineIndexDates(initial="2026-06-15"),
    )
    assert get_images_initial_index_name(event) == "images-initial-2026-06-15"


def _seed_initial_images(ids: list[str]) -> None:
    index = f"images-initial-{PIPELINE_DATE}"
    for image_id in ids:
        MockElasticsearchClient.index(
            index=index,
            id=image_id,
            document={"indexed_at": "2026-06-10T12:00:00Z"},
        )


def test_handler_returns_partitioned_work() -> None:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_initial_images(["a", "b", "c"])

    event = FindWorkEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, partition_size=2
    )
    result = find_work.handler(event, es_mode="private")

    assert len(result.partitions) == 2
    all_ids = [image_id for p in result.partitions for image_id in (p.ids or [])]
    assert sorted(all_ids) == ["a", "b", "c"]
    assert all(p.pipeline_date == PIPELINE_DATE for p in result.partitions)


def test_lambda_handler_writes_partitions_to_s3_and_returns_refs() -> None:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_initial_images(["a", "b", "c"])

    event = {
        "pipeline_date": PIPELINE_DATE,
        "graph_date": PIPELINE_DATE,
        "partition_size": 2,
        "window": {
            "start_time": "2026-06-01T00:00:00Z",
            "end_time": "2026-06-30T00:00:00Z",
        },
    }
    result = find_work.lambda_handler(event, _LambdaContext())

    # 3 ids at partition_size 2 -> 2 partitions, returned as small S3 refs (no
    # ids inline) so the state machine Map payload stays under the 256 KB limit.
    refs = result["partitions"]
    assert len(refs) == 2
    assert all(r["s3_uri"].startswith("s3://") for r in refs)
    # Partitions are written under a window-keyed prefix (not an opaque run id),
    # mirroring the pipeline's standard event-keyed S3 layout.
    assert all(
        "/find_work/windows/20260601T0000-20260630T0000/" in r["s3_uri"] for r in refs
    )
    assert sum(r["count"] for r in refs) == 3
    assert all("ids" not in r for r in refs)

    # The refs resolve back to the full partition events in S3.
    resolved_ids: list[str] = []
    for ref in refs:
        partition = pydantic_from_s3_json(InferenceManagerEvent, ref["s3_uri"])
        assert partition is not None
        assert partition.pipeline_date == PIPELINE_DATE
        resolved_ids += partition.ids or []
    assert sorted(resolved_ids) == ["a", "b", "c"]


def test_lambda_handler_accepts_scheduled_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PIPELINE_DATE", PIPELINE_DATE)
    monkeypatch.setenv("GRAPH_DATE", PIPELINE_DATE)
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_initial_images(["a"])

    # scheduled_time - 5min lag = window end 12:05; start defaults to 11:50,
    # covering the seeded indexed_at of 12:00.
    result = find_work.lambda_handler(
        {"scheduled_time": "2026-06-10T12:10:00Z"}, _LambdaContext()
    )
    assert len(result["partitions"]) == 1


def test_handler_builds_window_query_on_indexed_at() -> None:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_initial_images(["a"])

    event = FindWorkEvent.model_validate(
        {
            "graph_date": PIPELINE_DATE,
            "pipeline_date": PIPELINE_DATE,
            "window": {"end_time": "2026-06-10T12:00:00Z"},
        }
    )
    find_work.handler(event, es_mode="private")

    # indexed_at, falling back to modifiedTime for images written before the index stamped it
    bounds = {"gte": "2026-06-10T11:45:00+00:00", "lte": "2026-06-10T12:00:00+00:00"}
    assert MockElasticsearchClient.queries[-1] == {
        "bool": {
            "should": [
                {"range": {"indexed_at": bounds}},
                {
                    "bool": {
                        "must_not": {"exists": {"field": "indexed_at"}},
                        "filter": {"range": {"modifiedTime": bounds}},
                    }
                },
            ],
            "minimum_should_match": 1,
        }
    }


CACHE_CONFIG = inference_config(use_cache=True)
IMAGE_IDS = [f"img{n:05d}" for n in range(40)]


def _seed_images_with_locations(ids: list[str]) -> None:
    index = f"images-initial-{PIPELINE_DATE}"
    for image_id in ids:
        document = initial_image_doc(image_id, info_json_url(image_id))
        document["indexed_at"] = "2026-06-10T12:00:00Z"
        MockElasticsearchClient.index(index=index, id=image_id, document=document)


def _find_work_with_cache(
    partition_size: int = DEFAULT_PARTITION_SIZE,
    copy_partition_size: int = DEFAULT_COPY_PARTITION_SIZE,
) -> find_work.FindWorkResult:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    event = FindWorkEvent(
        pipeline_date=PIPELINE_DATE,
        graph_date=PIPELINE_DATE,
        partition_size=partition_size,
        copy_partition_size=copy_partition_size,
    )
    return find_work.handler(
        event,
        es_mode="private",
        inference_config=CACHE_CONFIG,
        use_rest_api_table=False,
    )


def _ids(partitions: list) -> list[str]:
    ids: list[str] = []
    for partition in partitions:
        ids += partition.ids or []
    return sorted(ids)


def _cache_metrics() -> dict[str, int]:
    metrics = {}
    for metric in MockCloudwatchClient.metrics_reported:
        if metric["dimensions"]["pipeline_step"] == "inference_find_work":
            metrics[metric["metric_name"]] = metric["value"]
    return metrics


def test_without_the_cache_every_image_is_partitioned_for_inference() -> None:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_images_with_locations(["a", "b", "c"])

    event = FindWorkEvent(pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE)
    result = find_work.handler(
        event, es_mode="private", inference_config=inference_config()
    )

    assert _ids(result.partitions) == ["a", "b", "c"]
    assert result.copy_partitions == []
    assert _cache_metrics() == {}


def test_without_the_cache_the_cache_tables_are_not_opened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unexpected_open(*args: object, **kwargs: object) -> IcebergTable:
        raise AssertionError("a cache table was opened")

    monkeypatch.setattr(FEATURES_TABLE, "get_table", unexpected_open)
    monkeypatch.setattr(IMAGE_PROPERTIES_TABLE, "get_table", unexpected_open)
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_images_with_locations(["a"])

    event = FindWorkEvent(pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE)
    result = find_work.handler(
        event, es_mode="private", inference_config=inference_config()
    )

    assert _ids(result.partitions) == ["a"]


def test_with_empty_cache_tables_every_image_is_a_miss(
    cache_tables: CacheTables,
) -> None:
    _seed_images_with_locations(["a", "b", "c"])

    result = _find_work_with_cache(partition_size=2)

    assert len(result.partitions) == 2
    assert _ids(result.partitions) == ["a", "b", "c"]
    assert result.copy_partitions == []
    assert _cache_metrics() == {"cache_hit_count": 0, "cache_miss_count": 3}


def test_with_no_cache_tables_every_image_is_a_miss(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing_table(use_rest_api_table: bool) -> IcebergTable:
        raise NoSuchTableError("not created yet")

    monkeypatch.setattr(FEATURES_TABLE, "get_table", missing_table)
    _seed_images_with_locations(["a", "b"])

    result = _find_work_with_cache()

    assert _ids(result.partitions) == ["a", "b"]
    assert result.copy_partitions == []


def test_cached_images_are_copied_and_the_rest_are_inferred(
    cache_tables: CacheTables,
) -> None:
    _seed_images_with_locations(["a", "b", "c", "d"])
    cache_tables.cache("a", "c")

    result = _find_work_with_cache()

    assert _ids(result.partitions) == ["b", "d"]
    assert _ids(result.copy_partitions) == ["a", "c"]
    assert _cache_metrics() == {"cache_hit_count": 2, "cache_miss_count": 2}


def test_copy_partitions_name_the_snapshots_the_hits_were_found_in(
    cache_tables: CacheTables,
) -> None:
    _seed_images_with_locations(["a"])
    cache_tables.cache("a")
    features_snapshot = cache_tables.features.current_snapshot()
    image_properties_snapshot = cache_tables.image_properties.current_snapshot()
    assert features_snapshot and image_properties_snapshot

    result = _find_work_with_cache()

    (partition,) = result.copy_partitions
    assert partition.cache_snapshot_ids == CacheSnapshotIds(
        features=features_snapshot.snapshot_id,
        image_properties=image_properties_snapshot.snapshot_id,
    )
    assert partition.pipeline_date == PIPELINE_DATE


def test_each_copy_partition_holds_ids_of_one_id_bucket(
    cache_tables: CacheTables,
) -> None:
    _seed_images_with_locations(IMAGE_IDS)
    cache_tables.cache(*IMAGE_IDS)

    result = _find_work_with_cache()

    assert result.partitions == []
    assert _ids(result.copy_partitions) == IMAGE_IDS
    buckets = []
    for partition in result.copy_partitions:
        (bucket,) = {id_bucket(image_id) for image_id in partition.ids or []}
        buckets.append(bucket)
    assert len(buckets) > 1
    assert buckets == sorted(set(buckets))


def test_a_bucket_is_split_into_copy_partitions_of_at_most_the_copy_partition_size(
    cache_tables: CacheTables,
) -> None:
    _seed_images_with_locations(IMAGE_IDS)
    cache_tables.cache(*IMAGE_IDS)

    result = _find_work_with_cache(copy_partition_size=1)

    assert len(result.copy_partitions) == len(IMAGE_IDS)
    assert _ids(result.copy_partitions) == IMAGE_IDS


def test_an_image_whose_location_changed_since_it_was_cached_is_a_miss(
    cache_tables: CacheTables,
) -> None:
    cache_tables.cache("a")
    document = initial_image_doc("a", info_json_url("a-redigitised"))
    MockElasticsearchClient.index(
        index=f"images-initial-{PIPELINE_DATE}", id="a", document=document
    )

    result = _find_work_with_cache()

    assert _ids(result.partitions) == ["a"]
    assert result.copy_partitions == []


def test_with_no_images_in_scope_the_cache_is_not_read(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_read(use_rest_api_table: bool) -> IcebergTable:
        raise AssertionError("the cache was read")

    monkeypatch.setattr(FEATURES_TABLE, "get_table", unexpected_read)

    result = _find_work_with_cache()

    assert result.partitions == []
    assert result.copy_partitions == []
    assert _cache_metrics() == {"cache_hit_count": 0, "cache_miss_count": 0}


def test_lambda_handler_returns_no_copy_partitions_without_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMAGE_USE_CACHE", raising=False)
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_images_with_locations(["a"])

    result = find_work.lambda_handler(
        {"pipeline_date": PIPELINE_DATE, "graph_date": PIPELINE_DATE, "full": True},
        _LambdaContext(),
    )

    assert len(result["partitions"]) == 1
    assert result["copy_partitions"] == []


def test_lambda_handler_writes_copy_partitions_to_s3_and_returns_refs(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("IMAGE_USE_CACHE", "true")
    monkeypatch.setenv("IMAGE_MODEL_IDENTITY", VGG16)
    monkeypatch.setenv("IMAGE_PALETTE_ENCODER_VERSION", PALETTE_V1)
    mock_es_secrets("inferrer", PIPELINE_DATE)
    _seed_images_with_locations(["a", "b", "c"])
    cache_tables.cache("a", "b")

    result = find_work.lambda_handler(
        {
            "pipeline_date": PIPELINE_DATE,
            "graph_date": PIPELINE_DATE,
            "window": {
                "start_time": "2026-06-01T00:00:00Z",
                "end_time": "2026-06-30T00:00:00Z",
            },
        },
        _LambdaContext(),
    )

    (inference_ref,) = result["partitions"]
    inference_partition = pydantic_from_s3_json(
        InferenceManagerEvent, inference_ref["s3_uri"]
    )
    assert inference_partition is not None
    assert inference_partition.ids == ["c"]

    copy_refs = result["copy_partitions"]
    assert sum(ref["count"] for ref in copy_refs) == 2
    copied_ids: list[str] = []
    for ref in copy_refs:
        assert (
            "/find_work/windows/20260601T0000-20260630T0000/copy-partition-"
            in (ref["s3_uri"])
        )
        partition = pydantic_from_s3_json(CopyFromCacheEvent, ref["s3_uri"])
        assert partition is not None
        copied_ids += partition.ids or []
    assert sorted(copied_ids) == ["a", "b"]
