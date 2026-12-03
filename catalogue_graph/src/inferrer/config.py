"""Image inference settings for a pipeline date, read from environment variables."""

from __future__ import annotations

import os
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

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
}


class ImageInferenceConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    aspect_ratio_in_process: bool = False
    palette_in_process: bool = False

    use_cache: bool = False
    # The versions of the inference cache rows this pipeline date reads.
    model_identity: str | None = None
    palette_encoder_version: str | None = None

    @model_validator(mode="after")
    def _cache_needs_versions(self) -> Self:
        if self.use_cache and not (
            self.model_identity and self.palette_encoder_version
        ):
            raise ValueError(
                "use_cache needs a model_identity and a palette_encoder_version"
            )
        return self

    @property
    def sidecars(self) -> list[Inferrer]:
        """The inferrers to call over HTTP: those the manager does not run itself."""
        sidecars = [FEATURE_INFERRER]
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
