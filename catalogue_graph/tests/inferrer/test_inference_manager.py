import contextlib
import hashlib
import json
from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from botocore.exceptions import ClientError
from PIL import Image

from core.source import BaseSource
from inferrer.adapters import (
    ASPECT_RATIO_INFERRER,
    FEATURE_INFERRER,
    PALETTE_INFERRER,
    Inferrer,
)
from inferrer.cache.staging import staging_s3_prefix
from inferrer.config import ImageInferenceConfig
from inferrer.embedding_client import (
    ImageEmbeddingClient,
    ModelVersionMismatchError,
)
from inferrer.image_downloader import local_image_path
from inferrer.models import InferenceManagerEvent
from inferrer.steps import inference_manager
from inferrer.steps.inference_manager import (
    InferenceFailedError,
    InferenceTransformer,
    PoisonedImageError,
    event_validator,
    validate_inferred,
)
from ingestor.models.augmented.image import InferredData
from models.incremental_window import IncrementalWindow
from tests.inferrer.factories import (
    FEATURE_VECTOR_SIZE,
    PALETTE_V1,
    VGG16,
    encode_floats,
    inference_config,
    info_json_url,
    initial_image_doc,
    make_initial_image,
    staged_rows,
    thumbnail_url,
)
from tests.mocks import (
    MockCloudwatchClient,
    MockElasticsearchClient,
    MockRequest,
    MockSmartOpen,
    mock_es_secrets,
)
from utils.aws import pydantic_to_s3_json, table_to_s3_parquet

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


def _reported(metric_name: str) -> float:
    """The value of a metric that the task reported once."""
    (metric,) = [
        m
        for m in MockCloudwatchClient.metrics_reported
        if m["metric_name"] == metric_name
    ]
    assert metric["dimensions"]["pipeline_step"] == "inference_manager"
    value: float = metric["value"]
    return value


def _thumbnail(image_id: str) -> bytes:
    return f"jpeg-{image_id}".encode()


def _seed_images(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image_ids: list[str],
    config: ImageInferenceConfig | None = None,
    missing: tuple[str, ...] = (),
    poisoned: tuple[str, ...] = (),
) -> InferenceManagerEvent:
    """Index an initial image for each id and return the event for all of them.

    The thumbnail of a `missing` image is a 404, and the feature vector of a
    `poisoned` image has the wrong length.
    """
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    if config is not None:
        monkeypatch.setattr(inference_manager, "INFERENCE_CONFIG", config)
    mock_es_secrets("inferrer", PIPELINE_DATE)

    for image_id in image_ids:
        image = make_initial_image(image_id, info_json_url(image_id))
        MockElasticsearchClient.index(
            index=f"images-initial-{PIPELINE_DATE}",
            id=image_id,
            document=initial_image_doc(image_id, info_json_url(image_id)),
        )
        if image_id in missing:
            MockRequest.mock_response(
                method="GET", url=thumbnail_url(image_id), status_code=404
            )
            continue
        MockRequest.mock_response(
            method="GET",
            url=thumbnail_url(image_id),
            content_bytes=_thumbnail(image_id),
        )
        size = 10 if image_id in poisoned else FEATURE_VECTOR_SIZE
        _mock_inferrers(
            local_image_path(image, str(tmp_path)).as_uri(), features=[0.1] * size
        )

    return InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=image_ids
    )


def _indexed_ids() -> list[str]:
    return sorted(action["_id"] for action in MockElasticsearchClient.inputs)


