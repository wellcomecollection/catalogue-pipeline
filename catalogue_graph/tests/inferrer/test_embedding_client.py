import base64
import json
import math
from io import BytesIO
from typing import Any

import boto3.session
import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    IncompleteReadError,
    ReadTimeoutError,
    ResponseStreamingError,
)

from inferrer import embedding_client
from inferrer.embedding_client import (
    INVALID_VECTOR,
    MAX_IMAGES_PER_REQUEST,
    EmbeddingEndpointError,
    EmbeddingFailure,
    EndpointBusyError,
    ImageEmbeddingClient,
    ModelVersionMismatchError,
    endpoint_runtime_client,
)

ENDPOINT_NAME = "siglip2-test"
MODEL_VERSION = "siglip2-test-p1"
UNIT_VECTOR = [0.6, 0.8, 0.0, 0.0]


class BrokenBody:
    """A response body that raises an error when it is read."""

    def __init__(self, error: Exception):
        self.error = error

    def read(self) -> bytes:
        raise self.error


class StubRuntimeClient:
    """Answers each call with the next response, raising it if it is an error."""

    def __init__(self, *responses: dict | bytes | BrokenBody | Exception):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def invoke_endpoint(self, **kwargs: Any) -> dict:
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, BrokenBody):
            return {"Body": response}
        if isinstance(response, bytes):
            return {"Body": BytesIO(response)}
        return {"Body": BytesIO(json.dumps(response).encode())}


def _ok(image_id: str, embedding: Any = UNIT_VECTOR) -> dict:
    return {"id": image_id, "status": "ok", "embedding": embedding}


def _rejected(image_id: str, code: str) -> dict:
    return {
        "id": image_id,
        "status": "error",
        "error": {"code": code, "message": f"{image_id} was rejected"},
    }


def _response(*results: dict, model_version: str = MODEL_VERSION) -> dict:
    return {"model_version": model_version, "results": list(results)}


def _model_error(status: int) -> ClientError:
    # SageMaker adds the container's status to the error response
    response: Any = {
        "Error": {"Code": "ModelError", "Message": f"Received {status}"},
        "OriginalStatusCode": status,
    }
    return ClientError(response, "InvokeEndpoint")


