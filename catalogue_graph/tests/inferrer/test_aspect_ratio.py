from io import BytesIO

import pytest
from PIL import Image, UnidentifiedImageError

from inferrer.aspect_ratio import aspect_ratio


def _jpeg(width: int, height: int) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height)).save(buffer, format="JPEG")
    return buffer.getvalue()


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [(400, 200, 2.0), (200, 400, 0.5), (300, 300, 1.0)],
)
def test_aspect_ratio_is_width_over_height(
    width: int, height: int, expected: float
) -> None:
    assert aspect_ratio(_jpeg(width, height)) == expected


def test_aspect_ratio_raises_on_bytes_that_are_not_an_image() -> None:
    with pytest.raises(UnidentifiedImageError):
        aspect_ratio(b"not an image")
