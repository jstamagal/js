"""A file's bytes as the file tools read them: a regular file read whole or to a limit, and its content hash."""

from __future__ import annotations

import errno
import hashlib
import os
import stat
from pathlib import Path

from .. import jail


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def open_regular(path: Path) -> int:
    """A descriptor open for reading on *path*, refusing anything that is not
    a regular file and never blocking on a FIFO/socket/device.

    O_NONBLOCK makes the open return immediately for a pipe with no writer (the
    kernel would otherwise park the caller in fifo_open->wait_for_partner);
    on a regular file the flag has no effect and the read proceeds normally.
    Raises IsADirectoryError for a directory, an OSError without a number for
    anything else that is no file."""
    fd = jail.opener(path, os.O_RDONLY | os.O_NONBLOCK)
    mode = os.fstat(fd).st_mode
    if stat.S_ISREG(mode):
        return fd
    os.close(fd)
    if stat.S_ISDIR(mode):
        raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(path))
    raise OSError(f"not a regular file: {path}")


def read_open(fd: int, limit: int | None = None) -> bytes:
    """What ``fd`` holds from where it stands, up to ``limit`` bytes."""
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


def read_whole(fd: int, most: int) -> bytes | None:
    """All that ``fd``, just opened, holds; None when that is over ``most``
    bytes."""
    if os.fstat(fd).st_size > most:
        return None
    data = read_open(fd, most + 1)
    if len(data) <= most:
        return data
    os.lseek(fd, 0, os.SEEK_SET)
    return None


def read_regular_bytes(path: Path, limit: int | None = None) -> bytes:
    """The bytes of the regular file *path* (`open_regular`)."""
    fd = open_regular(path)
    try:
        return read_open(fd, limit)
    finally:
        os.close(fd)


def lf(text: str) -> str:
    """``text`` with every line ending, CRLF or CR, made LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n") if "\r" in text else text
