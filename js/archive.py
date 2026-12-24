"""Rotated files: the archive tree that mirrors the home's `var/`, and the one
place that decides whether a file is read from its live path or from its archive.

A rotated file lives at `paths.archive_root()` / its path relative to
`var/`, with the compression suffix added:

    ~/.js/var/sessions/-home-me-proj/repl-2026-10-01-12-00/session.jsonl
      -> ~/.js/var/archive/sessions/-home-me-proj/repl-2026-10-01-12-00/session.jsonl.xz
    ~/.js/var/log/defaultagent/defaultagent-4242.log
      -> ~/.js/var/archive/log/defaultagent/defaultagent-4242.log.xz

One archive file holds one original file, byte for byte. Everything outside
this module names a file by its live path; `located` says where its bytes
are, `open_read` reads them, `restore` puts them back at the live path.

A file can exist at both places only in these states, and in each one the
live file holds every byte of the archive as its prefix:

- a rotation stopped after the archive was written and before the live file
  was removed (the two are identical);
- a restore stopped after the live file was linked and before the archive
  was removed, and the live file may have been appended to since.

So the live file wins whenever it exists, and `restore` never removes an
archive beside one. An archive that is not a prefix of its live file is a
conflict `archive_file` refuses: it leaves both files alone.
"""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import lzma
import os
import secrets
import shutil
import signal
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import IO, Any

from . import messages as msgs, oslock, paths

_CHUNK = 1 << 20
_XZ_PRESET = 6
_GZIP_LEVEL = 6
# Compression format name -> the suffix its archive files carry.
FORMATS = {"xz": ".xz", "gz": ".gz"}


def _opener(archived: Path):
    return lzma.open if archived.suffix == ".xz" else gzip.open


def compressor(fmt: str):
    if fmt == "xz":
        return lzma.LZMACompressor(preset=_XZ_PRESET)
    if fmt == "gz":
        return zlib.compressobj(_GZIP_LEVEL, zlib.DEFLATED, 31)
    raise ValueError(f"unknown compression format: {fmt}")


def archive_base(live: Path) -> Path | None:
    """Where `live`'s archive goes, without the compression suffix, or None
    when `live` is outside the session and log trees."""
    try:
        relative = Path(os.path.abspath(live)).relative_to(paths.var_dir())
    except ValueError:
        return None
    if not relative.parts or relative.parts[0] not in (paths.sessions_root().name, paths.logs_root().name):
        return None
    return paths.archive_root() / relative


def archive_path(live: Path, fmt: str) -> Path | None:
    """The archive file `live` rotates to in format `fmt`."""
    base = archive_base(live)
    return None if base is None else base.with_name(base.name + FORMATS[fmt])


def archives_of(live: Path) -> list[Path]:
    """Every archive of `live` that exists, in `FORMATS` order."""
    base = archive_base(live)
    if base is None:
        return []
    return [candidate for suffix in FORMATS.values()
            if (candidate := base.with_name(base.name + suffix)).is_file() and not candidate.is_symlink()]


def located(live: Path) -> Path | None:
    """The file that holds `live`'s bytes: `live` itself when it exists, else
    its archive, else None."""
    live = Path(live)
    if live.is_file():
        return live
    found = archives_of(live)
    return found[0] if found else None


def exists(live: Path) -> bool:
    """Whether `live` is a file, live or rotated."""
    return located(live) is not None


def is_archived(live: Path) -> bool:
    """Whether `live`'s bytes are only in the archive."""
    return not Path(live).is_file() and bool(archives_of(live))


def stat(live: Path) -> os.stat_result:
    """The stat of the file that holds `live`'s bytes. Its mtime is the
    original's: rotation keeps it."""
    found = located(live)
    if found is None:
        raise FileNotFoundError(2, "No such file", str(live))
    return found.stat()


@contextlib.contextmanager
def open_read(live: Path, *, binary: bool = False, shared_lock: bool = False) -> Iterator[IO[Any]]:
    """Open `live`'s bytes for reading, from the live file or its archive.
    `shared_lock` takes LOCK_SH on a live file, as session readers do; an
    archive is never written, so it needs none."""
    found = located(live)
    if found is None:
        raise FileNotFoundError(2, "No such file", str(live))
    is_live = found == Path(live)
    opener = open if is_live else _opener(found)
    with opener(found, "rb") if binary else opener(found, "rt", encoding="utf-8", errors="replace") as stream:
        if shared_lock and is_live:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
        yield stream


def archived_under(live_root: Path, pattern: str = "*") -> set[Path]:
    """The live paths of the archived files under `live_root` matching the
    glob `pattern`, rglob'd, whether or not a live file is there too. Hidden
    names are left out."""
    base = archive_base(live_root)
    if base is None:
        return set()
    return {Path(live_root, archived.relative_to(base).with_suffix("")) for archived in base.rglob(f"{pattern}.*")
            if archived.suffix in FORMATS.values() and not archived.name.startswith(".") and archived.is_file()}


def files_under(live_root: Path, pattern: str) -> list[Path]:
    """The live paths of every file under `live_root` matching the glob
    `pattern`, rglob'd, live or rotated, each once, sorted. Hidden names are
    left out."""
    return sorted(archived_under(live_root, pattern).union(
        path for path in Path(live_root).rglob(pattern) if not path.name.startswith(".") and path.is_file()))


# --- moving bytes ------------------------------------------------------------


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _make_dirs(directory: Path) -> None:
    """`directory` and its missing ancestors, each new one fsynced into its
    parent: what is moved there is removed where it was, so the way to it has
    to be on the disk first."""
    missing: list[Path] = []
    while not directory.is_dir():
        missing.append(directory)
        directory = directory.parent
    for each in reversed(missing):
        each.mkdir(exist_ok=True)
        _fsync_dir(each.parent)


