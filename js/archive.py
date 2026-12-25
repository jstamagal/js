"""Both places can hold a file, as with a recreated kill.log; the live file wins."""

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
    path, var = os.path.abspath(live), f"{paths.var_dir()}/"
    relative = path.removeprefix(var)
    if relative == path or relative.partition("/")[0] not in (paths.sessions_root().name, paths.logs_root().name):
        return None
    return paths.archive_root() / relative


def archive_path(live: Path, fmt: str) -> Path | None:
    base = archive_base(live)
    return None if base is None else base.with_name(base.name + FORMATS[fmt])


def archives_of(live: Path) -> list[Path]:
    base = archive_base(live)
    if base is None:
        return []
    return [candidate for suffix in FORMATS.values()
            if (candidate := base.with_name(base.name + suffix)).is_file() and not candidate.is_symlink()]


def located(live: Path) -> Path | None:
    live = Path(live)
    if live.is_file():
        return live
    found = archives_of(live)
    return found[0] if found else None


def exists(live: Path) -> bool:
    return located(live) is not None


def is_archived(live: Path) -> bool:
    return not Path(live).is_file() and bool(archives_of(live))


def stat(live: Path) -> os.stat_result:
    """Rotation keeps the original's mtime."""
    found = located(live)
    if found is None:
        raise FileNotFoundError(2, "No such file", str(live))
    return found.stat()


@contextlib.contextmanager
def open_read(live: Path, *, binary: bool = False, shared_lock: bool = False) -> Iterator[IO[Any]]:
    found = located(live)
    if found is None:
        raise FileNotFoundError(2, "No such file", str(live))
    is_live = found == Path(live)
    opener = open if is_live else _opener(found)
    with opener(found, "rb") if binary else opener(found, "rt", encoding="utf-8", errors="replace") as stream:
        if shared_lock and is_live:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH)
        yield stream


def archived_under(live_root: Path) -> set[Path]:
    base = archive_base(live_root)
    if base is None:
        return set()
    return {Path(live_root, archived.relative_to(base).with_suffix("")) for archived in base.rglob("*.*")
            if archived.suffix in FORMATS.values() and not archived.name.startswith(".") and archived.is_file()}


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _make_dirs(directory: Path) -> None:
    """Each new directory is fsynced into its parent before a move removes its source."""
    missing: list[Path] = []
    while not directory.is_dir():
        missing.append(directory)
        directory = directory.parent
    for each in reversed(missing):
        each.mkdir(exist_ok=True)
        _fsync_dir(each.parent)


def _bytes_held(archived: Path, live: Path) -> int | None:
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
    """The kernel grants a write lease only when this is the file's sole open."""
    # Lease breaks send SIGURG, not the default SIGIO that would end the process.
    fcntl.fcntl(stream, fcntl.F_SETSIG, signal.SIGURG)
    try:
        fcntl.fcntl(stream, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    except BlockingIOError:
        return True
    fcntl.fcntl(stream, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    return False


class LeftAlone(Exception):
    pass


def _prune(directory: Path) -> None:
    root = paths.archive_root()
    while directory != root and directory.is_relative_to(root):
        try:
            directory.rmdir()
        except OSError:
            return
        directory = directory.parent


def _settle(out: IO[bytes], info: os.stat_result) -> None:
    out.flush()
    os.fchmod(out.fileno(), info.st_mode & 0o7777)
    os.utime(out.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
    os.fsync(out.fileno())


def _check_unchanged(live: Path, info: os.stat_result) -> None:
    now = os.stat(live)
    if (now.st_size, now.st_mtime_ns, now.st_ino) != (info.st_size, info.st_mtime_ns, info.st_ino):
        raise LeftAlone(msgs.ROTATE_SKIP_CHANGED.text())


def archive_file(live: Path, fmt: str, *, source: IO[bytes] | None = None) -> tuple[int, int]:
    """live goes once its archive is verified and fsynced, unless it changed or is open
    elsewhere."""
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
    """Existing live files and their archives are kept; the archive is removed after linking."""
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
