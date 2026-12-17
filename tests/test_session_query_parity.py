"""The js-sessions binary lists what the Python reference rules
(`js.session_query`) list, in the same order, for the same queries: a
generated home of chats of every kind, in several directories, over several
days, searched and filtered with every part of the grammar."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from js import paths, session_binary, session_index, session_query as Q, session_store

NOW = datetime(2026, 9, 29, 12, 0).timestamp()
WORDS = ("zebra crossing", "motherboard died", "niri compositor", "exact phrase here", "qwen tuning",
         "picker speed", "nothing special")


def _ts(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 9, day, hour, minute).timestamp()


def _record(stream, record: dict) -> None:
    stream.write(json.dumps(record) + "\n")


def _chat(path: Path, *, cwd: Path, agent: str, mode: str, start: float, turns: int, words: str,
          replied: bool = True, calls: int = 0, reply_length: int = 2000, model: str = "deepseek-v4-flash",
          parent: Path | None = None) -> None:
    """A chat written as js writes one: a start record, then `turns` user
    messages, each answered (or not), with `calls` tool calls in the first."""
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = start
    with path.open("w", encoding="utf-8") as stream:
        start_record = {"kind": "session_metadata", "version": 3, "ts": ts, "cwd": str(cwd), "agent": agent,
                        "model": model, "mode": mode}
        if parent is not None:
            start_record["parent_session"] = session_store.link_name(parent)
        _record(stream, start_record)
        stamp = {"model": model, "provider": "test"}
        for turn in range(turns):
            ts += 600
            _record(stream, {"kind": "message", "version": 1, "ts": ts,
                             "message": {"role": "user", "content": f"{words} turn {turn}"}})
            for call in range(calls if turn == 0 else 0):
                ts += 10
                _record(stream, {"kind": "message", "version": 1, "ts": ts, "stamp": stamp, "message": {
                    "role": "assistant", "content": "looking", "tool_calls": [
                        {"id": f"c{call}", "type": "function",
                         "function": {"name": "shell", "arguments": json.dumps({"command": "ls"})}}]}})
                _record(stream, {"kind": "message", "version": 1, "ts": ts + 1,
                                 "message": {"role": "tool", "tool_call_id": f"c{call}", "content": "ok\n[exit 0, 0.1s]"}})
            if replied:
                ts += 60
                _record(stream, {"kind": "message", "version": 1, "ts": ts, "stamp": stamp, "message": {
                    "role": "assistant", "content": ("reply " * reply_length)[:reply_length]}})


@pytest.fixture
def home(tmp_path):
    user = paths.user_home()
    project = user / "proj"
    places = [project, project / "sub", project / "sub" / "deep", user / "other", user]
    for place in places:
        place.mkdir(parents=True, exist_ok=True)
    number = 0
    agents = ("defaultagent", "research", "subagents/coder", "none")
    modes = ("repl", "-p", "pipe", "repl", "commit")
    for day in range(20, 30):
        for hour in (1, 9, 15, 23):
            number += 1
            cwd = places[number % len(places)]
            folder = session_store.folder_for(cwd)
            kind = ("repl", "prompt", "pipe", "task")[number % 4]
            name = f"{kind}-2026-09-{day:02d}-{hour:02d}-{number % 60:02d}" if number % 7 else f"named-{number}"
            path = folder / name / "session.jsonl"
            _chat(path, cwd=cwd, agent=agents[number % len(agents)], mode=modes[number % len(modes)],
                  start=_ts(day, hour, number % 60), turns=1 + number % 6, words=WORDS[number % len(WORDS)],
                  replied=number % 5 != 1, calls=number % 4, reply_length=(300, 2000)[number % 2],
                  model=("deepseek-v4-flash", "qwen/qwen3-coder")[number % 3 == 0])
            if number % 3 == 0:
                run = path.parent / "agents" / f"explore-{number:02d}" / "session.jsonl"
                _chat(run, cwd=cwd, agent="explore", mode="subagent", start=_ts(day, hour, 30), turns=2,
                      words="subagent zebra report", parent=path)
    session_index.catch_up()
    return paths.home()


def _python(query: str, show_all: bool, cwd: str) -> list[str]:
    parsed = Q.parse_query(query, now=NOW, home=str(paths.user_home()), cwd=cwd)
    expression = Q.fts_expression(parsed)
    with closing(sqlite3.connect(session_index.db_path())) as connection:
        sessions = [Q.Session.from_summary({**json.loads(info), "path": path, "mtime": mtime_ns / 1e9})
                    for path, mtime_ns, info in connection.execute(
                        "SELECT path, mtime_ns, info FROM sessions ORDER BY id")]
        scores = None
        if expression is not None:
            try:
                scores = dict(connection.execute(
                    "SELECT sessions.path, bm25(docs) FROM docs JOIN sessions ON sessions.id = docs.rowid "
                    "WHERE docs MATCH ?", (expression,)))
            except sqlite3.OperationalError:
                scores = {}
    return [session.path for session in Q.select(sessions, parsed, show_all=show_all, scores=scores)]


def _binary(query: str, show_all: bool, cwd: str) -> list[str]:
    args = ["query", "--home", str(paths.home()), "--cwd", cwd, "--user-home", str(paths.user_home()),
            "--query", query, "--now", repr(NOW)]
    rows = session_binary.run_json([*args, "--all"] if show_all else args)
    return [row["path"] for row in rows]


QUERIES = ["", "zebra", "zeb", "z", "Z", "motherboard died", "mother di", '"exact phrase"', '"phrase exact"',
           ">3", "<2", ">=2,<=4", "=1", "today", "yesterday", "week", "2026", "2026-09", "2026-09-28",
           "2026-08", "today:zebra", "agent:research", "agent:*coder*", "agent:none", "dir:~/proj",
           "dir:~/proj/*", "dir:~/proj/**", "dir:.", "dir:sub/*", "mode:-p", "mode:p", "mode:quick",
           "mode:empty", "mode:subagent", "mode:script", "mode:commit", "model:*qwen*", "model:DEEPSEEK*",
           "zebra >2", "niri agent:default*", "nothing-matches-this", '"unbalanced', "AND", "it\"s",
           "week mode:repl picker"]


@pytest.mark.parametrize("show_all", [False, True])
def test_the_binary_lists_what_the_python_rules_list(home, show_all):
    cwd = str(paths.user_home() / "proj")
    compared = 0
    for query in QUERIES:
        expected = _python(query, show_all, cwd)
        assert _binary(query, show_all, cwd) == expected, query
        compared += bool(expected)
    # Most queries list something: the comparison is not of empty lists.
    assert compared > len(QUERIES) * 2 // 3
