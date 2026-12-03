import json
from datetime import datetime
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from inferrer.adapters import (
    ASPECT_RATIO_INFERRER,
    FEATURE_INFERRER,
    FEATURE_VECTOR_SIZE,
    PALETTE_INFERRER,
    Inferrer,
)
from inferrer.config import ImageInferenceConfig
from inferrer.image_downloader import ImageDownloadError, file_url, local_image_path
from inferrer.models import InferenceManagerEvent
from inferrer.steps import inference_manager
from inferrer.steps.inference_manager import (
    PoisonedImageError,
    event_validator,
    generate_operations,
    validate_inferred,
)
from ingestor.models.augmented.image import InferredData
from tests.inferrer.factories import (
    encode_floats,
    initial_image_doc,
    make_initial_image,
)
from tests.mocks import (
    MockCloudwatchClient,
    MockElasticsearchClient,
    MockRequest,
    mock_es_secrets,
)
from utils.aws import pydantic_to_s3_json

PIPELINE_DATE = "2026-06-01"
THUMBNAIL_URL = "http://iiif.test/image/imgA/full/!400,400/0/default.jpg"
INFO_JSON_URL = "http://iiif.test/image/imgA/info.json"


def _valid_inferred(**overrides: object) -> InferredData:
    base: dict = {
        "features": [0.1] * FEATURE_VECTOR_SIZE,
        "palette_embedding": [0.2, 0.3],
        "average_color_hex": "#abcdef",
        "aspect_ratio": 1.2,
    }
    base.update(overrides)
    return InferredData(**base)


def _mock_inferrers(query_url: str, features: list[float] | None = None) -> None:
    features = features if features is not None else [0.1] * FEATURE_VECTOR_SIZE
    responses: dict[str, dict] = {
        "feature": {"features_b64": encode_floats(features)},
        "palette": {
            "palette_embedding": encode_floats([0.2, 0.3]),
            "average_color_hex": "#abcdef",
        },
        "aspect_ratio": {"aspect_ratio": 1.2},
    }
    for inferrer in (FEATURE_INFERRER, PALETTE_INFERRER, ASPECT_RATIO_INFERRER):
        MockRequest.mock_response(
            method="GET",
            url=f"{inferrer.base_url}{inferrer.path}",
            params={"query_url": query_url},
            json_data=responses[inferrer.name],
        )


def test_validate_inferred_accepts_complete_data() -> None:
    validate_inferred("img1", _valid_inferred())


@pytest.mark.parametrize(
    "overrides",
    [
        {"features": [0.1] * 10},
        {"features": []},
        {"palette_embedding": []},
        {"average_color_hex": None},
        {"aspect_ratio": None},
    ],
)
def test_validate_inferred_rejects_poisoned_data(overrides: dict) -> None:
    with pytest.raises(PoisonedImageError):
        validate_inferred("img1", _valid_inferred(**overrides))


def test_generate_operations_uses_external_gte_versioning() -> None:
    image = make_initial_image("imgA", INFO_JSON_URL)
    augmented = inference_manager._build_augmented(image, _valid_inferred())

    operations = list(
        generate_operations(f"images-augmented-{PIPELINE_DATE}", [augmented])
    )

    expected_version = int(
        datetime.fromisoformat("2026-06-10T12:00:00Z").timestamp() * 1000
    )
    assert operations == [
        {
            "_index": f"images-augmented-{PIPELINE_DATE}",
            "_id": "imgA",
            "_source": operations[0]["_source"],
            "_version": expected_version,
            "_version_type": "external_gte",
        }
    ]
    # augmentedTime and inferredData are present in the serialised state.
    assert "augmentedTime" in operations[0]["_source"]["state"]
    assert len(operations[0]["_source"]["state"]["inferredData"]["features"]) == (
        FEATURE_VECTOR_SIZE
    )


