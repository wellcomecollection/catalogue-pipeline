"""Tests for how the image inference transformer augments, batches and reports images."""

import threading
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from core.document import Document
from core.sinks import WriteResult
from core.source import BaseSource
from core.transformer import SinkResult
from inferrer.image_downloader import (
    TransientImageDownloadError,
)
from inferrer.models import InitialImage
from inferrer.transformer import (
    ImageAugmentationTransformer,
    SkipImage,
    augmented_document,
)
from ingestor.models.augmented.image import AugmentedImage
from tests.inferrer.factories import (
    info_json_url,
    initial_image_doc,
    make_augmented_image,
)


class _ListSource(BaseSource):
    def __init__(self, documents: list[dict]):
        self.documents = documents

    def stream_raw(self) -> Generator[dict]:
        yield from self.documents


class _BatchSink:
    """Accepts every document and keeps the ids of each batch it is given."""

    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    def write(self, documents: list[Document]) -> WriteResult:
        self.batches.append([document.target_id for document in documents])
        return WriteResult(accepted=list(documents))


class ImageInferenceTransformer(ImageAugmentationTransformer):
    """Augments each image with the given function."""

    def __init__(
        self,
        source: BaseSource,
        augment: Callable[[InitialImage], AugmentedImage],
        pool: ThreadPoolExecutor | None = None,
    ):
        super().__init__(source, pool or ThreadPoolExecutor(max_workers=1))
        self.augment_function = augment

    def augment(self, image: InitialImage) -> AugmentedImage:
        return self.augment_function(image)


def _augment(
    failures: dict[str, Exception],
) -> Callable[[InitialImage], AugmentedImage]:
    """Augments every image except those given, which raise their exception."""

    def augment(image: InitialImage) -> AugmentedImage:
        image_id = image.state.canonical_id
        if image_id in failures:
            raise failures[image_id]
        return make_augmented_image(image_id)

    return augment


def _documents(*image_ids: str) -> list[dict]:
    return [initial_image_doc(i, info_json_url(i)) for i in image_ids]


def _run(
    documents: list[dict], failures: dict[str, Exception] | None = None
) -> tuple[ImageInferenceTransformer, _BatchSink, SinkResult]:
    sink = _BatchSink()
    with ThreadPoolExecutor(max_workers=4) as pool:
        transformer = ImageInferenceTransformer(
            _ListSource(documents), _augment(failures or {}), pool
        )
        result = transformer.stream_to(sink)
    return transformer, sink, result


@pytest.fixture
def batches_of_two(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ImageInferenceTransformer, "batch_size", 2)


class TestAugmentedDocument:
    def test_the_document_is_written_under_the_image_id(self) -> None:
        document = augmented_document(make_augmented_image("imgA"))

        assert document.source_id == "imgA"
        assert document.target_id == "imgA"

    def test_the_version_is_the_image_modified_time(self) -> None:
        image = make_augmented_image("imgA")

        document = augmented_document(image)

        modified = datetime.fromisoformat("2026-06-10T12:00:00Z")
        assert image.modified_time == "2026-06-10T12:00:00Z"
        assert document.version == int(modified.timestamp() * 1000)

    def test_the_body_is_the_image_as_indexed(self) -> None:
        image = make_augmented_image("imgA")

        body = augmented_document(image).body

        assert body["state"]["canonicalId"] == "imgA"
        assert body["state"]["thumbnailSha256"] == "sha-imgA"
        assert body["state"]["inferredData"]["averageColorHex"] == "#aabbcc"
        assert AugmentedImage.model_validate(body) == image


