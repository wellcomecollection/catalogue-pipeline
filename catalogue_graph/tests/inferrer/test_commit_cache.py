"""Tests for the step that commits staged rows to the inference cache tables."""

import json
import os
from argparse import ArgumentParser
from typing import Any

import pyarrow as pa
import pytest
from pyiceberg.table import Table as IcebergTable

import config
from inferrer.cache.inference_cache import InferenceCache
from inferrer.cache.staging import staging_s3_prefix
from inferrer.config import ImageInferenceConfig
from inferrer.models import CommitCacheEvent
from inferrer.steps import commit_cache
from inferrer.steps.commit_cache import (
    CacheCommitFailedError,
    StagedRowsCommitter,
    handler,
    lambda_handler,
    local_handler,
)
from tests.inferrer.conftest import CacheTables
from tests.inferrer.factories import (
    inference_config,
    list_staged_files,
    stage_cache_rows,
    staged_keys,
    thumbnail_url,
)
from tests.mocks import MockCloudwatchClient, MockS3Client, MockSmartOpen
from utils.aws import table_to_s3_parquet

EVENT = CommitCacheEvent(pipeline_date="2026-06-01", graph_date="2026-05-01")
CONFIG = inference_config(use_cache=True)
FEATURES = "image_features"
IMAGE_PROPERTIES = "image_properties"


def _stage(*image_ids: str) -> None:
    """Stages one file of the images for each cache table."""
    stage_cache_rows(EVENT, CONFIG, *image_ids)


def _stage_file(name: str, content: bytes | pa.Table) -> str:
    """Stages a file with this content for the features table, returning its key."""
    uri = f"{staging_s3_prefix(EVENT, FEATURES)}/{name}"
    if isinstance(content, bytes):
        MockSmartOpen.mock_s3_file(uri, content)
    else:
        table_to_s3_parquet(content, uri)
    list_staged_files(EVENT)
    return uri.removeprefix(f"s3://{config.CATALOGUE_GRAPH_S3_BUCKET}/")


def _commit() -> None:
    handler(EVENT, use_rest_api_table=False)


def _commit_failing() -> None:
    with pytest.raises(CacheCommitFailedError):
        _commit()


def _hits(*image_ids: str, config: ImageInferenceConfig = CONFIG) -> set[str]:
    cache = InferenceCache.open(config, use_rest_api_table=False)
    return cache.hits({image_id: thumbnail_url(image_id) for image_id in image_ids})


def _row_count(table: IcebergTable) -> int:
    return table.refresh().scan().to_arrow().num_rows


def _deleted_keys() -> set[str]:
    return {key for _, key in MockS3Client.deleted_keys}


def _metrics() -> dict[str, int]:
    """The value of each metric the step published."""
    metrics = {}
    for metric in MockCloudwatchClient.metrics_reported:
        metrics[metric["metric_name"]] = metric["value"]
    return metrics


