"""Client for the image embedding endpoint in the Machine Learning account."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import backoff
import numpy as np
import structlog
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    ConnectionError,
    HTTPClientError,
    IncompleteReadError,
)

from utils.aws import assumed_role_session, get_ssm_parameter

logger = structlog.get_logger(__name__)

# The endpoint rejects a request with more images than this.
MAX_IMAGES_PER_REQUEST = 32
# How far a vector's length may be from 1 before it is treated as invalid.
NORM_TOLERANCE = 1e-3

# Holds the ARN of the role in the Machine Learning account that may call the endpoints.
INVOKE_ROLE_ARN_PARAMETER = "/catalogue_pipeline/image_embedder/invoke_role_arn"

# The failure code for a vector that the endpoint returned and the client rejected.
INVALID_VECTOR = "invalid_vector"

# The endpoint is busy or restarting, and the same request can succeed later.
RETRYABLE_MODEL_STATUSES = {429, 503}
RETRYABLE_ERROR_CODES = {"ThrottlingException", "ServiceUnavailable"}
# SageMaker itself failed or could not be reached, as opposed to the model.
RETRYABLE_SERVICE_STATUSES = {429, 500, 502, 503, 504}
# How long a request is retried while the endpoint is busy.
RETRY_SECONDS = 300

# SageMaker waits 60 seconds for the model, so its answer arrives within the read
# timeout. The client retries by itself, so botocore makes one attempt.
RUNTIME_CLIENT_CONFIG = Config(
    connect_timeout=10, read_timeout=70, retries={"total_max_attempts": 1}
)


class EmbeddingEndpointError(Exception):
    """Raised when a request fails as a whole, or its response cannot be trusted."""


class EndpointBusyError(EmbeddingEndpointError):
    """Raised when the endpoint is still busy or unavailable after every retry."""


class ModelVersionMismatchError(EmbeddingEndpointError):
    """Raised when the endpoint reports a model version other than the configured one."""


@dataclass(frozen=True)
class EmbeddingFailure:
    """Why one image has no vector."""

    code: str
    message: str


def endpoint_runtime_client(region: str = "eu-west-2") -> Any:
    """Build a SageMaker runtime client that calls the endpoint as the invoke role."""
    role_arn = get_ssm_parameter(INVOKE_ROLE_ARN_PARAMETER)
    return assumed_role_session(role_arn).client(
        "sagemaker-runtime", region_name=region, config=RUNTIME_CLIENT_CONFIG
    )


def _is_retryable(error: ClientError) -> bool:
    code = error.response.get("Error", {}).get("Code")
    if code == "ModelError":
        return error.response.get("OriginalStatusCode") in RETRYABLE_MODEL_STATUSES
    status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in RETRYABLE_ERROR_CODES or status in RETRYABLE_SERVICE_STATUSES


def _log_retry(details: Any) -> None:
    client = details["args"][0]
    logger.warning(
        "Image embedding endpoint busy, retrying",
        endpoint_name=client.endpoint_name,
        error=str(details["exception"]),
        tries=details["tries"],
    )


class ImageEmbeddingClient:
    def __init__(
        self,
        runtime_client: Any,
        endpoint_name: str,
        model_version: str,
        dimensions: int,
    ):
        self.runtime_client = runtime_client
        self.endpoint_name = endpoint_name
        self.model_version = model_version
        self.dimensions = dimensions

    def embed(
        self, images: dict[str, bytes]
    ) -> dict[str, list[float] | EmbeddingFailure]:
        """Embed a batch of JPEGs, returning a unit-length vector or a failure for each id."""
        if not images:
            return {}
        if len(images) > MAX_IMAGES_PER_REQUEST:
            raise ValueError(
                f"{len(images)} images in one request, "
                f"the endpoint accepts {MAX_IMAGES_PER_REQUEST}"
            )

        body = json.dumps(
            {
                "images": [
                    {"id": image_id, "data": base64.b64encode(data).decode("ascii")}
                    for image_id, data in images.items()
                ]
            }
        )
        response = self._invoke(body)

        reported_version = response.get("model_version")
        if reported_version != self.model_version:
            raise ModelVersionMismatchError(
                f"Endpoint {self.endpoint_name} reported model version "
                f"{reported_version}, expected {self.model_version}"
            )

        results = response.get("results", [])
        returned_ids = [result.get("id") for result in results]
        if returned_ids != list(images):
            raise EmbeddingEndpointError(
                f"Endpoint {self.endpoint_name} returned results for different "
                "images, or in a different order, than the request"
            )

        return {result["id"]: self._parse_result(result) for result in results}

    @backoff.on_exception(
        backoff.expo,
        EndpointBusyError,
        max_time=lambda: RETRY_SECONDS,
        jitter=backoff.full_jitter,
        on_backoff=_log_retry,
    )
    def _invoke(self, body: str) -> dict:
        try:
            response = self.runtime_client.invoke_endpoint(
                EndpointName=self.endpoint_name,
                ContentType="application/json",
                Accept="application/json",
                Body=body,
            )
            # The body arrives after the call returns, so reading it can fail too
            parsed: dict = json.loads(response["Body"].read())
        except ClientError as e:
            if _is_retryable(e):
                raise EndpointBusyError(str(e)) from e
            raise EmbeddingEndpointError(str(e)) from e
        except (ConnectionError, HTTPClientError, IncompleteReadError) as e:
            # The endpoint could not be reached, or did not answer in full and in time
            raise EndpointBusyError(str(e)) from e
        except json.JSONDecodeError as e:
            raise EmbeddingEndpointError(f"Response is not JSON: {e}") from e

        return parsed

    def _parse_result(self, result: dict) -> list[float] | EmbeddingFailure:
        if result.get("status") != "ok":
            error = result.get("error") or {}
            return EmbeddingFailure(
                code=error.get("code", "unknown"), message=error.get("message", "")
            )

        try:
            vector = np.asarray(result.get("embedding"), dtype=np.float32)
        except (ValueError, TypeError) as e:
            return EmbeddingFailure(INVALID_VECTOR, f"Vector is not numeric: {e}")
        if vector.shape != (self.dimensions,):
            return EmbeddingFailure(
                INVALID_VECTOR,
                f"Vector has shape {vector.shape}, expected ({self.dimensions},)",
            )
        if not np.isfinite(vector).all():
            return EmbeddingFailure(INVALID_VECTOR, "Vector has non-finite values")

        norm = float(np.linalg.norm(vector))
        if abs(norm - 1) > NORM_TOLERANCE:
            return EmbeddingFailure(
                INVALID_VECTOR, f"Vector has length {norm:.4f}, expected 1"
            )

        normalised: list[float] = (vector / np.linalg.norm(vector)).tolist()
        return normalised
