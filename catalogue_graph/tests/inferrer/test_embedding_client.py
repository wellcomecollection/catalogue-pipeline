import base64
import json
import math
from io import BytesIO
from typing import Any

import pytest
from botocore.exceptions import ClientError

from inferrer.embedding_client import (
    INVALID_VECTOR,
    MAX_IMAGES_PER_REQUEST,
    EmbeddingEndpointError,
    EmbeddingFailure,
    EndpointBusyError,
    ImageEmbeddingClient,
    ModelVersionMismatchError,
)

ENDPOINT_NAME = "siglip2-test"
MODEL_VERSION = "siglip2-test-p1"
UNIT_VECTOR = [0.6, 0.8, 0.0, 0.0]


class StubRuntimeClient:
    """Answers each call with the next response, raising it if it is an error."""

    def __init__(self, *responses: dict | Exception):
        self.responses = list(responses)
        self.calls: list[dict] = []

    def invoke_endpoint(self, **kwargs: Any) -> dict:
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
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


def _service_error(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": code}}, "InvokeEndpoint")


def _client(
    runtime_client: StubRuntimeClient, retry_seconds: float = 300
) -> ImageEmbeddingClient:
    return ImageEmbeddingClient(
        runtime_client,
        endpoint_name=ENDPOINT_NAME,
        model_version=MODEL_VERSION,
        dimensions=len(UNIT_VECTOR),
        retry_seconds=retry_seconds,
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
    ],
)
def test_embed_retries_while_the_endpoint_is_busy(
    error: ClientError, no_sleep: None
) -> None:
    runtime_client = StubRuntimeClient(error, error, _response(_ok("imgA")))

    embeddings = _client(runtime_client).embed({"imgA": b"a"})

    assert embeddings["imgA"] == pytest.approx(UNIT_VECTOR)
    assert len(runtime_client.calls) == 3


def test_embed_gives_up_when_the_endpoint_stays_busy(no_sleep: None) -> None:
    runtime_client = StubRuntimeClient(_model_error(429), _response(_ok("imgA")))

    with pytest.raises(EndpointBusyError, match="Received 429"):
        _client(runtime_client, retry_seconds=0).embed({"imgA": b"a"})

    assert len(runtime_client.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        _model_error(400),
        _model_error(413),
        _model_error(500),
        _service_error("ValidationError"),
        _service_error("AccessDeniedException"),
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
