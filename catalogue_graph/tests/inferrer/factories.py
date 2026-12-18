"""Test factories for image inference."""

from __future__ import annotations

import base64
import os
import struct
from datetime import UTC, datetime, timedelta

import pyarrow as pa
import pyarrow.parquet as pq
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.table import Table as IcebergTable

import config
from inferrer.cache.staging import (
    staging_key_prefix,
    staging_s3_prefix,
    staging_sinks,
)
from inferrer.config import ImageInferenceConfig
from inferrer.models import InitialImage
from inferrer.transformer import augmented_document
from ingestor.models.augmented.image import (
    AugmentedImage,
    AugmentedImageState,
    InferredData,
)
from models.events import BasePipelineEvent
from tests.mocks import MockS3Client, MockSmartOpen

VGG16 = "vgg16"
# The size of a VGG16 vector, which is the default the manager expects.
FEATURE_VECTOR_SIZE = 4096
PALETTE_V1 = "palette-v1"
CACHE_TABLE_NAMES = ("image_features", "image_properties")
WRITTEN = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def encode_floats(floats: list[float]) -> str:
    """Encode floats as the inferrers do: base64 little-endian float32."""
    return base64.b64encode(struct.pack(f"<{len(floats)}f", *floats)).decode()


def iiif_location(url: str) -> dict:
    return {
        "type": "DigitalLocation",
        "locationType": {"id": "iiif-image"},
        "accessConditions": [],
        "url": url,
    }


def initial_image_doc(canonical_id: str, location_url: str) -> dict:
    """A minimal-but-valid `images-initial` document (camelCase, as in ES)."""
    return {
        "version": 1,
        "modifiedTime": "2026-06-10T12:00:00Z",
        "state": {
            "canonicalId": canonical_id,
            "sourceIdentifier": {
                "identifierType": {"id": "miro-image-number"},
                "ontologyType": "Image",
                "value": f"V-{canonical_id}",
            },
        },
        "source": {
            "id": {
                "sourceIdentifier": {
                    "identifierType": {"id": "sierra-system-number"},
                    "ontologyType": "Work",
                    "value": "b1234567",
                },
                "canonicalId": "work1234",
            },
            "data": {},
            "version": 1,
        },
        "locations": [iiif_location(location_url)],
    }


def make_initial_image(canonical_id: str, location_url: str) -> InitialImage:
    return InitialImage.model_validate(initial_image_doc(canonical_id, location_url))


def make_augmented_image(
    canonical_id: str, inferred_time: datetime = WRITTEN
) -> AugmentedImage:
    """An augmented image whose location is `info_json_url`."""
    image = make_initial_image(canonical_id, info_json_url(canonical_id))
    state = AugmentedImageState(
        canonical_id=image.state.canonical_id,
        source_identifier=image.state.source_identifier,
        inferred_data=InferredData(
            features=[0.5] * FEATURE_VECTOR_SIZE,
            palette_embedding=[0.5, 0.25],
            average_color_hex="#aabbcc",
            aspect_ratio=1.5,
        ),
        augmented_time="2026-12-01T12:00:00Z",
        thumbnail_sha256=f"sha-{canonical_id}",
        inferred_time=inferred_time,
    )
    return AugmentedImage(
        state=state,
        source=image.source,
        locations=image.locations,
        version=image.version,
        modified_time=image.modified_time,
    )


def inference_config(
    aspect_ratio_in_process: bool = False,
    palette_in_process: bool = False,
    use_cache: bool = False,
) -> ImageInferenceConfig:
    """The configuration of a pipeline date that uses VGG16 and the first palette encoder."""
    return ImageInferenceConfig(
        aspect_ratio_in_process=aspect_ratio_in_process,
        palette_in_process=palette_in_process,
        use_cache=use_cache,
        model_identity=VGG16,
        palette_encoder_version=PALETTE_V1,
    )


def info_json_url(image_id: str) -> str:
    return f"https://iiif.test/image/{image_id}/info.json"


def thumbnail_url(image_id: str) -> str:
    """The thumbnail URL of an image whose location is `info_json_url`."""
    return f"https://iiif.test/image/{image_id}/full/!400,400/0/default.jpg"


