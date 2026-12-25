"""A chat resumed after its process was killed finds the subagents it left
mid-turn in its own records (`task_records`), lists them and restarts them;
a chat open in a live process is not opened twice."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from js import config, memory, oslock, paths
from js.toolkit import subagents, task_jobs, task_records
from js.toolkit.core import ToolContext


def _line(record: dict) -> str:
    return json.dumps(record) + "\n"


def _start(ts: float, **extra) -> str:
    return _line({"kind": "session_metadata", "ts": ts, **extra})


def _task_call(call_id: str, ts: float, **args) -> str:
    call = {"id": call_id, "type": "function", "function": {"name": "task", "arguments": json.dumps(args)}}
    return _line({"kind": "message", "ts": ts, "message": {"role": "assistant", "content": "", "tool_calls": [call]}})


def _task_result(call_id: str, ts: float, text: str) -> str:
    return _line({"kind": "message", "ts": ts,
                  "message": {"role": "tool", "tool_call_id": call_id, "name": "task", "content": text}})


def _chat(tmp_path: Path, *lines: str) -> Path:
    chat = tmp_path / "chat"
    chat.mkdir()
    (chat / "session.jsonl").write_text("".join(lines))
    return chat / "session.jsonl"


def _worker_chat(session_file: Path, name: str, *starts: tuple[float, str | None]) -> Path:
    folder = session_file.parent / paths.AGENTS_DIR / name
    folder.mkdir(parents=True)
    (folder / "session.jsonl").write_text("".join(
        _start(ts, agent="subagents/do", mode="subagent", job_id=job) for ts, job in starts))
    return folder


STARTED = "task t1 started: 1 subagent of agent `subagents/do` (t1.1), running while you work.\nHANDLE t1 RUNNING"


def _left_running(tmp_path: Path, *after: str) -> Path:
    return _chat(tmp_path, _start(100.0),
                 _task_call("c1", 110.0, agent_id="do", tasks=["build the world"], labels=["world"]),
                 _task_result("c1", 110.5, STARTED), *after)


def test_a_started_subagent_with_no_result_is_interrupted_with_its_chat(tmp_path):
    session = _left_running(tmp_path)
    folder = _worker_chat(session, "subagents__do-01", (110.2, "t1.1"))
    [found] = task_records.interrupted(session)
    assert (found.handle, found.agent, found.label, found.folder, found.began, found.ran) == (
        "t1.1", "subagents/do", "world", folder, True, False)
    # Once its chat holds messages of that run, a restart continues them.
    with open(folder / "session.jsonl", "a") as stream:
        stream.write(json.dumps({"kind": "message", "ts": 110.3, "message": {"role": "user", "content": "go"}},
                                separators=(",", ":")) + "\n")
    assert task_records.interrupted(session)[0].ran


def test_a_line_typed_in_a_window_that_js_took_with_it_is_interrupted(tmp_path):
    session = _chat(tmp_path, _start(100.0))
    memory.append_event(session, "compaction", stage="failed", detail={"task": 1})
    for handle in ("t2.1", "t3.1"):
        memory.append_event(session, "task_typed", handle=handle, agent="subagents/do", label="world", task="go on",
                            model="m", reasoning="high", session_id="subagents__do-01")
    memory.append_event(session, "task_ended", handle="t2.1")
    folder = _worker_chat(session, "subagents__do-01")
    [found] = task_records.interrupted(session)
    assert (found.handle, found.task, found.folder, found.began) == ("t3.1", "go on", folder, False)
    # Its restart is cut off too, then goes on to its end.
    memory.append_event(session, "task_restarted", handle="t5.1", of="t3.1", session_id=str(folder))
    [found] = task_records.interrupted(session)
    assert (found.handle, found.task, found.folder) == ("t5.1", "go on", folder)
    memory.append_event(session, "task_ended", handle="t5.1")
    assert task_records.interrupted(session) == []


def test_a_waiting_run_whose_chat_went_on_since_is_not_interrupted(tmp_path):
    session = _chat(tmp_path, _start(100.0))
    memory.append_event(session, "task_typed", handle="t3.1", agent="subagents/do", label="world", task="go on",
                        session_id="subagents__do-01")
    _worker_chat(session, "subagents__do-01", (time.time(), "t4.1"))
    assert task_records.interrupted(session) == []


def test_a_byte_that_is_not_utf8_does_not_stop_the_resume(tmp_path):
    session = _left_running(tmp_path)
    folder = _worker_chat(session, "subagents__do-01", (110.2, "t1.1"))
    with open(session, "ab") as stream:
        stream.write(b'{"kind": "note", "text": "\xff"}\n')
    assert [found.folder for found in task_records.interrupted(session)] == [folder]


def test_a_result_reminder_settles_it(tmp_path):
    note = {"role": "user", "content": "<js-reminder>Background task t1 (agent `subagents/do`, 1 task) finished after 3s."}
    session = _left_running(tmp_path, _start(200.0), _line({"kind": "message", "ts": 120.0, "message": note}))
    _worker_chat(session, "subagents__do-01", (110.2, "t1.1"))
    assert task_records.interrupted(session) == []


def test_a_handle_reused_by_a_later_process_does_not_settle_it(tmp_path):
    later = _task_call("c2", 210.0, agent_id="do", tasks=["other"])
    note = {"role": "user", "content": "<js-reminder>Background task t1 (agent `subagents/do`, 1 task) finished after 3s."}
    session = _left_running(tmp_path, _start(200.0), later, _task_result("c2", 210.5, STARTED),
                            _line({"kind": "message", "ts": 220.0, "message": note}))
    _worker_chat(session, "subagents__do-01", (110.2, "t1.1"))
    _worker_chat(session, "subagents__do-02", (210.2, "t1.1"))
    [found] = task_records.interrupted(session)
    assert (found.run, found.folder.name) == (1, "subagents__do-01")


def test_a_chat_run_again_since_is_not_interrupted(tmp_path):
    session = _left_running(tmp_path)
    _worker_chat(session, "subagents__do-01", (110.2, "t1.1"), (300.0, "t2.1"))
    assert task_records.interrupted(session) == []


def test_resume_restarts_it_in_its_chat_and_kill_drops_it(tmp_path, monkeypatch):
    session = _left_running(tmp_path)
    folder = _worker_chat(session, "subagents__do-01", (110.2, "t1.1"))
    context = ToolContext()
    [worker] = task_records.adopt(session, context)
    listed = task_jobs.list_text(context.task_owner)
    assert worker.state == "interrupted" and worker.state in listed and "t1.1" in listed

    seen = {}

    def restart(workers, model, reasoning, context):
        seen["workers"] = workers
        return "restarted"

    monkeypatch.setattr(subagents, "_restart", restart)
    assert subagents.task(action="resume", handle="interrupted", context=context) == "restarted"
    assert seen["workers"] == [worker] and worker.session_file == folder / "session.jsonl"

    said = subagents.task(action="kill", handle="t1.1", context=context)
    # The chat's next resume reads the end of t1.1 out of this answer.
    assert task_records._WORKER_ENDED.match(said)[1] == "t1.1"
    assert task_jobs.interrupted_workers(context.task_owner) == []


def test_holders_names_another_process_that_holds_the_chat(tmp_path):
    chat = tmp_path / "chat"
    chat.mkdir()
    hold = ("import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY); "
            "fcntl.flock(fd, fcntl.LOCK_SH); print('held', flush=True); time.sleep(30)")
    other = subprocess.Popen([sys.executable, "-c", hold, str(chat)], stdout=subprocess.PIPE, text=True)
    try:
        assert other.stdout.readline().strip() == "held"
        with oslock.ChatHold(chat):
            assert oslock.holders(chat) == [other.pid]
    finally:
        other.kill()
        other.wait()
    time.sleep(0.05)
    assert oslock.holders(chat) == []


def test_a_compaction_log_names_its_chat(tmp_path):
    chat = paths.sessions_root() / "-p" / "repl-2026-12-03-10-00"
    (chat / paths.COMPACTIONS_DIR).mkdir(parents=True)
    log = chat / paths.COMPACTIONS_DIR / "2026-12-03-10-30-00.jsonl"
    log.write_text("{}\n")
    with pytest.raises(ValueError) as refused:
        config.resolve_session_file(chat.parent, str(log))
    assert str(chat / "session.jsonl") in str(refused.value)
