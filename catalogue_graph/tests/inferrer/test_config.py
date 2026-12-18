import pytest

from inferrer.adapters import (
    ASPECT_RATIO_INFERRER,
    FEATURE_INFERRER,
    PALETTE_INFERRER,
    Inferrer,
)
from inferrer.config import ImageInferenceConfig
from tests.inferrer.factories import inference_config


def test_from_env_defaults_to_every_inferrer_in_a_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMAGE_ASPECT_RATIO_IN_PROCESS", raising=False)
    monkeypatch.delenv("IMAGE_PALETTE_IN_PROCESS", raising=False)

    assert ImageInferenceConfig.from_env() == inference_config(
        aspect_ratio_in_process=False, palette_in_process=False
    )


def test_from_env_reads_false_as_every_inferrer_in_a_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMAGE_ASPECT_RATIO_IN_PROCESS", "false")
    monkeypatch.setenv("IMAGE_PALETTE_IN_PROCESS", "false")

    config = ImageInferenceConfig.from_env()

    assert config == ImageInferenceConfig()
    assert config.sidecars == [
        FEATURE_INFERRER,
        PALETTE_INFERRER,
        ASPECT_RATIO_INFERRER,
    ]


def test_from_env_reads_the_aspect_ratio_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMAGE_ASPECT_RATIO_IN_PROCESS", "true")

    assert ImageInferenceConfig.from_env() == inference_config(
        aspect_ratio_in_process=True
    )


def test_from_env_reads_the_palette_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMAGE_PALETTE_IN_PROCESS", "true")

    assert ImageInferenceConfig.from_env() == inference_config(palette_in_process=True)


@pytest.mark.parametrize(
    ("config", "sidecars"),
    [
        (
            inference_config(),
            [FEATURE_INFERRER, PALETTE_INFERRER, ASPECT_RATIO_INFERRER],
        ),
        (
            inference_config(aspect_ratio_in_process=True),
            [FEATURE_INFERRER, PALETTE_INFERRER],
        ),
        (
            inference_config(palette_in_process=True),
            [FEATURE_INFERRER, ASPECT_RATIO_INFERRER],
        ),
        (
            inference_config(aspect_ratio_in_process=True, palette_in_process=True),
            [FEATURE_INFERRER],
        ),
    ],
)
def test_sidecars_leave_out_the_inferrers_run_in_process(
    config: ImageInferenceConfig, sidecars: list[Inferrer]
) -> None:
    assert config.sidecars == sidecars


def test_sidecars_leave_out_the_feature_inferrer_with_an_embedding_endpoint() -> None:
    config = ImageInferenceConfig(embedding_endpoint_name="siglip2-test")

    assert config.sidecars == [PALETTE_INFERRER, ASPECT_RATIO_INFERRER]


def test_no_sidecar_is_called_with_an_endpoint_and_the_rest_in_process() -> None:
    config = ImageInferenceConfig(
        embedding_endpoint_name="siglip2-test",
        aspect_ratio_in_process=True,
        palette_in_process=True,
    )

    assert config.sidecars == []


def test_from_env_defaults_to_the_feature_sidecar_and_its_vector_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMAGE_EMBEDDING_ENDPOINT_NAME", raising=False)
    monkeypatch.delenv("IMAGE_FEATURE_VECTOR_SIZE", raising=False)

    config = ImageInferenceConfig.from_env()

    assert config.embedding_endpoint_name is None
    assert config.feature_vector_size == 4096


def test_from_env_reads_the_embedding_endpoint_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMAGE_EMBEDDING_ENDPOINT_NAME", "siglip2-test")
    monkeypatch.setenv("IMAGE_FEATURE_VECTOR_SIZE", "768")

    config = ImageInferenceConfig.from_env()

    assert config.embedding_endpoint_name == "siglip2-test"
    assert config.feature_vector_size == 768


def test_from_env_reads_the_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMAGE_MODEL_IDENTITY", "siglip2")
    monkeypatch.setenv("IMAGE_PALETTE_ENCODER_VERSION", "palette-v2")

    config = ImageInferenceConfig.from_env()

    assert (config.model_identity, config.palette_encoder_version) == (
        "siglip2",
        "palette-v2",
    )


def test_from_env_defaults_to_the_versions_of_the_live_pipelines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMAGE_MODEL_IDENTITY", raising=False)
    monkeypatch.delenv("IMAGE_PALETTE_ENCODER_VERSION", raising=False)

    config = ImageInferenceConfig.from_env()

    assert (config.model_identity, config.palette_encoder_version) == (
        "vgg16",
        "palette-v1",
    )


def test_from_env_defaults_to_no_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IMAGE_USE_CACHE", raising=False)

    assert ImageInferenceConfig.from_env().use_cache is False


def test_from_env_reads_the_cache_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMAGE_USE_CACHE", "true")

    assert ImageInferenceConfig.from_env().use_cache is True
