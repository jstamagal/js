"""Locks js takes from the kernel with `flock`.

- A chat's directory: a process in the chat holds it shared (`hold_chat`), a
  process that must be alone in it (a subagent or swarm worker, a rotation)
  holds it exclusive. A chat is live while its directory is locked (`locked`).
- A chat's `session.jsonl`: the journal. Writers hold it exclusive.
- A directory under the user's lock root in `/tmp`: serializes edits to the
  corresponding path, including paths that can be deleted or replaced.
- The home's `var/sessions/` directory (`home_lock_target`): every process that
  starts or opens a chat holds it shared for as long as it runs
  (`hold_home`); `js init -b` takes it exclusive, so no chat starts while the
  home is moved.

flock belongs to an open file description: two opens of one file in one
process exclude each other as two processes do.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import os
import signal
import stat
import threading
from collections.abc import Iterator
from pathlib import Path

SHARED = fcntl.LOCK_SH
EXCLUSIVE = fcntl.LOCK_EX
_EDIT_LOCK_BASE = Path("/tmp")


class Busy(OSError):
    """Another process holds the lock."""


def _open(path: Path) -> int:
    path = Path(path)
    flags = os.O_RDONLY | (os.O_DIRECTORY if path.is_dir() else 0)
    return os.open(path, flags | os.O_CLOEXEC)


def take(path: Path, mode: int, *, wait: bool = True) -> int:
    """An open descriptor of ``path`` holding a ``mode`` lock; closing it
    releases the lock. Without ``wait``, `Busy` when another holds it."""
    fd = _open(path)
    try:
        fcntl.flock(fd, mode | (0 if wait else fcntl.LOCK_NB))
    except BlockingIOError as exc:
        os.close(fd)
        raise Busy(errno.EWOULDBLOCK, "locked by another process", str(path)) from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextlib.contextmanager
def held(path: Path, mode: int, *, wait: bool = True) -> Iterator[int]:
    fd = take(path, mode, wait=wait)
    try:
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def hold_edit_paths(*paths: Path) -> Iterator[None]:
    """Hold edited paths exclusively and their ancestors shared."""
    uid = os.geteuid()
    root = _EDIT_LOCK_BASE / f"js-edit-{uid}"
    root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or info.st_mode & 0o077:
        raise PermissionError(errno.EACCES, "edit lock directory must be private", str(root))
    leaves = {path.parent.resolve() / path.name for path in paths}
    ancestors = {parent for leaf in leaves for parent in leaf.parents}
    with contextlib.ExitStack() as stack:
        # Use one order even when undo names both a symlink and its target.
        for name in sorted(leaves | ancestors):
            directory = root / hashlib.sha256(os.fsencode(name)).hexdigest()
            directory.mkdir(mode=0o700, exist_ok=True)
            stack.enter_context(held(directory, EXCLUSIVE if name in leaves else SHARED))
        yield


def locked(path: Path) -> bool | None:
    """Whether any open of ``path``, in this process or another, holds a lock
    on it: False when it is free or gone, None when it cannot be opened."""
    try:
        fd = _open(path)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return None
    finally:
        os.close(fd)
    return False


# The chat directories this process holds a lock on, by resolved path, with
# how many holds each has.
_chats: dict[str, int] = {}
_chats_guard = threading.Lock()


def _key(path: Path) -> str:
    return os.path.realpath(path)


def holds_chat(chat: Path) -> bool:
    """Whether this process holds a lock on the chat directory ``chat``."""
    with _chats_guard:
        return _chats.get(_key(chat), 0) > 0


@contextlib.contextmanager
def hold_chat(chat: Path, mode: int = SHARED, *, wait: bool = True) -> Iterator[int]:
    """Hold the chat directory ``chat`` (`take`), counted in `holds_chat`."""
    fd = take(chat, mode, wait=wait)
    key = _key(chat)
    with _chats_guard:
        _chats[key] = _chats.get(key, 0) + 1
    try:
        yield fd
    finally:
        with _chats_guard:
            _chats[key] -= 1
            if not _chats[key]:
                del _chats[key]
        os.close(fd)


class ChatHold:
    """A held chat directory released by `release`, for a hold that outlives
    the block that took it."""

    def __init__(self, chat: Path, mode: int = SHARED, *, wait: bool = True) -> None:
        self._context = hold_chat(chat, mode, wait=wait)
        self._context.__enter__()

    def release(self) -> None:
        if self._context is not None:
            context, self._context = self._context, None
            context.__exit__(None, None, None)


# --- the home ------------------------------------------------------------------

_homes: dict[str, int] = {}
_homes_guard = threading.Lock()


def home_lock_target(home: Path) -> Path:
    """What the home-level hold is taken on: the home's `var/sessions/`,
    which moves with the home and is no other lock's."""
    return Path(home) / "var" / "sessions"