def _staged_ids(event: InferenceManagerEvent, table_name: str) -> list[str]:
    rows = staged_rows(staging_s3_prefix(event, table_name))
    return sorted(row["id"] for row in rows)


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
    _mock_inferrers(local_image_path(image, str(tmp_path)).as_uri())

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    result = inference_manager.handler(event, es_mode="private")

    assert result.processed_count == 1
    assert result.augmented_count == 1

    indexed = MockElasticsearchClient.inputs
    assert len(indexed) == 1
    assert indexed[0]["_index"] == f"images-augmented-{PIPELINE_DATE}"
    assert indexed[0]["_id"] == "imgA"
    assert "augmentedTime" in indexed[0]["_source"]["state"]
    modified = datetime.fromisoformat("2026-06-10T12:00:00Z")
    assert indexed[0]["_version"] == int(modified.timestamp() * 1000)
    assert indexed[0]["_version_type"] == "external_gte"
    assert _reported("augmented_count") == 1
    assert _reported("download_failure_count") == 0
    assert _reported("failure_count") == 0
    assert MockSmartOpen.file_lookup == {}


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
    _mock_sidecars(local_image_path(image, str(tmp_path)).as_uri(), config)


def test_handler_computes_the_aspect_ratio_in_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_image_for_in_process_inference(
        tmp_path,
        monkeypatch,
        _jpeg(400, 200),
        inference_config(aspect_ratio_in_process=True),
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
        inference_config(palette_in_process=True),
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
        inference_config(aspect_ratio_in_process=True, palette_in_process=True),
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
        inference_config(aspect_ratio_in_process=True),
        inference_config(palette_in_process=True),
        inference_config(aspect_ratio_in_process=True, palette_in_process=True),
    ],
)
def test_handler_fails_on_an_image_that_cannot_be_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: ImageInferenceConfig
) -> None:
    _seed_image_for_in_process_inference(tmp_path, monkeypatch, b"not an image", config)

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(InferenceFailedError, match="Image imgA cannot be read"):
        inference_manager.handler(event, es_mode="private")

    assert MockElasticsearchClient.inputs == []


def test_handler_fails_on_a_truncated_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    truncated = _jpeg(400, 200)[:400]
    config = inference_config(palette_in_process=True)
    _seed_image_for_in_process_inference(tmp_path, monkeypatch, truncated, config)

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(InferenceFailedError, match="Image imgA cannot be read"):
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
    with pytest.raises(InferenceFailedError, match="Image imgA cannot be read"):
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
    with pytest.raises(InferenceFailedError, match="Image imgA cannot be read"):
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
        local_image_path(image, str(tmp_path)).as_uri(), features=[0.1] * 10
    )

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA"]
    )
    with pytest.raises(InferenceFailedError, match="Refusing to index poisoned"):
        inference_manager.handler(event, es_mode="private")

    assert MockElasticsearchClient.inputs == []
    assert _reported("failure_count") == 1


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
    _mock_inferrers(local_image_path(good, str(tmp_path)).as_uri())

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA", "imgGone"]
    )
    result = inference_manager.handler(event, es_mode="private")

    assert result.processed_count == 2
    assert result.augmented_count == 1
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
    _mock_inferrers(local_image_path(good, str(tmp_path)).as_uri())

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["imgA", "imgEmpty"]
    )
    result = inference_manager.handler(event, es_mode="private")

    assert result.processed_count == 2
    assert result.augmented_count == 1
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
    with pytest.raises(InferenceFailedError, match="failed with status 503"):
        inference_manager.handler(event, es_mode="private")
    assert MockElasticsearchClient.inputs == []
    assert _reported("failure_count") == 1
    assert _reported("download_failure_count") == 0


@pytest.mark.parametrize(
    "window",
    [
        None,
        IncrementalWindow(
            start_time=datetime.fromisoformat("2026-06-10T00:00:00Z"),
            end_time=datetime.fromisoformat("2026-06-11T00:00:00Z"),
        ),
    ],
)
def test_handler_refuses_an_event_without_ids(window: IncrementalWindow | None) -> None:
    mock_es_secrets("inferrer", PIPELINE_DATE)
    MockElasticsearchClient.index(
        index=f"images-initial-{PIPELINE_DATE}",
        id="imgA",
        document=initial_image_doc("imgA", INFO_JSON_URL),
    )
    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, window=window
    )

    with pytest.raises(ValueError, match="Window and full mode are not supported"):
        inference_manager.handler(event, es_mode="private")

    assert MockRequest.calls == []
    assert MockElasticsearchClient.inputs == []
    assert MockCloudwatchClient.metrics_reported == []


