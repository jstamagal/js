"""`js init` in a js home: the directories of the layout
(`paths.layout_dirs`), the `agents` and `skills` links (`paths.LAYER_LINKS`)
and an empty `jsrc`, each only where nothing is there.

The stock setup is read from the shipped `defaults/` and is not copied into
the home: a file the operator puts in the home replaces the shipped file of
the same relative path.

Three forms:
- plain: makes what is missing and replaces nothing.
- `backup`: renames the home to `<home>-YYYY-MM-DD` (`-2`, `-3`, ... for a
  second the same day), then makes a new home as plain does. Sessions, logs,
  logins and the rest stay in the renamed home.
- `archive`: `backup`, then `<home>-YYYY-MM-DD.tar.gz` of the renamed home
  beside the home or in a directory named, and the renamed home removed
  when the person at the terminal answers yes, so the old home is the one
  tarball. The tarball is written under a temporary name, fsynced, read
  back whole and compared byte for byte with the renamed home (`verify`),
  and linked into place. After confirmation, the published tarball is
  checked again and copied to a private recovery file. Only unchanged,
  archived paths are removed. The recovery file protects the backup while
  cleanup runs.

Something other than a directory where the layout has one, and anything at
`jsrc`, is left alone in every form. No form runs git.
"""

from __future__ import annotations

import datetime
import gzip
import hashlib
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zlib
from collections.abc import Callable
from contextlib import ExitStack, nullcontext, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from . import home as home_mod, messages as msgs, oslock, paths, session_store


@dataclass
class Laid:
    """What `lay` made in a home and what it found there, by path relative to it."""

    made_files: list[str] = field(default_factory=list)
    made_dirs: list[str] = field(default_factory=list)
    made_links: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)


def lay(home: Path) -> Laid:
    """Make the layout's directories, its two links and an empty `jsrc` in
    ``home`` where nothing is there yet."""
    laid = Laid()
    for directory in paths.layout_dirs():
        if not directory.is_relative_to(home):
            continue
        rel = str(directory.relative_to(home)) + "/"
        try:
            directory.mkdir(parents=True)
        except FileExistsError:
            laid.kept.append(rel)
            continue
        laid.made_dirs.append(rel)
    laid.made_links = paths.make_layer_links(home)
    laid.kept += [name for name, _target in paths.LAYER_LINKS if name not in laid.made_links]
    try:
        with open(home / "jsrc", "x", encoding="utf-8"):
            pass
    except FileExistsError:
        laid.kept.append("jsrc")
    else:
        laid.made_files.append("jsrc")
    return laid


def backup_name(home: Path, tarballs: Path | None = None, today: datetime.date | None = None) -> Path:
    """`<home>-YYYY-MM-DD`, or with `-2`, `-3`, ... the first that is free
    beside the home and, as a `.tar.gz`, in ``tarballs`` (default: beside
    the home)."""
    stamp = (today or datetime.date.today()).isoformat()
    candidate = home.with_name(f"{home.name}-{stamp}")
    number = 1
    while any(path.exists() or path.is_symlink()
              for path in (candidate, tarball_name(candidate, tarballs or home.parent))):
        number += 1
        candidate = home.with_name(f"{home.name}-{stamp}-{number}")
    return candidate


def tarball_name(moved: Path, directory: Path) -> Path:
    """The tarball of the moved home ``moved`` in ``directory``."""
    return directory / f"{moved.name}.tar.gz"


class Incomplete(OSError):
    """A tarball that does not hold what it was written from."""


# One entry of a home as a tarball must hold it: (kind, size or link target).
Entry = tuple[str, int | str]
_CHUNK = 1 << 20
_HEX = re.compile(r"[0-9a-f]{64}")


class HasherFailed(Exception):
    """The hasher program failed or printed no digest."""


