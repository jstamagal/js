"""The session catalog and search index: one SQLite file under ~/.js/var/cache/.

For each session file it keeps the summary the picker lists (where and how
the session started, its turns, calls and model stamps, its preview; see
`js.session_text._Transcript.summary`), its message rows for the picker's
message list, and one FTS5 document: every row the operator and the model
wrote, and each tool row's label and call, one row per line. Tool output is
not in it. js writes this file; the `js-sessions` binary (`rust/sessions`)
reads it to list, search and pick, and its README is the layout's contract.

`js.session_text.refresh` stores a session here when a turn is saved, a chat
is named or `/model` switches, from the parse it already holds. `catch_up()` asks the binary which session files
changed since they were stored (or are not stored, or are gone) and parses
only those, so a file written by an older js, or while the index was
missing, is caught up before the next listing. The file is derived; a
missing or unreadable one is built again from the sessions.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path

from . import (
    archive,
    messages as msgs,
    oslock,
    paths,
    session_binary,
    session_store,
    session_text,
    settings,
)

# 3: prefix indexes for one- to three-letter searches, message rows, and the
# preview and `js session --json` fields in the summary.
_SCHEMA = 3
_TOKENIZER = "porter unicode61 remove_diacritics 2"
# A catch-up of at least this many files says so on stderr first.
_CATCH_UP_SAID = 50

# Held for one use of the connection, not for a whole listing: a chat's save
# waits for it. Never taken under a chat's lock (`session_text._lock`).
_lock = threading.RLock()
# This process's open connection: (pid, index path, connection, (st_dev,
# st_ino) of the file it opened).
_current: tuple[int, str, sqlite3.Connection, tuple[int, int] | None] | None = None


def db_path() -> Path:
    return paths.cache_root() / "sessions.sqlite"


def _is_corrupt(exc: sqlite3.Error) -> bool:
    """Whether `exc` says the file is damaged or not a database. Only that
    makes the index worth deleting; a busy or locked database is another
    process at work and passes."""
    code = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF
    return code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def _identity(path: Path) -> tuple[int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return info.st_dev, info.st_ino


@contextlib.contextmanager
def _writing(connection: sqlite3.Connection) -> Iterator[None]:
    """The write lock, committed at the end of the block, or rolled back."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        # SQLite rolls a transaction back by itself on some errors (a corrupt
        # page met at COMMIT among them); a ROLLBACK then would raise over the
        # error that ended it.
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def _create(connection: sqlite3.Connection) -> None:
    # Processes that open a missing index together all read user_version 0.
    # The first to take the write lock builds the tables; the others read the
    # version again under the lock and leave them alone.
    with _writing(connection):
        if connection.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA:
            connection.execute("DROP TABLE IF EXISTS sessions")
            connection.execute("DROP TABLE IF EXISTS docs")
            connection.execute(
                "CREATE TABLE sessions (id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL, "
                "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, info TEXT NOT NULL, "
                "rows TEXT NOT NULL DEFAULT '[]')")
            connection.execute(
                f"CREATE VIRTUAL TABLE docs USING fts5(text, lines UNINDEXED, tokenize='{_TOKENIZER}', "
                "prefix='1 2 3')")
            connection.execute(f"PRAGMA user_version = {_SCHEMA}")


