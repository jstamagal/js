"""The bytes of the images and other media a session sends, stored once by content.

A history message lists its media parts, ``{"type": "media", "sha256", "mime",
"size"}``, under ``MEDIA_KEY``; the provider gets the bytes. Each chat that
sent them holds a hard link (across filesystems a copy) in its own `images/`,
so the shared store is a cache that can be wiped.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from . import atomic, paths

# The start of a native read's image marker, `IMAGE_RESULT\t<path>\t<mime>\t<stub>`:
# the provider gets the image at <path>, and the text is <stub>.
IMAGE_RESULT_PREFIX = "IMAGE_RESULT\t"
MEDIA_KEY = "media"
_DIGEST = re.compile(r"[0-9a-f]{64}")
_known: dict[str, set[str]] = {}


def _place(source: str | Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, target)
    except FileExistsError:
        pass
    except OSError:
        atomic.write(target, Path(source).read_bytes())


def _copies(digest: str) -> list[str | Path]:
    return [*_known.get(digest, ()), paths.shared_image_path(digest)]


def store(data: bytes, mime: str) -> dict:
    digest = hashlib.sha256(data).hexdigest()
    path = paths.shared_image_path(digest)
    if not path.exists():
        atomic.write(path, data)
    return {"type": "media", "sha256": digest, "mime": mime, "size": len(data)}


def is_part(value: Any) -> bool:
    return (isinstance(value, dict) and value.get("type") == "media" and isinstance(value.get("mime"), str)
            and _DIGEST.fullmatch(str(value.get("sha256"))) is not None)


def parts_of(record: dict) -> list[dict]:
    """A message record's, or a bare message's own."""
    message = record.get("message") if isinstance(record.get("message"), dict) else record
    return [part for part in message.get(MEDIA_KEY) or () if is_part(part)]


def link_into(chat: Path, parts: Iterable[dict], *, sources: Iterable[Path] = ()) -> None:
    """Give ``chat`` its own link of each image, from the chats ``sources`` or
    any copy known. OSError when there is none: a record must not name an
    image its chat does not hold."""
    for digest in [part["sha256"] for part in parts]:
        target = paths.image_path(chat, digest)
        if not target.is_file():
            copies = [*(paths.image_path(source, digest) for source in sources), *_copies(digest)]
            source = next(filter(os.path.isfile, copies), None)
            if source is None:
                raise FileNotFoundError(errno.ENOENT, "image bytes are gone", digest)
            _place(source, target)
        _known.setdefault(digest, set()).add(str(target))


def adopt(chat: Path) -> None:
    """Read the images of ``chat`` from its own copies from now on, and link
    those the shared store lacks back into it."""
    images = Path(chat) / paths.IMAGES_DIR
    try:
        names = os.listdir(images)
    except OSError:
        return
    for digest in filter(_DIGEST.fullmatch, names):
        _known.setdefault(digest, set()).add(f"{images}/{digest}")
        shared = paths.shared_image_path(digest)
        if not shared.exists():
            with contextlib.suppress(OSError):
                _place(images / digest, shared)


def load(part: dict) -> bytes | None:
    for path in _copies(part["sha256"]):
        with contextlib.suppress(OSError), open(path, "rb") as file:
            return file.read()
    return None
