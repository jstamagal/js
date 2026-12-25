"""What was typed is not lost when a turn is stopped: the lines that wait run
next, and the text in the input line stays."""
from __future__ import annotations

import asyncio
import copy
import threading
import time
from dataclasses import replace

import pytest
from repl_driver import run_on_screen, thread_event, until
from turn_driver import reply

from js import pastes, repl, runtime, subagent_windows
from js.config import from_env
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return replace(from_env(), session_file=tmp_path / "session.jsonl")


class Turn:
    """A turn whose first reply calls a tool that blocks until ``release``;
    every later model call waits until ``answer`` is set, then says "ok".
    ``asked`` holds the messages of each call."""

    def __init__(self, monkeypatch) -> None:
        self.asked: list = []
        self.blocked, self.release = threading.Event(), threading.Event()
        self.answer = False
        registry = ToolRegistry((Tool("hold", "Hold.", self._hold, {}),), {})
        run_turn = runtime.run_turn_async

        async def turn(*args, **kwargs):
            await run_turn(*args, **{**kwargs, "tool_registry": registry})

        monkeypatch.setattr(runtime, "run_turn_async", turn)
        monkeypatch.setattr(runtime.model_client, "stream_model_async", self._model)

    def _hold(self) -> str:
        self.blocked.set()
        assert self.release.wait(10)
        return "held"

    async def _model(self, **kwargs):
        self.asked.append(copy.copy(kwargs["messages"]))
        if len(self.asked) == 1:
            return reply(("c1", "hold", "{}"))
        while not self.answer:
            await asyncio.sleep(0.01)
        return reply(text="ok")

    async def start(self, live) -> None:
        live._pipe.send_text("go\r")
        await thread_event(self.blocked, "the turn to reach the tool")


async def sent(live, *lines: str) -> None:
    for line in lines:
        live._pipe.send_text(f"{line}\r")
        waiting = live.session.turns.waiting
        await until(lambda line=line: any(item.message == line for item in waiting), f"{line!r} to wait")


def input_of(live):
    return live.app.current_buffer


@pytest.mark.parametrize("key", ["interrupt", "cancel_turn"])
@pytest.mark.parametrize("steer_mode", ["now", "batch", "one"])
def test_waiting_lines_run_next_and_the_text_being_typed_stays(monkeypatch, cfg, steer_mode, key):
    turn = Turn(monkeypatch)
    turn.answer = True

    async def script(live):
        live.session.state.settings["STEER_MODE"] = steer_mode
        await turn.start(live)
        await sent(live, "first", "second")
        live._pipe.send_text("half typed\x1b[D\x1b[D")
        await until(lambda: input_of(live).cursor_position == 8, "the keys to be read")
        live.press(key)
        turn.release.set()
        await live.idle()
        assert input_of(live).text == "half typed"
        assert input_of(live).document.text_after_cursor == "ed"
        input_of(live).reset()

    state = run_on_screen(monkeypatch, cfg, script)

    typed = "\n".join(m["content"] for m in state.messages if m["role"] == "user" and "interrupted" not in m["content"])
    assert typed == "go\nfirst\nsecond"
    assert repl.M.load_replay_messages(cfg.session_file) == state.messages


def test_a_large_paste_comes_back_as_its_label(monkeypatch, cfg):
    asked = threading.Event()
    pasted = "\n".join(f"pasted {n}" for n in range(30))

    async def model(**kwargs):
        asked.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)

    async def script(live):
        live._pipe.send_text(f"read this: \x1b[200~{pasted}\n\x1b[201~")
        await until(lambda: input_of(live).text.startswith("read this: "), "the paste")
        line = input_of(live).text
        live._pipe.send_text("\r")
        await thread_event(asked, "the model to be called")
        live.press("interrupt")
        await live.idle()
        assert input_of(live).text == line
        assert pastes.expand(line).strip() == f"read this: {pasted}"
        input_of(live).reset()

    run_on_screen(monkeypatch, cfg, script)


def test_a_draft_cleared_with_ctrl_c_is_in_the_history(monkeypatch, cfg):
    async def script(live):
        live._pipe.send_text("a draft")
        await until(lambda: input_of(live).text == "a draft", "the draft")
        live.press("interrupt")
        assert input_of(live).text == ""
        live._pipe.send_text("\x1b[A")
        await until(lambda: input_of(live).text == "a draft", "Up to bring it back")
        input_of(live).reset()

    run_on_screen(monkeypatch, cfg, script)


@pytest.mark.parametrize("then", ["a task ends", "a subagent asks"])
def test_what_had_come_for_the_agent_starts_no_turn_after_a_stop(monkeypatch, cfg, then):
    """A result and a message from before the stop wait for the owner's next
    line; the next task to end or a message sent later starts a turn."""
    turn, ended, came, woken = Turn(monkeypatch), [], [], []

    async def wake(turns):
        ended.clear(), came.clear()
        woken.append(True)

    monkeypatch.setattr(repl.task_jobs, "unread", lambda owner: list(ended))
    monkeypatch.setattr(repl.board, "wake_due", lambda seat, after=0.0: any(sent > after for sent in came))
    monkeypatch.setattr(repl.Turns, "_wake", wake)

    async def script(live):
        await turn.start(live)
        ended.append("t1"), came.append(time.time())
        live.press("interrupt")
        turn.release.set()
        await live.idle()
        live.session.turns.advance()
        await live.idle()
        assert not woken
        if then == "a task ends":
            live.session.turns.task_ended()
        else:
            came.append(time.time())
            live.session.turns.advance()
        await live.idle()
        assert woken

    run_on_screen(monkeypatch, cfg, script)


def test_closing_a_subagents_window_gives_its_queued_lines_back(monkeypatch, cfg):
    async def script(live):
        await live.enter("/window new")
        window = live.session.windows.on_screen()
        assert isinstance(window, subagent_windows.SubagentWindow)
        window.task = asyncio.create_task(asyncio.sleep(60))
        window.send("one")
        window.send("two")
        live._pipe.send_text("/window kill\r")
        await until(lambda: input_of(live).text == "one\ntwo", "the lines to come back")
        input_of(live).reset()

    run_on_screen(monkeypatch, cfg, script)
