"""The session catalog and search index: one SQLite file under ~/.js/var/cache/.

For each session file it keeps the summary the picker lists (where and how
the session started, its turns, calls and model stamps, its preview; see
`js.session_text._Transcript.summary`), its message rows for the picker's
message list, and one FTS5 document: every row the operator and the model
wrote, and each tool row's label and call, one row per line. Tool output is
not in it. js writes this file; the `js-sessions` binary (`rust/sessions`)
reads it to list, search and pick, and its README is the layout's contract.

`js.session_text.refresh` stores a session here after every write, from the
parse it already holds. `catch_up()` asks the binary which session files
changed since they were stored (or are not stored, or are gone) and parses
only those, so a file written by an older js, or while the index was
missing, is caught up before the next listing. The file is derived; a
missing or unreadable one is built again from the sessions.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from . import archive, messages as msgs, oslock, paths, session_binary, session_text

# 3: prefix indexes for one- to three-letter searches, message rows, and the
# preview and `--list-sessions` fields in the summary.
_SCHEMA = 3
_TOKENIZER = "porter unicode61 remove_diacritics 2"
# A catch-up of at least this many files says so on stderr first.
_CATCH_UP_SAID = 50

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


def _rollback(connection: sqlite3.Connection) -> None:
    # SQLite rolls a transaction back by itself on some errors (a corrupt
    # page met at COMMIT among them); a ROLLBACK then would raise over the
    # error that ended it.
    if connection.in_transaction:
        connection.execute("ROLLBACK")


def _create(connection: sqlite3.Connection) -> None:
    # Processes that open a missing index together all read user_version 0.
    # The first to take the write lock builds the tables; the others read the
    # version again under the lock and leave them alone.
    connection.execute("BEGIN IMMEDIATE")
    try:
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
        connection.execute("COMMIT")
    except BaseException:
        _rollback(connection)
        raise


def _open(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
    try:
        # WAL lets readers through while another process writes. Changing the
        # journal mode takes a lock and fails at once (busy handler skipped)
        # when another opener races it, so it is best-effort: the loser stays
        # in rollback mode, which works. fetchone() steps the cursor so it
        # does not keep holding a shared lock.
        try:
            connection.execute("PRAGMA journal_mode = WAL").fetchone()
        except sqlite3.OperationalError:
            pass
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


class _RebuildLock:
    """Cross-process lock held while the index file is deleted and built
    again: the directory that holds the index, which a rebuild never
    replaces, so every process locks the same inode."""

    def __init__(self, path: Path) -> None:
        self._path = Path(path).parent
        self._fd: int | None = None

    def __enter__(self) -> None:
        self._path.mkdir(parents=True, exist_ok=True)
        self._fd = oslock.take(self._path, oslock.EXCLUSIVE)

    def __exit__(self, *exc_info) -> None:
        os.close(self._fd)


def _intact(connection: sqlite3.Connection) -> bool:
    """Whether every page of the open index, and the search index's own
    structure, check out. `_open`'s probe reads one small index and passes a
    file whose table pages are damaged. A busy database raises: it says
    nothing either way."""
    try:
        if connection.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            return False
        connection.execute("INSERT INTO docs(docs) VALUES ('integrity-check')")
    except sqlite3.DatabaseError as exc:
        if _is_corrupt(exc):
            return False
        raise
    return True


def _recover(path: Path, seen: tuple[int, int] | None = None) -> sqlite3.Connection:
    """A connection to the index after it failed as corrupt. Another process
    may have rebuilt it in the meantime, so under the rebuild lock the file is
    always opened and checked whole again first; only a file that fails that
    check under the lock is deleted and built again. Busy or I/O errors raise
    and delete nothing.

    `seen` (the identity of the file that failed) is not consulted: file
    systems reuse a freed inode number, so the same (dev, ino) can be a
    healthy file another process just built."""
    del seen
    with _RebuildLock(path):
        try:
            connection = _open(path)
        except sqlite3.DatabaseError as exc:
            if not _is_corrupt(exc):
                raise
        else:
            try:
                if _intact(connection):
                    return connection
            except BaseException:
                connection.close()
                raise
            connection.close()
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
    seen = _identity(path)
    try:
        connection = _open(path)
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt(exc):
            raise
        # Damaged: it is derived, so it is built again.
        connection = _recover(path, seen)
    _current = (*key, connection, _identity(path))
    return connection


def reset() -> None:
    """Close and delete the index; the next use builds it again."""
    with _lock:
        close()
        path = db_path()
        with _RebuildLock(path):
            _remove(path)


def _file_key(session_file: Path) -> str:
    return str(Path(session_file).resolve(strict=False))


def store(session_file: Path, summary: dict[str, Any], lines: list[tuple[int, str, float | None, str]],
          rows: list[list[Any]], *, size: int, mtime_ns: int) -> None:
    """Keep `summary`, the message `rows` and the search `lines` of one
    session, as of `size` bytes."""
    key = _file_key(session_file)
    text = "\n".join(" ".join(line[3].split()) for line in lines)
    meta = json.dumps([[number, who, ts] for number, who, ts, _ in lines], separators=(",", ":"))
    info = json.dumps(summary, separators=(",", ":"), default=str)
    rows_text = json.dumps(rows, separators=(",", ":"), default=str)
    with _lock:
        connection = _connection()
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute("SELECT id FROM sessions WHERE path = ?", (key,)).fetchone()
            if row is None:
                session_id = connection.execute(
                    "INSERT INTO sessions (path, size, mtime_ns, info, rows) VALUES (?, ?, ?, ?, ?)",
                    (key, size, mtime_ns, info, rows_text)).lastrowid
            else:
                session_id = row[0]
                connection.execute("UPDATE sessions SET size = ?, mtime_ns = ?, info = ?, rows = ? WHERE id = ?",
                                   (size, mtime_ns, info, rows_text, session_id))
                connection.execute("DELETE FROM docs WHERE rowid = ?", (session_id,))
            connection.execute("INSERT INTO docs (rowid, text, lines) VALUES (?, ?, ?)", (session_id, text, meta))
            connection.execute("COMMIT")
        except BaseException:
            _rollback(connection)
            raise


def forget(session_file: Path) -> None:
    """Drop one session from the index."""
    key = _file_key(session_file)
    with _lock:
        connection = _connection()
        row = connection.execute("SELECT id FROM sessions WHERE path = ?", (key,)).fetchone()
        if row is None:
            return
        connection.execute("BEGIN IMMEDIATE")
        try:
            connection.execute("DELETE FROM docs WHERE rowid = ?", (row[0],))
            connection.execute("DELETE FROM sessions WHERE id = ?", (row[0],))
            connection.execute("COMMIT")
        except BaseException:
            _rollback(connection)
            raise



def _index_file(session_file: Path, info: os.stat_result) -> None:
    try:
        transcript = session_text.parse(session_file)
    except (OSError, EOFError):
        return
    store(session_file, session_text._well_formed(transcript.summary()),
          session_text._well_formed(transcript.search_lines()),
          session_text._well_formed(transcript.message_rows()),
          size=info.st_size, mtime_ns=info.st_mtime_ns)


def catch_up() -> None:
    """Bring the index in step with the session files: each file whose size
    or mtime differs from what is stored, or that is not stored, is parsed
    and stored; an entry whose file is gone is dropped. Which ones that is,
    `js-sessions stale` says. An index that turns out damaged is built
    again; a locked one raises."""
    try:
        _catch_up_busy_retry()
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt(exc):
            raise
        with _lock:
            seen = _current[3] if _current is not None else None
            close()
            _recover(db_path(), seen).close()
        _catch_up()


_BUSY_TRIES = 3


def _is_busy(exc: sqlite3.Error) -> bool:
    code = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _catch_up_busy_retry() -> None:
    """`_catch_up`, tried again when another process holds the database past
    the 5s busy timeout; the third busy raises. Nothing is deleted."""
    for attempt in range(_BUSY_TRIES):
        try:
            return _catch_up()
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc) or attempt == _BUSY_TRIES - 1:
                raise
    raise AssertionError("unreachable")


def _catch_up() -> None:
    with _lock:
        # Made or brought to this layout first, so the binary reads it.
        _connection()
        found = session_binary.run_json(["stale", "--home", str(paths.home())])
        stale, gone = found.get("stale", []), found.get("gone", [])
        if len(stale) >= _CATCH_UP_SAID:
            msgs.warn(msgs.SESSIONS_INDEXING, count=len(stale))
        for name in stale:
            session_file = Path(name)
            try:
                info = archive.stat(session_file)
            except OSError:
                continue
            _index_file(session_file, info)
        for name in gone:
            forget(Path(name))