def _open(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    try:
        # WAL lets readers through while another process writes. Changing the
        # journal mode takes a lock and fails at once (busy handler skipped)
        # when another opener races it, so it is best-effort: the loser stays
        # in rollback mode, which works. fetchone() steps the cursor so it
        # does not keep holding a shared lock.
        with contextlib.suppress(sqlite3.OperationalError):
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
        connection.execute("PRAGMA synchronous = OFF")
        if connection.execute("PRAGMA user_version").fetchone()[0] != _SCHEMA:
            _create(connection)
        connection.execute("SELECT count(*) FROM sessions").fetchone()
    except sqlite3.DatabaseError:
        connection.close()
        raise
    return connection


def _remove(path: Path) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def _rebuild(path: Path) -> sqlite3.Connection:
    """A connection to a new, empty index in place of a damaged one: it is
    derived. The lock is on the directory, which a rebuild never replaces."""
    with oslock.held(path.parent, oslock.EXCLUSIVE):
        _remove(path)
        return _open(path)


def close() -> None:
    """Close this process's connection to the index; the next use opens it
    again."""
    global _current
    with _lock:
        if _current is not None and _current[0] == os.getpid():
            _current[2].close()
        _current = None


@atexit.register
def _close_at_exit() -> None:
    """Close the index as js ends: the last one to close it folds its log into
    the file and deletes the log. It waits for nobody: a thread still at the
    index leaves that to the next js."""
    if _current is not None and _lock.acquire(blocking=False):
        try:
            close()
        finally:
            _lock.release()


def _connection() -> sqlite3.Connection:
    """This process's connection to the index, created or rebuilt as needed.
    A cached connection is used only while the path still names the file it
    opened; after a rebuild elsewhere it would write into the deleted file."""
    global _current
    path = db_path()
    key = (os.getpid(), str(path))
    if _current is not None and _current[:2] == key:
        opened = _current[3]
        if opened is not None and _identity(path) == opened:
            return _current[2]
    close()
    try:
        connection = _open(path)
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt(exc):
            raise
        connection = _rebuild(path)
    _current = (*key, connection, _identity(path))
    return connection


# What the index keeps of a session: its summary, message rows, search text and
# what each line of that is.
_Entry = tuple[str, str, str, str]


def entry(transcript: session_text._Transcript, before: _Entry | None = None) -> _Entry | None:
    """What the index keeps of ``transcript``. The messages up to its `base`,
    which has no rows of them, come from the session's entry ``before``; None
    when that does not tell all of them."""
    rows, lines = transcript.message_rows(), transcript.search_lines()
    said, about = [" ".join(line[3].split()) for line in lines], [line[:3] for line in lines]
    if transcript.base:
        if before is None or (known := _known(transcript, before)) is None:
            return None
        summary, kept, kept_said, kept_about = known
        rows = kept + rows
        title = 1 if about and about[0][0] == 0 else 0
        said[title:title], about[title:title] = kept_said, kept_about
        summary.update(messages=len(rows), tool_calls=sum([row[2].startswith("tool:") for row in rows]),
                       replied=any(row[2] == session_text.ASSISTANT or row[2].startswith("tool:") for row in rows))
    else:
        summary = transcript.summary()
    info, rows_text, meta = (json.dumps(value, separators=(",", ":"), default=str) for value in (summary, rows, about))
    return info, rows_text, "\n".join(said), meta


def _known(transcript: session_text._Transcript, before: _Entry) -> tuple[dict, list, list[str], list] | None:
    """The summary of ``transcript`` on top of that in the entry ``before``,
    and what this has of the messages up to `base`: their rows, their search
    text, and what each line of that is."""
    summary, rows, about = map(session_store.loads, (before[0], before[1], before[3]))
    base, gone = transcript.base, transcript.taken_out
    # A record's id is in its row: the entry is of this file, and goes as far as `base`.
    if not rows or rows[-1][0] < base or transcript.numbers.get(rows[-1][4]) != rows[-1][0]:
        return None
    if gone and not gone.isdisjoint([row[0] for row in rows]):
        mark = settings.live_value("SESSION_STATUS_MARK")
        if mark and summary["preview"][1].startswith(mark):
            return None    # from a message that may be gone
        summary = transcript.summary()
        if not (summary["final_len"] and all(summary["preview"])):
            return None
    else:
        summary = transcript.summary(summary)
    kept = [(text, line) for text, line in zip(before[2].split("\n"), about) if 0 < line[0] <= base and line[0] not in gone]
    return (summary, [row for row in rows if row[0] <= base and row[0] not in gone],
            [text for text, _ in kept], [line for _, line in kept])


def stored(session_file: Path) -> _Entry | None:
    """The `entry` kept of one session."""
    with _lock, contextlib.suppress(OSError, sqlite3.Error):
        return _connection().execute("SELECT info, rows, text, lines FROM sessions JOIN docs ON docs.rowid = id WHERE path = ?",
                                     (session_store.file_key(str(session_file)),)).fetchone()
    return None


def stored_size(session_file: Path) -> int | None:
    """The size of the session file its entry was made at, None without one."""
    with _lock, contextlib.suppress(OSError, sqlite3.Error):
        row = _connection().execute("SELECT size FROM sessions WHERE path = ?",
                                    (session_store.file_key(str(session_file)),)).fetchone()
        return row[0] if row is not None else None
    return None


def store(session_file: Path, found: _Entry, *, size: int, mtime_ns: int) -> None:
    """Keep the `entry` ``found`` of one session, as of `size` bytes."""
    key = session_store.file_key(str(session_file))
    info, rows_text, text, meta = found
    with _lock:
        connection = _connection()
        with _writing(connection):
            [(session_id,)] = connection.execute(
                "INSERT INTO sessions (path, size, mtime_ns, info, rows) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (path) DO UPDATE SET size = excluded.size, mtime_ns = excluded.mtime_ns, "
                "info = excluded.info, rows = excluded.rows RETURNING id",
                (key, size, mtime_ns, info, rows_text)).fetchall()
            # Taking a long chat's text out and in again is most of the work here.
            if connection.execute("SELECT text, lines FROM docs WHERE rowid = ?", (session_id,)).fetchone() != (text, meta):
                connection.execute("DELETE FROM docs WHERE rowid = ?", (session_id,))
                connection.execute("INSERT INTO docs (rowid, text, lines) VALUES (?, ?, ?)", (session_id, text, meta))


def forget(session_file: Path) -> None:
    """Drop one session from the index."""
    key = session_store.file_key(str(session_file))
    with _lock:
        connection = _connection()
        row = connection.execute("SELECT id FROM sessions WHERE path = ?", (key,)).fetchone()
        if row is None:
            return
        with _writing(connection):
            connection.execute("DELETE FROM docs WHERE rowid = ?", (row[0],))
            connection.execute("DELETE FROM sessions WHERE id = ?", (row[0],))


def _changes() -> tuple[list[Path], list[Path]]:
    """The session files whose size or mtime differs from what is stored, or
    that are not stored, and those stored that are gone, as `js-sessions
    stale` says."""
    with _lock:
        # Made or brought to this layout first, so the binary reads it.
        _connection()
    found = session_binary.run_json(["stale", "--home", str(paths.home())])
    return [Path(name) for name in found.get("stale", [])], [Path(name) for name in found.get("gone", [])]


def _catch_up(changes: tuple[list[Path], list[Path]] | None) -> None:
    stale, gone = changes or _changes()
    if len(stale) >= _CATCH_UP_SAID:
        msgs.warn(msgs.SESSIONS_INDEXING, count=len(stale))
    for session_file in stale:
        if session_text.index_kept(session_file):
            continue
        try:
            info = archive.stat(session_file)
            made = entry(session_text.parse(session_file))
        except (OSError, EOFError):
            continue
        store(session_file, made, size=info.st_size, mtime_ns=info.st_mtime_ns)
    for session_file in gone:
        forget(session_file)


def catch_up(changes: tuple[list[Path], list[Path]] | None = None) -> None:
    """Bring the index in step with the session files: with all of them, or
    first with ``changes``. An index that turns out damaged is built again; a
    locked one raises."""
    try:
        _catch_up(changes)
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt(exc):
            raise
        with _lock:
            close()
            _rebuild(db_path()).close()
        _catch_up(None)


def catch_up_but_grown() -> list[Path]:
    """`catch_up`, but for the chats that have an entry and have grown past
    it: those are the answer, for a `catch_up` while the list is on the screen."""
    try:
        stale, gone = _changes()
        if len(stale) < _CATCH_UP_SAID:
            grown = [session_file for session_file in stale if stored_size(session_file) is not None]
            _catch_up(([session_file for session_file in stale if session_file not in grown], gone))
            return grown
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt(exc):
            raise
    catch_up()
    return []
