"""The session catalog and search index: one SQLite file under ~/.js/var/cache/.

For each session file it keeps the summary the picker lists (where and how
the session started, its turns, calls and model stamps; see
`js.session_text._Transcript.summary`) and one FTS5 document: every row the
operator and the model wrote, and each tool row's label and call, one row per
line. Tool output is not in it.

`js.session_text.refresh` stores a session here after every write, from the
parse it already holds. `catalog()` walks the sessions folder, compares each
file's size and mtime with what is stored, and parses only the files that
changed since, so a file written by an older js, or while the index was
missing, is caught up on the next open. The file is derived; a missing or
unreadable one is built again from the sessions.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import archive, journal_tail, oslock, paths, session_store, session_text

_SCHEMA = 2  # Rebuild summaries written before model_switch stamps were parsed.
_MARK_OPEN = "\x01"
_MARK_CLOSE = "\x02"
_TOKENIZER = "porter unicode61 remove_diacritics 2"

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
                "size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, info TEXT NOT NULL)")
            connection.execute(
                f"CREATE VIRTUAL TABLE docs USING fts5(text, lines UNINDEXED, tokenize='{_TOKENIZER}')")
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
          *, size: int, mtime_ns: int) -> None:
    """Keep `summary` and the search `lines` of one session, as of `size` bytes."""
    key = _file_key(session_file)
    text = "\n".join(" ".join(line[3].split()) for line in lines)
    meta = json.dumps([[number, who, ts] for number, who, ts, _ in lines], separators=(",", ":"))
    info = json.dumps(summary, separators=(",", ":"), default=str)
    with _lock:
        connection = _connection()
        connection.execute("BEGIN IMMEDIATE")
        try:
            row = connection.execute("SELECT id FROM sessions WHERE path = ?", (key,)).fetchone()
            if row is None:
                session_id = connection.execute(
                    "INSERT INTO sessions (path, size, mtime_ns, info) VALUES (?, ?, ?, ?)",
                    (key, size, mtime_ns, info)).lastrowid
            else:
                session_id = row[0]
                connection.execute("UPDATE sessions SET size = ?, mtime_ns = ?, info = ? WHERE id = ?",
                                   (size, mtime_ns, info, session_id))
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


def _index_file(session_file: Path) -> dict[str, Any] | None:
    try:
        with session_store.journal(session_file, restore=False):
            info = archive.stat(session_file)
            size = journal_tail.committed_size(session_file, info.st_size)
            transcript = session_text.parse(session_file)
            summary = session_text._well_formed(transcript.summary())
            store(session_file, summary, session_text._well_formed(transcript.search_lines()),
                  size=size, mtime_ns=info.st_mtime_ns)
            return summary
    except (OSError, EOFError):
        return None


def _session_files(root: Path) -> list[Path]:
    return session_store.chats(root)


def catalog(root: Path | None = None) -> list[dict[str, Any]]:
    """Every session under `root` (the sessions folder by default), each as its
    stored summary plus `path` and `mtime`. A file whose size or mtime differs
    from what is stored is parsed and stored again first; an entry whose file
    is gone is dropped. An index that turns out damaged is built again; a
    locked one raises."""
    try:
        return _catalog_busy_retry(root)
    except sqlite3.DatabaseError as exc:
        if not _is_corrupt(exc):
            raise
        with _lock:
            seen = _current[3] if _current is not None else None
            close()
            _recover(db_path(), seen).close()
        return _catalog(root)


_BUSY_TRIES = 3


def _is_busy(exc: sqlite3.Error) -> bool:
    code = (getattr(exc, "sqlite_errorcode", None) or 0) & 0xFF
    return code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _catalog_busy_retry(root: Path | None) -> list[dict[str, Any]]:
    """`_catalog`, tried again when another process holds the database past
    the 5s busy timeout; the third busy raises. Nothing is deleted."""
    for attempt in range(_BUSY_TRIES):
        try:
            return _catalog(root)
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc) or attempt == _BUSY_TRIES - 1:
                raise
    raise AssertionError("unreachable")


def _catalog(root: Path | None) -> list[dict[str, Any]]:
    root = Path(paths.sessions_root() if root is None else root)
    prefix = _file_key(root).rstrip("/") + "/"
    with _lock:
        connection = _connection()
        stored = {path: (size, mtime_ns, info) for path, size, mtime_ns, info in connection.execute(
            "SELECT path, size, mtime_ns, info FROM sessions WHERE substr(path, 1, ?) = ?", (len(prefix), prefix))}
    # Parse outside the database lock. Journal refreshes acquire the journal
    # before taking the database lock to store their results.
    found: list[dict[str, Any]] = []
    for session_file in _session_files(root):
        try:
            info = archive.stat(session_file)
            size = journal_tail.committed_size(session_file, info.st_size)
        except OSError:
            continue
        key = _file_key(session_file)
        known = stored.pop(key, None)
        summary = None
        if known is not None and known[0] == size and known[1] == info.st_mtime_ns:
            try:
                summary = json.loads(known[2])
            except json.JSONDecodeError:
                summary = None
        if summary is None:
            summary = _index_file(session_file)
        if summary is None:
            continue
        entry = {**summary, "path": key, "mtime": info.st_mtime}
        for link in ("branch_of", "parent"):
            if isinstance(entry.get(link), str):
                entry[link] = _file_key(session_store.linked_file(entry[link]))
        found.append(entry)
    for gone in stored:
        forget(Path(gone))
    return found


@dataclass(frozen=True)
class Hit:
    """A search hit: its BM25 score (lower ranks higher) and the row it matched best."""

    score: float
    number: int | None = None
    who: str = ""
    ts: float | None = None
    # The matched row's text, and the character spans the query matched in it.
    line: str = ""
    spans: tuple[tuple[int, int], ...] = ()


def _best_line(highlighted: str, meta: list) -> tuple[int, str, tuple[tuple[int, int], ...]]:
    """The index of the line with the most distinct matched terms, its text,
    and the matched spans in it."""
    best = (-1, 0, "", ())
    for index, line in enumerate(highlighted.split("\n")):
        if _MARK_OPEN not in line:
            continue
        plain: list[str] = []
        spans: list[tuple[int, int]] = []
        terms: set[str] = set()
        cursor = 0
        position = 0
        while True:
            start = line.find(_MARK_OPEN, cursor)
            if start < 0:
                plain.append(line[cursor:])
                break
            end = line.find(_MARK_CLOSE, start)
            if end < 0:
                end = len(line)
            plain.append(line[cursor:start])
            position += start - cursor
            word = line[start + 1:end]
            plain.append(word)
            spans.append((position, position + len(word)))
            position += len(word)
            terms.add(word.lower())
            cursor = end + 1
        if len(terms) > best[1]:
            best = (index, len(terms), "".join(plain), tuple(spans))
    return best[0], best[2], best[3]


def search(expression: str, root: Path | None = None) -> dict[str, float]:
    """Session path -> BM25 score for every session under `root` whose text
    matches the FTS5 `expression`. A lower score ranks higher."""
    with _lock:
        return _search(_connection(), expression, root)


def _search(connection: sqlite3.Connection, expression: str, root: Path | None = None) -> dict[str, float]:
    root = Path(paths.sessions_root() if root is None else root)
    prefix = _file_key(root).rstrip("/") + "/"
    try:
        rows = connection.execute(
            "SELECT sessions.path, bm25(docs) FROM docs JOIN sessions ON sessions.id = docs.rowid "
            "WHERE docs MATCH ? AND substr(sessions.path, 1, ?) = ?",
            (expression, len(prefix), prefix)).fetchall()
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_ERROR:
            raise
        return {}  # an expression FTS5 cannot parse matches nothing
    return {path: score for path, score in rows}


def matching_lines(expression: str, scores: dict[str, float],
                   connection: sqlite3.Connection | None = None) -> Iterator[tuple[str, Hit]]:
    """The best-matching row of each session in `scores` for the FTS5
    `expression`, as (path, hit) pairs, best BM25 score first. One highlighted
    document is held at a time. `connection` defaults to this process's index
    connection, held under its lock while the pairs are read."""
    if not scores:
        return
    if connection is None:
        with _lock:
            yield from matching_lines(expression, scores, _connection())
        return
    wanted = json.dumps(list(scores))
    try:
        ids = {row_id: path for row_id, path in connection.execute(
            "SELECT id, path FROM sessions WHERE path IN (SELECT value FROM json_each(?))", (wanted,))}
        # The CASE keeps highlight() to the wanted documents; ORDER BY rank
        # returns them best first, each highlighted as it is stepped to.
        cursor = connection.execute(
            "SELECT rowid, CASE WHEN rowid IN (SELECT value FROM json_each(?)) "
            "THEN highlight(docs, 0, ?, ?) END, docs.lines FROM docs WHERE docs MATCH ? ORDER BY rank",
            (json.dumps(list(ids)), _MARK_OPEN, _MARK_CLOSE, expression))
        for row_id, highlighted, meta_text in cursor:
            if highlighted is None or row_id not in ids:
                continue
            try:
                meta = json.loads(meta_text)
            except json.JSONDecodeError:
                meta = []
            index, line, spans = _best_line(highlighted, meta)
            number, who, ts = meta[index] if 0 <= index < len(meta) else (None, "", None)
            path = ids[row_id]
            yield path, Hit(scores[path], number, who, ts, line, spans)
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_ERROR:
            raise
        return  # an expression FTS5 cannot parse matches nothing


class LineReader:
    """Picker searches and excerpts on a connection owned by the reader thread.
    `interrupt`, from any thread, ends an active query with SQLITE_INTERRUPT."""

    def __init__(self) -> None:
        self._connection: sqlite3.Connection | None = None

    def _connect(self) -> sqlite3.Connection:
        if self._connection is None:
            self._connection = sqlite3.connect(db_path(), timeout=5, isolation_level=None,
                                               check_same_thread=False)
        return self._connection

    def search(self, expression: str) -> dict[str, float]:
        return _search(self._connect(), expression)

    def __call__(self, expression: str, scores: dict[str, float]) -> Iterator[tuple[str, Hit]]:
        try:
            yield from matching_lines(expression, scores, self._connect())
        except sqlite3.Error as exc:
            if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT:
                raise
            return  # an index another process is rebuilding or has locked: no hits this time

    def interrupt(self) -> None:
        connection = self._connection
        if connection is not None:
            connection.interrupt()

    def close(self) -> None:
        if self._connection is not None:
            self._connection.close()
            self._connection = None