def hold_home(home: Path) -> None:
    """Hold ``home`` shared for the rest of this process, once
    (`home_lock_target`). A home that was moved while this waited is let go
    and the one now at that path is held instead."""
    key = str(home)
    with _homes_guard:
        if key in _homes:
            return
        target = home_lock_target(home)
        for _ in range(100):
            # `js init -b` may be between moving the home and making the new one.
            target.mkdir(parents=True, exist_ok=True)
            try:
                fd = take(target, SHARED)
            except FileNotFoundError:
                continue
            try:
                same = os.fstat(fd).st_ino == os.stat(target).st_ino
            except FileNotFoundError:
                same = False
            if same:
                _homes[key] = fd
                return
            os.close(fd)
        raise FileNotFoundError(errno.ENOENT, "the home kept moving", str(home))


def release_home(home: Path) -> None:
    """Let go of this process's hold on ``home``."""
    with _homes_guard:
        fd = _homes.pop(str(home), None)
    if fd is not None:
        os.close(fd)


# --- the journal ---------------------------------------------------------------

# Each thread's exclusive journal holds: resolved session file -> depth.
_journals = threading.local()


def _journal_depths() -> dict[str, int]:
    depths = getattr(_journals, "depths", None)
    if depths is None:
        depths = _journals.depths = {}
    return depths


def holds_journal(session_file: Path) -> bool:
    """Whether this thread holds ``session_file`` exclusive (`hold_journal`):
    what it opens of that file under the hold takes no lock of its own."""
    return _journal_depths().get(_key(session_file), 0) > 0


@contextlib.contextmanager
def hold_journal(session_file: Path, opened: Iterator | None = None) -> Iterator[None]:
    """Hold ``session_file`` exclusive for this thread, reentrantly.
    ``opened`` is a context manager yielding a descriptor already locked."""
    depths = _journal_depths()
    key = _key(session_file)
    if depths.get(key, 0):
        if opened is not None:
            opened.__exit__(None, None, None)
        depths[key] += 1
        try:
            yield
        finally:
            depths[key] -= 1
        return
    with opened if opened is not None else held(session_file, EXCLUSIVE):
        depths[key] = 1
        try:
            yield
        finally:
            del depths[key]


# --- who has a path open ---------------------------------------------------------


def try_read_lease(fd: int) -> bool | None:
    """Hold a Linux read lease until fd closes. False means a conflicting open."""
    if not hasattr(fcntl, "F_SETLEASE") or not hasattr(fcntl, "F_SETSIG"):
        return None
    if signal.getsignal(signal.SIGURG) not in (signal.SIG_DFL, signal.SIG_IGN):
        return None
    try:
        # Use an ignored notification while the short-lived lease is held.
        fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
    except OSError:
        return None
    try:
        fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
    except BlockingIOError:
        return False
    except OSError:
        return None
    return True


def _process_ids() -> list[int]:
    return [int(name) for name in os.listdir("/proc") if name.isdigit()]


def _descriptors(pid: int) -> list[Path]:
    return list((Path("/proc") / str(pid) / "fd").iterdir())


def _could_share_uid(pid: int) -> bool:
    """Check credentials when a process's descriptors are inaccessible."""
    try:
        status = (Path("/proc") / str(pid) / "status").read_text()
        for line in status.splitlines():
            if line.startswith("Uid:"):
                return str(os.geteuid()) in line.split()[1:]
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        pass
    return True


def _writable_descriptor(fd: Path) -> bool | None:
    for line in (fd.parent.with_name("fdinfo") / fd.name).read_text().splitlines():
        if line.startswith("flags:"):
            flags = int(line.split()[1], 8)
            return (flags & os.O_ACCMODE) in (os.O_WRONLY, os.O_RDWR)
    return None


def has_open_writer(info: os.stat_result) -> bool | None:
    """Find writers through procfs. None means the scan could not rule one out."""
    try:
        pids = _process_ids()
    except OSError:
        return None
    uncertain = False
    for pid in pids:
        try:
            descriptors = _descriptors(pid)
        except (FileNotFoundError, ProcessLookupError):
            continue
        except OSError:
            uncertain |= _could_share_uid(pid)
            continue
        for fd in descriptors:
            try:
                if os.path.samestat(info, fd.stat()):
                    writable = _writable_descriptor(fd)
                    if writable:
                        return True
                    uncertain |= writable is None
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                uncertain |= _could_share_uid(pid)
    return None if uncertain else False


def processes_in(directory: Path) -> list[int]:
    """The other processes this user can see that have a file or directory
    under ``directory`` open."""
    root = os.path.realpath(directory)
    prefix = root.rstrip("/") + "/"
    found: list[int] = []
    own = os.getpid()
    try:
        pids = _process_ids()
    except OSError:
        return found
    for pid in pids:
        if pid == own:
            continue
        try:
            descriptors = _descriptors(pid)
        except OSError:
            continue
        for link in descriptors:
            try:
                target = os.readlink(link)
            except OSError:
                continue
            target = target.removesuffix(" (deleted)")
            if target == root or target.startswith(prefix):
                found.append(pid)
                break
    return found
