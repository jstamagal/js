"""Images fitted before they are sent, the way Claude Code fits them.

An image over 2000 px on a side is scaled to fit 2000 x 2000. One over
3.75 MiB (5 MiB of base64) is encoded smaller. The image on disk is never
changed.
"""

from __future__ import annotations

import hashlib
import io
import mimetypes
import warnings
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

from . import atomic, paths

MAX_EDGE = 2000
MAX_BYTES = 5 * 1024 * 1024 * 3 // 4
_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/gif": "GIF", "image/webp": "WEBP"}


class Fitted(NamedTuple):
    data: bytes
    mime: str
    note: str  # what the model and the user are told of the change

    @property
    def changed(self) -> bool:
        return bool(self.note)


def fit(data: bytes, mime: str) -> Fitted | None:
    """None without Pillow or for an image it cannot decode."""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                image.load()
                return _fit(image, data, mime)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def _fit(image, data: bytes, mime: str) -> Fitted:
    if mime not in _FORMATS:
        mime = next((known for known, name in _FORMATS.items() if name == image.format), "image/png")
    width, height = image.size
    if len(data) <= MAX_BYTES and max(width, height) <= MAX_EDGE:
        return Fitted(data, mime, "")
    for data, mime, (w, h), encoding in _encodings(image, mime):  # the last one is sent whatever its size
        if len(data) <= MAX_BYTES:
            break
    notes = []
    if (w, h) != (width, height):
        notes.append(f"original {width}x{height}, displayed at {w}x{h}. "
                     f"Multiply coordinates by {width / w:.2f} to map to the original image.")
    if encoding:
        notes.append(f"Re-encoded as {encoding} to fit the 5 MB image limit.")
    return Fitted(data, mime, f"[Image: {' '.join(notes)}]")


def _encodings(image, mime: str) -> Iterator[tuple[bytes, str, tuple[int, int], str]]:
    """The image within MAX_EDGE as bytes, mime, size and how it was encoded, the best first."""
    from PIL.Image import Resampling

    edge = max(*image.size, MAX_EDGE)
    width, height = size = tuple(max(1, round(side * MAX_EDGE / edge)) for side in image.size)
    scaled = image
    if size != image.size:
        scaled = image.resize(size, Resampling.LANCZOS)
        yield _encode(scaled, _FORMATS[mime]), mime, size, ""
    if mime == "image/png":
        yield _encode(scaled.convert("RGBA").quantize(256), "PNG", optimize=True), mime, size, "a 256-colour PNG"
    for quality in (80, 60, 40, 20):
        yield _encode(scaled, "JPEG", quality=quality), "image/jpeg", size, f"JPEG at quality {quality}"
    small = min(width, 1000), max(1, round(height * min(width, 1000) / width))
    yield _encode(image.resize(small, Resampling.LANCZOS), "JPEG", quality=20), "image/jpeg", small, "JPEG at quality 20"


def _encode(image, fmt: str, **options) -> bytes:
    if fmt == "JPEG" and image.mode not in ("RGB", "L"):
        image = image.convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **{"quality": 80, **options})
    return buffer.getvalue()


def stored(fitted: Fitted) -> Path:
    suffix = mimetypes.guess_extension(fitted.mime) or ".img"
    path = paths.tmp_dir() / f"image-{hashlib.sha256(fitted.data).hexdigest()[:24]}{suffix}"
    if not path.exists():
        atomic.write(path, fitted.data)
    return path
