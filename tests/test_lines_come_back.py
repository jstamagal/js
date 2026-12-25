"""Stopping gives back what was typed: the lines no turn took, or that the
model had not answered, go ahead of the text in the input line."""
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


@pytest.mark.parametrize("steer_mode", ["now", "batch", "one"])
def test_waiting_lines_go_ahead_of_the_text_being_typed(monkeypatch, cfg, steer_mode):
    turn = Turn(monkeypatch)

    async def script(live):
        live.session.state.settings["STEER_MODE"] = steer_mode
        await turn.start(live)
        await sent(live, "first", "second")
        live._pipe.send_text("half typed\x1b[D\x1b[D")
        await until(lambda: input_of(live).cursor_position == 8, "the keys to be read")
        live.press("interrupt")
        assert input_of(live).text == "first\nsecond\nhalf typed"
        assert input_of(live).document.text_after_cursor == "ed"
        turn.release.set()
        await live.idle()
        input_of(live).reset()

    state = run_on_screen(monkeypatch, cfg, script)

    assert len(turn.asked) == 1
    assert [m["content"] for m in state.messages if m["role"] == "user"] == ["go"]


@pytest.mark.parametrize("answered", [False, True])
def test_a_line_the_turn_took_comes_back_until_the_model_answers_it(monkeypatch, cfg, answered):
    """Esc stops the tool, the turn takes the line, and Esc again stops it."""
    turn = Turn(monkeypatch)

    async def script(live):
        await turn.start(live)
        await sent(live, "do this instead")
        live.press("cancel_turn")
        turn.release.set()
        await until(lambda: len(turn.asked) == 2, "the model to be asked again")
        assert "do this instead" in str(turn.asked[1][-1].parts)
        turn.answer = answered
        if answered:
            await live.idle()
        live.press("cancel_turn")
        await live.idle()
        assert input_of(live).text == ("" if answered else "do this instead")
        input_of(live).reset()

    state = run_on_screen(monkeypatch, cfg, script)

    users = [m["content"] for m in state.messages if m["role"] == "user"]
    assert users == (["go", "do this instead"] if answered else ["go"])
    assert [m["content"] for m in repl.M.load_replay_messages(cfg.session_file) if m["role"] == "user"] == users


def test_a_large_paste_comes_back_as_its_label(monkeypatch, cfg):
    turn = Turn(monkeypatch)
    pasted = "\n".join(f"pasted {n}" for n in range(30))

    async def script(live):
        await turn.start(live)
        live._pipe.send_text(f"read this: \x1b[200~{pasted}\n\x1b[201~")
        await until(lambda: input_of(live).text.startswith("read this: "), "the paste")
        line = input_of(live).text
        live._pipe.send_text("\r")
        await until(lambda: input_of(live).text == "", "the line to be sent")
        live.press("interrupt")
        assert input_of(live).text == line
        assert pastes.expand(line).strip() == f"read this: {pasted}"
        turn.release.set()
        await live.idle()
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


def test_ctrl_c_while_the_turn_is_still_stopping_leaves_the_input_alone(monkeypatch, cfg):
    turn = Turn(monkeypatch)

    async def script(live):
        await turn.start(live)
        await sent(live, "first")
        live.press("interrupt")
        live.press("interrupt")
        assert input_of(live).text == "first"
        turn.release.set()
        await live.idle()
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


def test_ctrl_c_in_a_subagents_window_gives_its_queued_lines_back(monkeypatch, cfg):
    async def script(live):
        await live.enter("/window new")
        window = live.session.windows.on_screen()
        assert isinstance(window, subagent_windows.SubagentWindow)
        window.task = asyncio.create_task(asyncio.sleep(60))
        window.send("/greet one", "Say hello to one.")
        window.send("two", "two")
        live.press("interrupt")
        assert input_of(live).text == "/greet one\ntwo"
        assert window.inbox == []
        input_of(live).reset()

    run_on_screen(monkeypatch, cfg, script)


@pytest.mark.parametrize("back, line", [(1, "read @note.txt again"), (2, "go")])
def test_a_rewound_message_comes_back_as_it_was_typed(monkeypatch, cfg, tmp_path, back, line):
    (tmp_path / "note.txt").write_text("the note")
    turn = Turn(monkeypatch)
    turn.answer = True
    turn.release.set()

    async def script(live):
        await live.enter("go")
        await live.enter("read @note.txt again")
        live._pipe.send_text(f"/rewind {back}\r")
        await until(lambda: input_of(live).text == line, "the message to come back")
        assert repl.M.load_replay_messages(cfg.session_file) == live.session.state.messages
        live._pipe.send_text("\r")
        await until(lambda: input_of(live).text == "", "the line to be sent")
        await live.idle()

    run_on_screen(monkeypatch, cfg, script)

    def sent_in(call):
        return [[getattr(part, "text", part.kind) for part in message.parts] for message in turn.asked[call]]

    # Sent again, the message is what it was, after the same messages.
    assert sent_in(-1) == sent_in({1: 2, 2: 0}[back])


def test_a_rewind_waits_for_the_compaction_sent_before_it(monkeypatch, cfg):
    turn, summarize, held = Turn(monkeypatch), asyncio.Event(), []
    turn.answer = True
    turn.release.set()

    async def compact(cfg, system, messages, **options):
        before = list(messages)
        await summarize.wait()
        held.append(messages == before)

    monkeypatch.setattr(repl.conversation, "compact_and_say", compact)

    async def script(live):
        await live.enter("go")
        live._pipe.send_text("/compact\r/rewind\r")
        await until(lambda: len(live.session.turns.waiting) == 2, "/rewind to wait")
        summarize.set()
        await until(lambda: input_of(live).text == "go", "the message to come back")
        input_of(live).reset()

    assert run_on_screen(monkeypatch, cfg, script).messages == []
    assert held == [True]


@pytest.mark.parametrize("by_js", [False, True])
@pytest.mark.parametrize("tools", [False, True])
def test_a_handler_rewinds_the_turn_that_failed_and_not_the_line_that_waits(monkeypatch, cfg, tools, by_js):
    asked, sessions = [], []

    async def model(**kwargs):
        asked.append([message.parts for message in kwargs["messages"]])
        if "XYZZY" not in str(asked[-1]):
            return reply(text="ok")
        assert len(asked) < 5, "the failed message is still sent"
        if tools and len(asked) == 2:
            return reply(("c1", "nothing", "{}"))
        sessions[0].turns.send("later")
        raise ValueError("refused")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)

    async def script(live):
        sessions.append(live.session)
        await live.enter("first")
        await live.enter("/on error rewind 1")
        if by_js:
            live.session.turns._add(repl._Prompt(repl.history_record.js_message("XYZZY")))
            await live.idle()
        else:
            await live.enter("XYZZY")
        assert input_of(live).text == ""

    state = run_on_screen(monkeypatch, cfg, script)

    assert [m["content"] for m in state.messages if m["role"] == "user"] == ["first", "later"]
    assert "XYZZY" not in str(asked[-1])
