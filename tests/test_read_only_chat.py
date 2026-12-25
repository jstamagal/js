"""A chat a REPL has open is resumed read-only: the run loads its history as a
resume does and works in a copy in the scratch directory. One that another run
holds is opened so by the REPL alone, and refused to any other run that would
save to it. Nothing either does reaches the held chat's directory."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from repl_driver import record_turns, type_into_js
from turn_driver import js, reply

from js import (
    memory,
    messages as msgs,
    paths,
    runtime,
    session_catalog,
    session_store,
)
from js.config import resolve_session_file


@pytest.fixture(autouse=True)
def fresh_tool_context(monkeypatch, tmp_path):
    from js.toolkit.core import ToolContext

    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", ToolContext(cwd=tmp_path))


def _hold(chat: Path) -> subprocess.Popen:
    """Another process holding ``chat`` shared, as a js in that chat does."""
    hold = ("import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY); "
            "fcntl.flock(fd, fcntl.LOCK_SH); print('held', flush=True); time.sleep(60)")
    other = subprocess.Popen([sys.executable, "-c", hold, str(chat)], stdout=subprocess.PIPE, text=True)
    assert other.stdout.readline().strip() == "held"
    return other


def _release(other: subprocess.Popen) -> None:
    other.kill()
    other.wait()
    other.stdout.close()


def _tree(chat: Path) -> dict[str, tuple]:
    """Every entry under ``chat``: a file's sha256, size and mtime, a
    directory's mtime."""
    found = {}
    for path in sorted(chat.rglob("*")):
        info = path.lstat()
        if path.is_dir():
            found[str(path.relative_to(chat))] = ("dir", info.st_mtime_ns)
        else:
            found[str(path.relative_to(chat))] = (hashlib.sha256(path.read_bytes()).hexdigest(),
                                                  info.st_size, info.st_mtime_ns)
    found["."] = ("dir", chat.stat().st_mtime_ns)
    return found


def _without_ids(value):
    """``value`` without the `id` keys the SDK makes up for each message and part."""
    if isinstance(value, dict):
        return {key: _without_ids(item) for key, item in value.items() if key != "id"}
    if isinstance(value, list):
        return [_without_ids(item) for item in value]
    return value


def _sent(kwargs: dict) -> list[str]:
    """What one model call was sent, one JSON text per message."""
    return [json.dumps(_without_ids(message.model_dump(mode="json")), sort_keys=True)
            for message in kwargs["messages"]]


def _scripted(monkeypatch, *replies):
    """The model answers ``replies`` in turn; each call's messages are kept."""
    calls: list[list[str]] = []
    queue = list(replies)

    def model(**kwargs):
        calls.append(_sent(kwargs))
        answer = queue.pop(0)
        # The answer streams as a provider's does, so --debug shows it live.
        if answer.text and kwargs.get("on_text") is not None:
            kwargs["on_text"](answer.text)
        return answer

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    return calls


def _started_chat(monkeypatch, tmp_path) -> Path:
    """A saved chat `held` with one exchange: its session file."""
    monkeypatch.chdir(tmp_path)
    _scripted(monkeypatch, reply(text="ok"))
    assert js(monkeypatch, "--session", "held", "-p", "Remember PELICAN.") == 0
    return resolve_session_file(session_store.project_folder(tmp_path), "held")


def _copies() -> list[Path]:
    return sorted(paths.tmp_root().glob("*/held/session.jsonl"))


def test_a_held_chat_resumes_read_only_in_prompt_mode_and_writes_nothing_to_it(monkeypatch, tmp_path, capsys):
    session = _started_chat(monkeypatch, tmp_path)
    session_catalog.record_session_start(session, cwd=tmp_path, mode="repl")
    chat = session.parent
    capsys.readouterr()
    shell = ("c1", "shell", json.dumps({"command": "seq 1 300000"}))
    other = _hold(chat)
    try:
        before = _tree(chat)
        calls = _scripted(monkeypatch, reply(shell), reply(text="PELICAN"))
        assert js(monkeypatch, "--debug", "--session", "held", "-p", "Which word?") == 0
        assert _tree(chat) == before
    finally:
        _release(other)
    shown = capsys.readouterr()
    err = shown.err
    # --debug streams the run to the terminal and the answer is on stdout, as for
    # a chat of its own.
    assert "PELICAN" in shown.out
    # Said once, in place of the refusal; no Continue line offers the chat.
    assert err.count(msgs.CHAT_READ_ONLY.text(pid=other.pid, path=chat)) == 1
    assert msgs.CHAT_OPEN_ELSEWHERE.text(pid=other.pid, path=chat) not in err
    assert msgs.CONTINUE_HINT.text(command="") not in err
    # The model got the chat's history, then the new prompt.
    assert any("Remember PELICAN." in message for message in calls[0])
    # The turn, its spilled result and its logs are in the copy.
    [copy] = _copies()
    assert [m["content"] for m in memory.load_replay_messages(copy)][-1] == "PELICAN"
    assert list((copy.parent / paths.TOOL_RESULTS_DIR).iterdir())
    assert not (chat / paths.TOOL_RESULTS_DIR).exists()
    assert [m["content"] for m in memory.load_replay_messages(session)] == ["Remember PELICAN.", "ok"]

    # A resume once nothing holds the chat sends the model the same history.
    resumed = _scripted(monkeypatch, reply(shell), reply(text="PELICAN"))
    assert js(monkeypatch, "--session", "held", "-p", "Which word?") == 0
    assert resumed[0] == calls[0]
    assert msgs.CONTINUE_HINT.text(command="") in capsys.readouterr().err