class _Sha256:
    name = "sha256"

    def __init__(self) -> None:
        self._digest = hashlib.sha256()

    def update(self, data: bytes) -> None:
        self._digest.update(data)

    def hexdigest(self) -> str:
        return self._digest.hexdigest()

    def close(self) -> None:
        pass


class _B3sum:
    """One `b3sum` process hashing everything written to it as one stream."""

    name = "BLAKE3"

    def __init__(self, program: str) -> None:
        try:
            self._process = subprocess.Popen([program], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                             stderr=subprocess.PIPE)
        except OSError as exc:
            raise HasherFailed(str(exc)) from exc

    def update(self, data: bytes) -> None:
        try:
            self._process.stdin.write(data)
        except OSError as exc:
            self._process.kill()
            self._process.wait()
            raise HasherFailed(str(exc)) from exc

    def hexdigest(self) -> str:
        try:
            out, err = self._process.communicate()
        except OSError as exc:
            raise HasherFailed(str(exc)) from exc
        words = out.decode("ascii", "replace").split()
        if self._process.returncode != 0 or not words or not _HEX.fullmatch(words[0]):
            detail = err.decode("utf-8", "replace").strip() or f"exit {self._process.returncode}"
            raise HasherFailed(detail)
        return words[0]

    def close(self) -> None:
        """Stop the process if it is still running."""
        if self._process.poll() is None:
            self._process.kill()
            self._process.communicate()


def hashers() -> list[Callable[[], _Sha256 | _B3sum]]:
    """The hashers to try in turn: `b3sum` when it is on PATH, then sha256."""
    program = shutil.which("b3sum")
    found: list[Callable[[], _Sha256 | _B3sum]] = []
    if program is not None:
        found.append(lambda: _B3sum(program))
    found.append(_Sha256)
    return found


def _member(moved: Path, path: Path) -> str:
    return str(Path(moved.name, path.relative_to(moved)))


def _walk(moved: Path) -> dict[str, Path]:
    """Every path in ``moved``, by tarball member name, ``moved`` included."""
    found = {moved.name: moved}
    for top, dirs, files in os.walk(moved):
        for name in (*dirs, *files):
            path = Path(top, name)
            found[_member(moved, path)] = path
    return found


def _stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns


@dataclass(frozen=True)
class ArchivedPath:
    info: os.stat_result
    content: bytes | str | None


def _on_disk(path: Path) -> Entry | None:
    """``path`` as a tarball entry; None for a kind tar does not archive."""
    if path.is_symlink():
        return ("link", os.readlink(path))
    if path.is_dir():
        return ("dir", 0)
    if path.is_file():
        return ("file", path.lstat().st_size)
    if stat.S_ISFIFO(path.lstat().st_mode):
        return ("fifo", 0)
    return None


def _feed(stream, *hashers) -> None:
    while chunk := stream.read(_CHUNK):
        for hasher in hashers:
            hasher.update(chunk)


