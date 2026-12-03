from typing import cast

from elasticsearch import Elasticsearch

from inferrer.models import FindWorkEvent
from inferrer.source import ImagesInitialSource, ImagesInitialThumbnailSource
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
