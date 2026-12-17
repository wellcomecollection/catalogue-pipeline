import csv
import json
from collections.abc import Generator
from functools import lru_cache
from typing import Any, Literal, overload

import boto3
import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import smart_open
import structlog
from botocore.credentials import (
    AssumeRoleCredentialFetcher,
    CredentialProvider,
    DeferredRefreshableCredentials,
)
from botocore.session import get_session
from pydantic import BaseModel

logger = structlog.get_logger(__name__)


@lru_cache
def get_secret(secret_name: str) -> str:
    """Returns an AWS Secrets Manager secret string associated with a given secret name."""
    secrets_manager_client = boto3.Session().client("secretsmanager")
    response = secrets_manager_client.get_secret_value(SecretId=secret_name)

    secret: str = response["SecretString"]
    return secret


def get_ssm_parameter(parameter_name: str) -> str:
    """Returns an AWS SSM Parameter Store parameter value associated with a given parameter name."""
    ssm_client = boto3.Session().client("ssm")
    response = ssm_client.get_parameter(Name=parameter_name, WithDecryption=True)

    parameter_value: str = response["Parameter"]["Value"]
    return parameter_value


class RoleCredentialProvider(CredentialProvider):
    """Provides credentials for the given role, which botocore renews before they expire."""

    METHOD = "role-credentials"

    def __init__(self, role_arn: str):
        super().__init__()
        self.role_arn = role_arn

    def load(self) -> DeferredRefreshableCredentials:
        source = get_session()
        fetcher = AssumeRoleCredentialFetcher(
            # The stubs type this as taking no arguments, but botocore passes the service name.
            client_creator=source.create_client,  # type: ignore[arg-type]
            source_credentials=source.get_credentials(),
            role_arn=self.role_arn,
        )
        return DeferredRefreshableCredentials(fetcher.fetch_credentials, self.METHOD)


def assumed_role_session(role_arn: str) -> boto3.Session:
    """Returns a session whose clients call AWS as the given role."""
    session = get_session()
    session.get_component("credential_provider").insert_before(
        "env", RoleCredentialProvider(role_arn)
    )
    return boto3.Session(botocore_session=session)


def publish_batch_to_sns(
    topic_arn: str,
    messages: list[str],
    client: Any | None = None,
) -> None:
    """Publishes a batch of up to 10 messages to the specified SNS topic."""

    assert len(messages) <= 10

    request_entries = []
    for i, message in enumerate(messages):
        request_entries.append(
            {
                "Id": f"batch_message_{i}",
                "Message": json.dumps({"default": message}),
                "MessageStructure": "json",
            }
        )

    sns_client = boto3.Session().client("sns") if client is None else client
    response = sns_client.publish_batch(
        TopicArn=topic_arn,
        PublishBatchRequestEntries=request_entries,
    )

    failed = response.get("Failed", [])
    if failed:
        raise RuntimeError(
            f"Failed to publish {len(failed)}/{len(messages)} SNS messages: {failed}"
        )


def get_csv_from_s3(s3_uri: str) -> Generator[Any]:
    logger.info("Downloading from S3", s3_uri=s3_uri)
    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_uri, "r", transport_params=transport_params) as f:
        csv_reader = csv.DictReader(f)

        yield from csv_reader


def write_csv_to_s3(s3_uri: str, items: list[dict]) -> None:
    if not items:
        raise ValueError("Cannot create a CSV file from an empty list.")

    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_uri, "w", transport_params=transport_params) as f:
        csv_writer = csv.DictWriter(f, fieldnames=items[0].keys())
        csv_writer.writeheader()

        for item in items:
            csv_writer.writerow(item)


def df_from_s3_parquet(s3_file_uri: str) -> pl.DataFrame:
    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_file_uri, "rb", transport_params=transport_params) as f:
        df = pl.read_parquet(f)

    return df


