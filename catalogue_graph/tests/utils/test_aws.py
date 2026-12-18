from datetime import UTC, datetime, timedelta
from typing import Any

import boto3.session
import pytest
from botocore.session import Session

from tests.mocks import MockS3Client
from utils import aws
from utils.aws import (
    assumed_role_session,
    delete_s3_keys,
    delete_s3_objects,
    list_s3_objects,
)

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


def _report_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """Makes every delete request report that its first key was not deleted."""

    def report_error(self: MockS3Client, Bucket: str, Delete: dict) -> dict:  # noqa: N803
        key = Delete["Objects"][0]["Key"]
        return {"Errors": [{"Key": key, "Code": "AccessDenied", "Message": "Denied"}]}

    monkeypatch.setattr(MockS3Client, "delete_objects", report_error)


def test_delete_s3_keys_returns_the_error_codes_of_every_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report_errors(monkeypatch)

    assert delete_s3_keys(BUCKET, _keys(1500)) == {
        "prefix/0.parquet": "AccessDenied",
        "prefix/1000.parquet": "AccessDenied",
    }


def test_delete_s3_objects_raises_when_a_key_is_not_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report_errors(monkeypatch)
    MockS3Client.add_list_objects_response(
        BUCKET, "prefix/", [{"Key": "prefix/0.parquet", "Size": 1}]
    )

    with pytest.raises(RuntimeError, match="AccessDenied"):
        delete_s3_objects(BUCKET, "prefix/", ".parquet")


ROLE_ARN = "arn:aws:iam::000000000000:role/test-role"


class FakeStsClient:
    """Issues numbered credentials that expire after the given time."""

    def __init__(self, lifetime: timedelta):
        self.lifetime = lifetime
        self.calls: list[dict] = []

    def assume_role(self, **kwargs: Any) -> dict:
        self.calls.append(kwargs)
        number = len(self.calls)
        return {
            "Credentials": {
                "AccessKeyId": f"assumed-key-{number}",
                "SecretAccessKey": f"assumed-secret-{number}",
                "SessionToken": f"assumed-token-{number}",
                "Expiration": datetime.now(UTC) + self.lifetime,
            }
        }


class FakeStsSession(Session):
    """A botocore session whose STS client is the given one."""

    sts_client: FakeStsClient

    def create_client(self, service_name: str, *args: Any, **kwargs: Any) -> Any:
        if service_name == "sts":
            return self.sts_client
        return super().create_client(service_name, *args, **kwargs)


def _mock_sts(monkeypatch: pytest.MonkeyPatch, lifetime: timedelta) -> FakeStsClient:
    """Give the caller credentials of its own and an STS that issues role credentials."""
    sts_client = FakeStsClient(lifetime)

    def get_session() -> Session:
        session = FakeStsSession()
        session.sts_client = sts_client
        return session

    monkeypatch.setattr(aws, "get_session", get_session)
    monkeypatch.setattr("boto3.Session", boto3.session.Session)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "caller-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "caller-secret")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    return sts_client


def _credentials(session: boto3.session.Session) -> Any:
    credentials = session.get_credentials()
    assert credentials is not None
    return credentials


def test_assumed_role_session_uses_the_credentials_of_the_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sts_client = _mock_sts(monkeypatch, lifetime=timedelta(hours=1))

    session = assumed_role_session(ROLE_ARN)
    credentials = _credentials(session).get_frozen_credentials()

    assert credentials.access_key == "assumed-key-1"
    assert credentials.token == "assumed-token-1"
    (call,) = sts_client.calls
    assert call["RoleArn"] == ROLE_ARN


def test_assumed_role_session_signs_client_requests_as_the_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_sts(monkeypatch, lifetime=timedelta(hours=1))

    client = assumed_role_session(ROLE_ARN).client(
        "sagemaker-runtime", region_name="eu-west-2"
    )
    credentials = client._request_signer._credentials.get_frozen_credentials()

    assert credentials.access_key == "assumed-key-1"
    assert client.meta.region_name == "eu-west-2"


def test_assumed_role_session_does_not_assume_the_role_until_it_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sts_client = _mock_sts(monkeypatch, lifetime=timedelta(hours=1))

    assumed_role_session(ROLE_ARN).client("sagemaker-runtime", region_name="eu-west-2")

    assert sts_client.calls == []


def test_assumed_role_session_keeps_credentials_that_are_not_about_to_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sts_client = _mock_sts(monkeypatch, lifetime=timedelta(hours=1))

    credentials = _credentials(assumed_role_session(ROLE_ARN))
    credentials.get_frozen_credentials()
    second = credentials.get_frozen_credentials()

    assert second.access_key == "assumed-key-1"
    assert len(sts_client.calls) == 1


def test_assumed_role_session_renews_credentials_that_are_about_to_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sts_client = _mock_sts(monkeypatch, lifetime=timedelta(minutes=5))

    credentials = _credentials(assumed_role_session(ROLE_ARN))
    credentials.get_frozen_credentials()
    second = credentials.get_frozen_credentials()

    assert second.access_key == "assumed-key-2"
    assert len(sts_client.calls) == 2
