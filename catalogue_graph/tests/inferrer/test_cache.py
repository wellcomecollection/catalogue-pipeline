"""Tests for the inference cache tables, their rows and their readers."""

import json
import os
from collections.abc import Callable, Generator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import uuid1

import polars as pl
import pyarrow as pa
import pytest
from pydantic import ValidationError
from pyiceberg.io.pyarrow import schema_to_pyarrow
from pyiceberg.partitioning import PartitionField, PartitionSpec
from pyiceberg.table import Table as IcebergTable
from pyiceberg.transforms import BucketTransform, IdentityTransform

from adapters.utils.iceberg import LocalIcebergTableConfig, get_local_table
from core.document import Document
from core.sinks import IcebergSink
from inferrer.cache.iceberg import FEATURES_TABLE, IMAGE_PROPERTIES_TABLE
from inferrer.cache.reader import CacheReader
from inferrer.cache.schemata import (
    FEATURES_ICEBERG_SCHEMA,
    FEATURES_VERSION_COLUMN,
    ID_BUCKET_COUNT,
    IMAGE_PROPERTIES_ICEBERG_SCHEMA,
    IMAGE_PROPERTIES_VERSION_COLUMN,
    features_row,
    id_bucket,
    image_properties_row,
)
from ingestor.models.augmented.image import (
    AugmentedImage,
    AugmentedImageState,
    InferredData,
)
from tests.inferrer.factories import make_initial_image

WRITTEN = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
VGG16 = "vgg16"
SIGLIP2 = "siglip2"
PALETTE_V1 = "palette-v1"
IDS = [f"img{n:05d}" for n in range(64)]


def _test_config(config: LocalIcebergTableConfig) -> LocalIcebergTableConfig:
    return config.model_copy(
        update={
            "table_name": str(uuid1()),
            "namespace": "test",
            "db_name": "test_catalog",
        }
    )


@pytest.fixture
def features_config() -> LocalIcebergTableConfig:
    return _test_config(FEATURES_TABLE.local)


@pytest.fixture
def features_table(features_config: LocalIcebergTableConfig) -> Generator[IcebergTable]:
    table = get_local_table(features_config, create_if_not_exists=True)
    try:
        yield table
    finally:
        table.catalog.drop_table(table.name())


@pytest.fixture
def image_properties_table() -> Generator[IcebergTable]:
    config = _test_config(IMAGE_PROPERTIES_TABLE.local)
    table = get_local_table(config, create_if_not_exists=True)
    try:
        yield table
    finally:
        table.catalog.drop_table(table.name())


def _document(
    image_id: str,
    inferred_data: InferredData,
    location_url: str | None = None,
    thumbnail_sha256: str | None = None,
    inferred_time: datetime = WRITTEN,
) -> Document:
    """An augmented image as the inference manager writes it to the index."""
    initial = make_initial_image(
        image_id, location_url or f"https://iiif.test/{image_id}"
    )
    image = AugmentedImage(
        state=AugmentedImageState(
            canonical_id=image_id,
            source_identifier=initial.state.source_identifier,
            inferred_data=inferred_data,
            thumbnail_sha256=thumbnail_sha256 or f"sha-{image_id}",
            inferred_time=inferred_time,
        ),
        source=initial.source,
        locations=initial.locations,
        version=initial.version,
        modified_time=initial.modified_time,
    )
    body = json.loads(image.model_dump_json(exclude_none=True))
    return Document(source_id=image_id, target_id=image_id, body=body)


def _inferred(value: float = 0.5, size: int = 8) -> InferredData:
    return InferredData(
        features=[value] * size,
        palette_embedding=[value, 0.25],
        average_color_hex="#aabbcc",
        aspect_ratio=1.5,
    )


def _features_row(
    image_id: str,
    model_identity: str = VGG16,
    value: float = 0.5,
    size: int = 8,
    minutes: int = 0,
    location_url: str | None = None,
) -> dict:
    """A features row of an image, inferred and written `minutes` after the first."""
    later = WRITTEN + timedelta(minutes=minutes)
    document = _document(
        image_id, _inferred(value, size), location_url, inferred_time=later
    )
    return features_row(document, later, model_identity)


