"""Move old chats and logs into the archive tree, compressed one file per
original (`js.archive`), and bring them back. `js rotate` is the command
(`js.rotate_cli`).

What one rotation takes, for every chat under the project directories
(`js.session_store.folders`: each directory holding a `session.jsonl`, a
swarm run's members included) whose newest session file, its subagent runs'
included, was last modified in AGE: every file of the chat's directory, the
subagent runs inside it included, except its `images/` (hard links of the
shared store, compressed already) and files already compressed (`.xz`,
`.zst`, ...). They land at the same paths under `archive/sessions/`. The
chat's lock files that nothing holds are removed from the lock directory.
Then every file under `paths.logs_root()`, the logs that belong to no chat,
whose own modification time falls in AGE.

Never rotated: a chat modified within `ROTATE_AGE_MIN`, a file any process
has open, a chat any of whose sessions has a liveness record naming a live
process (or one that cannot be read), and a chat whose record a writer has
locked.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    archive,
    memory,
    messages as msgs,
    paths,
    session_catalog,
    session_store,
    session_text,
)

_UNITS = {"h": 3600, "d": 86400, "w": 7 * 86400}
_AGE = re.compile(r"\s*([<>])?\s*(\d+(?:\.\d+)?)\s*([hdw])\s*")
# Files a log directory holds already compressed.
_COMPRESSED = frozenset({".xz", ".gz", ".zst", ".bz2", ".lz4", ".zip", ".7z", ".tgz"})
# How much of the selected files a dry run compresses to estimate the result.
_SAMPLE_FILE_BYTES = 8 << 20
_SAMPLE_TOTAL_BYTES = 128 << 20


@dataclass(frozen=True)
class Age:
    """A window of modification times: `older` is "not modified in `seconds`
    or more", else "modified within the last `seconds`"."""

    older: bool
    seconds: float

    def selects(self, mtime: float, now: float, floor: float) -> bool:
        idle = now - mtime
        if idle < floor:
            return False
        return idle >= self.seconds if self.older else idle < self.seconds


def parse_age(text: str) -> Age:
    """`30d`, `>30d`: not modified in 30 days or more. `<7d`: modified within
    the last 7 days. Units: h, d, w."""
    match = _AGE.fullmatch(text or "")
    if match is None:
        raise ValueError(msgs.ROTATE_BAD_AGE.said(age=text))
    sign, number, unit = match.groups()
    return Age(older=sign != "<", seconds=float(number) * _UNITS[unit])


def _open_files() -> set[tuple[int, int]]:
    """(st_dev, st_ino) of every file another process this user can see has
    open. This process's own opens are the rotation's."""
    found: set[tuple[int, int]] = set()
    try:
        processes = os.listdir("/proc")
    except OSError:
        return found
    own = str(os.getpid())
    for pid in processes:
        if not pid.isdigit() or pid == own:
            continue
        directory = f"/proc/{pid}/fd"
        try:
            descriptors = os.listdir(directory)
        except OSError:
            continue
        for fd in descriptors:
            try:
                info = os.stat(f"{directory}/{fd}")
            except OSError:
                continue
            found.add((info.st_dev, info.st_ino))
    return found


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_dev, info.st_ino


# --- what a rotation takes ---------------------------------------------------


@dataclass
class Plan:
    """The files one rotation takes: chats, each by its record, and logs,
    and the chats left live because they are in use."""

    sessions: list[Path] = field(default_factory=list)
    logs: list[Path] = field(default_factory=list)
    in_use: list[Path] = field(default_factory=list)

    def files(self) -> list[Path]:
        return [*(path for session in self.sessions for path in chat_files(session)), *self.logs]


def _chats_in(directory: Path) -> list[Path]:
    """The session files of the chats directly in ``directory``, and of the
    members of its swarm runs."""
    found: list[Path] = []
    with contextlib.suppress(OSError):
        for entry in sorted(directory.iterdir()):
            if entry.name.startswith(".") or entry.is_symlink() or not entry.is_dir():
                continue
            record = session_store.session_file_of(entry)
            if record.is_file():
                found.append(record)
            elif entry.name.startswith("swarm-"):
                found.extend(_chats_in(entry))
    return found


