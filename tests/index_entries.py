"""What the session index holds, read the way the js-sessions binary reads
it: tests use these where they check what js stored."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any

from js import session_index


def entries() -> list[dict[str, Any]]:
    """Every stored summary, with its `path`, after the index is caught up."""
    session_index.catch_up()
    with closing(sqlite3.connect(session_index.db_path())) as connection:
        return [{**json.loads(info), "path": path}
                for path, info in connection.execute("SELECT path, info FROM sessions ORDER BY id")]


def by_path() -> dict[str, dict[str, Any]]:
    return {entry["path"]: entry for entry in entries()}


def search(text: str) -> dict[str, float]:
    """Session path -> BM25 score for the words of `text`, as the picker
    searches, once the index is caught up."""
    session_index.catch_up()
    expression = " AND ".join(f'"{word}"*' for word in text.split())
    with closing(sqlite3.connect(session_index.db_path())) as connection:
        try:
            return dict(connection.execute(
                "SELECT sessions.path, bm25(docs) FROM docs JOIN sessions ON sessions.id = docs.rowid "
                "WHERE docs MATCH ?", (expression,)))
        except sqlite3.OperationalError:
            return {}


def rows(path: str) -> list[list[Any]]:
    """The message rows stored for the session at `path`, once the index is
    caught up."""
    session_index.catch_up()
    with closing(sqlite3.connect(session_index.db_path())) as connection:
        found = connection.execute("SELECT rows FROM sessions WHERE path = ?", (path,)).fetchone()
    return json.loads(found[0]) if found else []
