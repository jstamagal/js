"""Move old chats and logs into the archive tree, compressed one file per
original (`js.archive`), and bring them back. `js rotate` is the command
(`js.rotate_cli`).

What one rotation takes, for every chat under the project directories
(`js.session_store.folders`: each directory holding a `session.jsonl`, a
swarm run's members included) whose newest session file, its subagent runs'
included, was last modified in AGE: every file of the chat's directory, the
subagent runs inside it included, except its `images/` (hard links of the
shared store, compressed already) and files already compressed (`.xz`,
`.zst`, ...). They land at the same paths under `var/archive/sessions/`. The
chat's lock files that nothing holds are removed from the lock directory.
Then every file under `paths.logs_root()`, the logs that belong to no chat,
whose own modification time falls in AGE. Scheduler output stays live for
cron append redirection.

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
import stat
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import (
    archive,
    messages as msgs,
    oslock,
    paths,
    session_catalog,
    session_store,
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


# --- what a rotation takes ---------------------------------------------------


@dataclass
class Plan:
    """The files one rotation takes: chats, each its record with its files,
    and logs, and the chats left live because they are in use."""

    sessions: dict[Path, list[Path]] = field(default_factory=dict)
    logs: list[Path] = field(default_factory=list)
    in_use: list[Path] = field(default_factory=list)

    def files(self) -> list[Path]:
        return [*(path for files in self.sessions.values() for path in files), *self.logs]


def _session_files() -> list[Path]:
    """Records of top-level chats and swarm members with live directories."""
    return sorted(path for folder in session_store.folders() for path in session_store.chats_in(folder)
                  if not path.is_symlink() and path.parent.is_dir())


def _records(session: Path) -> list[Path]:
    """The session records of a chat and its subagent runs, live or rotated."""
    return session_store.with_runs(session_store.chat_of(session))


def _files(root: Path, *kept: Path) -> list[Path]:
    """The files under ``root`` a rotation takes: none under ``kept``, hidden
    or already compressed, and no links."""
    found = []
    for here, dirs, files in os.walk(root):
        dirs[:] = [name for name in dirs if Path(here, name) not in kept]
        for name in files:
            if name.startswith(".") or os.path.splitext(name)[1] in _COMPRESSED:
                continue
            path = Path(here, name)
            with contextlib.suppress(OSError):
                if stat.S_ISREG(path.lstat().st_mode):
                    found.append(path)
    return sorted(found, key=str)


def chat_files(session: Path) -> list[Path]:
    """The files a rotation of the chat of ``session`` takes: every file in
    its directory but its images, hidden files and files already compressed.
    The record comes first: it is archived under its own lock."""
    chat = session_store.chat_of(session)
    return sorted(_files(chat, chat / paths.IMAGES_DIR), key=lambda path: path != session)


def _open_elsewhere(path: Path) -> bool:
    try:
        with open(path, "rb") as stream:
            return archive.in_use(stream)
    except OSError:
        return False


def _newest(records: list[Path]) -> float | None:
    times = []
    for record in records:
        with contextlib.suppress(OSError):
            times.append(archive.stat(record).st_mtime)
    return max(times, default=None)


def plan(age: Age, *, floor: float = 0.0) -> Plan:
    """What a rotation over `age` takes now. Reads only: no lock is kept
    and nothing is created."""
    now = time.time()
    result = Plan()
    for session in _session_files():
        records = _records(session)
        mtime = _newest(records)
        if mtime is None or not age.selects(mtime, now, floor) or not (files := chat_files(session)):
            continue
        if any(session_catalog.session_in_flight(record) is not False or _open_elsewhere(record) for record in records):
            result.in_use.append(session)
        else:
            result.sessions[session] = files
    root = paths.logs_root()
    # Operator bundles and scheduler output written through shell redirection stay.
    for log in _files(root, root / "archive", root / "schedule"):
        with contextlib.suppress(OSError):
            if age.selects(log.stat().st_mtime, now, floor) and not _open_elsewhere(log):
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
        compressor = archive.compressor(fmt)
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

    def skip(self, path: Path, why: object) -> None:
        self.skipped.append((path, str(why)))

    def fail(self, path: Path, error: OSError) -> None:
        self.skip(path, error)
        self.failed += 1


def _archive_one(path: Path, fmt: str, tally: Tally, source=None) -> bool:
    try:
        before, after = archive.archive_file(path, fmt, source=source)
    except archive.LeftAlone as exc:
        tally.skip(path, exc)
    except oslock.Busy:
        tally.skip(path, msgs.ROTATE_SKIP_IN_USE.text())
    except OSError as exc:
        tally.fail(path, exc)
    else:
        tally.files += 1
        tally.before += before
        tally.after += after
        return True
    return False


def _rotate_session(session: Path, fmt: str, tally: Tally) -> None:
    """Rotate one chat, holding its directory and its subagent runs' alone,
    and each of their records, from its first file to its last."""
    with contextlib.ExitStack() as held:
        try:
            records = _records(session)
            for record in records:
                chat = session_store.chat_of(record)
                if chat.is_dir():
                    held.enter_context(oslock.hold_chat(chat, oslock.EXCLUSIVE, wait=False))
            streams = {record: held.enter_context(open(record, "rb")) for record in records if record.is_file()}
            for stream in streams.values():
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            in_use = any(map(archive.in_use, streams.values()))
        except (oslock.Busy, BlockingIOError):
            in_use = True
        except OSError as exc:
            tally.fail(session, exc)
            return
        if in_use:
            tally.skip(session, msgs.ROTATE_SKIP_IN_USE.text())
            return
        for path in chat_files(session):
            if not _archive_one(path, fmt, tally, streams.get(path)) and path == session:
                return


def rotate(age: Age, fmt: str, *, floor: float = 0.0) -> Tally:
    selected = plan(age, floor=floor)
    tally = Tally()
    for session in selected.sessions:
        _rotate_session(session, fmt, tally)
    for log in selected.logs:
        _archive_one(log, fmt, tally)
    return tally


# --- restoring ------------------------------------------------------------------


def archived_files(*live_roots: Path) -> list[Path]:
    """The live path of every file under ``live_roots``, by default the whole
    archive tree, whose bytes are only in the archive."""
    return sorted(path for root in live_roots or (paths.sessions_root(), paths.logs_root())
                  for path in archive.archived_under(root) if not path.is_file())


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