def test_handler_writes_the_other_images_before_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _seed_images(
        tmp_path,
        monkeypatch,
        ["imgA", "imgBad", "imgB", "imgGone"],
        missing=("imgGone",),
        poisoned=("imgBad",),
    )

    with pytest.raises(InferenceFailedError, match="1 of 4 images") as raised:
        inference_manager.handler(event, es_mode="private")

    assert "imgBad" in str(raised.value)
    assert _indexed_ids() == ["imgA", "imgB"]
    assert _reported("augmented_count") == 2
    assert _reported("download_failure_count") == 1
    assert _reported("failure_count") == 1


def test_handler_writes_the_batches_after_a_failed_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inference_manager.InferenceTransformer, "batch_size", 1)
    event = _seed_images(
        tmp_path,
        monkeypatch,
        ["imgA", "imgB", "imgC"],
        config=inference_config(use_cache=True),
        poisoned=("imgA",),
    )

    with pytest.raises(InferenceFailedError, match="1 of 3 images"):
        inference_manager.handler(event, es_mode="private")

    assert _indexed_ids() == ["imgB", "imgC"]
    assert _staged_ids(event, "image_features") == ["imgB", "imgC"]
    assert _staged_ids(event, "image_properties") == ["imgB", "imgC"]


def test_handler_fails_when_elasticsearch_rejects_a_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _seed_images(tmp_path, monkeypatch, ["imgA", "imgB"])
    MockElasticsearchClient.bulk_errors = [
        {"index": {"_id": "imgB", "error": {"type": "mapper_parsing_exception"}}}
    ]

    with pytest.raises(InferenceFailedError, match="mapper_parsing_exception"):
        inference_manager.handler(event, es_mode="private")

    assert _reported("augmented_count") == 1
    assert _reported("failure_count") == 1


@pytest.mark.parametrize(
    "error_type", ["mapper_parsing_exception", "version_conflict_engine_exception"]
)
def test_handler_stages_cache_rows_for_a_document_elasticsearch_did_not_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_type: str
) -> None:
    event = _seed_images(
        tmp_path,
        monkeypatch,
        ["imgA", "imgB"],
        config=inference_config(use_cache=True),
    )
    MockElasticsearchClient.bulk_errors = [
        {"index": {"_id": "imgB", "error": {"type": error_type}}}
    ]

    # The rejected document fails the task. The superseded one does not.
    with contextlib.suppress(InferenceFailedError):
        inference_manager.handler(event, es_mode="private")

    assert _staged_ids(event, "image_features") == ["imgA", "imgB"]
    assert _staged_ids(event, "image_properties") == ["imgA", "imgB"]


