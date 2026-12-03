import pytest

from inferrer.adapters import (
    ASPECT_RATIO_INFERRER,
    FEATURE_INFERRER,
    PALETTE_INFERRER,
    Inferrer,
)
from inferrer.config import ImageInferenceConfig


def test_from_env_defaults_to_every_inferrer_in_a_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMAGE_ASPECT_RATIO_IN_PROCESS", raising=False)
    monkeypatch.delenv("IMAGE_PALETTE_IN_PROCESS", raising=False)

    assert ImageInferenceConfig.from_env() == ImageInferenceConfig(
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

    assert ImageInferenceConfig.from_env() == ImageInferenceConfig(
        aspect_ratio_in_process=True
    )


def test_from_env_reads_the_palette_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMAGE_PALETTE_IN_PROCESS", "true")

    assert ImageInferenceConfig.from_env() == ImageInferenceConfig(
        palette_in_process=True
    )


@pytest.mark.parametrize(
    ("config", "sidecars"),
    [
        (
            ImageInferenceConfig(),
            [FEATURE_INFERRER, PALETTE_INFERRER, ASPECT_RATIO_INFERRER],
        ),
        (
            ImageInferenceConfig(aspect_ratio_in_process=True),
            [FEATURE_INFERRER, PALETTE_INFERRER],
        ),
        (
            ImageInferenceConfig(palette_in_process=True),
            [FEATURE_INFERRER, ASPECT_RATIO_INFERRER],
        ),
        (
            ImageInferenceConfig(aspect_ratio_in_process=True, palette_in_process=True),
            [FEATURE_INFERRER],
        ),
    ],
)
def test_sidecars_leave_out_the_inferrers_run_in_process(
    config: ImageInferenceConfig, sidecars: list[Inferrer]
) -> None:
    assert config.sidecars == sidecars