def _image_properties_row(
    image_id: str, version: str = PALETTE_V1, value: float = 0.5, minutes: int = 0
) -> dict:
    later = WRITTEN + timedelta(minutes=minutes)
    document = _document(image_id, _inferred(value), inferred_time=later)
    return image_properties_row(document, later, version)


def _append_rows(table: IcebergTable, *rows: dict) -> None:
    """Appends rows as they are, so a test controls each row's written time."""
    schema = schema_to_pyarrow(table.schema())
    table.append(pa.Table.from_pylist(list(rows), schema=schema))


def _by_id(rows: pl.DataFrame) -> dict[str, dict[str, Any]]:
    assert rows["id"].is_unique().all()
    return {row["id"]: row for row in rows.to_dicts()}


def _delete_data_files(table: IcebergTable, where: Callable[[Any], bool]) -> None:
    """Deletes the data files whose partition matches, so that reading one fails."""
    for task in table.scan().plan_files():
        if where(task.file.partition):
            os.remove(task.file.file_path.removeprefix("file://"))


class TestTables:
    def test_features_table_is_created_with_its_schema_and_partitions(
        self, features_table: IcebergTable
    ) -> None:
        assert (
            features_table.schema().as_struct() == FEATURES_ICEBERG_SCHEMA.as_struct()
        )
        assert features_table.spec() == PartitionSpec(
            PartitionField(2, 1000, IdentityTransform(), "model_identity"),
            PartitionField(1, 1001, BucketTransform(ID_BUCKET_COUNT), "id_bucket"),
        )
        assert [field.source_id for field in features_table.sort_order().fields] == [1]

    def test_image_properties_table_is_created_with_its_schema_and_partitions(
        self, image_properties_table: IcebergTable
    ) -> None:
        assert (
            image_properties_table.schema().as_struct()
            == IMAGE_PROPERTIES_ICEBERG_SCHEMA.as_struct()
        )
        assert image_properties_table.spec() == PartitionSpec(
            PartitionField(2, 1000, IdentityTransform(), "palette_encoder_version"),
            PartitionField(1, 1001, BucketTransform(ID_BUCKET_COUNT), "id_bucket"),
        )

    def test_getting_an_existing_table_does_not_create_it_again(
        self, features_config: LocalIcebergTableConfig, features_table: IcebergTable
    ) -> None:
        _append_rows(features_table, _features_row("img00001"))

        table = get_local_table(features_config, create_if_not_exists=True)

        assert table.name() == features_table.name()
        assert table.scan().to_arrow().num_rows == 1


