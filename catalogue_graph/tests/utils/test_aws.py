from typing import Any

import pytest

from tests.mocks import MockS3Client
from utils.aws import delete_s3_keys, list_s3_objects

BUCKET = "test-bucket"


def _keys(count: int) -> list[str]:
    return [f"prefix/{index}.parquet" for index in range(count)]


def test_list_s3_objects_returns_the_objects_of_every_page() -> None:
    first, second, third = (
        {"Key": "prefix/a.parquet", "Size": 1},
        {"Key": "prefix/b.parquet", "Size": 2},
        {"Key": "prefix/c.parquet", "Size": 3},
    )
    MockS3Client.add_list_objects_response(
        BUCKET, "prefix/", [{"Contents": [first, second]}, {"Contents": [third]}]
    )

    assert list_s3_objects(BUCKET, "prefix/") == [first, second, third]
    assert MockS3Client.list_objects_v2_calls == [(BUCKET, "prefix/")]


def test_list_s3_objects_returns_nothing_for_an_empty_prefix() -> None:
    assert list_s3_objects(BUCKET, "prefix/") == []


@pytest.mark.parametrize(
    "key_count, request_sizes",
    [(0, []), (3, [3]), (2500, [1000, 1000, 500])],
    ids=["no keys", "one request", "a request per 1000 keys"],
)
def test_delete_s3_keys_deletes_at_most_1000_keys_per_request(
    monkeypatch: pytest.MonkeyPatch, key_count: int, request_sizes: list[int]
) -> None:
    delete_objects = MockS3Client.delete_objects
    requests = []

    def record_request(self: MockS3Client, Bucket: str, Delete: dict) -> dict:  # noqa: N803
        requests.append(len(Delete["Objects"]))
        return delete_objects(self, Bucket, Delete)

    monkeypatch.setattr(MockS3Client, "delete_objects", record_request)

    delete_s3_keys(BUCKET, _keys(key_count))

    assert requests == request_sizes
    assert MockS3Client.deleted_keys == [(BUCKET, key) for key in _keys(key_count)]


def test_delete_s3_keys_raises_when_a_key_is_not_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def report_error(*args: Any, **kwargs: Any) -> dict:
        return {"Errors": [{"Key": "prefix/0.parquet", "Code": "AccessDenied"}]}

    monkeypatch.setattr(MockS3Client, "delete_objects", report_error)

    with pytest.raises(RuntimeError, match="AccessDenied"):
        delete_s3_keys(BUCKET, _keys(1))
