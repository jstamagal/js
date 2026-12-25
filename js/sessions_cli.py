"""`js sessions`: the saved chats, listed, shown, renamed, and picked from.

js brings the session index up to date and the `js-sessions` binary
(`js.session_binary`) answers from it, with the picker's own query grammar and
order. `search` is the picker (`js.session_picker`); under the REPL
`repl_session_commands` opens it."""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

from . import (
    config,
    messages as msgs,
    paths,
    session_binary,
    session_catalog,
    session_index,
    session_picker,
    session_store,
    settings_file,
    text_layout,
    tool_binaries,
)

# How many chats the table shows. The line under it says how many more there are.
_SHOWN = 40
_TITLE_CELLS = 60


def parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js sessions", allow_abbrev=False, usage=msgs.SESSIONS_USAGE.words(),
                            description=msgs.SESSIONS_DESCRIPTION.words(), epilog=msgs.SESSIONS_EPILOG.words(),
                            formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("words", nargs="*", metavar="WORD", help=msgs.SESSIONS_OPT_WORD.words())
    p.add_argument("--json", action="store_true", help=msgs.SESSIONS_OPT_JSON.words())
    return p


def show_parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js sessions show", allow_abbrev=False,
                            description=msgs.SESSIONS_SHOW_DESCRIPTION.words())
    p.add_argument("name", metavar="NAME", help=msgs.SESSIONS_OPT_NAME.words())
    p.add_argument("--json", action="store_true", help=msgs.SESSIONS_SHOW_OPT_JSON.words())
    return p


def rename_parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js sessions rename", allow_abbrev=False,
                            description=msgs.SESSIONS_RENAME_DESCRIPTION.words())
    p.add_argument("name", metavar="NAME", help=msgs.SESSIONS_OPT_NAME.words())
    p.add_argument("title", nargs="+", metavar="TITLE", help=msgs.SESSIONS_RENAME_OPT_TITLE.words())
    return p


def search_parser() -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog="js sessions search", allow_abbrev=False,
                            description=msgs.SESSIONS_SEARCH_DESCRIPTION.words())
    p.add_argument("words", nargs="*", metavar="WORD", help=msgs.SESSIONS_OPT_WORD.words())
    return p


def subcommands() -> dict[str, argparse.ArgumentParser]:
    return {"search": search_parser(), "show": show_parser(), "rename": rename_parser()}


def main(argv: list[str]) -> int:
    word = argv[0] if argv else None
    try:
        if word == "search":
            return _search(" ".join(search_parser().parse_args(argv[1:]).words))
        if word == "show":
            args = show_parser().parse_args(argv[1:])
            return _show(args.name, as_json=args.json)
        if word == "rename":
            parsing = rename_parser()
            args = parsing.parse_args(argv[1:])
            title = " ".join(" ".join(args.title).split())
            if not title:
                parsing.error(msgs.SESSIONS_RENAME_EMPTY.text())
            return _rename(args.name, title)
        args = parser().parse_args(argv)
        return _list(" ".join(args.words), as_json=args.json)
    except (ValueError, OSError, sqlite3.Error, tool_binaries.NotBuilt, session_binary.Failed) as exc:
        msgs.warn(msgs.FAILED, error=msgs.of_error(exc))
        return 1


def _catalog() -> str:
    """Every chat as one JSON array, newest file first (`js-sessions list`,
    whose README names the fields)."""
    session_index.catch_up()
    return session_binary.run_text(["list", "--home", str(paths.home())])


def _picked(query: str) -> tuple[list[dict], Counter[str]]:
    """The rows of the chats a picker lists, in its order, and how many of
    each hidden kind it leaves out. A ``query`` looks at every chat."""
    rows = {row["path"]: row for row in json.loads(_catalog())}
    args = ["query", *session_picker.query_args(Path.cwd(), query)]
    every = session_binary.run_json([*args, "--all"])
    shown = every if query else session_binary.run_json(args)
    left_out = Counter(each["kind"] for each in every) - Counter(each["kind"] for each in shown)
    return [rows[each["path"]] for each in shown if each["path"] in rows], left_out