def _service_error(code: str, status: int = 400) -> ClientError:
    response: Any = {
        "Error": {"Code": code, "Message": code},
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    return ClientError(response, "InvokeEndpoint")


def _client(runtime_client: StubRuntimeClient) -> ImageEmbeddingClient:
    return ImageEmbeddingClient(
        runtime_client,
        endpoint_name=ENDPOINT_NAME,
        model_version=MODEL_VERSION,
        dimensions=len(UNIT_VECTOR),
    )


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("time.sleep", lambda seconds: None)


def test_embed_sends_the_images_in_one_request() -> None:
    runtime_client = StubRuntimeClient(_response(_ok("imgA"), _ok("imgB")))

    _client(runtime_client).embed({"imgA": b"jpeg-a", "imgB": b"jpeg-b"})

    (call,) = runtime_client.calls
    assert call["EndpointName"] == ENDPOINT_NAME
    assert call["ContentType"] == "application/json"
    assert json.loads(call["Body"]) == {
        "images": [
            {"id": "imgA", "data": base64.b64encode(b"jpeg-a").decode()},
            {"id": "imgB", "data": base64.b64encode(b"jpeg-b").decode()},
        ]
    }


def test_embed_returns_a_vector_or_a_failure_for_each_image() -> None:
    runtime_client = StubRuntimeClient(
        _response(_ok("imgA"), _rejected("imgB", "undecodable_image"))
    )

    embeddings = _client(runtime_client).embed({"imgA": b"a", "imgB": b"b"})

    assert embeddings["imgA"] == pytest.approx(UNIT_VECTOR)
    assert embeddings["imgB"] == EmbeddingFailure(
        "undecodable_image", "imgB was rejected"
    )


def test_embed_makes_no_request_without_images() -> None:
    runtime_client = StubRuntimeClient()

    assert _client(runtime_client).embed({}) == {}
    assert runtime_client.calls == []


def test_embed_refuses_more_images_than_one_request_holds() -> None:
    runtime_client = StubRuntimeClient()
    images = {f"img{index}": b"jpeg" for index in range(MAX_IMAGES_PER_REQUEST + 1)}

    with pytest.raises(ValueError, match="33 images in one request"):
        _client(runtime_client).embed(images)

    assert runtime_client.calls == []


def test_embed_returns_a_vector_of_length_one() -> None:
    # Within the tolerance, but not exactly unit length
    embedding = [0.6003, 0.8004, 0.0, 0.0]
    runtime_client = StubRuntimeClient(_response(_ok("imgA", embedding)))

    vector = _client(runtime_client).embed({"imgA": b"a"})["imgA"]

    assert isinstance(vector, list)
    assert math.sqrt(sum(value * value for value in vector)) == pytest.approx(1)


@pytest.mark.parametrize(
    ("embedding", "message"),
    [
        ([0.6, 0.8, 0.0], "shape"),
        ([[0.6, 0.8, 0.0, 0.0]], "shape"),
        (None, "shape"),
        ([0.6, "a", 0.0, 0.0], "not numeric"),
        ({"values": UNIT_VECTOR}, "not numeric"),
        ([0.6, 0.8, 0.0, float("nan")], "non-finite"),
        ([0.6, 0.8, 0.0, float("inf")], "non-finite"),
        ([0.5, 0.5, 0.0, 0.0], "expected 1"),
        ([0.0, 0.0, 0.0, 0.0], "expected 1"),
    ],
)
def test_an_invalid_vector_is_a_failure_for_that_image_only(
    embedding: Any, message: str
) -> None:
    runtime_client = StubRuntimeClient(
        _response(_ok("imgA"), _ok("imgBad", embedding), _ok("imgB"))
    )

    embeddings = _client(runtime_client).embed(
        {"imgA": b"a", "imgBad": b"bad", "imgB": b"b"}
    )

    failure = embeddings["imgBad"]
    assert isinstance(failure, EmbeddingFailure)
    assert failure.code == INVALID_VECTOR
    assert message in failure.message
    assert embeddings["imgA"] == pytest.approx(UNIT_VECTOR)
    assert embeddings["imgB"] == pytest.approx(UNIT_VECTOR)


def test_embed_fails_when_the_endpoint_reports_another_model_version() -> None:
    runtime_client = StubRuntimeClient(
        _response(_ok("imgA"), model_version="siglip2-test-p2")
    )

    with pytest.raises(ModelVersionMismatchError, match="siglip2-test-p2"):
        _client(runtime_client).embed({"imgA": b"a"})


@pytest.mark.parametrize(
    "results",
    [
        [_ok("imgA")],
        [_ok("imgB"), _ok("imgA")],
        [_ok("imgA"), _ok("imgB"), _ok("imgC")],
        [_ok("imgA"), _ok("imgA")],
    ],
)
def test_embed_fails_when_the_results_do_not_match_the_request(
    results: list[dict],
) -> None:
    runtime_client = StubRuntimeClient(_response(*results))

    with pytest.raises(EmbeddingEndpointError, match="different images"):
        _client(runtime_client).embed({"imgA": b"a", "imgB": b"b"})


@pytest.mark.parametrize(
    "error",
    [
        _model_error(429),
        _model_error(503),
        _service_error("ThrottlingException"),
        _service_error("ServiceUnavailable"),
        _service_error("InternalFailure", status=500),
        _service_error("ModelNotReadyError", status=429),
        _service_error("502", status=502),
        EndpointConnectionError(endpoint_url="https://runtime.test"),
        ReadTimeoutError(endpoint_url="https://runtime.test"),
    ],
)
def test_embed_retries_while_the_endpoint_is_busy(
    error: Exception, no_sleep: None
) -> None:
    runtime_client = StubRuntimeClient(error, error, _response(_ok("imgA")))

    embeddings = _client(runtime_client).embed({"imgA": b"a"})

    assert embeddings["imgA"] == pytest.approx(UNIT_VECTOR)
    assert len(runtime_client.calls) == 3


@pytest.mark.parametrize(
    "error",
    [
        ReadTimeoutError(endpoint_url="https://runtime.test"),
        ResponseStreamingError(error="connection broken"),
        IncompleteReadError(actual_bytes=10, expected_bytes=20),
    ],
)
def test_embed_retries_when_the_response_body_cannot_be_read(
    error: Exception, no_sleep: None
) -> None:
    runtime_client = StubRuntimeClient(BrokenBody(error), _response(_ok("imgA")))

    embeddings = _client(runtime_client).embed({"imgA": b"a"})

    assert embeddings["imgA"] == pytest.approx(UNIT_VECTOR)
    assert len(runtime_client.calls) == 2


def test_embed_does_not_retry_a_response_that_is_not_json(no_sleep: None) -> None:
    runtime_client = StubRuntimeClient(b"<html>", _response(_ok("imgA")))

    with pytest.raises(EmbeddingEndpointError, match="not JSON") as raised:
        _client(runtime_client).embed({"imgA": b"a"})

    assert not isinstance(raised.value, EndpointBusyError)
    assert len(runtime_client.calls) == 1


def test_embed_gives_up_when_the_endpoint_stays_busy(
    monkeypatch: pytest.MonkeyPatch, no_sleep: None
) -> None:
    monkeypatch.setattr(embedding_client, "RETRY_SECONDS", 0)
    runtime_client = StubRuntimeClient(_model_error(429), _response(_ok("imgA")))

    with pytest.raises(EndpointBusyError, match="Received 429"):
        _client(runtime_client).embed({"imgA": b"a"})

    assert len(runtime_client.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        _model_error(400),
        _model_error(413),
        _model_error(500),
        _service_error("ValidationError"),
        _service_error("AccessDeniedException", status=403),
    ],
)
def test_embed_does_not_retry_a_request_that_cannot_succeed(
    error: ClientError,
) -> None:
    runtime_client = StubRuntimeClient(error, _response(_ok("imgA")))

    with pytest.raises(EmbeddingEndpointError) as raised:
        _client(runtime_client).embed({"imgA": b"a"})

    assert not isinstance(raised.value, EndpointBusyError)
    assert len(runtime_client.calls) == 1