def table_from_s3_parquet(
    s3_file_uri: str, columns: list[str] | None = None
) -> pa.Table:
    """Read a parquet file from S3, reading only the named columns, or all of them.
    Nested fields use dotted paths."""
    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_file_uri, "rb", transport_params=transport_params) as f:
        return pq.read_table(f, columns=columns)


def table_to_s3_parquet(table: pa.Table, s3_file_uri: str) -> None:
    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_file_uri, "wb", transport_params=transport_params) as f:
        pq.write_table(table, f)


def df_to_s3_parquet(df: pl.DataFrame, s3_file_uri: str) -> None:
    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_file_uri, "wb", transport_params=transport_params) as f:
        df.write_parquet(f)


def delete_s3_object(s3_uri: str) -> None:
    uri = smart_open.parse_uri(s3_uri)
    boto3.client("s3").delete_object(Bucket=uri.bucket_id, Key=uri.key_id)


def list_s3_objects(bucket: str, prefix: str) -> list[dict]:
    """The listing entry of every object under the prefix, with its Key and Size."""
    paginator = boto3.client("s3").get_paginator("list_objects_v2")
    s3_objects = []
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        s3_objects.extend(page.get("Contents", []))
    return s3_objects


def delete_s3_keys(bucket: str, keys: list[str]) -> dict[str, str]:
    """Delete the objects, returning the S3 error code of each key that was not deleted."""
    s3_client = boto3.client("s3")
    error_codes = {}

    # DeleteObjects takes at most 1000 keys per request.
    for i in range(0, len(keys), 1000):
        response = s3_client.delete_objects(
            Bucket=bucket,
            Delete={"Objects": [{"Key": k} for k in keys[i : i + 1000]], "Quiet": True},
        )
        for error in response.get("Errors", []):
            error_codes[error["Key"]] = error["Code"]
    return error_codes


def delete_s3_objects(bucket: str, prefix: str, suffix: str) -> int:
    """Delete every object under the prefix whose key ends with the suffix, returning the count."""
    keys = []
    for s3_object in list_s3_objects(bucket, prefix):
        if s3_object["Key"].endswith(suffix):
            keys.append(s3_object["Key"])

    if error_codes := delete_s3_keys(bucket, keys):
        raise RuntimeError(f"Failed to delete S3 objects: {error_codes}")
    return len(keys)


def dicts_from_s3_jsonl(s3_uri: str) -> list[dict]:
    """Read a JSONL file from S3 and return its contents as a list of dictionaries"""
    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_uri, "r", transport_params=transport_params) as f:
        return [json.loads(line) for line in f.read().splitlines() if line.strip()]


def pydantic_to_s3_json(model: BaseModel, s3_uri: str) -> None:
    """Create a JSON file from a Pydantic model and save it to S3."""
    transport_params = {"client": boto3.client("s3")}
    with smart_open.open(s3_uri, "w", transport_params=transport_params) as f:
        f.write(model.model_dump_json())


@overload
def pydantic_from_s3_json[T: BaseModel](
    model_type: type[T], s3_uri: str, ignore_missing: Literal[False] = ...
) -> T: ...


@overload
def pydantic_from_s3_json[T: BaseModel](
    model_type: type[T], s3_uri: str, ignore_missing: Literal[True]
) -> T | None: ...


def pydantic_from_s3_json[T: BaseModel](
    model_type: type[T], s3_uri: str, ignore_missing: bool = False
) -> T | None:
    """Create a Pydantic model of type `model_type` from a JSON file stored in S3.

    Without ignore_missing a missing file raises FileNotFoundError, so the
    return is only Optional when ignore_missing is True."""
    try:
        with smart_open.open(s3_uri, "r") as f:
            return model_type.model_validate_json(f.read())
    except (OSError, KeyError) as e:
        # if file does not exist, ignore
        if ignore_missing:
            logger.info("S3 file not found", error=str(e))
            return None

        raise FileNotFoundError(f"S3 file not found: {e}") from e