def test_handler_counts_a_document_already_at_a_newer_version_as_augmented(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _seed_images(tmp_path, monkeypatch, ["imgA", "imgB"])
    MockElasticsearchClient.bulk_errors = [
        {
            "index": {
                "_id": "imgB",
                "error": {"type": "version_conflict_engine_exception"},
            }
        }
    ]

    result = inference_manager.handler(event, es_mode="private")

    assert result.processed_count == 2
    assert result.augmented_count == 2
    assert _reported("augmented_count") == 2
    assert _reported("failure_count") == 0


def test_handler_stages_no_cache_rows_for_images_that_were_not_inferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _seed_images(
        tmp_path,
        monkeypatch,
        ["imgA", "imgBad", "imgB", "imgGone"],
        config=inference_config(use_cache=True),
        missing=("imgGone",),
        poisoned=("imgBad",),
    )

    with pytest.raises(InferenceFailedError):
        inference_manager.handler(event, es_mode="private")

    assert _indexed_ids() == ["imgA", "imgB"]
    assert _staged_ids(event, "image_features") == ["imgA", "imgB"]
    assert _staged_ids(event, "image_properties") == ["imgA", "imgB"]


def test_handler_stages_what_it_indexed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _seed_images(
        tmp_path, monkeypatch, ["imgA"], config=inference_config(use_cache=True)
    )

    inference_manager.handler(event, es_mode="private")

    (indexed,) = MockElasticsearchClient.inputs
    state = indexed["_source"]["state"]
    sha256 = hashlib.sha256(_thumbnail("imgA")).hexdigest()
    assert state["thumbnailSha256"] == sha256

    (features,) = staged_rows(staging_s3_prefix(event, "image_features"))
    (properties,) = staged_rows(staging_s3_prefix(event, "image_properties"))
    assert features["model_identity"] == VGG16
    assert features["features"] == pytest.approx(state["inferredData"]["features"])
    assert properties["palette_embedding"] == pytest.approx(
        state["inferredData"]["paletteEmbedding"]
    )
    assert properties["average_color_hex"] == state["inferredData"]["averageColorHex"]
    assert properties["aspect_ratio"] == state["inferredData"]["aspectRatio"]
    for row in (features, properties):
        assert row["thumbnail_url"] == thumbnail_url("imgA")
        assert row["thumbnail_sha256"] == sha256
        assert row["inferred_at"] == datetime.fromisoformat(state["inferredTime"])


def test_handler_fails_when_cache_rows_cannot_be_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = _seed_images(
        tmp_path, monkeypatch, ["imgA"], config=inference_config(use_cache=True)
    )

    def fail(table: object, s3_file_uri: str) -> None:
        raise OSError("access denied")

    monkeypatch.setattr("core.sinks.table_to_s3_parquet", fail)

    with pytest.raises(OSError, match="access denied"):
        inference_manager.handler(event, es_mode="private")

    # The document is indexed before its rows are staged.
    assert _indexed_ids() == ["imgA"]


def test_handler_stops_at_the_batch_whose_cache_rows_cannot_be_staged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inference_manager.InferenceTransformer, "batch_size", 1)
    event = _seed_images(
        tmp_path,
        monkeypatch,
        ["imgA", "imgB", "imgC"],
        config=inference_config(use_cache=True),
    )
    writes: list[str] = []

    def fail_on_the_fourth_write(table: pa.Table, s3_file_uri: str) -> None:
        writes.append(s3_file_uri)
        if len(writes) == 4:
            raise OSError("access denied")
        table_to_s3_parquet(table, s3_file_uri)

    monkeypatch.setattr("core.sinks.table_to_s3_parquet", fail_on_the_fourth_write)

    with pytest.raises(OSError, match="access denied"):
        inference_manager.handler(event, es_mode="private")

    # The first batch is whole. The second is indexed and half staged. The third is not started.
    assert len(_indexed_ids()) == 2
    assert len(_staged_ids(event, "image_features")) == 2
    assert len(_staged_ids(event, "image_properties")) == 1
    thumbnail_urls = {thumbnail_url(image_id) for image_id in event.ids or []}
    downloads = [c for c in MockRequest.calls if c["url"] in thumbnail_urls]
    assert len(downloads) == 2
    assert MockCloudwatchClient.metrics_reported == []


def test_handler_warns_about_ids_missing_from_the_initial_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    event = _seed_images(tmp_path, monkeypatch, ["imgA"])
    event.ids = ["imgA", "imgMissing"]

    result = inference_manager.handler(event, es_mode="private")

    assert result.processed_count == 1
    assert result.augmented_count == 1
    assert result.failure_count == 0
    (warning,) = [r for r in caplog.records if "Initial images not found" in r.message]
    assert "imgMissing" in warning.message
    assert "imgA" not in warning.message


def test_handler_does_not_warn_when_every_id_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    event = _seed_images(tmp_path, monkeypatch, ["imgA"])

    inference_manager.handler(event, es_mode="private")

    assert "Initial images not found" not in caplog.text


SIGLIP2 = "siglip2-test-p1"
EMBEDDING_SIZE = 4
ENDPOINT_CONFIG = ImageInferenceConfig(
    aspect_ratio_in_process=True,
    palette_in_process=True,
    model_identity=SIGLIP2,
    palette_encoder_version=PALETTE_V1,
    embedding_endpoint_name="siglip2-test",
    feature_vector_size=EMBEDDING_SIZE,
)