class TestRows:
    def test_documents_written_through_the_sink_are_read_back(
        self, features_table: IcebergTable, image_properties_table: IcebergTable
    ) -> None:
        inferred = InferredData(
            features=[0.5, -0.25, 1.0],
            palette_embedding=[0.125, 0.75],
            average_color_hex="#102030",
            aspect_ratio=1.3333333333333333,
        )
        document = _document(
            "img00001", inferred, "https://iiif.test/img00001/info.json", "sha-1"
        )
        thumbnail_url = "https://iiif.test/img00001/full/!400,400/0/default.jpg"
        before = datetime.now(UTC)

        IcebergSink(features_table, partial(features_row, model_identity=VGG16)).write(
            [document]
        )
        IcebergSink(
            image_properties_table,
            partial(image_properties_row, palette_encoder_version=PALETTE_V1),
        ).write([document])

        features = CacheReader(
            features_table, FEATURES_VERSION_COLUMN, VGG16
        ).read_rows(["img00001"])
        [features_read] = features.to_dicts()
        assert features_read.pop("written_at") >= before
        assert features_read == {
            "id": "img00001",
            "model_identity": VGG16,
            "features": [0.5, -0.25, 1.0],
            "thumbnail_url": thumbnail_url,
            "thumbnail_sha256": "sha-1",
            "inferred_at": WRITTEN,
        }
        assert features.schema["features"] == pl.List(pl.Float32)
        properties = CacheReader(
            image_properties_table, IMAGE_PROPERTIES_VERSION_COLUMN, PALETTE_V1
        )
        [properties_read] = properties.read_rows(["img00001"]).to_dicts()
        assert properties_read.pop("written_at") >= before
        assert properties_read == {
            "id": "img00001",
            "palette_encoder_version": PALETTE_V1,
            "palette_embedding": [0.125, 0.75],
            "average_color_hex": "#102030",
            "aspect_ratio": 1.3333333333333333,
            "thumbnail_url": thumbnail_url,
            "thumbnail_sha256": "sha-1",
            "inferred_at": WRITTEN,
        }

    @pytest.mark.parametrize(
        "inferred",
        [
            InferredData(features=[0.5], palette_embedding=[0.5], aspect_ratio=1.5),
            InferredData(
                features=[0.5], palette_embedding=[0.5], average_color_hex="#aabbcc"
            ),
        ],
    )
    def test_document_without_a_colour_or_an_aspect_ratio_is_not_written(
        self, image_properties_table: IcebergTable, inferred: InferredData
    ) -> None:
        sink = IcebergSink(
            image_properties_table,
            partial(image_properties_row, palette_encoder_version=PALETTE_V1),
        )

        with pytest.raises(pa.ArrowInvalid, match="non-nullable"):
            sink.write([_document("img00001", inferred)])

        assert image_properties_table.current_snapshot() is None

    def test_document_without_a_thumbnail_hash_is_not_written(
        self, features_table: IcebergTable
    ) -> None:
        document = _document("img00001", _inferred())
        del document.body["state"]["thumbnailSha256"]
        sink = IcebergSink(features_table, partial(features_row, model_identity=VGG16))

        with pytest.raises(pa.ArrowInvalid, match="non-nullable"):
            sink.write([document])

        assert features_table.current_snapshot() is None

    def test_document_without_an_inferred_time_is_not_written(
        self, features_table: IcebergTable
    ) -> None:
        document = _document("img00001", _inferred())
        del document.body["state"]["inferredTime"]
        sink = IcebergSink(features_table, partial(features_row, model_identity=VGG16))

        with pytest.raises(pa.ArrowInvalid, match="non-nullable"):
            sink.write([document])

        assert features_table.current_snapshot() is None

    def test_an_inferred_time_without_a_timezone_is_rejected(self) -> None:
        document = _document("img00001", _inferred())
        document.body["state"]["inferredTime"] = "2026-12-01T12:00:00"

        with pytest.raises(ValidationError, match="timezone"):
            features_row(document, WRITTEN, VGG16)


