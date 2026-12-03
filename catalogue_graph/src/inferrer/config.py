"""Image inference settings for a pipeline date, read from environment variables."""

from __future__ import annotations

import os

from pydantic import BaseModel, ConfigDict

ENVIRONMENT_VARIABLES = {
    "aspect_ratio_in_process": "IMAGE_ASPECT_RATIO_IN_PROCESS",
    "palette_in_process": "IMAGE_PALETTE_IN_PROCESS",
}


class ImageInferenceConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    aspect_ratio_in_process: bool = False
    palette_in_process: bool = False

    @property
    def in_process_inferrers(self) -> frozenset[str]:
        """Names of the inferrers the manager runs itself, with no sidecar."""
        names = set()
        if self.aspect_ratio_in_process:
            names.add("aspect_ratio")
        if self.palette_in_process:
            names.add("palette")
        return frozenset(names)

    @classmethod
    def from_env(cls) -> ImageInferenceConfig:
        """Read the settings from the environment, with defaults for unset variables."""
        values = {}
        for field, variable in ENVIRONMENT_VARIABLES.items():
            if variable in os.environ:
                values[field] = os.environ[variable]
        return cls.model_validate(values)