def test_handler_indexes_augmented_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    mock_es_secrets("inferrer", PIPELINE_DATE)

    image = make_initial_image("imgA", INFO_JSON_URL)
    MockElasticsearchClient.index(
        index=f"images-initial-{PIPELINE_DATE}",
        id="imgA",
        document=initial_image_doc("imgA", INFO_JSON_URL),
    )
    MockRequest.mock_response(method="GET", url=THUMBNAIL_URL, content_bytes=b"jpeg")
    _mock_inferrers(file_url(local_image_path(image, str(tmp_path))))

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    result = inference_manager.handler(event, es_mode="private")

    assert result.processed == 1
    assert result.augmented == 1

    indexed = MockElasticsearchClient.inputs
    assert len(indexed) == 1
    assert indexed[0]["_index"] == f"images-augmented-{PIPELINE_DATE}"
    assert indexed[0]["_id"] == "imgA"
    assert "augmentedTime" in indexed[0]["_source"]["state"]


def _jpeg(width: int, height: int) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height)).save(buffer, format="JPEG")
    return buffer.getvalue()


def _sidecar_url(inferrer: Inferrer) -> str:
    return f"{inferrer.base_url}{inferrer.path}"


def _mock_sidecars(query_url: str, config: ImageInferenceConfig) -> None:
    responses: dict[str, dict] = {
        "feature": {"features_b64": encode_floats([0.1] * FEATURE_VECTOR_SIZE)},
        "palette": {
            "palette_embedding": encode_floats([0.2, 0.3]),
            "average_color_hex": "#abcdef",
        },
        "aspect_ratio": {"aspect_ratio": 1.2},
    }
    for inferrer in config.sidecars:
        MockRequest.mock_response(
            method="GET",
            url=_sidecar_url(inferrer),
            params={"query_url": query_url},
            json_data=responses[inferrer.name],
        )


def _seed_image_for_in_process_inference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    thumbnail: bytes,
    config: ImageInferenceConfig,
) -> None:
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    monkeypatch.setattr(inference_manager, "INFERENCE_CONFIG", config)
    mock_es_secrets("inferrer", PIPELINE_DATE)

    image = make_initial_image("imgA", INFO_JSON_URL)
    MockElasticsearchClient.index(
        index=f"images-initial-{PIPELINE_DATE}",
        id="imgA",
        document=initial_image_doc("imgA", INFO_JSON_URL),
    )
    MockRequest.mock_response(method="GET", url=THUMBNAIL_URL, content_bytes=thumbnail)
    _mock_sidecars(file_url(local_image_path(image, str(tmp_path))), config)


def test_handler_computes_the_aspect_ratio_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_image_for_in_process_inference(
        tmp_path,
        monkeypatch,
        _jpeg(400, 200),
        ImageInferenceConfig(aspect_ratio_in_process=True),
    )

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    inference_manager.handler(event, es_mode="private")

    indexed = MockElasticsearchClient.inputs
    assert len(indexed) == 1
    assert indexed[0]["_source"]["state"]["inferredData"]["aspectRatio"] == 2.0


def test_handler_computes_the_palette_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_image_for_in_process_inference(
        tmp_path,
        monkeypatch,
        _jpeg(400, 200),
        ImageInferenceConfig(palette_in_process=True),
    )

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    inference_manager.handler(event, es_mode="private")

    indexed = MockElasticsearchClient.inputs
    assert len(indexed) == 1
    inferred = indexed[0]["_source"]["state"]["inferredData"]
    assert len(inferred["paletteEmbedding"]) == 1000
    assert inferred["averageColorHex"] == "#000000"
    assert inferred["aspectRatio"] == 1.2


def test_handler_calls_only_the_feature_sidecar_when_the_rest_is_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_image_for_in_process_inference(
        tmp_path,
        monkeypatch,
        _jpeg(400, 200),
        ImageInferenceConfig(aspect_ratio_in_process=True, palette_in_process=True),
    )

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    inference_manager.handler(event, es_mode="private")

    indexed = MockElasticsearchClient.inputs
    assert len(indexed) == 1
    inferred = indexed[0]["_source"]["state"]["inferredData"]
    assert len(inferred["paletteEmbedding"]) == 1000
    assert inferred["averageColorHex"] == "#000000"
    assert inferred["aspectRatio"] == 2.0
    called_urls = [call["url"] for call in MockRequest.calls]
    assert called_urls == [THUMBNAIL_URL, _sidecar_url(FEATURE_INFERRER)]