def _read_tarball(tarball: Path, by_member: dict[str, Path], starts: dict[str, os.stat_result], hasher) -> tuple[list[str], set[str], dict[str, bytes | str]]:
    """Read ``tarball`` from start to end: each member checked against the
    path it was written from, and every regular
    file's bytes, in member order, fed to ``hasher``. The regular files in
    that order, every member, and their file digests or symlink targets."""
    files: list[str] = []
    seen: set[str] = set()
    contents: dict[str, bytes | str] = {}
    try:
        with gzip.open(tarball, "rb") as stream:
            with tarfile.open(fileobj=stream, mode="r|") as tar:
                for member in tar:
                    path = by_member.get(member.name)
                    if path is None:
                        raise Incomplete(msgs.INIT_HOME_ARCHIVE_EXTRA.text(member=member.name))
                    if member.issym():
                        held: Entry = ("link", member.linkname)
                        contents[member.name] = member.linkname
                    elif member.isdir():
                        held = ("dir", 0)
                    elif member.isfifo():
                        held = ("fifo", 0)
                    elif member.islnk():
                        # A hard link has no body of its own: it is the file
                        # it names, whose bytes are already in the stream.
                        linked = by_member.get(member.linkname)
                        digest = contents.get(member.linkname)
                        if (linked is None or not isinstance(digest, bytes)
                                or not os.path.samefile(linked, path)):
                            raise Incomplete(msgs.INIT_HOME_ARCHIVE_DIFFERS.text(member=member.name))
                        held = ("file", path.lstat().st_size)
                        contents[member.name] = digest
                    elif member.isfile():
                        held = ("file", member.size)
                        digest = hashlib.sha256()
                        _feed(tar.extractfile(member), hasher, digest)
                        contents[member.name] = digest.digest()
                        files.append(member.name)
                    else:
                        raise Incomplete(msgs.INIT_HOME_ARCHIVE_DIFFERS.text(member=member.name))
                    mode = stat.S_IMODE(member.mode)
                    original = starts[member.name]
                    current = path.lstat()
                    # tarfile stores PAX mtimes as floats. Match that precision,
                    # and keep the full on-disk nanoseconds for the deletion check.
                    if (_on_disk(path) != held or stat.S_IMODE(original.st_mode) != mode
                            or stat.S_IMODE(current.st_mode) != mode
                            or original.st_mtime != member.mtime or current.st_mtime != member.mtime):
                        raise Incomplete(msgs.INIT_HOME_ARCHIVE_DIFFERS.text(member=member.name))
                    seen.add(member.name)
            while stream.read(_CHUNK):
                pass
    except (EOFError, tarfile.TarError, gzip.BadGzipFile, zlib.error) as exc:
        raise Incomplete(msgs.INIT_HOME_ARCHIVE_UNREADABLE.text(error=exc)) from exc
    return files, seen, contents


def _first_differing(tarball: Path, by_member: dict[str, Path]) -> str | None:
    """The first regular file whose bytes in ``tarball`` differ from the
    file's: one sha256 per file, for naming it."""
    with tarfile.open(tarball, "r:gz") as tar:
        for member in tar:
            if member.isfile():
                packed, here = hashlib.sha256(), hashlib.sha256()
                _feed(tar.extractfile(member), packed)
                with open(by_member[member.name], "rb") as stream:
                    _feed(stream, here)
                if packed.digest() != here.digest():
                    return member.name
    return None


def _compare(tarball: Path, moved: Path, make_hasher) -> tuple[str, dict[str, ArchivedPath]]:
    by_member = _walk(moved)
    starts = {name: path.lstat() for name, path in by_member.items()}
    packed = make_hasher()
    try:
        files, seen, contents = _read_tarball(tarball, by_member, starts, packed)
        packed_digest = packed.hexdigest()
    finally:
        packed.close()
    here = make_hasher()
    try:
        for name in files:
            with open(by_member[name], "rb") as stream:
                _feed(stream, here)
        here_digest = here.hexdigest()
    finally:
        here.close()
    if here_digest != packed_digest:
        differs = _first_differing(tarball, by_member) or files[0]
        raise Incomplete(msgs.INIT_HOME_ARCHIVE_DIFFERS.text(member=differs))
    return packed.name, {name: ArchivedPath(starts[name], contents.get(name)) for name in seen}