@pytest.mark.parametrize("flag", ["--json", "--json-stream"])
def test_a_held_chat_resumes_read_only_under_json_and_writes_nothing_to_it(monkeypatch, tmp_path, capsys, flag):
    session = _started_chat(monkeypatch, tmp_path)
    session_catalog.record_session_start(session, cwd=tmp_path, mode="repl")
    chat = session.parent
    capsys.readouterr()
    other = _hold(chat)
    try:
        before = _tree(chat)
        calls = _scripted(monkeypatch, reply(text="PELICAN"))
        assert js(monkeypatch, "--session", "held", "-p", "Which word?", flag) == 0
        assert _tree(chat) == before
    finally:
        _release(other)
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines() if line.strip()]
    final = lines[-1]
    # The answer is in the result; no session id offers a chat this run did not save to.
    assert "PELICAN" in json.dumps(final)
    assert not final.get("session_id") and str(chat) not in out
    assert any("Remember PELICAN." in message for message in calls[0])
    [copy] = _copies()
    assert [m["content"] for m in memory.load_replay_messages(copy)][-1] == "PELICAN"
    assert [m["content"] for m in memory.load_replay_messages(session)] == ["Remember PELICAN.", "ok"]


@pytest.mark.parametrize("argv", [
    ["--session", "held", "-p", "Which word?"], ["--session", "held", "-p", "Which word?", "--json"],
    ["--session", "held", "-p", "Which word?", "--json-stream"], ["--compact", "held"]])
def test_a_chat_a_run_holds_is_refused_before_a_model_is_called(monkeypatch, tmp_path, capsys, argv):
    session = _started_chat(monkeypatch, tmp_path)
    chat = session.parent
    calls = _scripted(monkeypatch)
    other = _hold(chat)
    try:
        before = _tree(chat)
        try:
            code = js(monkeypatch, *argv)
        except SystemExit as refused:
            code = refused.code
        assert code == 2 and _tree(chat) == before
    finally:
        _release(other)
    assert msgs.CHAT_OPEN_ELSEWHERE.text(pid=other.pid, path=chat) in capsys.readouterr().err
    assert calls == [] and _copies() == []


def test_a_run_that_saves_nothing_reads_a_held_chat(monkeypatch, tmp_path):
    session = _started_chat(monkeypatch, tmp_path)
    other = _hold(session.parent)
    try:
        before = _tree(session.parent)
        calls = _scripted(monkeypatch, reply(text="PELICAN"))
        assert js(monkeypatch, "--no-save", "--session", "held", "-p", "Which word?") == 0
        assert _tree(session.parent) == before
    finally:
        _release(other)
    assert any("Remember PELICAN." in message for message in calls[0])


