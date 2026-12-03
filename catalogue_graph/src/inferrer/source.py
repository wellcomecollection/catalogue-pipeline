from collections.abc import Iterator

from elasticsearch import Elasticsearch

import config
from core.source import ElasticIdsSource, may_have_matches
from inferrer.image_downloader import thumbnail_url_of
from models.events import BasePipelineEvent
from models.pipeline.location import DigitalLocation
from utils.elasticsearch import get_images_initial_index_name


class ImagesInitialSource(ElasticIdsSource):
    """Streams the _ids of images-initial docs matching the event's time window."""

    def __init__(self, event: BasePipelineEvent, es_client: Elasticsearch):
        super().__init__(
            es_client=es_client,
            index_name=get_images_initial_index_name(event),
            # Written on index, not the matcher's modifiedTime, which a merger backlog delays
            query=event.to_elasticsearch_query(
                "indexed_at", fallback_field_name="modifiedTime"
            ),
            batch_size=config.ES_SOURCE_BATCH_SIZE,
            slice_count=config.ES_SOURCE_SLICE_COUNT,
            parallelism=config.ES_SOURCE_PARALLELISM,
        )


class ImagesInitialThumbnailSource(ImagesInitialSource):
    """Streams the same images, each as its _id and thumbnail URL."""

    fetch_source = True

    def __init__(self, event: BasePipelineEvent, es_client: Elasticsearch):
        super().__init__(event, es_client)
        self.fields = ["locations"]

    def stream_thumbnail_urls(self) -> Iterator[tuple[str, str | None]]:
        if not may_have_matches(self.es_client, self.index_name, self.query):
            return

        yield from self.stream_raw()

    def item(self, hit: dict) -> tuple[str, str | None]:
        locations = []
        for location in hit["_source"]["locations"]:
            locations.append(DigitalLocation.model_validate(location))
        return hit["_id"], thumbnail_url_of(locations)
