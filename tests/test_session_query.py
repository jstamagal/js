"""What the js-sessions binary lists, in order, for every part of the picker's
query grammar: a generated home of chats of every kind, in several
directories, over several days. `fixtures/session_queries.json` holds each
chat's kind and each query's list, with the hidden kinds and without, as a
second implementation of the rules gave them."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

import pytest

from js import paths, session_binary, session_index, session_store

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


EXPECTED = json.loads((Path(__file__).parent / "fixtures" / "session_queries.json").read_text(encoding="utf-8"))


@pytest.fixture(autouse=True, params=["js-sessions", "js.session_plain"])
def either(request, monkeypatch):
    """The binary, and the Python that answers where there is none."""
    if request.param == "js.session_plain":
        monkeypatch.setattr(session_binary, "command", lambda: [sys.executable, "-P", "-m", request.param])


def _rows(query: str, *more: str) -> list[dict]:
    return session_binary.run_json(["query", "--home", str(paths.home()), "--cwd", str(paths.user_home() / "proj"),
                                    "--user-home", str(paths.user_home()), "--query", query, "--now", repr(NOW), *more])


def _names(rows: list[dict]) -> list[str]:
    return [session_store.run_path(Path(row["path"])) for row in rows]


def test_every_query_lists_its_chats_in_order(home):
    for query, listed in EXPECTED["queries"].items():
        assert _names(_rows(query)) == listed["shown"], query
        assert _names(_rows(query, "--all")) == listed["all"], query


def test_every_chat_has_its_kind(home):
    rows = _rows("", "--all")
    assert dict(zip(_names(rows), (row["kind"] for row in rows), strict=True)) == EXPECTED["kinds"]


def test_the_hidden_kinds_setting_is_read(home):
    shown = _rows("", "--settings", json.dumps({"SESSION_HIDDEN_KINDS": ["empty", "subagent", "script"]}))
    assert {row["kind"] for row in shown} == {"shown", "quick"}
