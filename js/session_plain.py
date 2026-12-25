"""js-sessions in Python, for a js without that binary: its modes, arguments
and answers (`rust/sessions/README.md`), started in its place by
`js.session_binary`. The picker is a plain list: it leaves out the views, the
info screen, `s`, and the message a search found."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, time as clock, timedelta
from fnmatch import fnmatchcase
from functools import partial
from operator import eq, ge, gt, le, lt
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import archive, oslock, paths, session_store, settings

_COUNT = re.compile(r"([<>]=?|=)([0-9]+)")
_TESTS = {"<": lt, "<=": le, ">": gt, ">=": ge, "=": eq}


def _files() -> list[tuple[Path, str, os.stat_result]]:
    """Every chat: its file, its key in the index, and the stat."""
    root, found = paths.sessions_root(), []
    for live in session_store.chats():
        with contextlib.suppress(FileNotFoundError):
            found.append((live, os.path.join(os.path.realpath(root), live.relative_to(root)), archive.stat(live)))
    return found


def _index() -> sqlite3.Connection:
    path = paths.cache_root() / "sessions.sqlite"
    if not path.exists():
        raise OSError(f"no session index at {path}")
    return sqlite3.connect(path, timeout=5)


def _indexed(index: sqlite3.Connection, columns: str) -> list[tuple]:
    prefix = os.path.realpath(paths.sessions_root()) + "/"
    return [row for row in index.execute(f"SELECT path, {columns} FROM sessions ORDER BY id") if row[0].startswith(prefix)]


def _stale() -> dict[str, list[str]]:
    known = {}
    if (paths.cache_root() / "sessions.sqlite").exists():
        known = {path: stat for path, *stat in _indexed(_index(), "size, mtime_ns")}
    files = _files()
    return {"stale": [str(live) for live, key, stat in files if known.get(key) != [stat.st_size, stat.st_mtime_ns]],
            "gone": sorted(known.keys() - {key for _, key, _ in files})}


def _list() -> list[dict[str, Any]]:
    known = {path: json.loads(info) for path, info in _indexed(_index(), "info")}
    rows = []
    for live, key, stat in sorted(_files(), key=lambda file: -file[2].st_mtime):
        summary = known.get(key, {})
        start = summary.get("start") or {}
        rows.append({
            "agent": start.get("agent"), "name": session_store.display_name(live),
            "folder": live.relative_to(paths.sessions_root()).parts[0], "path": str(live), "mtime": stat.st_mtime,
            "size": stat.st_size, "user_turns": summary.get("user_records") or 0,
            "in_flight": bool(oslock.locked(live.parent.resolve())), "archived": archive.is_archived(live),
            **{name: start.get(name) for name in ("cwd", "caller_key", "job_id", "model", "mode")},
            "title": summary.get("title")})
    return rows


def _chats(index: sqlite3.Connection) -> list[dict[str, Any]]:
    """What the index says of each chat, with its kind, its given name and its times."""
    root, chats, rule = os.path.realpath(paths.sessions_root()), [], settings.live_value
    for path, mtime_ns, info in _indexed(index, "mtime_ns, info"):
        said = {key: value for key, value in json.loads(info).items() if value is not None}
        chat = {"turns": 0, "messages": 0, "tool_calls": 0, "final_len": 0, "models": [], **said, "path": path}
        live = paths.sessions_root() / os.path.relpath(path, root)
        run, name = session_store.is_subagent(live), live.parent.name
        chat["name"] = None if run or session_store.is_generated(name) else session_store.display_name(live)
        if chat.get("mode") == "subagent" or chat.get("parent") or run or session_store.chat_kind(name) == "task":
            chat["kind"] = "subagent"
        elif chat.get("mode") in rule("SESSION_SCRIPT_MODES"):
            chat["kind"] = "script"
        elif not chat.get("replied"):
            chat["kind"] = "empty"
        else:
            quick = (chat["turns"] <= rule("SESSION_QUICK_TURNS_MAX")
                     and chat["tool_calls"] <= rule("SESSION_QUICK_TOOL_CALLS_MAX")
                     and chat["final_len"] < rule("SESSION_QUICK_REPLY_CHARACTERS_MAX"))
            chat["kind"] = "quick" if quick else "shown"
        chat["when"] = chat.get("started", chat.get("last", mtime_ns / 1e9))
        chat["active"] = chat.get("last", chat["when"])
        chats.append(chat)
    return chats


def _span(token: str, now: float) -> tuple[float, float] | None:
    """The first and last moment a date token stands for."""
    today, day = datetime.combine(date.fromtimestamp(now), clock()), timedelta(1)
    if token in ("today", "week"):
        return today.timestamp() if token == "today" else now - 7 * 86400, (today + day).timestamp()
    if token == "yesterday":
        return (today - day).timestamp(), today.timestamp()
    if not re.fullmatch(r"[0-9]{4}(-[0-9]{2}){0,2}", token):
        return None
    given = [int(part) for part in token.split("-")]
    with contextlib.suppress(ValueError, OverflowError):
        start = datetime(*given, *[1] * (3 - len(given)))
        end = start + (day if len(given) == 3 else 31 * day if len(given) == 2 else 366 * day)
        end = end if len(given) == 3 else end.replace(day=1) if len(given) == 2 else end.replace(month=1, day=1)
        return start.timestamp(), end.timestamp()
    return None


def _under(parts: list[str], globs: list[str]) -> bool:
    """Whether a directory's parts match the pattern's: `**` is any number of them."""
    if not globs:
        return not parts
    if globs[0] == "**":
        return any(_under(parts[at:], globs[1:]) for at in range(len(parts) + 1))
    return bool(parts) and fnmatchcase(parts[0], globs[0]) and _under(parts[1:], globs[1:])


def _parts(path: str) -> list[str]:
    return [part for part in os.path.normpath(path).split("/") if part]


def _parse(text: str, given: SimpleNamespace) -> tuple[list[Any], list[str], str]:
    """The query's tests of a chat, the kinds and modes it names, and what to
    search for as FTS5 takes it."""
    tests: list[Any] = []
    modes, terms = [], []
    pending = [found.group() for found in re.finditer(r'"[^"]*"?|\S+', text)][::-1]
    while pending:
        token = pending.pop()
        if token.startswith('"'):
            if phrase := " ".join(token.strip('"').split()):
                terms.append(f'"{phrase}"')
            continue
        head, colon, rest = token.partition(":")
        if colon and _span(head.lower(), given.now):
            pending += [rest] if rest else []
            token, rest = head, ""
        if span := _span(token.lower(), given.now):
            tests.append(lambda chat, span=span: chat["when"] < span[1] and chat["active"] >= span[0])
        elif all(counts := [_COUNT.fullmatch(part) for part in token.split(",")]):
            tests += [lambda chat, test=_TESTS[count[1]], n=int(count[2]): test(chat["turns"], n) for count in counts]
        elif rest and head.lower() == "agent":
            tests.append(lambda chat, rest=rest: chat.get("agent") and fnmatchcase(chat["agent"], rest))
        elif rest and head.lower() == "dir":
            place = given.user_home + rest[1:] if rest == "~" or rest.startswith("~/") else rest
            globs = _parts(os.path.join(given.cwd, place))
            tests.append(lambda chat, globs=globs: chat.get("cwd") and _under(_parts(chat["cwd"]), globs))
        elif rest and head.lower() == "mode":
            modes.append("-p" if rest == "p" else rest.lower())
            tests.append(lambda chat, mode=modes[-1]: mode in (chat.get("mode"), chat["kind"]))
        elif rest and head.lower() == "model":
            tests.append(lambda chat, rest=rest.lower(): any(fnmatchcase(str(model).lower(), rest) for model in chat["models"]))
        elif any(map(str.isalnum, token)):
            terms.append('"' + token.replace('"', '""') + '"*')
    return tests, modes, " AND ".join(terms)


def _select(index: sqlite3.Connection, chats: list[dict[str, Any]], given: SimpleNamespace) -> list[dict[str, Any]]:
    """The chats the query lists, in order, each with its search score."""
    tests, modes, words = _parse(given.query, given)
    scores: dict[str, float] = {}
    if words:
        with contextlib.suppress(sqlite3.OperationalError):    # words FTS5 cannot read
            scores = dict(index.execute("SELECT path, bm25(docs) FROM docs JOIN sessions ON sessions.id = docs.rowid "
                                        "WHERE docs MATCH ?", (words,)))
    hidden = () if given.all else settings.live_value("SESSION_HIDDEN_KINDS")
    chosen = [chat | {"score": scores.get(chat["path"])} for chat in chats
              if (not words or chat["path"] in scores) and all(test(chat) for test in tests)
              and (chat["kind"] not in hidden or chat["kind"] in modes or chat.get("mode") in modes)]
    sort = given.sort or ("match" if words else settings.live_value("SESSION_SORT"))
    if sort == "started":
        return sorted(chosen, key=lambda chat: (-chat["when"], -chat["active"]))
    chosen.sort(key=lambda chat: (-chat["active"], -chat["when"]))
    if sort == "match" and words:
        chosen.sort(key=lambda chat: chat["score"])
    elif sort == "name":
        chosen.sort(key=lambda chat: (chat["name"] or chat.get("title") or Path(chat["path"]).parent.name).lower())
    elif sort == "turns":
        chosen.sort(key=lambda chat: (-chat["turns"], -chat["messages"]))
    return chosen


_MOVES = {"up": (("up",),), "down": (("down",),), "page_up": (("pageup",),), "page_down": (("pagedown",),),
          "interrupt": (("c-c",), ("c-d",)), "choose": (("enter",),), "back": (("escape",),)}
_LIST = {**_MOVES, "up": (("up",), ("k",)), "down": (("down",), ("j",)), "first": (("home",), ("g",)),
         "last": (("end",), ("G",)), "quit": (("q",),), "search": (("/",),), "messages": (("b",),), "all": (("a",),),
         "resume": (("r",),)}


class _Picker:
    keymaps = {"list": _LIST, "messages": _LIST, "search": {
        **_MOVES, "backspace": (("backspace",),), "clear": (("c-u",),), "delete_word": (("c-w",),)}}

    def __init__(self, given: SimpleNamespace) -> None:
        self.given, self.index = given, _index()
        self.query_text, self.screen, self.at, self.message = given.query, "list", 0, 0
        self.read()
        if given.chat:
            self.shown = [chat for chat in self.chats if chat["path"] == given.chat]
            if not self.shown:
                raise OSError(f"not in the index: {given.chat}")
            wanted = set(map(int, given.messages.split(",")))
            self.open_messages()
            self.rows = [row for row in self.rows if row[0] in wanted] + [[0, None, "", "(current)", None]]
            self.message = len(self.rows) - 1

    def read(self) -> None:
        self.chats = _chats(self.index)
        self.refresh(self.shown[self.at]["path"] if getattr(self, "shown", None) else None)

    def refresh(self, keep: str | None = None) -> None:
        self.given.query = self.query_text
        self.shown = _select(self.index, self.chats, self.given)
        self.at = next((at for at, chat in enumerate(self.shown) if chat["path"] == keep), 0)

    def open_messages(self) -> None:
        [(rows,)] = self.index.execute("SELECT rows FROM sessions WHERE path = ?", (self.shown[self.at]["path"],))
        self.rows, self.screen = json.loads(rows), "messages"
        self.message = max(0, len(self.rows) - 1)

    def move(self, delta: float) -> None:
        if self.screen == "messages":
            self.message = int(max(0, min(len(self.rows) - 1, self.message + delta)))
        else:
            self.at = int(max(0, min(len(self.shown) - 1, self.at + delta)))

    def press(self, key: Any) -> Any:
        from . import keys, picker

        if self.screen == "search":
            return picker.search_key(self, key)
        action, reading = keys.action_for(_LIST, key), self.screen == "messages"
        if action in picker.MOVES:
            self.move(picker.MOVES[action])
        elif action in ("first", "last"):
            self.move(-math.inf if action == "first" else math.inf)
        elif action in ("back", "quit") or (reading and action == "messages"):
            if reading and not self.given.chat:
                self.screen = "list"
            elif self.given.chat or action == "quit" or not self.query_text:
                return picker.CLOSED
            else:
                self.query_text = ""
                self.refresh(self.shown[self.at]["path"] if self.shown else None)
        elif action == "search" and not reading:
            self.screen = "search"
        elif action == "all" and not reading:
            self.given.all = not self.given.all
            self.refresh(self.shown[self.at]["path"] if self.shown else None)
        elif self.shown and action == "messages":
            self.open_messages()
        elif self.shown and (action == "choose" or (action == "resume" and reading and not self.given.chat)):
            if not reading or action == "resume":
                return self.choice("resume")
            if self.rows and self.rows[self.message][0]:
                return self.choice("branch", message=self.rows[self.message][0], message_id=self.rows[self.message][4])
            return picker.CLOSED if self.given.chat else None
        return None

    def choice(self, action: str, **more: Any) -> dict[str, Any]:
        chat = self.shown[self.at]
        jailed = any(part.startswith("-C") for part in chat.get("command", [])[1:])
        return {"action": action, "path": chat["path"], "cwd": chat.get("cwd"), "agent": chat.get("agent"),
                "jailed": jailed, **more}

    def title(self) -> list[tuple[str, str]]:
        if self.given.chat:
            text, keys = "REWIND  to before this message", "enter=go back, its text in the input  esc=close"
        elif self.screen == "messages":
            text, keys = "MESSAGES", "enter=branch here  r=resume at end  esc=back"
        else:
            text = f"SESSIONS  {len(self.shown)}{' · every kind' if self.given.all else ''}"
            keys = "enter=keep  esc=clear" if self.screen == "search" else "/=search  b=messages  a=all  esc=close"
        return [("class:title", f" {text}"), ("", "    "), ("class:keys", keys)]

    def subtitle(self) -> list[tuple[str, str]]:
        if self.screen == "search" or (self.query_text and self.screen == "list"):
            return [("bold", f" / {self.query_text}{'▏' if self.screen == 'search' else ''}")]
        return []

    def subtitle_height(self) -> int:
        return len(self.subtitle())

    def body(self) -> tuple[list[tuple[str, str]], int]:
        if self.screen == "messages":
            at, lines = self.message, [
                " ".join(f"{session_store.point_label(number)} {who:<10} | {heading}".split()) if number else heading
                for number, _, who, heading, *_ in self.rows]
        else:
            at, lines = self.at, []
            for chat in self.shown:
                when = time.strftime("%b %d %H:%M" if time.localtime(chat["active"])[0] == time.localtime()[0]
                                     else "%b %d %Y", time.localtime(chat["active"]))
                place = re.sub(f"^{re.escape(self.given.user_home)}(?=/|$)", "~", chat.get("cwd") or "-")
                about = " · ".join(filter(None, [chat["name"], "" if chat["kind"] == "shown" else chat["kind"],
                                                 chat.get("title"), *chat.get("preview", [])[:1]]))
                lines.append(f"{when:<12}  {(chat.get('agent') or '-')[:16]:<16}  {place[-28:]:<28} {chat['turns']:>5}  "
                             + " ".join(about.split()))
        return [("class:selected" if n == at else "", f"{'>' if n == at else ' '} {line}\n")
                for n, line in enumerate(lines)] or [("", "  Nothing here.")], at


def _pick(given: SimpleNamespace) -> dict[str, Any]:
    from prompt_toolkit.input import create_input
    from prompt_toolkit.output import create_output
    from prompt_toolkit.styles import Style

    from . import picker

    theme = json.loads(given.theme)
    style = Style.from_dict({"title": f"{theme.get('accent') or ''} bold", "keys": theme.get("ok") or "",
                             "selected": "reverse"})
    with open("/dev/tty", encoding="utf-8") as keys, open("/dev/tty", "w", encoding="utf-8") as screen:
        state, output = _Picker(given), create_output(screen)
        app = picker.list_application(state, style, input=create_input(keys), output=output)
        app.ttimeoutlen = 0.05

        def framed(mark: str, _app: Any) -> None:
            output.write_raw(f"\x1b[?2026{mark}")
            output.flush()

        app.before_render += partial(framed, "h")
        app.after_render += partial(framed, "l")

        def caught_up() -> None:
            asyncio.get_running_loop().remove_reader(0)
            state.read()
            app.invalidate()

        return app.run(pre_run=lambda: given.catching_up and asyncio.get_running_loop().add_reader(0, caught_up)
                       ) or {"action": "cancel"}


def main() -> int:
    mode, *words = sys.argv[1:]
    given = SimpleNamespace(home="", cwd=os.getcwd(), user_home=str(Path.home()), query="", sort="", settings="{}",
                            theme="{}", now=time.time(), chat="", messages="", all=False, catching_up=False)
    for flag in (left := iter(words)):
        name = flag.removeprefix("--").replace("-", "_")
        setattr(given, name, True if name in ("all", "catching_up") else next(left))
    try:
        given.now = float(given.now)
        paths.configure_home(given.home)
        settings.bind_live_settings(json.loads(given.settings))
        if mode == "query":
            index = _index()
            answer: Any = [{"path": chat["path"], "kind": chat["kind"]}
                           | ({} if chat["score"] is None else {"score": chat["score"]})
                           for chat in _select(index, _chats(index), given)]
        else:
            answer = {"stale": _stale, "list": _list, "pick": partial(_pick, given)}[mode]()
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"js-sessions: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(answer))
    return 0


if __name__ == "__main__":
    sys.exit(main())
