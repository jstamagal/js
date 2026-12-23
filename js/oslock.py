"""Locks js takes from the kernel: `flock` on a file or directory that already
exists and that the lock protects. There are no lock files.

- A chat's directory: a process in the chat holds it shared (`ChatHold`), a
  process that must be alone in it (a subagent or swarm worker, a rotation)
  holds it exclusive. A chat is live while its directory is locked (`locked`).
- A chat's `session.jsonl`: the journal. Its readers and writers hold it
  exclusive (`js.session_store.journal`).

flock belongs to an open file description: two opens of one file in one
process exclude each other as two processes do.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import os
import threading
from collections.abc import Iterator
from pathlib import Path

SHARED = fcntl.LOCK_SH
EXCLUSIVE = fcntl.LOCK_EX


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


class ChatHold:
    """The chat directory ``chat`` held (`take`), counted in `holds_chat`,
    until `release` or the end of the ``with`` block it opens."""

    def __init__(self, chat: Path, mode: int = SHARED, *, wait: bool = True) -> None:
        self._fd: int | None = take(chat, mode, wait=wait)
        self._chat = _key(chat)
        with _chats_guard:
            _chats[self._chat] = _chats.get(self._chat, 0) + 1

    def release(self) -> None:
        with _chats_guard:
            fd, self._fd = self._fd, None
            if fd is None:
                return
            _chats[self._chat] -= 1
            if not _chats[self._chat]:
                del _chats[self._chat]
        os.close(fd)

    def __enter__(self) -> ChatHold:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


# --- who has a path open ---------------------------------------------------------


def holders(path: Path) -> list[int]:
    """The pids of the other processes holding an flock on ``path``, read from
    /proc/locks; [] where that cannot be read."""
    try:
        info = os.stat(path)
        with open("/proc/locks", encoding="ascii", errors="replace") as stream:
            lines = stream.read().splitlines()
    except OSError:
        return []
    want = f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}"
    found = []
    for line in lines:
        fields = line.split()
        # "1: FLOCK  ADVISORY  READ 1234 103:03:35006347 0 EOF"; a waiter's line has "->".
        if len(fields) >= 6 and fields[1] == "FLOCK" and fields[5] == want and fields[4].isdigit():
            pid = int(fields[4])
            if pid != os.getpid() and pid not in found:
                found.append(pid)
    return found