def verify(tarball: Path, moved: Path) -> tuple[str, dict[str, ArchivedPath]]:
    """The equivalent of `gzip -t` and `tar --compare`: read ``tarball``
    from start to end and compare every member with the path in ``moved``
    it was written from, for kind, permissions, mtime, size, symlink target and bytes. Every
    path in ``moved`` is in the tarball and nothing else is. Raises
    Incomplete when any of that fails; else returns the name of the hash
    the bytes were compared with, and the verified members' metadata and
    file digests for the deletion check.

    A listing of the members is not enough: tar's own checksums cover each
    header only, so a corrupt or short file body lists cleanly. Reading
    every body through gzip checks the CRC over the whole stream, and the
    bytes are compared as two streams, every regular file in member order,
    one from the tarball and one from ``moved``, each through one hasher:
    one `b3sum` process each when it is on PATH, else sha256. A `b3sum`
    that fails is reported and the comparison runs again with sha256."""
    by_member = _walk(moved)
    choices = hashers()
    for index, make_hasher in enumerate(choices):
        try:
            name, stamps = _compare(tarball, moved, make_hasher)
        except HasherFailed as exc:
            if index + 1 == len(choices):
                raise Incomplete(str(exc)) from exc
            msgs.warn(msgs.INIT_HOME_HASHER_FAILED, error=exc)
            continue
        missing = [member for member, path in by_member.items()
                   if member not in stamps and _on_disk(path) is not None]
        if missing:
            raise Incomplete(msgs.INIT_HOME_ARCHIVE_INCOMPLETE.text(count=len(missing), first=missing[0]))
        return name, stamps
    raise AssertionError("unreachable")


def _written(staged: Path) -> None:
    """Called with the tarball once it is written and fsynced, before it is
    read back."""


@dataclass(frozen=True)
class ArchiveSignature:
    stamp: tuple[int, int, int, int, int]
    digest: bytes
    ctime_ns: int = field(compare=False)


def _open_for_check(path: Path, *, dir_fd: int | None = None):
    return open(path, "rb", opener=lambda path, flags: os.open(
        path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd
    ))


def _archive_signature(
    path: Path, *, copy_to: BinaryIO | None = None, dir_fd: int | None = None
) -> ArchiveSignature:
    """Identify the tarball inode and compressed bytes, optionally copying them."""
    with _open_for_check(path, dir_fd=dir_fd) as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise Incomplete(msgs.INIT_HOME_ARCHIVE_CHANGED.text(path=path))
        digest = hashlib.sha256()
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
            if copy_to is not None:
                copy_to.write(chunk)
        after = os.stat(path, dir_fd=dir_fd, follow_symlinks=False)
        if (_stamp(before), before.st_ctime_ns) != (_stamp(after), after.st_ctime_ns):
            raise Incomplete(msgs.INIT_HOME_ARCHIVE_CHANGED.text(path=path))
    return ArchiveSignature(_stamp(after), digest.digest(), after.st_ctime_ns)


def write_tarball(moved: Path, directory: Path) -> tuple[Path, str, dict[str, ArchivedPath], ArchiveSignature]:
    """`<moved>.tar.gz` holding the directory ``moved``, the hash its bytes
    were compared with, the verified paths and the archive signature.
    Written under a private temporary name, fsynced, verified, then linked
    into place. On failure, this attempt removes the staging file it created."""
    target = tarball_name(moved, directory)
    staged = target.with_name(f".{target.name}.partial")
    stream = open(staged, "xb", opener=lambda path, flags: os.open(path, flags, 0o600))
    try:
        with stream:
            with tarfile.open(fileobj=stream, mode="w:gz") as tar:
                tar.add(moved, arcname=moved.name)
            stream.flush()
            os.fsync(stream.fileno())
        _written(staged)
        before = staged.lstat()
        signature = _archive_signature(staged)
        hash_name, held = verify(staged, moved)
        after = staged.lstat()
        if (_stamp(before), before.st_ctime_ns) != (_stamp(after), after.st_ctime_ns):
            raise Incomplete(msgs.INIT_HOME_ARCHIVE_CHANGED.text(path=staged))
        os.link(staged, target)
        _sync_dir(target.parent)
    except BaseException:
        staged.unlink(missing_ok=True)
        raise
    staged.unlink()
    return target, hash_name, held, signature


def _sync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_verified_copy(
    source: Path, signature: ArchiveSignature, stream: BinaryIO, *, source_fd: int | None = None
) -> os.stat_result:
    if _archive_signature(source, copy_to=stream, dir_fd=source_fd) != signature:
        raise Incomplete(msgs.INIT_HOME_ARCHIVE_CHANGED.text(path=source))
    stream.flush()
    os.fsync(stream.fileno())
    return os.fstat(stream.fileno())