def _session_files() -> list[Path]:
    """The record of every top-level chat and swarm member."""
    return sorted(path for folder in session_store.folders() for path in _chats_in(folder))


def _records(session: Path) -> list[Path]:
    """The session files of a chat: its own and its subagent runs'."""
    chat = session_store.chat_of(session)
    with contextlib.suppress(OSError):
        return [session, *sorted(path for path in (chat / paths.AGENTS_DIR).rglob(session_store.SESSION_FILE)
                                 if path.is_file() and not path.is_symlink())]
    return [session]


def chat_files(session: Path) -> list[Path]:
    """The files a rotation of the chat of ``session`` takes: every file in
    its directory but its images, hidden files and files already compressed."""
    chat = session_store.chat_of(session)
    images = chat / paths.IMAGES_DIR
    found: list[Path] = []
    with contextlib.suppress(OSError):
        found.extend(path for path in chat.rglob("*")
                     if not path.name.startswith(".") and path.suffix not in _COMPRESSED
                     and not path.is_relative_to(images) and path.is_file() and not path.is_symlink())
    # The record first: it is archived under its own lock.
    return sorted(found, key=lambda path: (path != session, str(path)))


def _log_files() -> list[Path]:
    root = paths.logs_root()
    # The operator's own bundles of old logs, each beside its manifest.
    kept = root / "archive"
    found: list[Path] = []
    with contextlib.suppress(OSError):
        found.extend(path for path in root.rglob("*")
                     if not path.name.startswith(".") and path.suffix not in _COMPRESSED
                     and not path.is_relative_to(kept) and path.is_file() and not path.is_symlink())
    return sorted(found)


def _in_flight(session: Path, open_files: set[tuple[int, int]]) -> bool:
    return any(session_catalog.session_in_flight(record) is not False or _identity(record) in open_files
               for record in _records(session))


def _newest(session: Path) -> float | None:
    times = []
    for record in _records(session):
        with contextlib.suppress(OSError):
            times.append(record.stat().st_mtime)
    return max(times) if times else None


def plan(age: Age, *, now: float | None = None, floor: float = 0.0,
         open_files: set[tuple[int, int]] | None = None) -> Plan:
    """What a rotation over `age` takes now. Reads only: no lock is taken
    and nothing is created."""
    now = time.time() if now is None else now
    open_files = _open_files() if open_files is None else open_files
    result = Plan()
    for session in _session_files():
        mtime = _newest(session)
        if mtime is None or not age.selects(mtime, now, floor):
            continue
        if _in_flight(session, open_files):
            result.in_use.append(session)
        else:
            result.sessions.append(session)
    for log in _log_files():
        try:
            mtime = log.stat().st_mtime
        except OSError:
            continue
        if age.selects(mtime, now, floor) and _identity(log) not in open_files:
            result.logs.append(log)
    return result


def sizes(files: list[Path]) -> list[tuple[Path, int]]:
    sized = []
    for path in files:
        with contextlib.suppress(OSError):
            sized.append((path, path.stat().st_size))
    return sized


def estimate(files: list[Path], fmt: str) -> int:
    """About how many bytes `files` take once compressed in `fmt`: each of
    the largest compressed from its first 8 MiB, up to 128 MiB in all, the
    rest at their combined ratio. The whole of a long log compresses better
    than its start, so this tends to be high."""
    sized = sorted(sizes(files), key=lambda item: -item[1])
    sampled_in = sampled_out = 0
    estimated = 0.0
    rest = 0
    for path, size in sized:
        if sampled_in >= _SAMPLE_TOTAL_BYTES or size == 0:
            rest += size
            continue
        try:
            with open(path, "rb") as stream:
                sample = stream.read(_SAMPLE_FILE_BYTES)
        except OSError:
            rest += size
            continue
        compressor = archive._compressor(fmt)
        packed = len(compressor.compress(sample)) + len(compressor.flush())
        sampled_in += len(sample)
        sampled_out += packed
        estimated += size * packed / max(len(sample), 1)
    if rest:
        estimated += rest * (sampled_out / sampled_in if sampled_in else 1.0)
    return int(estimated)


# --- doing it ----------------------------------------------------------------