def test_the_runtime_client_calls_the_endpoint_as_the_invoke_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role_arns = []

    def session(role_arn: str) -> boto3.session.Session:
        role_arns.append(role_arn)
        return boto3.session.Session(
            aws_access_key_id="key", aws_secret_access_key="secret"
        )

    parameters = {"/catalogue_pipeline/image_embedder/invoke_role_arn": "role-arn"}
    monkeypatch.setattr(embedding_client, "get_ssm_parameter", parameters.__getitem__)
    monkeypatch.setattr(embedding_client, "assumed_role_session", session)

    client = endpoint_runtime_client()

    assert role_arns == ["role-arn"]
    assert client.meta.service_model.service_name == "sagemaker-runtime"
    assert client.meta.region_name == "eu-west-2"


def test_the_runtime_client_waits_for_sagemaker_and_leaves_retries_to_the_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = boto3.session.Session(
        aws_access_key_id="key", aws_secret_access_key="secret"
    )
    monkeypatch.setattr(embedding_client, "get_ssm_parameter", lambda name: name)
    monkeypatch.setattr(embedding_client, "assumed_role_session", lambda arn: session)

    config = endpoint_runtime_client().meta.config

    # SageMaker gives the model 60 seconds
    assert config.read_timeout > 60
    assert config.retries["total_max_attempts"] == 1