def _check_copy_name(copy: Path, info: os.stat_result, *, dir_fd: int | None = None) -> None:
    current = os.stat(copy, dir_fd=dir_fd, follow_symlinks=False)
    if (_stamp(current), current.st_ctime_ns) != (_stamp(info), info.st_ctime_ns):
        raise Incomplete(msgs.INIT_HOME_ARCHIVE_CHANGED.text(path=copy))


def _copy_verified(
    source: Path, signature: ArchiveSignature, directory: Path, prefix: str, *, source_fd: int | None = None
) -> tuple[Path, ArchiveSignature]:
    """Stage an independent copy in the directory where it will be published."""
    fd, name = tempfile.mkstemp(prefix=prefix, suffix=".tar.gz", dir=directory)
    copy = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            info = _write_verified_copy(source, signature, stream, source_fd=source_fd)
        _sync_dir(directory)
        _check_copy_name(copy, info)
    except BaseException:
        copy.unlink(missing_ok=True)
        raise
    return copy, ArchiveSignature(_stamp(info), signature.digest, info.st_ctime_ns)


@dataclass
class Recovery:
    home: Path
    home_fd: int
    directory: str
    fd: int
    name: Path
    signature: ArchiveSignature

    def close(self) -> None:
        os.close(self.fd)
        os.close(self.home_fd)

    def location(self) -> str:
        """Find the retained pathname by directory and file identity."""
        directory_info = os.fstat(self.fd)

        def matches(directory: Path) -> bool:
            with suppress(OSError):
                if os.path.samestat(directory.lstat(), directory_info):
                    info = (directory / self.name).lstat()
                    return _stamp(info)[:2] == self.signature.stamp[:2]
            return False

        original = self.home / self.directory
        if matches(original):
            return str(original / self.name)
        with suppress(OSError):
            # A rename within the original parent is discoverable without procfs.
            home_info = os.fstat(self.home_fd)
            for sibling in self.home.parent.iterdir():
                with suppress(OSError):
                    if os.path.samestat(sibling.lstat(), home_info) and matches(sibling / self.directory):
                        return str(sibling / self.directory / self.name)
        with suppress(OSError):
            directory = Path(os.readlink(f"/proc/self/fd/{self.fd}"))
            if matches(directory):
                return str(directory / self.name)
        return (f"{self.directory}/{self.name} in directory device {directory_info.st_dev}, "
                f"inode {directory_info.st_ino}, originally under {self.home}")


def _prepare_recovery(home: Path, public: Path, signature: ArchiveSignature) -> Recovery:
    directory = f".js-recovery-{secrets.token_hex(8)}"
    name = Path("pending.tar.gz")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as cleanup:
        home_fd = os.open(home, flags)
        cleanup.callback(os.close, home_fd)
        os.mkdir(directory, 0o700, dir_fd=home_fd)
        cleanup.callback(os.rmdir, directory, dir_fd=home_fd)
        fd = os.open(directory, flags, dir_fd=home_fd)
        cleanup.callback(os.close, fd)
        with open(name, "xb", opener=lambda path, flags: os.open(path, flags, 0o600, dir_fd=fd)) as stream:
            cleanup.callback(os.unlink, name, dir_fd=fd)
            info = _write_verified_copy(public, signature, stream)
        os.fsync(fd)
        os.fsync(home_fd)
        _check_copy_name(name, info, dir_fd=fd)
        cleanup.pop_all()
    return Recovery(home, home_fd, directory, fd, name, ArchiveSignature(_stamp(info), signature.digest, info.st_ctime_ns))


def _check_public(path: Path, expected: ArchiveSignature) -> None:
    checked = _archive_signature(path)
    info = path.lstat()
    if checked != expected or (_stamp(info), info.st_ctime_ns) != (checked.stamp, checked.ctime_ns):
        raise Incomplete(msgs.INIT_HOME_ARCHIVE_CHANGED.text(path=path))