class TestReader:
    def test_empty_table_reads_as_no_rows(self, features_table: IcebergTable) -> None:
        reader = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)

        assert reader.snapshot_reader.snapshot_id is None
        assert reader.read_keys().columns == ["id", "thumbnail_url", "written_at"]
        assert reader.read_keys().is_empty()
        assert reader.read_rows(["img00001"]).is_empty()
        assert reader.read_bucket(0).is_empty()

    def test_reads_the_latest_row_of_an_image_with_two(
        self, features_table: IcebergTable
    ) -> None:
        _append_rows(
            features_table,
            _features_row(
                "img00001", value=0.25, minutes=5, location_url="https://new"
            ),
            _features_row("img00002"),
        )
        # Appended later, written earlier.
        _append_rows(features_table, _features_row("img00001", value=0.75))
        reader = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)

        keys = _by_id(reader.read_keys())
        rows = _by_id(reader.read_rows(["img00001", "img00002"]))
        bucket = _by_id(reader.read_bucket(id_bucket("img00001")))

        assert sorted(keys) == ["img00001", "img00002"]
        assert keys["img00001"]["thumbnail_url"] == "https://new"
        assert keys["img00001"]["written_at"] == WRITTEN + timedelta(minutes=5)
        assert rows["img00001"]["features"] == [0.25] * 8
        assert rows["img00002"]["features"] == [0.5] * 8
        assert bucket["img00001"]["features"] == [0.25] * 8

    def test_reads_the_keys_of_the_given_images_only(
        self, features_table: IcebergTable
    ) -> None:
        _append_rows(
            features_table, _features_row("img00001"), _features_row("img00002")
        )
        reader = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)

        keys = reader.read_keys(["img00001", "img00003"])

        assert keys["id"].to_list() == ["img00001"]

    def test_newer_inference_wins_over_an_older_one_written_later(
        self, features_table: IcebergTable
    ) -> None:
        fresh = _document(
            "img00001", _inferred(0.25), inferred_time=WRITTEN + timedelta(minutes=5)
        )
        leftover = _document("img00001", _inferred(0.75), inferred_time=WRITTEN)
        _append_rows(
            features_table,
            features_row(fresh, WRITTEN, VGG16),
            features_row(leftover, WRITTEN + timedelta(minutes=10), VGG16),
        )

        [row] = (
            CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)
            .read_rows(["img00001"])
            .to_dicts()
        )

        assert row["features"] == [0.25] * 8

    def test_newer_inference_wins_within_one_append(
        self, features_table: IcebergTable
    ) -> None:
        leftover = _document("img00001", _inferred(0.75), inferred_time=WRITTEN)
        fresh = _document(
            "img00001", _inferred(0.25), inferred_time=WRITTEN + timedelta(minutes=5)
        )
        sink = IcebergSink(features_table, partial(features_row, model_identity=VGG16))

        sink.write([leftover, fresh])

        [row] = (
            CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)
            .read_rows(["img00001"])
            .to_dicts()
        )
        assert row["features"] == [0.25] * 8

    def test_model_identities_are_read_separately(
        self, features_table: IcebergTable
    ) -> None:
        _append_rows(
            features_table,
            _features_row("img00001", VGG16, value=0.25, size=4096),
            _features_row("img00002", VGG16, value=0.25, size=4096),
            # Written later than the other model's row of the same image.
            _features_row("img00001", SIGLIP2, value=0.75, size=768, minutes=5),
        )
        vgg16 = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)
        siglip2 = CacheReader(features_table, FEATURES_VERSION_COLUMN, SIGLIP2)

        assert sorted(vgg16.read_keys()["id"]) == ["img00001", "img00002"]
        assert siglip2.read_keys()["id"].to_list() == ["img00001"]
        ids = ["img00001", "img00002"]
        vgg16_rows = _by_id(vgg16.read_rows(ids))
        assert vgg16_rows["img00001"]["features"] == [0.25] * 4096
        assert vgg16_rows["img00002"]["features"] == [0.25] * 4096
        assert siglip2.read_rows(ids)["features"].to_list() == [[0.75] * 768]
        bucket = id_bucket("img00001")
        assert siglip2.read_bucket(bucket)["features"].to_list() == [[0.75] * 768]
        assert (
            CacheReader(features_table, FEATURES_VERSION_COLUMN, "another")
            .read_keys()
            .is_empty()
        )

    def test_keys_are_read_from_the_files_of_one_version_only(
        self, features_table: IcebergTable
    ) -> None:
        vgg16_rows = [_features_row(image_id, VGG16) for image_id in IDS]
        siglip2_rows = [_features_row(image_id, SIGLIP2) for image_id in IDS[:10]]
        _append_rows(features_table, *vgg16_rows, *siglip2_rows)
        _delete_data_files(features_table, lambda partition: partition[0] == VGG16)

        keys = CacheReader(features_table, FEATURES_VERSION_COLUMN, SIGLIP2).read_keys()

        assert keys.columns == ["id", "thumbnail_url", "written_at"]
        assert sorted(keys["id"]) == IDS[:10]
        with pytest.raises(FileNotFoundError):
            CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16).read_keys()

    def test_palette_encoder_versions_are_read_separately(
        self, image_properties_table: IcebergTable
    ) -> None:
        _append_rows(
            image_properties_table,
            _image_properties_row("img00001", PALETTE_V1, value=0.25),
            _image_properties_row("img00001", "palette-v2", value=0.75, minutes=5),
            _image_properties_row("img00002", "palette-v2", value=0.75),
        )
        version_1 = CacheReader(
            image_properties_table, IMAGE_PROPERTIES_VERSION_COLUMN, PALETTE_V1
        )
        version_2 = CacheReader(
            image_properties_table, IMAGE_PROPERTIES_VERSION_COLUMN, "palette-v2"
        )

        assert version_1.read_keys()["id"].to_list() == ["img00001"]
        assert sorted(version_2.read_keys()["id"]) == ["img00001", "img00002"]
        [row] = version_1.read_rows(["img00001", "img00002"]).to_dicts()
        assert row["palette_embedding"] == [0.25, 0.25]

    def test_every_image_is_read_from_the_bucket_of_its_id(
        self, features_table: IcebergTable
    ) -> None:
        _append_rows(features_table, *[_features_row(i) for i in IDS])
        _append_rows(features_table, *[_features_row(i, SIGLIP2) for i in IDS])
        reader = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)
        expected: dict[int, list[str]] = {}
        for image_id in IDS:
            expected.setdefault(id_bucket(image_id), []).append(image_id)

        read = {}
        for bucket in range(ID_BUCKET_COUNT):
            rows = reader.read_bucket(bucket)
            if not rows.is_empty():
                read[bucket] = sorted(rows["id"])

        assert read == expected
        assert len(read) > 1

    def test_a_bucket_is_read_from_its_own_files_only(
        self, features_table: IcebergTable
    ) -> None:
        _append_rows(features_table, *[_features_row(i) for i in IDS])
        bucket = id_bucket(IDS[0])
        in_bucket = [image_id for image_id in IDS if id_bucket(image_id) == bucket]
        _delete_data_files(features_table, lambda partition: partition[1] != bucket)
        reader = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)

        assert sorted(reader.read_bucket(bucket)["id"]) == in_bucket
        assert sorted(reader.read_rows(in_bucket)["id"]) == in_bucket
        assert reader.read_rows(in_bucket[:1])["id"].to_list() == in_bucket[:1]
        with pytest.raises(FileNotFoundError):
            reader.read_rows(IDS)

    def test_rows_are_read_for_the_wanted_ids_only(
        self, features_table: IcebergTable
    ) -> None:
        _append_rows(features_table, *[_features_row(i) for i in IDS])
        reader = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)

        rows = reader.read_rows(["img00003", "img00040", "missing"])

        assert sorted(rows["id"]) == ["img00003", "img00040"]
        assert reader.read_rows([]).is_empty()

    def test_reads_are_pinned_to_the_snapshot(
        self, features_table: IcebergTable
    ) -> None:
        _append_rows(features_table, _features_row("img00001", value=0.25))
        pinned = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)
        bucket = id_bucket("img00001")
        _append_rows(
            features_table,
            _features_row("img00001", value=0.75, minutes=5),
            _features_row("img00002"),
        )

        pinned_id = pinned.snapshot_reader.snapshot_id
        assert pinned_id is not None
        later_step = CacheReader(
            features_table, FEATURES_VERSION_COLUMN, VGG16, pinned_id
        )
        for reader in (pinned, later_step):
            assert reader.read_keys()["id"].to_list() == ["img00001"]
            rows = reader.read_rows(["img00001", "img00002"])
            assert rows["features"].to_list() == [[0.25] * 8]
            assert reader.read_bucket(bucket)["features"].to_list() == [[0.25] * 8]

        current = CacheReader(features_table, FEATURES_VERSION_COLUMN, VGG16)
        assert current.snapshot_reader.snapshot_id != pinned_id
        assert sorted(current.read_keys()["id"]) == ["img00001", "img00002"]
        assert current.read_rows(["img00001"])["features"].to_list() == [[0.75] * 8]

    def test_reader_of_a_table_with_another_partition_spec_raises(self) -> None:
        four_buckets = PartitionSpec(
            PartitionField(2, 1000, IdentityTransform(), "model_identity"),
            PartitionField(1, 1001, BucketTransform(4), "id_bucket"),
        )
        config = _test_config(FEATURES_TABLE.local).model_copy(
            update={"partition_spec": four_buckets}
        )
        table = get_local_table(config, create_if_not_exists=True)
        try:
            with pytest.raises(ValueError, match="partition spec"):
                CacheReader(table, FEATURES_VERSION_COLUMN, VGG16)
        finally:
            table.catalog.drop_table(table.name())