class TestOutcomes:
    def test_augmented_images_are_written_in_source_order(self) -> None:
        image_ids = ["a", "b", "c", "d", "e"]

        transformer, sink, result = _run(_documents(*image_ids))

        assert sink.batches == [image_ids]
        assert result.accepted_ids == image_ids
        assert result.errors == []
        assert transformer.processed_count == 5
        assert transformer.skipped_count == 0

    def test_an_image_whose_augmentation_raises_skip_image_is_skipped_and_counted(
        self,
    ) -> None:
        failures: dict[str, Exception] = {"gone": SkipImage("status 404")}

        transformer, sink, result = _run(_documents("a", "gone", "b"), failures)

        assert sink.batches == [["a", "b"]]
        assert result.errors == []
        assert transformer.skipped_count == 1
        assert transformer.processed_count == 3

    def test_without_a_pool_the_outcomes_are_the_same(self) -> None:
        failures = {"gone": SkipImage("status 404"), "bad": ValueError("poisoned")}
        source = _ListSource(_documents("a", "gone", "bad", "b"))
        sink = _BatchSink()

        transformer = ImageInferenceTransformer(source, _augment(failures))
        result = transformer.stream_to(sink)

        assert sink.batches == [["a", "b"]]
        assert [error.row_id for error in result.errors] == ["bad"]
        assert transformer.skipped_count == 1
        assert transformer.processed_count == 4

    @pytest.mark.parametrize(
        "failure",
        [
            TransientImageDownloadError("status 503"),
            ValueError("poisoned"),
            TimeoutError("sidecar timed out"),
        ],
    )
    def test_any_other_failure_is_an_error_for_that_image_only(
        self, failure: Exception
    ) -> None:
        transformer, sink, result = _run(_documents("a", "bad", "b"), {"bad": failure})

        assert sink.batches == [["a", "b"]]
        assert [(e.row_id, e.stage, e.detail) for e in result.errors] == [
            ("bad", "augment", str(failure))
        ]
        assert transformer.skipped_count == 0
        assert transformer.processed_count == 3

    def test_an_image_whose_modified_time_cannot_be_read_is_an_error(self) -> None:
        def augment(image: InitialImage) -> AugmentedImage:
            augmented = make_augmented_image(image.state.canonical_id)
            if image.state.canonical_id == "bad":
                augmented.modified_time = "yesterday"
            return augmented

        sink = _BatchSink()
        with ThreadPoolExecutor(max_workers=4) as pool:
            transformer = ImageInferenceTransformer(
                _ListSource(_documents("a", "bad", "b")), augment, pool
            )
            result = transformer.stream_to(sink)

        assert sink.batches == [["a", "b"]]
        assert [(e.row_id, e.stage) for e in result.errors] == [("bad", "augment")]

    def test_a_document_that_is_not_a_valid_image_is_an_error(self) -> None:
        invalid = initial_image_doc("invalid", info_json_url("invalid"))
        del invalid["locations"]

        _, sink, result = _run([invalid, *_documents("a")])

        assert sink.batches == [["a"]]
        assert [(e.row_id, e.stage) for e in result.errors] == [("invalid", "augment")]

    def test_the_images_of_a_batch_are_augmented_concurrently(self) -> None:
        # Each call waits for the other to start, so augmenting one at a time times out.
        both_started = threading.Barrier(2, timeout=5)

        def augment(image: InitialImage) -> AugmentedImage:
            both_started.wait()
            return make_augmented_image(image.state.canonical_id)

        sink = _BatchSink()
        with ThreadPoolExecutor(max_workers=2) as pool:
            source = _ListSource(_documents("a", "b"))
            result = ImageInferenceTransformer(source, augment, pool).stream_to(sink)

        assert result.errors == []
        assert sink.batches == [["a", "b"]]

    def test_every_image_is_accounted_for(self) -> None:
        failures: dict[str, Exception] = {
            "gone1": SkipImage("status 404"),
            "gone2": SkipImage("empty body"),
            "bad": ValueError("poisoned"),
        }
        image_ids = ["a", "gone1", "b", "bad", "gone2", "c"]

        transformer, _, result = _run(_documents(*image_ids), failures)

        assert transformer.processed_count == 6
        assert result.accepted_ids == ["a", "b", "c"]
        assert transformer.skipped_count == 2
        assert [e.row_id for e in result.errors] == ["bad"]


@pytest.mark.usefixtures("batches_of_two")
class TestBatches:
    def test_each_batch_is_written_before_the_next_is_augmented(self) -> None:
        sink = _BatchSink()
        written_before: dict[str, int] = {}

        def augment(image: InitialImage) -> AugmentedImage:
            image_id = image.state.canonical_id
            written_before[image_id] = len(sink.batches)
            return make_augmented_image(image_id)

        with ThreadPoolExecutor(max_workers=4) as pool:
            source = _ListSource(_documents("a", "b", "c", "d", "e"))
            ImageInferenceTransformer(source, augment, pool).stream_to(sink)

        assert sink.batches == [["a", "b"], ["c", "d"], ["e"]]
        assert written_before == {"a": 0, "b": 0, "c": 1, "d": 1, "e": 2}

    def test_a_failure_does_not_stop_the_batches_after_it(self) -> None:
        failures: dict[str, Exception] = {"bad": ValueError("poisoned")}

        transformer, sink, result = _run(
            _documents("bad", "a", "b", "c", "d"), failures
        )

        assert sink.batches == [["a"], ["b", "c"], ["d"]]
        assert [e.row_id for e in result.errors] == ["bad"]
        assert transformer.processed_count == 5

    def test_a_failure_in_the_last_batch_keeps_the_batches_before_it(self) -> None:
        failures: dict[str, Exception] = {"bad": ValueError("poisoned")}

        transformer, sink, result = _run(
            _documents("a", "b", "c", "d", "bad"), failures
        )

        assert sink.batches == [["a", "b"], ["c", "d"], []]
        assert result.accepted_ids == ["a", "b", "c", "d"]
        assert [e.row_id for e in result.errors] == ["bad"]
        assert transformer.processed_count == 5

    def test_a_batch_in_which_every_image_fails_writes_no_documents(self) -> None:
        failures: dict[str, Exception] = {
            "bad1": ValueError("poisoned"),
            "bad2": SkipImage("status 404"),
        }

        transformer, sink, result = _run(_documents("bad1", "bad2", "a"), failures)

        assert sink.batches == [[], ["a"]]
        assert result.accepted_ids == ["a"]
        assert [e.row_id for e in result.errors] == ["bad1"]
        assert transformer.skipped_count == 1


def test_inference_batches_hold_fifty_images() -> None:
    assert ImageInferenceTransformer.batch_size == 50