class FakeEmbeddingEndpoint:
    """Stands in for the SageMaker runtime client, answering as the endpoint does."""

    def __init__(self) -> None:
        # The image ids of each request
        self.requests: list[list[str]] = []
        # The error code of each image the endpoint rejects
        self.rejected: dict[str, str] = {}
        # The model version reported for each request, where it is not SIGLIP2
        self.model_versions: dict[int, str] = {}
        self.error: Exception | None = None

    def invoke_endpoint(self, **kwargs: Any) -> dict:
        if self.error is not None:
            raise self.error

        image_ids = [image["id"] for image in json.loads(kwargs["Body"])["images"]]
        self.requests.append(image_ids)
        response = {
            "model_version": self.model_versions.get(len(self.requests), SIGLIP2),
            "results": [self._result(image_id) for image_id in image_ids],
        }
        return {"Body": BytesIO(json.dumps(response).encode())}

    def _result(self, image_id: str) -> dict:
        if image_id in self.rejected:
            error = {"code": self.rejected[image_id], "message": "Rejected"}
            return {"id": image_id, "status": "error", "error": error}
        return {"id": image_id, "status": "ok", "embedding": [1.0, 0.0, 0.0, 0.0]}


def _seed_endpoint_images(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    image_ids: list[str],
    missing: tuple[str, ...] = (),
) -> tuple[InferenceManagerEvent, FakeEmbeddingEndpoint]:
    """Index an initial image for each id, on a pipeline date that uses an endpoint.

    The thumbnail of a `missing` image is a 404.
    """
    endpoint = FakeEmbeddingEndpoint()
    monkeypatch.setattr(inference_manager, "IMAGES_ROOT", str(tmp_path))
    monkeypatch.setattr(inference_manager, "INFERENCE_CONFIG", ENDPOINT_CONFIG)
    monkeypatch.setattr(inference_manager, "endpoint_runtime_client", lambda: endpoint)
    mock_es_secrets("inferrer", PIPELINE_DATE)

    for image_id in image_ids:
        MockElasticsearchClient.index(
            index=f"images-initial-{PIPELINE_DATE}",
            id=image_id,
            document=initial_image_doc(image_id, info_json_url(image_id)),
        )
        if image_id in missing:
            MockRequest.mock_response(
                method="GET", url=thumbnail_url(image_id), status_code=404
            )
        else:
            MockRequest.mock_response(
                method="GET", url=thumbnail_url(image_id), content_bytes=_jpeg(400, 200)
            )

    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=image_ids
    )
    return event, endpoint


def test_handler_embeds_a_batch_in_one_endpoint_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_ids = ["imgA", "imgB", "imgC"]
    event, endpoint = _seed_endpoint_images(tmp_path, monkeypatch, image_ids)

    result = inference_manager.handler(event, es_mode="private")

    assert result.augmented_count == 3
    assert [sorted(request) for request in endpoint.requests] == [image_ids]
    assert _indexed_ids() == image_ids
    for document in MockElasticsearchClient.inputs:
        inferred = document["_source"]["state"]["inferredData"]
        assert inferred["features"] == [1.0, 0.0, 0.0, 0.0]
        assert len(inferred["paletteEmbedding"]) == 1000
        assert inferred["aspectRatio"] == 2.0


def test_handler_calls_no_sidecar_and_saves_no_file_on_an_endpoint_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event, _ = _seed_endpoint_images(tmp_path, monkeypatch, ["imgA", "imgB"])

    inference_manager.handler(event, es_mode="private")

    called_urls = sorted(call["url"] for call in MockRequest.calls)
    assert called_urls == [thumbnail_url("imgA"), thumbnail_url("imgB")]
    assert list(tmp_path.iterdir()) == []


def test_handler_leaves_an_undownloadable_image_out_of_the_endpoint_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event, endpoint = _seed_endpoint_images(
        tmp_path, monkeypatch, ["imgA", "imgGone", "imgB"], missing=("imgGone",)
    )

    result = inference_manager.handler(event, es_mode="private")

    assert [sorted(request) for request in endpoint.requests] == [["imgA", "imgB"]]
    assert _indexed_ids() == ["imgA", "imgB"]
    assert result.download_failure_count == 1
    assert _reported("failure_count") == 0


