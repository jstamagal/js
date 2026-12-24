"""Esc stops the tool that runs and its turn goes on; pressed again, or with
no tool running, it stops the turn."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from types import SimpleNamespace

import pytest
from repl_driver import run_async, run_on_screen, thread_event, within
from turn_driver import config, reply

from js import messages as msgs, runtime, snippets
from js.config import from_env
from js.toolkit import shell
from js.toolkit.core import Tool, ToolContext
from js.toolkit.registry import ToolRegistry, _registry_from_tools

STOPPED = snippets.render("tool-stopped")


def run_and_stop(monkeypatch, tmp_path, registry: ToolRegistry, calls, blocked) -> list[dict]:
    """The messages of a turn whose first reply makes ``calls``, its tools
    stopped once ``blocked()``; the model then answers "carried on"."""
    messages = [{"role": "user", "content": "go"}]
    context = ToolContext(cwd=tmp_path)

    def model(**kwargs):
        return reply(*calls) if kwargs["messages"][-1].role == "user" else reply(text="carried on")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)

    async def drive() -> None:
        turn = asyncio.create_task(runtime.run_turn_async(
            config(tmp_path), "system", messages, runtime.Telemetry(None),
            tool_registry=registry, tool_context=context, suppress_output=True))
        while not blocked():
            assert not turn.done(), messages
            await asyncio.sleep(0.01)
        assert context.stop_tools(2)
        # Asked for again at once, it is the turn that is to stop.
        assert not context.stop_tools(2)
        await asyncio.wait_for(turn, 10)

    asyncio.run(drive())
    return messages


def test_the_command_dies_and_the_model_is_told_and_carries_on(monkeypatch, tmp_path):
    pid = tmp_path / "pid"
    messages = run_and_stop(monkeypatch, tmp_path, _registry_from_tools(shell.tools()), [
        ("c1", "shell", json.dumps({"command": f"echo $$ > {pid}; exec sleep 60"})),
        ("c2", "shell", json.dumps({"command": f"touch {tmp_path}/second"})),
    ], lambda: pid.exists() and pid.read_text().strip())

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    assert not (tmp_path / "second").exists()
    first, second = [m["content"] for m in messages if m["role"] == "tool"]
    assert "137" in first and STOPPED in first
    assert second == STOPPED
    assert messages[-1]["content"] == "carried on"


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
    assert [m["content"] for m in messages if m["role"] == "tool"] == ["result 1", STOPPED]
    assert messages[-1]["content"] == "carried on"


@pytest.fixture
def holding(monkeypatch, tmp_path):
    """A turn whose first reply calls a tool that blocks until ``release``."""
    turn = SimpleNamespace(asked=[], entered=threading.Event(), release=threading.Event())

    def hold() -> str:
        turn.entered.set()
        assert turn.release.wait(10)
        return "held"

    registry = ToolRegistry((Tool("hold", "Hold.", hold, {}),), {})
    run_turn = runtime.run_turn_async

    async def run(*args, **kwargs):
        await run_turn(*args, **{**kwargs, "tool_registry": registry})

    def model(**kwargs):
        turn.asked.append(kwargs)
        return reply(("c1", "hold", "{}")) if len(turn.asked) == 1 else reply(text="carried on")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime, "run_turn_async", run)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    return turn


@pytest.mark.parametrize("presses, model_calls", [(1, 2), (2, 1)])
def test_one_escape_leaves_the_turn_alive_and_two_stop_it(monkeypatch, holding, presses, model_calls):
    async def script(live):
        live._pipe.send_text("go\r")
        await thread_event(holding.entered, "the turn to reach the tool")
        for _ in range(presses):
            live.press("cancel_turn")
        holding.release.set()
        await live.idle()

    run_on_screen(monkeypatch, from_env(), script)
    assert len(holding.asked) == model_calls


@pytest.mark.parametrize("scrolled", [False, True])
def test_every_press_shows_at_once(monkeypatch, holding, scrolled):
    """Scrolling up does not hide it."""
    async def script(live):
        live._pipe.send_text("go\r")
        await thread_event(holding.entered, "the turn to reach the tool")
        if scrolled:
            live.scrollback.append("".join(f"line {n}\n" for n in range(200)))
            live.paint()
            live.press("scroll_up")
        for action, said in (
                ("cancel_turn", [msgs.TOOL_STOPPING.words(tool="hold", key="Esc")]),
                ("cancel_turn", [msgs.TURN_STOPPING.words()]),
                ("cancel_turn", [msgs.TURN_STILL_STOPPING_TOOL.words(tool="hold")]),
                ("interrupt", [msgs.TURN_STILL_STOPPING_TOOL.words(tool="hold"), msgs.EXIT_ARMED.words(key="Ctrl-C")])):
            live.press(action)
            screen = "\n".join(live.screen_rows())
            assert all(words in screen for words in said), screen
        holding.release.set()
        await live.idle()
        live.press("cancel_turn")
        assert msgs.NO_TURN_TO_CANCEL.words() in "\n".join(live.screen_rows())

    run_on_screen(monkeypatch, from_env(), script)


def test_an_escape_while_the_model_answers_stops_the_turn(monkeypatch, tmp_path):
    parts: dict = {}
    ended, entered = [], None

    async def model(**kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            ended.append(True)

    async def script(on_line):
        nonlocal entered
        entered = asyncio.Event()
        await on_line("go")
        await within(entered.wait(), "the model to be called")
        parts["on_escape"]()

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    run_async(monkeypatch, from_env(), script, screen_parts=parts)
    assert ended == [True]
