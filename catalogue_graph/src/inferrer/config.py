"""Image inference settings for a pipeline date, read from environment variables."""

from __future__ import annotations

import os
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

ENVIRONMENT_VARIABLES = {
    "feature_source": "IMAGE_FEATURE_SOURCE",
    "feature_vector_size": "IMAGE_FEATURE_VECTOR_SIZE",
    "model_identity": "IMAGE_MODEL_IDENTITY",
    "use_cache": "IMAGE_INFERENCE_USE_CACHE",
}


class ImageInferenceConfig(BaseModel):
    model_config = ConfigDict(frozen=True, protected_namespaces=())

    # The endpoint source and the cache are not built yet.
    feature_source: Literal["sidecar"] = "sidecar"
    feature_vector_size: int = 4096
    model_identity: str = "vgg16"
    use_cache: bool = False

    # Literal[False] would not parse the string "false" from the environment.
    @field_validator("use_cache")
    @classmethod
    def cache_is_off(cls, value: bool) -> bool:
        if value:
            raise ValueError("the inference cache is not built yet")
        return value

    @classmethod
    def from_env(cls) -> ImageInferenceConfig:
        """Read the settings from the environment, with defaults for unset variables."""
        values = {}
        for field, variable in ENVIRONMENT_VARIABLES.items():
            if variable in os.environ:
                values[field] = os.environ[variable]
        return cls.model_validate(values)