def _list(query: str, *, as_json: bool) -> int:
    if as_json:
        sys.stdout.write(_catalog() if not query else json.dumps(_picked(query)[0]) + "\n")
        return 0
    rows, left_out = _picked(query)
    code = _print_table(rows, query)
    if left_out:
        msgs.say(msgs.SESSIONS_LEFT_OUT, counts=", ".join(f"{count} {kind}" for kind, count in left_out.items()),
                 commands=", ".join(f"js sessions mode:{kind}" for kind in left_out))
    return code


def _print_table(rows: list[dict], query: str) -> int:
    if not rows:
        msgs.warn(msgs.SESSIONS_NONE_MATCH if query else msgs.SESSIONS_NONE, query=query)
        return 1 if query else 0
    table = [tuple(head.words() for head in (
        msgs.SESSIONS_HEAD_LAST, msgs.SESSIONS_HEAD_TURNS, msgs.SESSIONS_HEAD_AGENT, msgs.SESSIONS_HEAD_DIR,
        msgs.SESSIONS_HEAD_NAME, msgs.SESSIONS_HEAD_TITLE))]
    table += [(_when(row), str(row["user_turns"]), row["agent"] or "-", _directory(row), row["name"],
               text_layout.elide(row["title"] or "", _TITLE_CELLS)) for row in rows[:_SHOWN]]
    widths = [max(text_layout.cells(row[at]) for row in table) for at in range(len(table[0]))]
    for row in table:
        print("  ".join(cell + " " * (width - text_layout.cells(cell))
                        for cell, width in zip(row, widths, strict=True)).rstrip())
    if len(rows) > _SHOWN:
        msgs.say(msgs.SESSIONS_MORE, count=len(rows) - _SHOWN)
    return 0


def _when(row: dict) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(row["mtime"]))


def _directory(row: dict) -> str:
    return settings_file.shown(Path(row["cwd"])) if row["cwd"] else "-"


def _file(name: str) -> Path:
    """The chat ``name`` as `--session NAME` finds it."""
    return config.locate_session_file(session_store.project_folder(Path.cwd()), name, start=Path.cwd())


def _show(name: str, *, as_json: bool) -> int:
    path = _file(name).resolve()
    row = next((row for row in json.loads(_catalog()) if Path(row["path"]) == path), None)
    if row is None:
        msgs.warn(msgs.SESSIONS_NONE_MATCH, query=name)
        return 1
    if as_json:
        print(json.dumps(row))
        return 0
    transcript = path.with_name(paths.TEXT_FILE)
    rows = [
        (msgs.SESSIONS_HEAD_TITLE, row["title"]),
        (msgs.SESSIONS_HEAD_AGENT, row["agent"]),
        (msgs.SESSIONS_HEAD_MODEL, (session_catalog.last_stamp(path) or {}).get("model") or row["model"]),
        (msgs.SESSIONS_HEAD_MODE, row["mode"]),
        (msgs.SESSIONS_HEAD_DIR, _directory(row)),
        (msgs.SESSIONS_HEAD_TURNS, str(row["user_turns"])),
        (msgs.SESSIONS_HEAD_LAST, _when(row)),
        (msgs.SESSIONS_HEAD_FILE, str(path)),
        *([(msgs.SESSIONS_HEAD_TRANSCRIPT, str(transcript))] if transcript.is_file() else []),
    ]
    print(row["name"])
    width = max(len(label.words()) for label, _value in rows)
    for label, value in rows:
        print(f"{label.words().ljust(width)}  {value or '-'}")
    for state, said in ((row["in_flight"], msgs.SESSIONS_OPEN_NOW), (row["archived"], msgs.SESSIONS_ROTATED)):
        if state:
            msgs.say(said)
    return 0


def _rename(name: str, title: str) -> int:
    path = _file(name)
    session_store.restore_rotated(path)
    session_catalog.append_title(path, title)
    msgs.say(msgs.SESSION_TITLED, title=title)
    return 0


def _search(query: str) -> int:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        msgs.warn(msgs.SESSIONS_NEEDS_TERMINAL)
        return 2
    choice = session_picker.pick_session(Path.cwd(), query)
    if choice is None:
        return 0
    from . import repl

    repl.exec_session(session_picker.session_target(choice))
    return 0
