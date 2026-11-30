"""The commit boundary of an append to a session journal.

Under the journal flock, a writer durably records the old EOF before writing
any new bytes. It syncs the new bytes before removing the checkpoint. A
crash with the checkpoint in place leaves the old prefix readable, even on
a full or read-only filesystem. The next writer discards the tentative tail.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import logging
import os
from pathlib import Path

from . import oslock

_logger = logging.getLogger(__name__)


def _checkpoint(path: Path) -> Path:
    return path.with_name(f".{path.name}.pending")


def pending(path: Path) -> bool:
    return _checkpoint(path).exists()


def _boundary(path: Path, size: int) -> int | None:
    try:
        raw = _checkpoint(path).read_bytes()
    except FileNotFoundError:
        return None
    try:
        offset = int(raw)
    except ValueError as exc:
        raise OSError(errno.EIO, "invalid journal checkpoint", str(path)) from exc
    if not 0 <= offset <= size:
        raise OSError(errno.EIO, "journal checkpoint outside file", str(path))
    return offset


def committed_size(path: Path, size: int) -> int:
    offset = _boundary(path, size)
    return size if offset is None else offset


def recover(path: Path, fd: int) -> None:
    """Discard a pending append while holding the journal exclusive."""
    size = os.fstat(fd).st_size
    offset = _boundary(path, size)
    if offset is not None:
        if offset != size:
            os.ftruncate(fd, offset)
        # Sync even if truncation already happened during an earlier recovery.
        os.fsync(fd)
        _checkpoint(path).unlink()


def write(path: Path, stream: io.FileIO, data: bytes, start: int) -> None:
    """Append bytes to a recovered journal under its exclusive lock."""
    checkpoint = _checkpoint(path)
    staging = checkpoint.with_suffix(".pending.tmp")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with staging.open("wb") as out:
            out.write(str(start).encode("ascii"))
            out.flush()
            os.fsync(out.fileno())
        os.replace(staging, checkpoint)
        os.fsync(directory)
        stream.seek(start)
        if stream.write(data) != len(data):
            raise OSError(errno.ENOSPC, "short journal write", str(path))
        os.fsync(stream.fileno())
        checkpoint.unlink()
    except BaseException:
        with contextlib.suppress(OSError):
            recover(path, stream.fileno())
        raise
    else:
        try:
            os.fsync(directory)
        except OSError:
            # Publication already happened. Callers must adopt the records;
            # a power loss may still restore the previous checkpoint.
            _logger.warning("Journal commit visible but directory sync failed for %s", path, exc_info=True)
    finally:
        os.close(directory)
        with contextlib.suppress(OSError):
            staging.unlink()


class _Prefix(io.RawIOBase):
    """A view of a locked file through its committed EOF."""

    def __init__(self, source: io.FileIO, size: int) -> None:
        self.source = source
        self.size = size

    def fileno(self) -> int:
        return self.source.fileno()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        if whence == os.SEEK_END:
            return self.source.seek(self.size + offset)
        return self.source.seek(offset, whence)

    def tell(self) -> int:
        return self.source.tell()

    def readinto(self, target) -> int:
        size = max(0, self.size - self.tell())
        return self.source.readinto(memoryview(target)[:size])

    def close(self) -> None:
        try:
            super().close()
        finally:
            self.source.close()


def open_read(path: Path, *, binary: bool):
    """Open a journal for reading under its shared lock."""
    for _ in range(3):
        source = open(path, "rb", buffering=0)  # noqa: SIM115 - the caller closes the view
        try:
            if not oslock.holds_journal(path):
                fcntl.flock(source.fileno(), fcntl.LOCK_SH)
            info = os.fstat(source.fileno())
            try:
                named = os.stat(path)
            except FileNotFoundError:
                # A rotation already recovered the old inode before unlinking it.
                offset = None
            else:
                if not os.path.samestat(info, named):
                    source.close()
                    continue
                offset = _boundary(path, info.st_size)
            stream = io.BufferedReader(source if offset is None else _Prefix(source, offset))
            return stream if binary else io.TextIOWrapper(stream, encoding="utf-8", errors="replace")
        except BaseException:
            source.close()
            raise
    raise OSError(errno.ESTALE, "journal kept being replaced", str(path))
