from typing import cast
from unittest.mock import MagicMock

import pytest
from elasticsearch import Elasticsearch

from inferrer.models import FindWorkEvent, InferenceManagerEvent
from inferrer.source import (
    ImagesInitialDocumentSource,
    ImagesInitialSource,
    ImagesInitialThumbnailSource,
)
from models.events import BasePipelineEvent
from tests.inferrer.factories import info_json_url, initial_image_doc, thumbnail_url
from tests.mocks import MockElasticsearchClient

PIPELINE_DATE = "2026-06-01"
INDEX = f"images-initial-{PIPELINE_DATE}"
EVENT = FindWorkEvent(pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE)


def _client() -> Elasticsearch:
    return cast(Elasticsearch, MockElasticsearchClient({}, ""))


def test_the_ids_source_streams_ids() -> None:
    for image_id in ("a", "b"):
        document = initial_image_doc(image_id, info_json_url(image_id))
        MockElasticsearchClient.index(INDEX, image_id, document)

    source = ImagesInitialSource(EVENT, _client())

    assert sorted(source.stream_ids()) == ["a", "b"]


def test_the_thumbnail_source_streams_each_id_with_its_thumbnail_url() -> None:
    for image_id in ("a", "b"):
        document = initial_image_doc(image_id, info_json_url(image_id))
        MockElasticsearchClient.index(INDEX, image_id, document)

    source = ImagesInitialThumbnailSource(EVENT, _client())

    assert dict(source.stream_raw()) == {
        "a": thumbnail_url("a"),
        "b": thumbnail_url("b"),
    }


def test_an_image_with_no_iiif_image_location_has_no_thumbnail_url() -> None:
    document = initial_image_doc("a", info_json_url("a"))
    document["locations"][0]["locationType"] = {"id": "iiif-presentation"}
    MockElasticsearchClient.index(INDEX, "a", document)

    source = ImagesInitialThumbnailSource(EVENT, _client())

    assert dict(source.stream_raw()) == {"a": None}


def test_the_thumbnail_source_streams_nothing_from_an_empty_index() -> None:
    source = ImagesInitialThumbnailSource(EVENT, _client())

    assert list(source.stream_raw()) == []


def test_the_document_source_streams_the_whole_document_of_each_requested_id() -> None:
    documents = {}
    for image_id in ("a", "b", "c"):
        documents[image_id] = initial_image_doc(image_id, info_json_url(image_id))
        MockElasticsearchClient.index(INDEX, image_id, documents[image_id])
    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["a", "c"]
    )

    source = ImagesInitialDocumentSource(event, _client())

    streamed = sorted(source.stream_raw(), key=lambda d: d["state"]["canonicalId"])
    assert streamed == [documents["a"], documents["c"]]


def _searches(
    source_class: type[ImagesInitialSource], event: BasePipelineEvent
) -> list[dict]:
    """The body of each search the source makes, against a client with one hit."""
    client = MagicMock()
    client.count.return_value = {"count": 1, "_shards": {"failed": 0}}
    client.open_point_in_time.return_value = {"id": "pit"}
    hit = {
        "_id": "a",
        "_source": initial_image_doc("a", info_json_url("a")),
        "sort": [0],
    }
    bodies: list[dict] = []

    def search(body: dict) -> dict:
        bodies.append(body)
        first_page = (
            body.get("slice", {}).get("id", 0) == 0 and "search_after" not in body
        )
        return {"hits": {"hits": [hit] if first_page else []}}

    client.search.side_effect = search
    list(source_class(event, cast(Elasticsearch, client)).stream_raw())
    return bodies


def _searched_source_fields(source_class: type[ImagesInitialSource]) -> list[object]:
    """The `_source` of each search the source makes."""
    return [body["_source"] for body in _searches(source_class, EVENT)]


def test_a_partition_of_ids_is_read_in_one_unsliced_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("config.ES_SOURCE_SLICE_COUNT", 3)
    event = InferenceManagerEvent(
        pipeline_date=PIPELINE_DATE, graph_date=PIPELINE_DATE, ids=["a"]
    )

    bodies = _searches(ImagesInitialDocumentSource, event)

    # The page with the hit, then the empty page that ends the scan.
    assert len(bodies) == 2
    assert all("slice" not in body for body in bodies)


def test_a_window_or_full_scan_is_sliced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("config.ES_SOURCE_SLICE_COUNT", 3)

    bodies = _searches(ImagesInitialSource, EVENT)

    assert {body["slice"]["id"] for body in bodies} == {0, 1, 2}
    assert {body["slice"]["max"] for body in bodies} == {3}


def test_the_ids_source_fetches_no_document_source() -> None:
    assert set(_searched_source_fields(ImagesInitialSource)) == {False}


def test_the_thumbnail_source_fetches_only_locations() -> None:
    fields = _searched_source_fields(ImagesInitialThumbnailSource)

    assert fields and all(field == ["locations"] for field in fields)
