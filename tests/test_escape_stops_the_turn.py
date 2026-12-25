"""Esc and Ctrl-C stop the turn that runs: what its tools had done stays, and
the model is told of the stop."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from repl_driver import run_on_screen, thread_event, until
from turn_driver import config, reply

from js import conversation, memory, picker, runtime, snippets
from js.config import from_env
from js.toolkit import shell, subagents, task_jobs
from js.toolkit.core import Tool, ToolContext
from js.toolkit.registry import ToolRegistry, _registry_from_tools

STOPPED = snippets.render("tool-stopped")


def run_and_stop(monkeypatch, tmp_path, registry: ToolRegistry, calls, blocked) -> list[dict]:
    """The messages of a turn whose first reply makes ``calls`` and that the
    owner stops once ``blocked()``."""
    messages = [{"role": "user", "content": "go"}]
    context = ToolContext(cwd=tmp_path)

    async def model(**kwargs):
        return reply(*calls)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    chat = conversation.Conversation(config(tmp_path), "system", registry=registry, context=context,
                                     telemetry=runtime.Telemetry(None), messages=messages)

    async def drive() -> None:
        turn = asyncio.create_task(chat.turn({"role": "user", "content": "go"}, suppress_output=True))
        while not blocked():
            assert not turn.done(), messages
            await asyncio.sleep(0.01)
        context.stops.interrupted = True
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 10)
        conversation.note_interrupted(chat, in_tool=True)

    asyncio.run(drive())
    return chat.messages


def results(messages: list[dict]) -> list[str]:
    """The result of every call; each call has one, and the note comes last."""
    calls = [call["id"] for m in messages for call in m.get("tool_calls") or ()]
    answered = [m for m in messages if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in answered] == calls
    assert messages[-1]["role"] == "user" and "interrupted" in messages[-1]["content"]
    assert memory.balance_orphaned_tool_calls(messages) == messages
    return [m["content"] for m in answered]


def test_the_command_dies_and_no_other_starts(monkeypatch, tmp_path):
    pid = tmp_path / "pid"
    first, second = results(run_and_stop(monkeypatch, tmp_path, _registry_from_tools(shell.tools()), [
        ("c1", "shell", json.dumps({"command": f"echo $$ > {pid}; exec sleep 60"})),
        ("c2", "shell", json.dumps({"command": f"touch {tmp_path}/second"})),
    ], lambda: pid.exists() and pid.read_text().strip()))

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    assert not (tmp_path / "second").exists()
    assert "137" in first and STOPPED in first
    assert second == STOPPED


def test_an_async_call_is_cancelled_and_a_call_that_had_finished_keeps_its_result(monkeypatch, tmp_path):
    entered, ended = threading.Event(), []

    async def probe(n, context=None):
        if n == 1:
            return "result 1"
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(n)

    registry = ToolRegistry((Tool("probe", "test", probe, {"n": {"type": "integer"}}),), {})
    messages = run_and_stop(monkeypatch, tmp_path, registry,
                            [("c1", "probe", '{"n":1}'), ("c2", "probe", '{"n":2}')], entered.is_set)

    assert ended == [2]
    assert results(messages) == ["result 1", STOPPED]


@pytest.mark.parametrize("key", ["cancel_turn", "interrupt"])
@pytest.mark.parametrize("draft", ["", "half typed"])
def test_a_turn_stopped_before_it_showed_anything_loses_no_text(monkeypatch, tmp_path, key, draft):
    """With an empty input line its message goes back there and is gone from
    the chat; with text in it both stay where they are."""
    entered = threading.Event()

    async def model(**kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def script(live):
        live._pipe.send_text("go\r")
        await thread_event(entered, "the model to be called")
        live.app.current_buffer.insert_text(draft)
        live.press(key)
        await live.idle()
        assert live.app.current_buffer.text == (draft or "go")
        live.app.current_buffer.reset()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    state = run_on_screen(monkeypatch, from_env(), script)
    assert [m["content"] for m in state.messages][:1] == (["go"] if draft else [])


@pytest.mark.parametrize("lines", [["slow"], ["first", "slow"]])
def test_quitting_does_not_end_what_another_window_runs_unasked(monkeypatch, tmp_path, lines):
    """The task its first line starts, and a turn typed after it."""
    entered, asked = threading.Event(), []

    async def model(**kwargs):
        if "slow" not in str(kwargs["messages"][-1]):
            return reply(text="done")
        entered.set()
        await asyncio.Event().wait()

    async def script(live):
        await live.enter("/window new")
        window = live.session.windows.on_screen()
        for line in lines:
            live._pipe.send_text(f"{line}\r")
            await until(entered.is_set if line == "slow" else window.ended_here, f"{line!r} to run")
        live.windows.switch(1)
        await live.session._on_quit()
        assert asked and live.session.state.running and window.busy()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(picker, "ask", lambda title, about, answers: asked.append(about))
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    run_on_screen(monkeypatch, from_env(), script)


def test_a_chat_that_is_not_saved_goes_back_to_the_message_picked(monkeypatch, tmp_path):
    async def model(**kwargs):
        return reply(text="done")

    picked: list[str] = []

    async def script(live):
        for line in ("one", "two", "three"):
            await live.enter(line)
        await live.session._on_rewind()  # Enter where the list opens
        await live.idle()
        assert len(live.session.state.messages) == 6
        picked.append("two")
        await live.session._on_rewind()
        await live.idle()
        assert live.app.current_buffer.text == "two"
        live.app.current_buffer.reset()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(picker, "ask", lambda title, about, answers, at=0: answers.index(*picked) if picked else at)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    state = run_on_screen(monkeypatch, replace(from_env(), session_file=Path(os.devnull)), script)
    assert [m["content"] for m in state.messages] == ["one", "done"]


@pytest.mark.parametrize("where", ["its window", "the main window"])
def test_the_main_agent_is_told_at_once_only_of_a_subagent_stopped_in_its_window(monkeypatch, tmp_path, where):
    """Of two, the other one done. Stopped from the main window, what they
    came to goes with the next message."""
    told = []

    async def model(**kwargs):
        last = str(kwargs["messages"][-1])
        if "slow" in last:
            await asyncio.Event().wait()
        if "quick" not in last:
            told.append(last)
        return reply(text="done")

    async def script(live):
        main = live.session.windows.parent_context()
        subagents.window_opener.set(live.session.windows.open)
        await subagents.task_async(tasks=["slow", "quick"], agent_id="look", background=True, context=main)
        [job] = task_jobs.jobs(main.task_owner)
        slow, quick = job.workers
        await until(lambda: slow.window and slow.started and not quick.running(), "one to run alone")
        if where == "its window":
            assert live.windows.view(slow.window).owner.cancel()
        else:
            live.session._on_idle_interrupt()
            await until(lambda: not job.running(), "the job to end")
            await live.idle()
            assert not told
            await live.enter("next")
        await until(lambda: told, "the main agent to be told")
        assert slow.answer() in told[0] and "ERROR" not in slow.answer()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    run_on_screen(monkeypatch, from_env(), script)
