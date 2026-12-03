import pytest

from inferrer.config import ImageInferenceConfig


def test_from_env_defaults_to_every_inferrer_in_a_sidecar(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("IMAGE_ASPECT_RATIO_IN_PROCESS", raising=False)
    monkeypatch.delenv("IMAGE_PALETTE_IN_PROCESS", raising=False)

    assert ImageInferenceConfig.from_env() == ImageInferenceConfig(
        aspect_ratio_in_process=False, palette_in_process=False
    )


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


def test_in_process_inferrers_names_the_inferrers_switched_on() -> None:
    assert ImageInferenceConfig().in_process_inferrers == frozenset()
    assert ImageInferenceConfig(
        aspect_ratio_in_process=True
    ).in_process_inferrers == frozenset({"aspect_ratio"})
    assert ImageInferenceConfig(
        palette_in_process=True
    ).in_process_inferrers == frozenset({"palette"})
    assert ImageInferenceConfig(
        aspect_ratio_in_process=True, palette_in_process=True
    ).in_process_inferrers == frozenset({"aspect_ratio", "palette"})
