import math
from io import BytesIO

import numpy as np
import pytest
from PIL import Image, UnidentifiedImageError

from inferrer.adapters import parse_palette
from inferrer.palette import palette
from tests.test_utils import load_fixture, load_json_fixture


def _png(mode: str, colour: int | tuple[int, ...]) -> bytes:
    buffer = BytesIO()
    Image.new(mode, (30, 20), colour).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("image", "recorded"),
    [
        ("test-image.jpg", "test-image.json"),
        ("colour-image.png", "colour-image.json"),
    ],
)
def test_seeded_palette_equals_the_recorded_sidecar_response(
    image: str, recorded: str
) -> None:
    response = load_json_fixture(f"inferrer/palette/{recorded}")

    np.random.seed(response["seed"])
    result = palette(load_fixture(f"inferrer/palette/{image}"))

    assert result == parse_palette(response)


def test_palette_embedding_is_a_unit_vector_with_a_value_per_colour_bin() -> None:
    embedding = palette(_png("RGB", (255, 0, 128)))["palette_embedding"]

    assert len(embedding) == 1000
    assert math.sqrt(sum(value * value for value in embedding)) == pytest.approx(1)


def test_palette_average_colour_of_a_single_colour_image_is_that_colour() -> None:
    assert palette(_png("RGB", (255, 0, 128)))["average_color_hex"] == "#ff0080"


@pytest.mark.parametrize(
    ("mode", "colour"), [("L", 128), ("RGBA", (128, 128, 128, 255))]
)
def test_palette_converts_an_image_that_is_not_rgb(
    mode: str, colour: int | tuple[int, ...]
) -> None:
    assert palette(_png(mode, colour))["average_color_hex"] == "#808080"


def test_palette_raises_on_bytes_that_are_not_an_image() -> None:
    with pytest.raises(UnidentifiedImageError):
        palette(b"not an image")
