from io import BytesIO

from PIL import Image


def aspect_ratio(image_bytes: bytes) -> float:
    """Return the width of an encoded image divided by its height."""
    with Image.open(BytesIO(image_bytes)) as image:
        return image.width / image.height
