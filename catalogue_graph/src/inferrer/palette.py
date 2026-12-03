from io import BytesIO

import numpy as np
from PIL import Image


class PaletteEncoder:
    """Embeds the colour information of an image."""

    def __init__(self, n_bins: int = 10, alpha: float = 30):
        self.n_bins = n_bins
        self.bins = np.linspace(0, 255, n_bins + 1)
        self.alpha = alpha

    def embed(self, pixel_array: np.ndarray) -> np.ndarray:
        """Return a flattened colour histogram of unit length with n_bins^3 bins."""
        # Each pixel is repeated 100 times with noise added, so a colour near a
        # bin boundary is counted in more than one bin.
        repeated_pixel_array = np.repeat(pixel_array, 100, axis=0)
        noise = np.random.normal(0, self.alpha, repeated_pixel_array.shape)
        pixel_array = repeated_pixel_array + noise

        histogram: np.ndarray
        histogram, _ = np.histogramdd(
            pixel_array, bins=[self.bins, self.bins, self.bins]
        )

        # make sure the vector is of unit length
        histogram = histogram / np.linalg.norm(histogram)

        return histogram.flatten()

    def average_color_hex(self, pixel_array: np.ndarray) -> str:
        """Return the average colour of the pixels as a hex string, e.g. "#1a2b3c"."""
        average = pixel_array.mean(axis=0)
        r, g, b = average.astype(int)
        return f"#{r:02x}{g:02x}{b:02x}"

    def process_image(self, image: Image.Image) -> dict:
        """Return the float32 palette embedding and average colour of an image."""
        rgb_image = image.convert("RGB").resize(
            (50, 50),
            # Nearest neighbour keeps the original colours, where other
            # resampling methods blend them.
            resample=Image.Resampling.NEAREST,
        )
        pixel_array = np.array(rgb_image).reshape(-1, 3)
        embedding = self.embed(pixel_array)

        return {
            # dense_vector fields do not support double precision floats.
            "palette_embedding": np.float32(embedding),
            "average_color_hex": self.average_color_hex(pixel_array),
        }


palette_encoder = PaletteEncoder()


def palette(image_bytes: bytes) -> dict:
    """Return the palette embedding and average colour of an encoded image."""
    with Image.open(BytesIO(image_bytes)) as image:
        resized = image.resize((100, 100), resample=Image.Resampling.BILINEAR)
    result = palette_encoder.process_image(resized)
    return {
        "palette_embedding": result["palette_embedding"].tolist(),
        "average_color_hex": result["average_color_hex"],
    }
