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
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

SHARED = fcntl.LOCK_SH
EXCLUSIVE = fcntl.LOCK_EX


class Busy(OSError):
    """Another process holds the lock."""


def take(path: str | Path, mode: int, *, wait: bool = True) -> int:
    """An open descriptor of ``path`` holding a ``mode`` lock; closing it
    releases the lock. Without ``wait``, `Busy` when another holds it."""
    fd = os.open(path, os.O_RDONLY)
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
        fd = os.open(path, os.O_RDONLY)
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
_chats: Counter[str] = Counter()
_chats_guard = threading.Lock()


def holds_chat(chat: Path) -> bool:
    """Whether this process holds a lock on the chat directory ``chat``."""
    with _chats_guard:
        return _chats[os.path.realpath(chat)] > 0


class ChatHold:
    """The chat directory ``chat`` held (`take`), counted in `holds_chat`,
    until `release` or the end of the ``with`` block it opens."""

    def __init__(self, chat: Path, mode: int = SHARED, *, wait: bool = True) -> None:
        self._fd: int | None = take(chat, mode, wait=wait)
        self._chat = os.path.realpath(chat)
        with _chats_guard:
            _chats[self._chat] += 1

    def release(self) -> None:
        with _chats_guard:
            fd, self._fd = self._fd, None
            if fd is None:
                return
            _chats[self._chat] -= 1
        os.close(fd)

    def alone(self) -> bool:
        """Whether no other process holds the chat. Of several that ask at
        once one is told so: the kernel takes the lock of one that finds
        another's, which is released here. A chat this process holds twice is
        its own."""
        with _chats_guard:
            if _chats[self._chat] > 1:
                return True
        try:
            fcntl.flock(self._fd, EXCLUSIVE | fcntl.LOCK_NB)
        except BlockingIOError:
            self.release()
            return False
        fcntl.flock(self._fd, SHARED)
        return True

    def __enter__(self) -> ChatHold:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


# --- who has a path open ---------------------------------------------------------


def _proc_lines(name: str) -> list[str]:
    return Path("/proc", name).read_text(encoding="utf-8", errors="replace").splitlines()


def holders(path: Path) -> list[int]:
    """The pids of the other processes holding an flock on ``path``, read from
    /proc/locks; [] where that cannot be read."""
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            inode = os.fstat(fd).st_ino
            opened = dict(line.split(":", 1) for line in _proc_lines(f"self/fdinfo/{fd}") if ":" in line)
        finally:
            os.close(fd)
        # The device as the mount table gives it: on btrfs, stat names another.
        mounts = dict(line.split()[:3:2] for line in _proc_lines("self/mountinfo"))
        major, minor = map(int, mounts[opened["mnt_id"].strip()].split(":"))
        lines = _proc_lines("locks")
    except (OSError, KeyError):
        return []
    want = f"{major:02x}:{minor:02x}:{inode}"
    found = []
    for line in lines:
        fields = line.split()
        # "1: FLOCK  ADVISORY  READ 1234 103:03:35006347 0 EOF"; a waiter's line has "->".
        if len(fields) >= 6 and fields[1] == "FLOCK" and fields[5] == want and fields[4].isdigit():
            pid = int(fields[4])
            if pid != os.getpid() and pid not in found:
                found.append(pid)
    return found