def features_cache_row(
    image_id: str,
    url: str | None = None,
    model_identity: str = VGG16,
    minutes: int = 0,
) -> dict:
    """A features table row, inferred and written `minutes` after the first."""
    return {
        "id": image_id,
        "model_identity": model_identity,
        "features": [0.5] * 8,
        "thumbnail_url": url or thumbnail_url(image_id),
        "thumbnail_sha256": f"sha-{image_id}",
        "inferred_at": WRITTEN + timedelta(minutes=minutes),
        "written_at": WRITTEN + timedelta(minutes=minutes),
    }


def image_properties_cache_row(
    image_id: str,
    url: str | None = None,
    palette_encoder_version: str = PALETTE_V1,
    minutes: int = 0,
) -> dict:
    """An image properties table row, inferred and written `minutes` after the first."""
    return {
        "id": image_id,
        "palette_encoder_version": palette_encoder_version,
        "palette_embedding": [0.5, 0.25],
        "average_color_hex": "#aabbcc",
        "aspect_ratio": 1.5,
        "thumbnail_url": url or thumbnail_url(image_id),
        "thumbnail_sha256": f"sha-{image_id}",
        "inferred_at": WRITTEN + timedelta(minutes=minutes),
        "written_at": WRITTEN + timedelta(minutes=minutes),
    }


def append_cache_rows(table: IcebergTable, *rows: dict) -> None:
    schema = schema_to_pyarrow(table.schema())
    table.append(pa.Table.from_pylist(list(rows), schema=schema))


def staged_files(s3_prefix: str) -> list[pa.Table]:
    """The Parquet files written under an S3 prefix, in the order they were written."""
    files = []
    for uri, path in MockSmartOpen.file_lookup.items():
        if uri.startswith(f"{s3_prefix}/"):
            files.append(pq.read_table(path))
    return files


def staged_rows(s3_prefix: str) -> list[dict]:
    """The rows of every Parquet file written under an S3 prefix."""
    rows = []
    for file in staged_files(s3_prefix):
        rows.extend(file.to_pylist())
    return rows


def stage_cache_rows(
    event: BasePipelineEvent,
    inference_config: ImageInferenceConfig,
    *image_ids: str,
    inferred_time: datetime = WRITTEN,
) -> None:
    """Writes one batch of the images to the staging sink of each cache table."""
    documents = []
    for image_id in image_ids:
        image = make_augmented_image(image_id, inferred_time)
        documents.append(augmented_document(image))
    for sink in staging_sinks(event, inference_config):
        sink.write(documents)
    list_staged_files(event)


def staged_keys(event: BasePipelineEvent, table_name: str) -> list[str]:
    """The keys of the files staged for one cache table, in the order they were written."""
    s3_prefix = staging_s3_prefix(event, table_name)
    bucket_uri = f"s3://{config.CATALOGUE_GRAPH_S3_BUCKET}/"
    keys = []
    for uri in MockSmartOpen.file_lookup:
        if uri.startswith(f"{s3_prefix}/"):
            keys.append(uri.removeprefix(bucket_uri))
    return keys


def _staged_file_size(key: str) -> int:
    file = MockSmartOpen.file_lookup[f"s3://{config.CATALOGUE_GRAPH_S3_BUCKET}/{key}"]
    if isinstance(file, str):
        return os.path.getsize(file)
    return len(file.getvalue())


def list_staged_files(event: BasePipelineEvent) -> None:
    """Makes the mocked S3 list the files that are staged for each cache table and
    have not been deleted, under the table's prefix and under their own key."""
    bucket = config.CATALOGUE_GRAPH_S3_BUCKET
    for table_name in CACHE_TABLE_NAMES:
        contents = []
        for key in staged_keys(event, table_name):
            if (bucket, key) in MockS3Client.deleted_keys:
                MockS3Client.add_list_objects_response(bucket, key, [])
                continue
            s3_object = {"Key": key, "Size": _staged_file_size(key)}
            contents.append(s3_object)
            MockS3Client.add_list_objects_response(bucket, key, [s3_object])
        MockS3Client.add_list_objects_response(
            bucket, f"{staging_key_prefix(event, table_name)}/", contents
        )
