import pytest
from pydantic import ValidationError

from inferrer.config import ImageInferenceConfig


def test_from_env_defaults_to_the_vgg16_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for variable in (
        "IMAGE_FEATURE_SOURCE",
        "IMAGE_FEATURE_VECTOR_SIZE",
        "IMAGE_MODEL_IDENTITY",
        "IMAGE_INFERENCE_USE_CACHE",
    ):
        monkeypatch.delenv(variable, raising=False)

    assert ImageInferenceConfig.from_env() == ImageInferenceConfig(
        feature_source="sidecar",
        feature_vector_size=4096,
        model_identity="vgg16",
        use_cache=False,
    )


def test_from_env_reads_every_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMAGE_FEATURE_SOURCE", "sidecar")
    monkeypatch.setenv("IMAGE_FEATURE_VECTOR_SIZE", "768")
    monkeypatch.setenv("IMAGE_MODEL_IDENTITY", "siglip2-base-patch16-224")
    monkeypatch.setenv("IMAGE_INFERENCE_USE_CACHE", "false")

    assert ImageInferenceConfig.from_env() == ImageInferenceConfig(
        feature_source="sidecar",
        feature_vector_size=768,
        model_identity="siglip2-base-patch16-224",
        use_cache=False,
    )


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("IMAGE_FEATURE_SOURCE", "endpoint"),
        ("IMAGE_INFERENCE_USE_CACHE", "true"),
    ],
)
def test_from_env_rejects_behaviour_that_is_not_built(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValidationError):
        ImageInferenceConfig.from_env()
