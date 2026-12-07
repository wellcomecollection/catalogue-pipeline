"""Download IIIF images at thumbnail size for inference and clean them up afterwards."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import backoff
import requests

from inferrer.models import InitialImage
from ingestor.models.augmented.image import BaseImage
from models.pipeline.location import DigitalLocation

IIIF_IMAGE_LOCATION_TYPE = "iiif-image"
INFO_JSON = "info.json"
# A size IIIF keeps a derivative for, so the request is served without a render.
THUMBNAIL_SUFFIX = "full/!400,400/0/default.jpg"

# Statuses from the IIIF image API that typically clear on a retry.
TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
MAX_DOWNLOAD_ATTEMPTS = int(os.environ.get("IMAGE_DOWNLOAD_MAX_ATTEMPTS", "4"))
DOWNLOAD_BACKOFF_SECONDS = float(
    os.environ.get("IMAGE_DOWNLOAD_BACKOFF_SECONDS", "0.5")
)


class PermanentImageDownloadError(Exception):
    """A download failure that a retry cannot fix, such as a 404 or an empty body."""


class TransientImageDownloadError(Exception):
    """A download failure with a transient HTTP status, which is retried."""


def _to_thumbnail_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.path.endswith(INFO_JSON):
        new_path = parts.path[: -len(INFO_JSON)] + THUMBNAIL_SUFFIX
        return urlunsplit(parts._replace(path=new_path))
    return url


def thumbnail_url_of(locations: list[DigitalLocation]) -> str | None:
    for location in locations:
        if location.location_type.id == IIIF_IMAGE_LOCATION_TYPE:
            return _to_thumbnail_url(location.url)
    return None


def get_thumbnail_url(image: BaseImage) -> str | None:
    return thumbnail_url_of(image.locations)


def local_image_path(image: InitialImage, root: str) -> Path:
    return Path(root, image.state.id(), "default.jpg").resolve()


@backoff.on_exception(
    backoff.expo,
    (TransientImageDownloadError, requests.exceptions.RequestException),
    max_tries=lambda: MAX_DOWNLOAD_ATTEMPTS,
    factor=DOWNLOAD_BACKOFF_SECONDS,
)
def _fetch_image(url: str, timeout: float) -> requests.Response:
    """GET the image, retrying transient failures."""
    response = requests.get(url, timeout=timeout)
    if response.status_code == 200:
        # The IIIF image server sometimes answers 200 with an empty body, which
        # CloudFront caches for 28 days, so a retry reads the same response. An empty
        # file would otherwise fail inside the sidecars with an unexplained 500.
        if not response.content:
            raise PermanentImageDownloadError(
                f"Image request for {url} returned 200 with an empty body"
            )
        return response

    message = f"Image request for {url} failed with status {response.status_code}"
    if response.status_code in TRANSIENT_STATUS_CODES:
        raise TransientImageDownloadError(message)
    raise PermanentImageDownloadError(message)


def download_image(image: InitialImage, timeout: float) -> bytes:
    """The thumbnail bytes of the image."""
    url = get_thumbnail_url(image)
    if url is None:
        raise PermanentImageDownloadError(
            f"Could not extract an image URL from locations on image "
            f"{image.state.source_identifier}"
        )
    return _fetch_image(url, timeout).content


def save_image(image: InitialImage, content: bytes, root: str) -> Path:
    """Write the thumbnail to a per-image directory under root."""
    path = local_image_path(image, root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def delete_image(path: Path, root: str) -> None:
    """Delete the image file and any now-empty parent directories up to root."""
    root_path = Path(root).resolve()
    path.unlink(missing_ok=True)

    parent = path.parent
    while parent != root_path and parent != parent.parent:
        try:
            parent.rmdir()  # only succeeds if the directory is empty
        except OSError:
            break
        parent = parent.parent