@pytest.mark.parametrize("proc", ["readable", "unreadable"])
def test_of_several_processes_that_open_a_chat_at_once_one_gets_it(tmp_path, proc):
    code = ("import sys, time\nfrom pathlib import Path\nfrom js import oslock, session_catalog\n"
            "if sys.argv[2] == 'unreadable': oslock.holders = lambda path: []\n"
            "print('ready', flush=True); sys.stdin.readline()\n"
            "hold = session_catalog.acquire_session(Path(sys.argv[1]))\n"
            "print('got it', flush=True); sys.stdin.readline()\n")
    each = [subprocess.Popen([sys.executable, "-c", code, str(tmp_path / "chat" / "session.jsonl"), proc],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            for _ in range(3)]
    for process in each:
        assert process.stdout.readline() == "ready\n"
    for process in each:
        process.stdin.write("go\n")
        process.stdin.flush()
    said = [process.stdout.readline() for process in each]
    for process in each:
        process.communicate("done\n" if process.poll() is None else None)
    assert sorted(said) == ["", "", "got it\n"]
    assert sorted(process.returncode for process in each) == [0, 2, 2]


def test_a_held_chat_resumes_read_only_in_the_repl_and_writes_nothing_to_it(monkeypatch, tmp_path, capsys):
    session = _started_chat(monkeypatch, tmp_path)
    chat = session.parent
    capsys.readouterr()
    turns = record_turns(monkeypatch)
    other = _hold(chat)
    try:
        before = _tree(chat)
        assert type_into_js(monkeypatch, ["Which word?"], "--session", "held") == 0
        assert _tree(chat) == before
    finally:
        _release(other)
    [turn] = turns
    assert [m.get("content") for m in turn.messages][:2] == ["Remember PELICAN.", "ok"]
    assert turn.messages[2]["content"].startswith("Which word?")
    [copy] = _copies()
    assert turn.cfg.session_file == copy
    assert session_catalog.read_only(copy) == session_catalog.ReadOnly(session.resolve(), other.pid)
    shown = capsys.readouterr().out
    assert shown.count(msgs.CHAT_READ_ONLY.text(pid=other.pid, path=session.resolve().parent)) == 1
    assert msgs.RESUME_HINT.text(command="") not in shown


def test_a_change_of_agent_in_a_read_only_chat_stays_in_its_copy(monkeypatch, tmp_path):
    coder = paths.global_agents_dir() / "coder"
    coder.mkdir(parents=True)
    (coder / "01-prompt.md").write_text("CODER\n", encoding="utf-8")
    session = _started_chat(monkeypatch, tmp_path)
    _scripted(monkeypatch, reply(text="ok"))
    monkeypatch.setattr(session_catalog, "run_from_a_shell", lambda: True)
    assert js(monkeypatch, "--agent", "coder", "--session", "coders", "-p", "hello") == 0
    latest = session_catalog.last_typed("coder")
    assert latest is not None
    record_turns(monkeypatch)
    other = _hold(session.parent)
    try:
        before = _tree(session.parent)
        assert type_into_js(monkeypatch, ["/agent coder", "Which word?"], "--session", "held") == 0
        assert _tree(session.parent) == before
    finally:
        _release(other)
    [copy] = _copies()
    assert session_catalog.last_agent(copy) == "coder"
    # What `--agent coder --last` opens: the copy is thrown away.
    assert session_catalog.last_typed("coder") == latest


def test_a_chat_no_other_process_holds_resumes_in_place(monkeypatch, tmp_path, capsys):
    session = _started_chat(monkeypatch, tmp_path)
    capsys.readouterr()
    _scripted(monkeypatch, reply(text="again"))
    assert js(monkeypatch, "--session", "held", "-p", "Once more.") == 0
    # The Continue line, which a read-only run does not show.
    assert msgs.CONTINUE_HINT.text(command="") in capsys.readouterr().err
    assert _copies() == []
    assert [m["content"] for m in memory.load_replay_messages(session)][-1] == "again"


def test_a_read_only_copy_carries_what_a_resume_reads(tmp_path):
    chat = paths.sessions_root() / "-proj" / "repl-2026-12-17-10-00"
    session = chat / paths.SESSION_FILE
    memory.append_message(session, {"role": "user", "content": f"see {paths.CHAT_TOKEN}/plans/plan.md"})
    for name, text in ((paths.WORKSPACE_FILE, "home/a/b\n"), (paths.READS_FILE, "{}"), ("plans/plan.md", "plan"), ("tool-results/r.txt", "big"),
                       ("screen.log", "log"), ("agents/a-01/session.jsonl", "")):
        (chat / name).parent.mkdir(parents=True, exist_ok=True)
        (chat / name).write_text(text)

    copy = session_catalog.open_read_only(session, 4242)

    assert copy.parent.name == chat.name and copy.parent.parent.parent == paths.tmp_root()
    assert session_catalog.read_only(copy) == session_catalog.ReadOnly(session.resolve(), 4242)
    carried = {str(p.relative_to(copy.parent)) for p in copy.parent.rglob("*") if p.is_file()}
    assert carried == {paths.SESSION_FILE, paths.WORKSPACE_FILE, paths.READS_FILE,
                       "plans/plan.md", "tool-results/r.txt"}
    # Every file is a copy of its own: writing to it, in place or appending,
    # leaves the chat as it was.
    for name in (paths.SESSION_FILE, paths.WORKSPACE_FILE, paths.READS_FILE, "plans/plan.md",
                 "tool-results/r.txt"):
        assert not os.path.samefile(chat / name, copy.parent / name)
    with open(copy.parent / "tool-results/r.txt", "r+") as stream:
        stream.write("XXX")
    assert (chat / "tool-results/r.txt").read_text() == "big"
    held = session.read_bytes()
    memory.append_message(copy, {"role": "assistant", "content": "in the copy"})
    assert session.read_bytes() == held
    assert session_catalog.read_only(session) is None