def test_handler_makes_no_endpoint_request_when_no_thumbnail_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event, endpoint = _seed_endpoint_images(
        tmp_path, monkeypatch, ["imgGone"], missing=("imgGone",)
    )

    result = inference_manager.handler(event, es_mode="private")

    assert endpoint.requests == []
    assert result.download_failure_count == 1


def test_handler_fails_on_an_image_the_endpoint_rejects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event, endpoint = _seed_endpoint_images(
        tmp_path, monkeypatch, ["imgA", "imgBad", "imgB"]
    )
    endpoint.rejected = {"imgBad": "undecodable_image"}

    with pytest.raises(InferenceFailedError, match="1 of 3 images") as raised:
        inference_manager.handler(event, es_mode="private")

    assert "undecodable_image" in str(raised.value)
    assert _indexed_ids() == ["imgA", "imgB"]
    assert _reported("download_failure_count") == 0
    assert _reported("failure_count") == 1


def test_handler_fails_every_downloaded_image_of_a_failed_endpoint_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event, endpoint = _seed_endpoint_images(
        tmp_path, monkeypatch, ["imgA", "imgGone", "imgB"], missing=("imgGone",)
    )
    response: Any = {"Error": {"Code": "ModelError"}, "OriginalStatusCode": 500}
    endpoint.error = ClientError(response, "InvokeEndpoint")

    with pytest.raises(InferenceFailedError, match="2 of 3 images"):
        inference_manager.handler(event, es_mode="private")

    assert _indexed_ids() == []
    assert _reported("download_failure_count") == 1
    assert _reported("failure_count") == 2


def test_handler_writes_the_batches_after_a_failed_endpoint_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inference_manager, "MAX_IMAGES_PER_REQUEST", 1)
    event, endpoint = _seed_endpoint_images(
        tmp_path, monkeypatch, ["imgA", "imgB", "imgC"]
    )
    endpoint.rejected = {"imgA": "image_too_large"}

    with pytest.raises(InferenceFailedError, match="1 of 3 images"):
        inference_manager.handler(event, es_mode="private")

    assert len(endpoint.requests) == 3
    assert _indexed_ids() == ["imgB", "imgC"]


def test_handler_stops_when_the_endpoint_reports_another_model_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(inference_manager, "MAX_IMAGES_PER_REQUEST", 1)
    event, endpoint = _seed_endpoint_images(
        tmp_path, monkeypatch, ["imgA", "imgB", "imgC"]
    )
    endpoint.model_versions = {2: "siglip2-test-p2"}

    with pytest.raises(ModelVersionMismatchError, match="siglip2-test-p2"):
        inference_manager.handler(event, es_mode="private")

    # The batch before the mismatch is written, and the one after is never requested
    assert len(endpoint.requests) == 2
    assert len(MockElasticsearchClient.inputs) == 1


def test_handler_makes_no_endpoint_client_on_a_sidecar_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_endpoint() -> None:
        raise AssertionError("A sidecar date built an endpoint client")

    monkeypatch.setattr(inference_manager, "endpoint_runtime_client", no_endpoint)
    event = _seed_images(tmp_path, monkeypatch, ["imgA", "imgB"])

    result = inference_manager.handler(event, es_mode="private")

    assert result.augmented_count == 2


class _NoImages(BaseSource):
    def stream_raw(self) -> Generator[dict]:
        yield from ()


def test_only_an_endpoint_date_uses_batches_that_fit_in_one_request() -> None:
    source = _NoImages()
    client = ImageEmbeddingClient(
        FakeEmbeddingEndpoint(), "siglip2-test", SIGLIP2, EMBEDDING_SIZE
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        sidecar_date = InferenceTransformer(source, pool)
        endpoint_date = InferenceTransformer(source, pool, client)

    assert sidecar_date.batch_size == 50
    assert endpoint_date.batch_size == 32