@dataclass
class Tally:
    files: int = 0
    before: int = 0
    after: int = 0
    skipped: list[tuple[Path, str]] = field(default_factory=list)
    # The files that could not be read or written, as opposed to left alone.
    failed: int = 0

    def add(self, done: archive.Archived) -> None:
        self.files += 1
        self.before += done.before
        self.after += done.after


def _unused(path: Path):
    """Whether no process has `path` open, asked again just before its removal."""
    identity = _identity(path)
    return lambda: identity not in _open_files()


def _archive_one(path: Path, fmt: str, tally: Tally, *, source=None) -> bool:
    try:
        tally.add(archive.archive_file(path, fmt, source=source, unused=_unused(path)))
    except archive.Changed:
        tally.skipped.append((path, msgs.ROTATE_SKIP_CHANGED.text()))
        return False
    except archive.InUse:
        tally.skipped.append((path, msgs.ROTATE_SKIP_IN_USE.text()))
        return False
    except archive.Conflict as exc:
        tally.skipped.append((path, str(msgs.ROTATE_SKIP_CONFLICT.said(archive=exc))))
        return False
    except OSError as exc:
        tally.skipped.append((path, str(exc)))
        tally.failed += 1
        return False
    return True


def _remove_unheld(lock: Path) -> None:
    """Remove the lock file `lock` when no process holds it."""
    try:
        stream = open(lock, "rb")  # noqa: SIM115 - closed below
    except OSError:
        return
    with stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        if _identity(lock) == (os.fstat(stream.fileno()).st_dev, os.fstat(stream.fileno()).st_ino):
            lock.unlink()


def _rotate_session(session: Path, fmt: str, tally: Tally, open_files: set[tuple[int, int]]) -> bool:
    """Rotate one chat, its record under its own write lock; False when it is
    in use or its record could not be rotated."""
    try:
        stream = open(session, "rb")  # noqa: SIM115 - closed below
    except OSError as exc:
        tally.skipped.append((session, str(exc)))
        tally.failed += 1
        return False
    with stream:
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            tally.skipped.append((session, msgs.ROTATE_SKIP_IN_USE.text()))
            return False
        if _in_flight(session, open_files):
            tally.skipped.append((session, msgs.ROTATE_SKIP_IN_USE.text()))
            return False
        if not _archive_one(session, fmt, tally, source=stream):
            return False
    for path in chat_files(session):
        if path != session and path.is_file():
            _archive_one(path, fmt, tally)
    for record in _records(session):
        state, liveness_lock = session_catalog.liveness_paths(record)
        for lock in (liveness_lock, session_text.refresh_lock_path(record), memory.save_lock_path(record)):
            _remove_unheld(lock)
        if session_catalog.session_in_flight(record) is False:
            with contextlib.suppress(OSError):
                state.unlink()
    return True


def rotate(age: Age, fmt: str, *, floor: float = 0.0) -> Tally:
    open_files = _open_files()
    selected = plan(age, floor=floor, open_files=open_files)
    tally = Tally()
    for session in selected.sessions:
        _rotate_session(session, fmt, tally, open_files)
    for log in selected.logs:
        if _identity(log) in _open_files():
            tally.skipped.append((log, msgs.ROTATE_SKIP_IN_USE.text()))
            continue
        _archive_one(log, fmt, tally)
    return tally


# --- restoring ------------------------------------------------------------------


def archived_files() -> list[Path]:
    """The live path of every file in the archive tree."""
    root = paths.archive_root()
    found: list[Path] = []
    with contextlib.suppress(OSError):
        for archived in root.rglob("*"):
            if archived.name.startswith(".") or not archived.is_file():
                continue
            live = archive.live_path(archived)
            if live is not None:
                found.append(live)
    return sorted(set(found))


def session_archived_files(session: Path) -> list[Path]:
    """The archived files of one chat: every file of its directory, its
    subagent runs' included."""
    return [path for path in archive.files_under(session_store.chat_of(session), "*") if archive.is_archived(path)]


def restore_all(files: list[Path]) -> tuple[int, int, list[tuple[Path, str]]]:
    restored = size = 0
    failed: list[tuple[Path, str]] = []
    for live in files:
        try:
            if archive.restore(live):
                restored += 1
                size += live.stat().st_size
        except OSError as exc:
            failed.append((live, str(exc)))
    return restored, size, failed
