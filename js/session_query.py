"""What the session picker lists and how its query reads, in Python: the
reference the `js-sessions` binary's own copy of these rules
(`rust/sessions/src/query.rs`, `session.rs`) is checked against, query by
query, in tests/test_session_query_parity.py.

Pure functions over the index's session summaries (`js.session_index`): the
kind of a session, the query grammar, the filters and the default order.
Policy comes from registered settings; the caller passes `now`, `home` and
`cwd`.

Query grammar, terms combined with AND:

    niri motherboard            words, ranked with BM25 over the conversation text
    "exact phrase"              a phrase
    >10  <2  >=10,<=20          turn count
    today yesterday week        date: the session was active in that span
    2026  2026-09  2026-09-29
    today:niri                  the same as `today niri`
    agent:GLOB                  agent name
    dir:~/js                    started in exactly ~/js
    dir:~/js/*  dir:~/js/**     one level under ~/js / ~/js or anywhere under it
    mode:-p  mode:quick         how it was started, or its kind
    model:GLOB                  any message stamped with a matching model
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
from functools import cached_property
from pathlib import Path
from typing import Any

from . import session_store, settings as _settings

# Kinds. Every kind but SHOWN is hidden until `a`.
SHOWN = "shown"
EMPTY = "empty"
QUICK = "quick"
SUBAGENT = "subagent"
SCRIPT = "script"

_GLOB = re.compile(r"[*?\[]")
_COUNT = re.compile(r"(>=|<=|>|<|=)(\d+)")
_DAY = re.compile(r"(\d{4})(?:-(\d{2})(?:-(\d{2}))?)?")
_FILTERS = ("agent", "dir", "mode", "model")
_TOKEN = re.compile(r'"([^"]*)"?|(\S+)')


@dataclass(frozen=True, eq=False)
class Session:
    """One session as the index summarises it: what its kind and the query's
    filters and order read."""

    path: str
    agent: str | None = None
    cwd: str | None = None
    mode: str | None = None
    parent: str | None = None
    started: float | None = None
    last: float | None = None
    mtime: float | None = None
    turns: int = 0
    tool_calls: int = 0
    replied: bool = False
    final_len: int = 0
    models: tuple[str, ...] = ()

    @classmethod
    def from_summary(cls, summary: dict[str, Any]) -> Session:
        def text(key: str) -> str | None:
            value = summary.get(key)
            return value if isinstance(value, str) and value else None

        def number(key: str) -> float | None:
            value = summary.get(key)
            return float(value) if isinstance(value, (int, float)) else None

        def count(key: str) -> int:
            value = summary.get(key)
            return int(value) if isinstance(value, (int, float)) else 0

        return cls(
            path=str(summary.get("path") or ""),
            agent=text("agent"),
            cwd=text("cwd"),
            mode=text("mode"),
            parent=text("parent"),
            started=number("started"),
            last=number("last"),
            mtime=number("mtime"),
            turns=count("turns"),
            tool_calls=count("tool_calls"),
            replied=bool(summary.get("replied")),
            final_len=count("final_len"),
            models=tuple(str(model) for model in summary.get("models") or () if model),
        )

    @property
    def when(self) -> float:
        """When the session started."""
        for value in (self.started, self.last, self.mtime):
            if value is not None:
                return value
        return 0.0

    @property
    def active(self) -> float:
        """When the session was last written to, as the list orders it. Tags
        are written after a session ends and do not count (`js.session_text`)."""
        return self.last if self.last is not None else self.when

    @cached_property
    def stem(self) -> str:
        """The chat's own name: its directory's."""
        return session_store.chat_label(Path(self.path))


@dataclass(frozen=True)
class KindRules:
    """The settings `kind` and `visible` read, as one value a pass over the
    list reads once."""

    script_modes: Any
    quick_turns_max: int
    quick_tool_calls_max: int
    quick_reply_characters_max: int
    hidden_kinds: Any

    @classmethod
    def current(cls) -> KindRules:
        """The rules from the settings as they are now."""
        return cls(
            script_modes=_settings.live_value("SESSION_SCRIPT_MODES"),
            quick_turns_max=int(_settings.live_value("SESSION_QUICK_TURNS_MAX")),
            quick_tool_calls_max=int(_settings.live_value("SESSION_QUICK_TOOL_CALLS_MAX")),
            quick_reply_characters_max=int(_settings.live_value("SESSION_QUICK_REPLY_CHARACTERS_MAX")),
            hidden_kinds=_settings.live_value("SESSION_HIDDEN_KINDS"),
        )


def kind(session: Session, rules: KindRules | None = None) -> str:
    """Subagent and script-started runs first, then empty (nothing came back),
    then quick (one message, at most two tool calls, a short final reply). A
    subagent run is also known by where it is filed, and a `task` chat by its
    name. ``rules`` default to the current settings."""
    if (session.mode == "subagent" or session.parent is not None
            or session_store.is_subagent(Path(session.path)) or session_store.is_task(session.stem)):
        return SUBAGENT
    rules = KindRules.current() if rules is None else rules
    if session.mode in rules.script_modes:
        return SCRIPT
    if not session.replied:
        return EMPTY
    if (session.turns <= rules.quick_turns_max
            and session.tool_calls <= rules.quick_tool_calls_max
            and session.final_len < rules.quick_reply_characters_max):
        return QUICK
    return SHOWN


# --- the query -----------------------------------------------------------------


@dataclass(frozen=True)
class DirPattern:
    text: str
    path: str
    regex: re.Pattern[str]
    depth: str  # "exact", "one" or "any"


@dataclass
class Query:
    text: str = ""
    words: list[str] = field(default_factory=list)
    phrases: list[str] = field(default_factory=list)
    counts: list[tuple[str, int]] = field(default_factory=list)
    dates: list[tuple[str, float, float]] = field(default_factory=list)
    agents: list[str] = field(default_factory=list)
    dirs: list[DirPattern] = field(default_factory=list)
    modes: list[str] = field(default_factory=list)
    models: list[str] = field(default_factory=list)

    @property
    def ranked(self) -> bool:
        """Whether the query has words, so the list is in BM25 order."""
        return bool(self.words or self.phrases)


def _midnight(moment: datetime) -> datetime:
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def _date_span(token: str, now: float) -> tuple[float, float] | None:
    today = _midnight(datetime.fromtimestamp(now))
    if token == "today":
        return today.timestamp(), (today + timedelta(days=1)).timestamp()
    if token == "yesterday":
        return (today - timedelta(days=1)).timestamp(), today.timestamp()
    if token == "week":
        return now - 7 * 86400, (today + timedelta(days=1)).timestamp()
    match = _DAY.fullmatch(token)
    if match is None:
        return None
    year, month, day = (int(part) if part else None for part in match.groups())
    try:
        if month is None:
            start, end = datetime(year, 1, 1), datetime(year + 1, 1, 1)
        elif day is None:
            start = datetime(year, month, 1)
            end = datetime(year + (month == 12), month % 12 + 1, 1)
        else:
            start = datetime(year, month, day)
            end = start + timedelta(days=1)
        return start.timestamp(), end.timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def _counts(token: str) -> list[tuple[str, int]] | None:
    tests = []
    for part in token.split(","):
        match = _COUNT.fullmatch(part)
        if match is None:
            return None
        tests.append((match.group(1), int(match.group(2))))
    return tests


def _component(part: str) -> str:
    """One path component of a shell glob as a regex that stays within it."""
    out = []
    index = 0
    while index < len(part):
        char = part[index]
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[" and (close := part.find("]", index + 2)) > 0:
            body = part[index + 1:close]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append("[" + body.replace("\\", "\\\\") + "]")
            index = close
        else:
            out.append(re.escape(char))
        index += 1
    return "".join(out)


def _absolute(text: str, *, home: str, cwd: str) -> str:
    if text == "~" or text.startswith("~/"):
        text = home + text[1:]
    elif not text.startswith("/"):
        text = cwd.rstrip("/") + "/" + text
    parts = [part for part in text.split("/") if part and part != "."]
    kept: list[str] = []
    for part in parts:
        if part == ".." and kept:
            kept.pop()
        elif part != "..":
            kept.append(part)
    return "/" + "/".join(kept)


def dir_pattern(text: str, *, home: str, cwd: str) -> DirPattern:
    """`dir:` as a shell glob over start directories: `*` and `?` stay within
    one path component, `**` spans zero or more of them."""
    path = _absolute(text, home=home, cwd=cwd)
    parts = [part for part in path.split("/") if part]
    regex = "".join("(?:/[^/]+)*" if part == "**" else "/" + _component(part) for part in parts)
    plain = parts and not _GLOB.search("".join(parts[:-1]))
    depth = "any" if plain and parts[-1] == "**" else "one" if plain and parts[-1] == "*" else "exact"
    try:
        compiled = re.compile(f"^{regex or '/'}$")
    except re.error:
        compiled = re.compile(r"(?!)")
    return DirPattern(text, path, compiled, depth)


def _tokens(text: str) -> list[tuple[str, bool]]:
    """Whitespace-separated tokens; a double-quoted run is one, marked quoted."""
    return [(match.group(1), True) if match.group(1) is not None else (match.group(2), False)
            for match in _TOKEN.finditer(text)]


def parse_query(text: str, *, now: float, home: str | Path, cwd: str | Path) -> Query:
    query = Query(text=text)
    home_text, cwd_text = str(home).rstrip("/") or "/", str(cwd).rstrip("/") or "/"
    pending = list(reversed(_tokens(text)))
    while pending:
        token, quoted = pending.pop()
        if quoted:
            if token.strip():
                query.phrases.append(" ".join(token.split()))
            continue
        head, colon, rest = token.partition(":")
        if colon and _date_span(head.lower(), now) is not None:
            if rest:
                pending.append((rest, False))
            token = head
        lowered = token.lower()
        if (span := _date_span(lowered, now)) is not None:
            query.dates.append((lowered, *span))
            continue
        if (tests := _counts(token)) is not None:
            query.counts.extend(tests)
            continue
        key, colon, rest = token.partition(":")
        key = key.lower()
        if colon and key in _FILTERS and rest:
            if key == "agent":
                query.agents.append(rest)
            elif key == "dir":
                query.dirs.append(dir_pattern(rest, home=home_text, cwd=cwd_text))
            elif key == "mode":
                query.modes.append("-p" if rest == "p" else rest.lower())
            else:
                query.models.append(rest)
            continue
        if any(char.isalnum() for char in token):
            query.words.append(token)
    return query


def fts_expression(query: Query) -> str | None:
    """The FTS5 MATCH expression for the query's words: every word as a
    prefix, every phrase as it is, all required. None when there are none."""
    terms = [f'"{word.replace(chr(34), chr(34) * 2)}"*' for word in query.words]
    terms += [f'"{phrase.replace(chr(34), chr(34) * 2)}"' for phrase in query.phrases]
    return " AND ".join(terms) if terms else None


# --- filtering and order ---------------------------------------------------------


def _count_ok(value: int, op: str, n: int) -> bool:
    return {">": value > n, "<": value < n, ">=": value >= n, "<=": value <= n, "=": value == n}[op]


def matches(session: Session, query: Query, rules: KindRules | None = None) -> bool:
    """Whether the session passes every filter of the query. Words are not a
    filter here; search decides them."""
    if not all(_count_ok(session.turns, op, n) for op, n in query.counts):
        return False
    first = session.started if session.started is not None else session.when
    last = session.last if session.last is not None else first
    if not all(first < end and last >= start for _label, start, end in query.dates):
        return False
    if not all(session.agent is not None and fnmatchcase(session.agent, pattern) for pattern in query.agents):
        return False
    cwd = (session.cwd or "").rstrip("/") or ("/" if session.cwd else "")
    if not all(cwd and pattern.regex.match(cwd) for pattern in query.dirs):
        return False
    session_kind = kind(session, rules)
    if not all(mode in (session.mode, session_kind) for mode in query.modes):
        return False
    return all(any(fnmatchcase(model.lower(), pattern.lower()) for model in session.models)
               for pattern in query.models)


def visible(session: Session, query: Query, *, show_all: bool, rules: KindRules | None = None) -> bool:
    """Shown sessions always; the hidden kinds with `a`, or when the query
    names their kind or mode."""
    rules = KindRules.current() if rules is None else rules
    session_kind = kind(session, rules)
    if session_kind not in rules.hidden_kinds or show_all:
        return True
    return any(mode in (session_kind, session.mode) for mode in query.modes)


def select(sessions: list[Session], query: Query, *, show_all: bool,
           scores: dict[str, float] | None = None) -> list[Session]:
    """The sessions the list shows, in order: best BM25 score first when the
    query has words (only sessions with a score), else the one last written
    to first, the newer start first between equals."""
    rules = KindRules.current()
    chosen = [session for session in sessions
              if visible(session, query, show_all=show_all, rules=rules) and matches(session, query, rules)]
    if query.ranked:
        scores = scores or {}
        chosen = [session for session in chosen if session.path in scores]
        return sorted(chosen, key=lambda session: (scores[session.path], -session.active, -session.when))
    return sorted(chosen, key=lambda session: (-session.active, -session.when))
