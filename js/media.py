"""The bytes of the images and other media a session sends, stored once by content.

A history message lists its media parts, ``{"type": "media", "sha256", "mime",
"size"}``, under ``MEDIA_KEY``; the provider gets the bytes. The bytes live
once, at ``paths.shared_image_path(<sha256>)``, and each chat that sent them
holds a hard link of that file in its own `images/` (`paths.image_path`):
ten chats sending one image cost one copy on disk. Across filesystems the
link is a copy. A chat's own copy is what it reads: the shared store is the
cache, and a chat keeps working with it deleted. The session file stays small, and every later request, in
this run or after a resume, sends the same bytes in the same place, so a
provider's prompt cache keeps matching past the image.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import shutil
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import paths

MEDIA_PART = "media"
# The start of a native read's image marker, `IMAGE_RESULT\t<path>\t<mime>\t<stub>`:
# the provider gets the image at <path>, and the text is <stub>.
IMAGE_RESULT_PREFIX = "IMAGE_RESULT\t"
# The key of a history message's list of media parts.
MEDIA_KEY = "media"
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _place(source: Path | None, data: bytes | None, target: Path) -> None:
    """``target`` as a hard link of ``source``, a copy of it across
    filesystems, or ``data`` written; published whole by a rename."""
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f".{target.name}.{uuid4().hex}.partial")
    try:
        if source is not None:
            try:
                os.link(source, partial)
            except OSError:
                shutil.copyfile(source, partial)
        else:
            partial.write_bytes(data or b"")
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


# Every copy this process knows of each digest: chats' own copies first.
_known: dict[str, list[Path]] = {}


def _remember(digest: str, path: Path) -> None:
    found = _known.setdefault(digest, [])
    if path not in found:
        found.insert(0, path)


def _copies(digest: str, chats: list[Path] = ()) -> list[Path]:
    """Where the bytes of ``digest`` may be, in the order they are read:
    each of ``chats``' own copy, every chat copy this process knows, then
    the shared store."""
    return [*(paths.image_path(chat, digest) for chat in chats), *_known.get(digest, ()),
            paths.shared_image_path(digest)]


def store(data: bytes, mime: str) -> dict:
    """Keep ``data`` in the store and return the media part naming it."""
    digest = hashlib.sha256(data).hexdigest()
    path = paths.shared_image_path(digest)
    if not path.exists():
        _place(None, data, path)
    return {"type": MEDIA_PART, "sha256": digest, "mime": mime, "size": len(data)}


def is_part(value: Any) -> bool:
    """Whether ``value`` is a media part."""
    return (isinstance(value, dict) and value.get("type") == MEDIA_PART
            and isinstance(value.get("sha256"), str) and isinstance(value.get("mime"), str))


def parts_of(record: dict) -> list[dict]:
    """The media parts a session record lists: a message record's message's,
    or a bare message's own."""
    message = record.get("message") if isinstance(record.get("message"), dict) else record
    return [part for part in message.get(MEDIA_KEY) or () if is_part(part)]


def link_into(chat: Path, parts: Iterable[dict], *, sources: Iterable[Path] = ()) -> None:
    """Give chat ``chat`` its own link of each image ``parts`` name, from the
    chats ``sources``, any chat copy known, or the shared store. OSError when
    an image's bytes are nowhere: a record must not name an image its chat
    does not hold."""
    sources = list(sources)
    for part in parts:
        digest = part["sha256"]
        if not _DIGEST.fullmatch(digest):
            continue
        target = paths.image_path(chat, digest)
        if not target.is_file():
            source = next((path for path in _copies(digest, sources) if path.is_file()), None)
            if source is None:
                raise FileNotFoundError(errno.ENOENT, "image bytes are gone", digest)
            _place(source, None, target)
        _remember(digest, target)


def adopt(chat: Path) -> None:
    """Read the images of chat ``chat`` from its own copies from now on, and
    put back in the shared store every one it lacks, linked from them."""
    try:
        entries = list((Path(chat) / paths.IMAGES_DIR).iterdir())
    except OSError:
        return
    for entry in entries:
        if not _DIGEST.fullmatch(entry.name) or not entry.is_file():
            continue
        _remember(entry.name, entry)
        shared = paths.shared_image_path(entry.name)
        if not shared.exists():
            with contextlib.suppress(OSError):
                _place(entry, None, shared)


def load(part: dict) -> bytes | None:
    """The bytes ``part`` names; None when the store no longer has them."""
    digest = part["sha256"]
    if not _DIGEST.fullmatch(digest):
        return None
    for path in _copies(digest):
        try:
            return path.read_bytes()
        except OSError:
            continue
    return None