@pytest.mark.parametrize(
    "config",
    [
        ImageInferenceConfig(aspect_ratio_in_process=True),
        ImageInferenceConfig(palette_in_process=True),
        ImageInferenceConfig(aspect_ratio_in_process=True, palette_in_process=True),
    ],
)
def test_handler_fails_on_an_image_that_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: ImageInferenceConfig
) -> None:
    _seed_image_for_in_process_inference(tmp_path, monkeypatch, b"not an image", config)

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(PoisonedImageError, match="Image imgA cannot be read"):
        inference_manager.handler(event, es_mode="private")

    assert MockElasticsearchClient.inputs == []


def test_handler_fails_on_a_truncated_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    truncated = _jpeg(400, 200)[:400]
    config = ImageInferenceConfig(palette_in_process=True)
    _seed_image_for_in_process_inference(tmp_path, monkeypatch, truncated, config)

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(PoisonedImageError, match="Image imgA cannot be read"):
        inference_manager.handler(event, es_mode="private")

    assert MockElasticsearchClient.inputs == []


def test_handler_fails_on_an_image_truncated_after_its_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffer = BytesIO()
    Image.effect_noise((400, 200), 64).convert("RGB").save(buffer, format="JPEG")
    truncated = buffer.getvalue()[: len(buffer.getvalue()) // 2]
    config = ImageInferenceConfig(aspect_ratio_in_process=True, palette_in_process=True)
    _seed_image_for_in_process_inference(tmp_path, monkeypatch, truncated, config)

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(PoisonedImageError, match="Image imgA cannot be read"):
        inference_manager.handler(event, es_mode="private")

    assert MockElasticsearchClient.inputs == []


def test_handler_fails_on_an_image_larger_than_pillow_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    config = ImageInferenceConfig(aspect_ratio_in_process=True)
    _seed_image_for_in_process_inference(tmp_path, monkeypatch, _jpeg(400, 200), config)

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(PoisonedImageError, match="Image imgA cannot be read"):
        inference_manager.handler(event, es_mode="private")

    assert MockElasticsearchClient.inputs == []


def test_handler_fails_and_indexes_nothing_on_poison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    mock_es_secrets("inferrer", PIPELINE_DATE)

    image = make_initial_image("imgA", INFO_JSON_URL)
    MockElasticsearchClient.index(
        index=f"images-initial-{PIPELINE_DATE}",
        id="imgA",
        document=initial_image_doc("imgA", INFO_JSON_URL),
    )
    MockRequest.mock_response(method="GET", url=THUMBNAIL_URL, content_bytes=b"jpeg")
    # Feature vector of the wrong length -> poisoned doc -> the task must fail.
    _mock_inferrers(
        file_url(local_image_path(image, str(tmp_path))), features=[0.1] * 10
    )

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(PoisonedImageError):
        inference_manager.handler(event, es_mode="private")

    assert MockElasticsearchClient.inputs == []


def test_event_validator_resolves_s3_ref() -> None:
    # find_work writes the partition to S3 and the Map passes a small ref; the
    # task must resolve the ref back to the full event.
    s3_uri = "s3://wellcomecollection-catalogue-graph/inferrer/test/partition-0.json"
    partition = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["x", "y"]
    )
    pydantic_to_s3_json(partition, s3_uri)

    resolved = event_validator(json.dumps({"s3_uri": s3_uri, "count": 2}))

    assert resolved.ids == ["x", "y"]
    assert resolved.pipeline_date == PIPELINE_DATE


