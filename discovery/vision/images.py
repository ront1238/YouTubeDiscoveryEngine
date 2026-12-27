"""Bounded, Pillow-backed validation of thumbnail image bytes.

Stage 8.1 does not extract features, but it must not mark corrupt or truncated
files as valid assets. :func:`inspect_image` performs a full decoder-backed
check:

* only JPEG, PNG and static WebP are accepted;
* the declared Content-Type must match the actual format;
* dimensions/pixel count are checked *before* decoding;
* Pillow's own decompression-bomb protection and truncated-image protection
  are left enabled (never disabled or overridden here);
* ``verify()`` plus a fresh ``load()`` catches truncated scan/IDAT/bitstream
  data and corrupted chunks/CRCs;
* animated/multi-frame files are rejected to avoid frame-count bombs.

The configured pixel limits are deliberately far below Pillow's built-in
warning threshold; an image exceeding them is rejected before ``load()``.
"""
from __future__ import annotations

import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO

from PIL import Image, ImageFile, UnidentifiedImageError

ALLOWED_IMAGE_MIME_TYPES = ("image/jpeg", "image/png", "image/webp")
_MIME_TO_FORMAT = {
    "image/jpeg": "jpeg",
    "image/png": "png",
    "image/webp": "webp",
}
_FORMAT_TO_MIME = {value: key for key, value in _MIME_TO_FORMAT.items()}
_FORMAT_TO_EXTENSION = {"jpeg": "jpg", "png": "png", "webp": "webp"}
_PIL_FORMAT_TO_IMAGE_FORMAT = {"JPEG": "jpeg", "PNG": "png", "WEBP": "webp"}


class ImageInspectionError(ValueError):
    """Image bytes are not a valid, safe thumbnail of the declared format."""


@dataclass(frozen=True, slots=True)
class ImageInfo:
    mime_type: str
    image_format: str
    extension: str
    width: int
    height: int


def normalize_mime_type(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.split(";", 1)[0].strip().lower()
    return normalized or None


def extension_for_format(image_format: str) -> str:
    return _FORMAT_TO_EXTENSION[image_format]


def _check_dimensions(
    width: int,
    height: int,
    *,
    max_width: int,
    max_height: int,
    max_pixels: int,
) -> None:
    if width <= 0 or height <= 0:
        raise ImageInspectionError("image dimensions must be positive")
    if width > max_width or height > max_height:
        raise ImageInspectionError("image dimensions exceed configured limits")
    if width * height > max_pixels:
        raise ImageInspectionError("image pixel count exceeds configured limits")


@contextmanager
def _open_image(payload: bytes) -> Iterator[Image.Image]:
    # Pillow's built-in MAX_IMAGE_PIXELS is intentionally NOT modified. Its
    # decompression-bomb warning is escalated to an error inside this context;
    # DecompressionBombError is already an exception.
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        image = Image.open(BytesIO(payload))
        try:
            yield image
        finally:
            image.close()


def inspect_image(
    data: bytes,
    *,
    declared_mime: str | None,
    max_width: int,
    max_height: int,
    max_pixels: int,
) -> ImageInfo:
    """Fully validate JPEG/PNG/static-WebP bytes and return real dimensions."""

    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ImageInspectionError("empty image payload")
    payload = bytes(data)
    declared = normalize_mime_type(declared_mime)
    if declared not in ALLOWED_IMAGE_MIME_TYPES:
        raise ImageInspectionError("unsupported declared MIME type")
    # The library default is False. Refuse to run with an externally disabled
    # truncation guard rather than silently accepting truncated images.
    if bool(ImageFile.LOAD_TRUNCATED_IMAGES):
        raise ImageInspectionError(
            "Pillow truncated-image mode must remain disabled for safe validation"
        )

    image_format: str | None = None
    width: int
    height: int
    try:
        with _open_image(payload) as probe:
            pil_format = str(probe.format or "").upper()
            image_format = _PIL_FORMAT_TO_IMAGE_FORMAT.get(pil_format)
            if image_format is None:
                raise ImageInspectionError(
                    "only JPEG, PNG and WebP images are supported"
                )
            if _MIME_TO_FORMAT[declared] != image_format:
                raise ImageInspectionError(
                    "declared MIME type does not match image bytes"
                )
            width, height = probe.size
            _check_dimensions(
                width,
                height,
                max_width=max_width,
                max_height=max_height,
                max_pixels=max_pixels,
            )
            if bool(getattr(probe, "is_animated", False)) or int(
                getattr(probe, "n_frames", 1) or 1
            ) != 1:
                raise ImageInspectionError("animated or multi-frame images are not supported")
            # verify() checks container/chunk integrity (PNG CRCs etc.) without
            # leaving the image usable for pixel access.
            probe.verify()

        # Re-open from the beginning and fully decode the image. A header-only
        # or truncated file typically fails in verify() or here.
        with _open_image(payload) as decoded:
            decoded_format = _PIL_FORMAT_TO_IMAGE_FORMAT.get(
                str(decoded.format or "").upper()
            )
            if decoded_format != image_format:
                raise ImageInspectionError("image format changed while reopening")
            decoded_width, decoded_height = decoded.size
            if (decoded_width, decoded_height) != (width, height):
                raise ImageInspectionError("image dimensions changed while reopening")
            _check_dimensions(
                decoded_width,
                decoded_height,
                max_width=max_width,
                max_height=max_height,
                max_pixels=max_pixels,
            )
            decoded.load()
    except ImageInspectionError:
        raise
    except Exception as exc:
        # Pillow plugins may raise plugin-specific errors (IndexError,
        # struct.error, RuntimeError, etc.) on malformed/truncated input.
        # None of them may escape as an unclassified "valid" image.
        message = str(exc).strip()[:300] or type(exc).__name__
        raise ImageInspectionError(message) from None

    if image_format is None:  # pragma: no cover - defensive
        raise ImageInspectionError("image format could not be determined")
    return ImageInfo(
        mime_type=_FORMAT_TO_MIME[image_format],
        image_format=image_format,
        extension=extension_for_format(image_format),
        width=width,
        height=height,
    )


__all__ = [
    "ALLOWED_IMAGE_MIME_TYPES",
    "ImageInfo",
    "ImageInspectionError",
    "extension_for_format",
    "inspect_image",
    "normalize_mime_type",
]