def _fail(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("S3 or the catalogue is unavailable")


def test_staged_images_are_cache_hits_once_committed(
    cache_tables: CacheTables,
) -> None:
    _stage("a", "b")
    _stage("c")

    _commit()

    assert _hits("a", "b", "c", "d") == {"a", "b", "c"}


def test_staged_images_are_not_hits_for_another_model(
    cache_tables: CacheTables,
) -> None:
    _stage("a")

    _commit()

    other_model = ImageInferenceConfig(use_cache=True, model_identity="vit")
    assert _hits("a", config=other_model) == set()


def test_committed_files_are_deleted(cache_tables: CacheTables) -> None:
    _stage("a", "b")
    _stage("c")

    _commit()

    assert _deleted_keys() == {
        *staged_keys(EVENT, FEATURES),
        *staged_keys(EVENT, IMAGE_PROPERTIES),
    }


def test_the_report_counts_the_rows_and_files_of_both_tables(
    cache_tables: CacheTables,
) -> None:
    _stage("a", "b")
    _stage("c")

    report = handler(EVENT, use_rest_api_table=False)

    assert report.committed_row_count == 6
    assert report.committed_file_count == 4
    assert report.failed_file_count == 0


def test_metrics_are_published_for_the_pipeline_date(
    cache_tables: CacheTables,
) -> None:
    _stage("a", "b")

    _commit()

    assert _metrics() == {"committed_row_count": 4, "failed_file_count": 0}
    for metric in MockCloudwatchClient.metrics_reported:
        assert metric["namespace"] == "catalogue_graph_pipeline"
        assert metric["dimensions"] == {
            "pipeline_date": "2026-06-01",
            "pipeline_step": "inference_cache_commit",
        }


def test_nothing_staged_commits_nothing(cache_tables: CacheTables) -> None:
    report = handler(EVENT, use_rest_api_table=False)

    assert report.committed_row_count == 0
    assert report.committed_file_count == 0
    assert cache_tables.features.refresh().current_snapshot() is None
    assert MockS3Client.deleted_keys == []


@pytest.mark.parametrize(
    "group_max_bytes, commit_count",
    [(commit_cache.GROUP_MAX_BYTES, 1), (1, 3)],
    ids=["files that fit one group", "a group per file"],
)
def test_each_group_of_files_is_one_commit(
    cache_tables: CacheTables,
    monkeypatch: pytest.MonkeyPatch,
    group_max_bytes: int,
    commit_count: int,
) -> None:
    monkeypatch.setattr(commit_cache, "GROUP_MAX_BYTES", group_max_bytes)
    _stage("a")
    _stage("b")
    _stage("c")

    _commit()

    assert len(cache_tables.features.refresh().snapshots()) == commit_count
    assert len(cache_tables.image_properties.refresh().snapshots()) == commit_count
    assert _hits("a", "b", "c") == {"a", "b", "c"}


@pytest.mark.parametrize(
    "sizes, groups",
    [
        ({}, []),
        ({"a": 40, "b": 60}, [["a", "b"]]),
        ({"a": 60, "b": 50, "c": 40}, [["a"], ["b", "c"]]),
        ({"a": 10, "b": 200, "c": 10}, [["a"], ["b"], ["c"]]),
    ],
    ids=["no files", "files that fit", "files over the limit", "a file over the limit"],
)
def test_files_are_grouped_up_to_the_size_limit(
    monkeypatch: pytest.MonkeyPatch, sizes: dict[str, int], groups: list[list[str]]
) -> None:
    monkeypatch.setattr(commit_cache, "GROUP_MAX_BYTES", 100)
    staged_files = []
    for key, size in sizes.items():
        staged_files.append({"Key": key, "Size": size})

    assert list(StagedRowsCommitter._groups(staged_files)) == groups


def test_a_failed_append_leaves_its_files_in_s3_and_later_groups_are_committed(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commit_cache, "GROUP_MAX_BYTES", 1)
    append_rows = commit_cache.append_rows
    appends = []

    def fail_first_append(table: IcebergTable, rows: pa.Table) -> None:
        appends.append(table)
        if len(appends) == 1:
            _fail()
        append_rows(table, rows)

    monkeypatch.setattr(commit_cache, "append_rows", fail_first_append)
    _stage("a")
    _stage("b")

    _commit_failing()

    first_features_key, second_features_key = staged_keys(EVENT, FEATURES)
    assert _deleted_keys() == {
        second_features_key,
        *staged_keys(EVENT, IMAGE_PROPERTIES),
    }
    assert first_features_key not in _deleted_keys()
    assert _hits("a", "b") == {"b"}
    assert _metrics() == {"committed_row_count": 3, "failed_file_count": 1}


def test_files_that_cannot_be_deleted_are_committed_and_fail_the_step(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(commit_cache, "delete_s3_keys", _fail)
    _stage("a", "b")

    _commit_failing()

    assert _hits("a", "b") == {"a", "b"}
    assert _metrics() == {"committed_row_count": 4, "failed_file_count": 2}


@pytest.mark.parametrize(
    "content",
    [b"not a Parquet file", pa.table({"id": ["a"]})],
    ids=["not Parquet", "columns of another table"],
)
def test_an_invalid_file_is_left_in_s3_and_fails_the_step(
    cache_tables: CacheTables, content: bytes | pa.Table
) -> None:
    _stage("a")
    invalid_key = _stage_file("invalid.parquet", content)

    _commit_failing()

    assert invalid_key not in _deleted_keys()
    assert _hits("a") == {"a"}
    assert _metrics() == {"committed_row_count": 2, "failed_file_count": 1}


def test_a_file_that_no_longer_exists_is_skipped(cache_tables: CacheTables) -> None:
    _stage("a")
    _stage("b")
    # Another execution's commit step deletes a file after this one lists it.
    missing_key = staged_keys(EVENT, FEATURES)[0]
    missing_uri = f"s3://{config.CATALOGUE_GRAPH_S3_BUCKET}/{missing_key}"
    os.remove(MockSmartOpen.file_lookup.pop(missing_uri))

    report = handler(EVENT, use_rest_api_table=False)

    assert report.failed_file_count == 0
    assert report.committed_file_count == 3
    assert missing_key not in _deleted_keys()
    assert _row_count(cache_tables.features) == 1
    assert _row_count(cache_tables.image_properties) == 2


def test_lambda_handler_commits_the_pipeline_date_of_its_environment(
    cache_tables: CacheTables, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PIPELINE_DATE", EVENT.pipeline_date)
    monkeypatch.setenv("GRAPH_DATE", EVENT.graph_date)
    _stage("a", "b")

    result = lambda_handler({"partition_count": 1}, None)

    assert result == {
        "window": None,
        "pipeline_date": "2026-06-01",
        "committed_row_count": 4,
        "committed_file_count": 2,
        "failed_file_count": 0,
    }
    assert _hits("a", "b") == {"a", "b"}


def test_local_handler_commits_to_the_local_tables(
    cache_tables: CacheTables,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "sys.argv",
        ["commit_cache.py", "--pipeline-date=2026-06-01", "--graph-date=2026-05-01"],
    )
    _stage("a")

    local_handler(ArgumentParser())

    printed = capsys.readouterr().out.strip().splitlines()[-1]
    assert json.loads(printed)["committed_row_count"] == 2
    assert _hits("a") == {"a"}
