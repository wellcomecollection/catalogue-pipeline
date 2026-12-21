"""Image inference settings for a pipeline date, read from environment variables."""

from __future__ import annotations

import os

from pydantic import BaseModel, ConfigDict

from inferrer.adapters import (
    ASPECT_RATIO_INFERRER,
    FEATURE_INFERRER,
    PALETTE_INFERRER,
    Inferrer,
)

ENVIRONMENT_VARIABLES = {
    "aspect_ratio_in_process": "IMAGE_ASPECT_RATIO_IN_PROCESS",
    "palette_in_process": "IMAGE_PALETTE_IN_PROCESS",
    "use_cache": "IMAGE_USE_CACHE",
    "model_identity": "IMAGE_MODEL_IDENTITY",
    "palette_encoder_version": "IMAGE_PALETTE_ENCODER_VERSION",
    "embedding_endpoint_name": "IMAGE_EMBEDDING_ENDPOINT_NAME",
    "feature_vector_size": "IMAGE_FEATURE_VECTOR_SIZE",
}


class ImageInferenceConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    aspect_ratio_in_process: bool = False
    palette_in_process: bool = False

    use_cache: bool = False
    # The feature model and the palette encoder this pipeline date uses.
    # The defaults are those of the pipeline dates that set neither.
    model_identity: str = "vgg16"
    palette_encoder_version: str = "palette-v1"

    # With an endpoint name, feature vectors come from that embedding endpoint, which
    # must report model_identity as its model version. Without one, from the sidecar.
    embedding_endpoint_name: str | None = None
    # The default is the size of a VGG16 vector.
    feature_vector_size: int = 4096

    @property
    def sidecars(self) -> list[Inferrer]:
        """The inferrers to call over HTTP: those the manager does not run itself."""
        sidecars = []
        if not self.embedding_endpoint_name:
            sidecars.append(FEATURE_INFERRER)
        if not self.palette_in_process:
            sidecars.append(PALETTE_INFERRER)
        if not self.aspect_ratio_in_process:
            sidecars.append(ASPECT_RATIO_INFERRER)
        return sidecars

    @classmethod
    def from_env(cls) -> ImageInferenceConfig:
        """Read the settings from the environment, with defaults for unset variables."""
        values = {}
        for field, variable in ENVIRONMENT_VARIABLES.items():
            if variable in os.environ:
                values[field] = os.environ[variable]
        return cls.model_validate(values)