def _restore_public(public: Path, recovery: Recovery) -> None:
    staged, staged_signature = _copy_verified(
        recovery.name, recovery.signature, public.parent, ".archive-restore-", source_fd=recovery.fd
    )
    try:
        os.link(staged, public)
        _sync_dir(public.parent)
    finally:
        staged.unlink()
    _check_public(public, staged_signature)


def _finish_recovery(public: Path, signature: ArchiveSignature, recovery: Recovery) -> bool:
    """Validate the public archive before releasing the named private copy."""
    try:
        retained = Path("verified.tar.gz")
        os.rename(recovery.name, retained, src_dir_fd=recovery.fd, dst_dir_fd=recovery.fd)
        recovery.name = retained
        os.fsync(recovery.fd)
        try:
            _check_public(public, signature)
        except FileNotFoundError:
            _restore_public(public, recovery)
            msgs.say(msgs.INIT_HOME_ARCHIVE_RESTORED, path=public, recovery=recovery.location())
            return True
        os.unlink(recovery.name, dir_fd=recovery.fd)
    except OSError as exc:
        msgs.warn(msgs.INIT_HOME_RECOVERY_KEPT, path=recovery.location(), error=exc)
        return False
    try:
        info = os.stat(recovery.directory, dir_fd=recovery.home_fd, follow_symlinks=False)
        if os.path.samestat(info, os.fstat(recovery.fd)):
            os.rmdir(recovery.directory, dir_fd=recovery.home_fd)
    except FileNotFoundError:
        pass
    except OSError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return False
    return True


def _still_archived(path: Path, archived: ArchivedPath) -> bool:
    info = path.lstat()
    stamp = _stamp(info)
    if stamp != _stamp(archived.info):
        return False
    if isinstance(archived.content, str):
        # Unlinking another name for the symlink changes its ctime.
        return os.readlink(path) == archived.content and _stamp(path.lstat()) == stamp
    if archived.content is None:
        # Claiming a FIFO changes ctime but leaves its identity and mode intact.
        return stat.S_ISFIFO(info.st_mode)
    # Unlinking one hard link changes the others' ctime too. Compare the
    # bytes with the tar member and use ctime to detect edits during the read.
    with _open_for_check(path) as stream:
        opened = os.fstat(stream.fileno())
        if (_stamp(opened), opened.st_ctime_ns) != (stamp, info.st_ctime_ns):
            return False
        digest = hashlib.sha256()
        _feed(stream, digest)
    current = path.lstat()
    return (digest.digest() == archived.content
            and (_stamp(current), current.st_ctime_ns) == (stamp, info.st_ctime_ns))


def _unlink_checked(path: Path, info: os.stat_result) -> bool:
    opened = _open_for_check(path) if stat.S_ISREG(info.st_mode) else nullcontext()
    with opened as stream:
        if stream is not None:
            lease = oslock.try_read_lease(stream.fileno())
            if lease is False or (lease is None and oslock.has_open_writer(info) is not False):
                return False
        current = path.lstat()
        if (_stamp(current), current.st_ctime_ns) != (_stamp(info), info.st_ctime_ns):
            return False
        path.unlink()
    return True


def _claim_and_remove(path: Path, archived: ArchivedPath) -> Path | None:
    """Verify and unlink the entry moved to a private directory on the same filesystem."""
    staging = Path(tempfile.mkdtemp(prefix=".js-archive-", dir=path.parent))
    claimed = staging / path.name
    try:
        try:
            path.rename(claimed)
        except FileNotFoundError:
            return None
        info = claimed.lstat()
        if _still_archived(claimed, archived) and _unlink_checked(claimed, info):
            return None
        if not stat.S_ISDIR(claimed.lstat().st_mode):
            try:
                os.link(claimed, path, follow_symlinks=False)
            except FileExistsError:
                pass
            else:
                claimed.unlink()
                return path
        return claimed
    finally:
        if os.path.lexists(claimed):
            msgs.warn(msgs.INIT_HOME_CLAIM_KEPT, path=path, claimed=claimed)
        else:
            staging.rmdir()


