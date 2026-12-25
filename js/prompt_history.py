"""The prompt history: every line submitted at a REPL prompt, in one file.

`HISTORY_FILE` (unset = ~/.js/var/sessions/history.jsonl) holds one JSON object per
line: ts (epoch seconds), cwd, session, agent and text. Every js process
appends to the same file under an exclusive lock.

`PromptHistory` is that file as a prompt_toolkit history. It loads the newest
`HISTORY_SIZE` entries. With `HISTORY_ORDER` cwd, Up browses the
entries typed in the current directory first, newest first, then the rest;
with last, every entry in time order. A text is offered once, at its first place in
that order. Ctrl-R's incremental search runs over the same loaded entries, so
it finds a prompt typed in any directory, session or agent.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import math
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

from prompt_toolkit.history import History

from . import endpoint_uri, jsrc_line, pastes, secret_patterns, settings


@dataclass(frozen=True)
class Entry:
    ts: float
    cwd: str
    session: str
    agent: str
    text: str


@dataclass(frozen=True)
class Origin:
    """Where a prompt is typed: what an entry records besides its text."""

    cwd: str
    session: str
    agent: str


def _entry(record: object) -> Entry | None:
    if not isinstance(record, dict) or not isinstance(record.get("text"), str):
        return None
    ts = record.get("ts")
    timestamp = float(ts) if isinstance(ts, (int, float)) else 0.0
    if not math.isfinite(timestamp):
        return None
    return Entry(
        ts=timestamp,
        cwd=str(record.get("cwd") or ""),
        session=str(record.get("session") or ""),
        agent=str(record.get("agent") or ""),
        text=record["text"],
    )


def read_entries(path: Path, limit: int | None = None) -> list[Entry]:
    """The entries in ``path``, oldest first; only the newest ``limit`` when
    it is given. A line that is not an entry is skipped. Records split on
    "\n" only: older writers left U+2028/U+2029/U+0085 raw inside a record,
    and str.splitlines() would cut it there."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except FileNotFoundError:
        return []
    entries: list[Entry] = []
    for line in lines:
        try:
            entry = _entry(json.loads(line))
        except (ValueError, OverflowError):
            continue
        if entry is not None:
            entries.append(entry)
    entries.sort(key=lambda entry: entry.ts)
    return entries[-limit:] if limit else entries


def browse_order(entries: Iterable[Entry], cwd: str, *, cwd_first: bool) -> list[str]:
    """The texts of ``entries`` (oldest first) as Up offers them: newest
    first, those typed in ``cwd`` ahead of the rest when ``cwd_first``, each
    text once."""
    newest = list(entries)[::-1]
    if cwd_first:
        newest.sort(key=lambda entry: entry.cwd != cwd)
    return list(dict.fromkeys(entry.text for entry in newest))


def _line(entry: Entry) -> bytes:
    # One record, one physical line for every line tool: the separators
    # splitlines() honours besides \n go in as JSON escapes.
    text = json.dumps(asdict(entry), ensure_ascii=False)
    text = text.replace("\u2028", "\\u2028").replace("\u2029", "\\u2029").replace("\x85", "\\u0085")
    return (text + "\n").encode("utf-8", errors="backslashreplace")


def _append_lines(fd: int, data: bytes) -> None:
    size = os.fstat(fd).st_size
    if size and os.pread(fd, 1, size - 1) != b"\n":
        data = b"\n" + data
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if not written:
            raise OSError(errno.EIO, "history write made no progress")
        remaining = remaining[written:]


def append_entry(path: Path, entry: Entry) -> None:
    """Add ``entry`` under the history lock, closing a torn tail first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _append_lines(fd, _line(entry))
    finally:
        os.close(fd)


# The parts of a path, a URL, a NAME=VALUE or a quoted text are words of their own.
_WORD = re.compile(r"[\w.~+-]+")


def _looks_like_key(word: str) -> bool:
    """`endpoint_uri.is_key` for a word that may as well be a name or a digest:
    `sk-learn`, `anthropic-claude-3-5-sonnet-20241022`, a dashed model or folder, a sha256."""
    known = secret_patterns.load()
    return any(map(str.isdigit, word)) and (
        known.prefix(word) not in (None, "anthropic-")
        or word.isalnum() and not re.fullmatch("[0-9A-Fa-f]+", word) and known.high_entropy(word))


def _holds_secret(line: str) -> bool:
    """Whether ``line`` is a command with a secret in it: the value of a
    setting that is one, a login's key or header, a password in a URL, or a
    word that is a key. With a secret-patterns file that does not read, every
    command may hold one."""
    line = line.strip()
    verb, arg = (line.startswith("/") and jsrc_line.split_command(line)) or ("", "")
    if not verb:
        return False
    name = jsrc_line.first_word(arg)[0].partition("=")[0] if verb == "set" else verb
    spec = settings.spec_for(name) or settings.parent_spec(name)
    if spec is not None and spec.secret:
        return True
    if verb == "auth" and any(word.partition("=")[0] in ("--api-key", "--header") for word in arg.split()):
        return True
    urls = re.sub(r"://[^\s/:@]*@", "://", arg)  # a name alone is no secret
    if endpoint_uri.mask_credentials(urls) != urls:
        return True
    # A login's arguments and the value of a mistyped setting are where a key stands bare.
    bare = verb == "auth" or verb == "set" and spec is None
    words = _WORD.findall(re.sub(r"-model[\s=]+\S+", "", arg) if bare else arg)
    try:
        return any(map(endpoint_uri.is_key if bare else _looks_like_key, words))
    except secret_patterns.SecretPatternsError:
        return True


class PromptHistory(History):
    """The prompt history file as the input line's history. ``origin()`` is
    read when an entry is stored and when the history loads. A command with a
    secret in it is not kept (`_holds_secret`)."""

    def __init__(self, path: Path, origin: Callable[[], Origin], *,
                 cwd_first: bool = True, limit: int | None = None) -> None:
        super().__init__()
        self.path = path
        self._origin = origin
        self._cwd_first = cwd_first
        self._limit = limit

    def load_history_strings(self) -> Iterable[str]:
        entries = read_entries(self.path, self._limit)
        return browse_order(entries, self._origin().cwd, cwd_first=self._cwd_first)

    def append_string(self, string: str) -> None:
        if not _holds_secret(string):
            super().append_string(string)

    def store_string(self, string: str) -> None:
        # A prompt is sent whether or not its history line could be written.
        # The file keeps what was sent: a paste is written out whole.
        if not string.strip():
            return
        origin = self._origin()
        with contextlib.suppress(OSError):
            append_entry(self.path, Entry(ts=round(time.time(), 3), cwd=origin.cwd,
                                          session=origin.session, agent=origin.agent,
                                          text=pastes.shown(pastes.expand(string))))