def test_event_validator_parses_inline_event() -> None:
    # Backward-compat: a local/CLI invocation passes the event inline.
    raw = json.dumps(
        {"pipeline_date": PIPELINE_DATE, "graph_date": "2026-01-01", "ids": ["a"]}
    )

    resolved = event_validator(raw)

    assert resolved.ids == ["a"]
    assert resolved.pipeline_date == PIPELINE_DATE
    assert resolved.graph_date == "2026-01-01"


def test_handler_skips_permanently_undownloadable_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A 404 asset is skipped and counted; the rest of the batch still indexes."""
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    mock_es_secrets("inferrer", PIPELINE_DATE)

    good = make_initial_image("imgA", INFO_JSON_URL)
    bad_info = "http://iiif.test/image/imgGone/info.json"
    bad_thumb = "http://iiif.test/image/imgGone/full/!400,400/0/default.jpg"
    for cid, url in [("imgA", INFO_JSON_URL), ("imgGone", bad_info)]:
        MockElasticsearchClient.index(
            index=f"images-initial-{PIPELINE_DATE}",
            id=cid,
            document=initial_image_doc(cid, url),
        )
    MockRequest.mock_response(method="GET", url=THUMBNAIL_URL, content_bytes=b"jpeg")
    MockRequest.mock_response(method="GET", url=bad_thumb, status_code=404)
    _mock_inferrers(file_url(local_image_path(good, str(tmp_path))))

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA", "imgGone"]
    )
    result = inference_manager.handler(event, es_mode="private")

    assert result.processed == 2
    assert result.augmented == 1
    assert result.download_failure_count == 1
    indexed = MockElasticsearchClient.inputs
    assert [d["_id"] for d in indexed] == ["imgA"]
    reported = [
        m
        for m in MockCloudwatchClient.metrics_reported
        if m["metric_name"] == "download_failure_count"
    ]
    assert reported and reported[-1]["value"] == 1
    assert reported[-1]["dimensions"]["pipeline_step"] == "inference_manager"


def test_handler_skips_image_with_an_empty_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty 200 is skipped and counted; the rest of the batch still indexes."""
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    mock_es_secrets("inferrer", PIPELINE_DATE)

    good = make_initial_image("imgA", INFO_JSON_URL)
    empty_info = "http://iiif.test/image/imgEmpty/info.json"
    empty_thumb = "http://iiif.test/image/imgEmpty/full/!400,400/0/default.jpg"
    for cid, url in [("imgA", INFO_JSON_URL), ("imgEmpty", empty_info)]:
        MockElasticsearchClient.index(
            index=f"images-initial-{PIPELINE_DATE}",
            id=cid,
            document=initial_image_doc(cid, url),
        )
    MockRequest.mock_response(method="GET", url=THUMBNAIL_URL, content_bytes=b"jpeg")
    MockRequest.mock_response(method="GET", url=empty_thumb, content_bytes=b"")
    _mock_inferrers(file_url(local_image_path(good, str(tmp_path))))

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA", "imgEmpty"]
    )
    result = inference_manager.handler(event, es_mode="private")

    assert result.processed == 2
    assert result.augmented == 1
    assert result.download_failure_count == 1
    assert [d["_id"] for d in MockElasticsearchClient.inputs] == ["imgA"]
    reported = [
        m
        for m in MockCloudwatchClient.metrics_reported
        if m["metric_name"] == "download_failure_count"
    ]
    assert reported and reported[-1]["value"] == 1


def test_handler_still_fails_on_transient_download_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retry-exhausted transient failure (e.g. 503) still fails the task."""
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    monkeypatch.setattr("time.sleep", lambda *_a, **_k: None)
    mock_es_secrets("inferrer", PIPELINE_DATE)

    MockElasticsearchClient.index(
        index=f"images-initial-{PIPELINE_DATE}",
        id="imgA",
        document=initial_image_doc("imgA", INFO_JSON_URL),
    )
    MockRequest.mock_response(method="GET", url=THUMBNAIL_URL, status_code=503)

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(ImageDownloadError):
        inference_manager.handler(event, es_mode="private")
    assert MockElasticsearchClient.inputs == []