def remove_archived(moved: Path, held: dict[str, ArchivedPath]) -> list[Path]:
    """Remove from ``moved`` each file and symlink a checked tarball holds,
    when its metadata and contents still match, then the archived directories
    left empty. Return the paths left behind."""
    # Removing children changes directory mtimes. Check all the directory
    # stamps before the first unlink, then recheck identity before rmdir.
    removable_dirs = {name for name, path in _walk(moved).items()
                      if (archived := held.get(name)) is not None
                      and stat.S_ISDIR(archived.info.st_mode)
                      and _stamp(path.lstat()) == _stamp(archived.info)}
    left: list[Path] = []
    touched: set[Path] = set()
    for top, dirs, files in os.walk(moved, topdown=False):
        directory = Path(top)
        for name in files + [d for d in dirs if Path(top, d).is_symlink()]:
            path = Path(top, name)
            archived = held.get(_member(moved, path))
            if archived is None:
                left.append(path)
                continue
            remaining = _claim_and_remove(path, archived)
            touched.add(directory)
            if remaining is not None:
                left.append(remaining)
        member = _member(moved, directory)
        if member not in removable_dirs:
            left.append(directory)
            continue
        archived = held[member]
        info = directory.lstat()
        if (not os.path.samestat(info, archived.info) or info.st_mode != archived.info.st_mode
                or (directory not in touched and _stamp(info) != _stamp(archived.info))):
            left.append(directory)
            continue
        try:
            directory.rmdir()
            touched.add(directory.parent)
        except OSError:
            if not any(path.is_relative_to(top) for path in left):
                left.append(Path(top))
    return left


def in_use(home: Path) -> str | None:
    """What keeps ``home`` from being moved, or None: a chat in it a process
    holds (`oslock.locked`, a swarm member waiting on its bus included), or
    another process with a file under it open (a js of the layout before,
    which holds no lock). Asked under the home's exclusive hold, so no chat
    starts while it is asked and the home is moved."""
    # A home of the layout before var/ keeps its chats in sessions/.
    for root in (home / "var" / "sessions", home / "sessions"):
        for session in session_store.chats(root=root):
            if oslock.locked(session_store.chat_of(session)):
                return msgs.INIT_HOME_CHAT_HELD.text(chat=session_store.chat_of(session))
    others = oslock.processes_in(home)
    return msgs.INIT_HOME_OPEN_BY.text(pids=", ".join(str(pid) for pid in others)) if others else None


def _made(laid: Laid) -> str:
    """What `lay` made, by name for files and by count for directories and links."""
    dirs, links = len(laid.made_dirs), len(laid.made_links)
    parts = [*laid.made_files, *([(msgs.COUNT_DIRECTORY if dirs == 1 else msgs.COUNT_DIRECTORIES).words(number=dirs)]
                                 if dirs else []), *([msgs.plural(links, "link")] if links else [])]
    return " and ".join(parts)


def _say(home: Path, laid: Laid) -> None:
    made = _made(laid)
    if not made:
        msgs.say(msgs.INIT_HOME_NOTHING_MADE, home=home, kept=msgs.plural(len(laid.kept), "path"))
    elif laid.kept:
        msgs.say(msgs.INIT_HOME_MADE_REST_THERE, made=made, home=home, kept=msgs.plural(len(laid.kept), "path"))
    else:
        msgs.say(msgs.INIT_HOME_MADE, made=made, home=home)


