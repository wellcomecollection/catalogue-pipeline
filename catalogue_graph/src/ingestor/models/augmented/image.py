from datetime import datetime

from pydantic import AwareDatetime

from ingestor.models.indexable.record import IndexableRecord
from models.pipeline.identifier import Identified
from models.pipeline.image_state import ImageState
from models.pipeline.location import DigitalLocation
from models.pipeline.serialisable import SerialisableModel
from models.pipeline.work_data import WorkData


class ParentWork(SerialisableModel):
    id: Identified
    data: WorkData
    version: int


class InferredData(SerialisableModel):
    features: list[float]
    palette_embedding: list[float]
    average_color_hex: str | None = None
    aspect_ratio: float | None = None


class AugmentedImageState(ImageState):
    inferred_data: InferredData
    augmented_time: str | None = None
    # Hash of the thumbnail bytes the data was inferred from.
    thumbnail_sha256: str | None = None
    # When the data was inferred. A copy from the inference cache keeps it.
    inferred_time: AwareDatetime | None = None


class BaseImage(SerialisableModel):
    state: ImageState
    source: ParentWork
    locations: list[DigitalLocation]
    version: int
    modified_time: str


class AugmentedImage(BaseImage, IndexableRecord):
    state: AugmentedImageState

    def get_id(self) -> str:
        return self.state.id()

    def get_modified_time(self) -> datetime:
        return datetime.fromisoformat(self.modified_time)