def _bytes_held(archived: Path, live: Path) -> int | None:
    """How many bytes `archived` holds, when they are a prefix of `live`'s;
    None when they are not, or cannot be read."""
    size = 0
    try:
        with _opener(archived)(archived, "rb") as packed, open(live, "rb") as plain:
            while chunk := packed.read(_CHUNK):
                if plain.read(len(chunk)) != chunk:
                    return None
                size += len(chunk)
    except (OSError, EOFError, lzma.LZMAError, zlib.error):
        return None
    return size


def in_use(stream: IO[bytes]) -> bool:
    """Whether the file open as `stream` is open anywhere else: the kernel
    grants a write lease only to a file's one open."""
    # An open that arrives in between breaks the lease with a signal, by default one that ends this process.
    fcntl.fcntl(stream, fcntl.F_SETSIG, signal.SIGURG)
    try:
        fcntl.fcntl(stream, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    except BlockingIOError:
        return True
    fcntl.fcntl(stream, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    return False


class LeftAlone(Exception):
    """`archive_file` left the file live; the text says why."""


def _prune(directory: Path) -> None:
    """Remove `directory` and its parents while they are empty, up to the archive root."""
    root = paths.archive_root()
    while directory != root and directory.is_relative_to(root):
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def _settle(out: IO[bytes], info: os.stat_result) -> None:
    """Give the file open as `out` the mode and times of `info`, then fsync it."""
    out.flush()
    os.fchmod(out.fileno(), info.st_mode & 0o7777)
    os.utime(out.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
    os.fsync(out.fileno())


def _check_unchanged(live: Path, info: os.stat_result) -> None:
    now = os.stat(live)
    if (now.st_size, now.st_mtime_ns, now.st_ino) != (info.st_size, info.st_mtime_ns, info.st_ino):
        raise LeftAlone(msgs.ROTATE_SKIP_CHANGED.text())


def archive_file(live: Path, fmt: str, *, source: IO[bytes] | None = None) -> tuple[int, int]:
    """Compress `live` into its archive and remove it; the bytes of each.

    The archive is written beside its final name, checked to decompress to
    exactly `live`'s bytes, given `live`'s mode and times, fsynced and renamed
    into place; only then, and only if `live`'s size and mtime are what they
    were when the copy started and nothing else has it open, is `live`
    removed. A stop at any point leaves `live`, or a complete checked archive,
    or both identical. `source` is `live` already open for reading (a caller
    holding its lock). `LeftAlone` when `live` changed, is in use, or has an
    archive that is not a prefix of it."""
    live = Path(live)
    target = archive_path(live, fmt)
    if target is None:
        raise ValueError(f"not under the home: {live}")
    root = paths.archive_root()
    _make_dirs(root)
    with (oslock.held(root, oslock.EXCLUSIVE, wait=False),
          open(live, "rb") if source is None else contextlib.nullcontext(source) as stream):
        for other in archives_of(live):
            if _bytes_held(other, live) is None:
                raise LeftAlone(msgs.ROTATE_SKIP_CONFLICT.text(archive=other))
        _make_dirs(target.parent)
        info = os.fstat(stream.fileno())
        staging = target.with_name(f".{secrets.token_hex(4)}.{target.name}")
        size = 0
        try:
            packer = compressor(fmt)
            stream.seek(0)
            with open(staging, "wb") as out:
                while chunk := stream.read(_CHUNK):
                    size += len(chunk)
                    out.write(packer.compress(chunk))
                out.write(packer.flush())
                _settle(out, info)
            whole = _bytes_held(staging, live) == size
            _check_unchanged(live, info)
            if not whole:
                raise OSError(f"archive does not decompress to the original: {live}")
            os.replace(staging, target)
        finally:
            staging.unlink(missing_ok=True)
        _fsync_dir(target.parent)
        # From here to the unlink, live and archive are identical; a
        # restore leaves both alone.
        _check_unchanged(live, info)
        if in_use(stream):
            raise LeftAlone(msgs.ROTATE_SKIP_IN_USE.text())
        for other in archives_of(live):
            if other != target:
                other.unlink()
        live.unlink()
        return size, target.stat().st_size


def restore(live: Path) -> bool:
    """Put `live`'s bytes back at `live` from its archive. True when it did.

    A live file that already exists stays as it is, and so does its archive:
    the live file holds every byte the archive does, and the next rotation
    of it replaces the archive. The restored copy is written beside `live`,
    given the archive's mode and times, fsynced and linked into place; only
    then is the archive removed. A failure (a full disk) removes the partial
    copy and leaves the archive."""
    live = Path(live)
    if not archives_of(live):
        return False
    with oslock.held(paths.archive_root(), oslock.EXCLUSIVE):
        found = archives_of(live)
        if not found or live.exists():
            return False
        archived = found[0]
        _make_dirs(live.parent)
        staging = live.with_name(f".{live.name}.{secrets.token_hex(4)}.tmp")
        try:
            with _opener(archived)(archived, "rb") as packed, open(staging, "wb") as out:
                try:
                    shutil.copyfileobj(packed, out, _CHUNK)
                except (EOFError, lzma.LZMAError, zlib.error) as exc:
                    raise OSError(f"cannot decompress {archived}: {exc}") from exc
                _settle(out, archived.stat())
            os.link(staging, live)
        finally:
            staging.unlink(missing_ok=True)
        _fsync_dir(live.parent)
        archived.unlink()
        for other in found[1:]:
            if _bytes_held(other, live) is not None:
                other.unlink()
        _prune(archived.parent)
        return True