def _archive_dir_problem(directory: Path, home: Path) -> str | None:
    """Why the tarball cannot go in ``directory``; None when it can."""
    if not directory.is_dir():
        return msgs.INIT_HOME_ARCHIVE_DIR_MISSING.text(directory=directory)
    if not os.access(directory, os.W_OK | os.X_OK):
        return msgs.INIT_HOME_ARCHIVE_DIR_READ_ONLY.text(directory=directory)
    if directory.resolve().is_relative_to(home.resolve()):
        return msgs.INIT_HOME_ARCHIVE_DIR_IN_HOME.text(directory=directory)
    return None


def _delete_agreed(moved: Path) -> bool:
    """Whether the person at the terminal answers y or yes to deleting
    ``moved``. No terminal, end of input, Ctrl-C or any other answer is no."""
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(msgs.INIT_HOME_DELETE_ASK.words(path=moved))
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return False
    return answer.strip().lower() in ("y", "yes")


def run(home: Path, *, backup: bool = False, archive: Path | None = None) -> int:
    """`js init`, `js init -b`, or with ``archive`` naming the directory the
    tarball goes in, `js init -a [DIR]`, in the home ``home``."""
    if archive is not None and (problem := _archive_dir_problem(archive, home)) is not None:
        msgs.warn(msgs.FAILED, error=problem)
        return 2
    backup = backup or archive is not None
    if not backup and home_mod.previous_layout(home):
        # Laying the skeleton into it would leave it half in each layout.
        msgs.warn(msgs.INIT_HOME_PREVIOUS_LAYOUT, home=home)
        return 1
    moved = None
    had_schedule_logs = False
    try:
        if backup:
            # This process lets go of its own hold: only other processes keep it.
            oslock.release_home(home)
            try:
                target = oslock.home_lock_target(home)
                target.mkdir(parents=True, exist_ok=True)
                hold = oslock.take(target, oslock.EXCLUSIVE, wait=False)
            except oslock.Busy:
                msgs.warn(msgs.INIT_HOME_LIVE, reason=msgs.INIT_HOME_HELD.text())
                return 1
            try:
                live = in_use(home)
                if live is not None:
                    msgs.warn(msgs.INIT_HOME_LIVE, reason=live)
                    return 1
                moved = backup_name(home, archive)
                had_schedule_logs = paths.schedule_logs_dir(home).is_dir()
                os.rename(home, moved)
                msgs.say(msgs.INIT_HOME_MOVED, home=home, moved=moved)
                home.mkdir(exist_ok=True)
            finally:
                os.close(hold)
        laid = lay(home)
        if had_schedule_logs:
            paths.schedule_logs_dir(home).mkdir(exist_ok=True)
    except OSError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 1
    _say(home, laid)
    if archive is None or moved is None:
        return 0
    tarball = tarball_name(moved, archive)
    msgs.warn(msgs.INIT_HOME_ARCHIVING, path=tarball)
    try:
        made, hash_name, held, signature = write_tarball(moved, archive)
    except OSError as exc:
        msgs.warn(msgs.INIT_HOME_ARCHIVE_FAILED, path=tarball, error=exc, moved=moved)
        return 1
    msgs.say(msgs.INIT_HOME_ARCHIVED, path=made, hash=hash_name)
    if not _delete_agreed(moved):
        msgs.say(msgs.INIT_HOME_KEPT, moved=moved)
        return 0
    try:
        recovery = _prepare_recovery(home, made, signature)
    except OSError as exc:
        msgs.warn(msgs.INIT_HOME_REMOVE_UNVERIFIED, moved=moved, error=exc)
        return 1
    try:
        left = remove_archived(moved, held)
    except OSError as exc:
        msgs.warn(msgs.INIT_HOME_REMOVE_FAILED, moved=moved, error=exc)
        return 1
    finally:
        try:
            archive_ok = _finish_recovery(made, signature, recovery)
        finally:
            recovery.close()
    if left:
        msgs.warn(msgs.INIT_HOME_LEFT, moved=moved, paths=msgs.plural(len(left), "path"))
        return 1
    return 0 if archive_ok else 1
