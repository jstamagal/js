"""A file's bytes as the file tools read them: a regular file read whole or to a limit, its content hash, and its line endings taken off and put back."""

from __future__ import annotations

import difflib
import hashlib
import os
import re
import stat
from pathlib import Path


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def read_regular_bytes(path: Path, limit: int | None = None) -> bytes:
    """Read bytes from *path*, refusing anything that is not a regular file and
    never blocking on a FIFO/socket/device.

    O_NONBLOCK makes the open return immediately for a pipe with no writer (the
    kernel would otherwise park the caller in fifo_open->wait_for_partner);
    on a regular file the flag has no effect and the read proceeds normally.
    Raises OSError for a non-regular file or any read error so callers degrade
    exactly as they do for a plain OSError."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"not a regular file: {path}")
        chunks: list[bytes] = []
        read_so_far = 0
        while limit is None or read_so_far < limit:
            want = 65536 if limit is None else min(65536, limit - read_so_far)
            chunk = os.read(fd, want)
            if not chunk:
                break
            chunks.append(chunk)
            read_so_far += len(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


_ENDING = re.compile(r"\r\n|\r|\n")


def lf(text: str) -> str:
    """``text`` with every line ending, CRLF or CR, made LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text


def line_endings(text: str) -> list[str]:
    """The ending of each line of ``text`` in order; empty when all are LF."""
    return _ENDING.findall(text) if "\r" in text else []


def with_endings(text: str, endings: list[str]) -> str:
    """LF ``text`` with ``endings``, as line_endings gives them, put back."""
    if not endings:
        return text
    return "".join(line + ending for line, ending in zip(text.split("\n"), [*endings, ""], strict=True))


def edited_endings(endings: list[str], first: int, old: str, new: str) -> list[str]:
    """The line endings of ``new``, which replaces ``old``, the LF text whose
    first ending is ``endings[first]``. A line the edit kept, or changed in
    place, keeps its own; an added line takes the one before it, or the
    nearest when it comes first."""
    if len(set(endings)) == 1:
        return endings[:1] * new.count("\n")
    nearest = (endings[first:first + 1] or endings[-1:] or ["\n"])[0]
    kept: list[str] = []
    for _tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
        None, old.split("\n")[:-1], new.split("\n")[:-1]
    ).get_opcodes():
        for offset in range(j2 - j1):
            kept.append(endings[first + i1 + offset] if i1 + offset < i2 else kept[-1] if kept else nearest)
    return kept
