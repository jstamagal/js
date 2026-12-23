"""Lines sent from the input line are handled one at a time, in the order
typed; a prompt during a turn and a line that quits do not wait."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import replace

import pytest
from repl_driver import repl_state, run_on_screen, thread_event, until, within

from js import fset, output, repl, repl_commands, repl_session_commands, runtime, subagent_windows
from js.config import from_env


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    return replace(from_env(), session_file=tmp_path / "session.jsonl")


@pytest.fixture
def prompts(monkeypatch):
    """The prompt of each turn the main chat ran."""
    ran: list[str] = []

    async def turn(cfg, system, messages, *args, **kwargs):
        ran.append(messages[-1]["content"])

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    return ran


@pytest.fixture
def slow(monkeypatch):
    """`/stats` takes until ``release`` is set; ``started`` says it runs."""
    started, release = threading.Event(), threading.Event()
    stock = repl_commands.COMMANDS["stats"]

    def run(arg, state, cfg):
        started.set()
        assert release.wait(10)

    monkeypatch.setitem(repl_commands.COMMANDS, "stats", replace(stock, run=run))
    yield started, release
    release.set()


def test_a_prompt_sent_with_a_window_command_lands_in_that_window(monkeypatch, cfg, prompts):
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(subagent_windows.SubagentWindow, "send",
                        lambda window, text: sent.append((window.number, text)))

    async def script(live):
        await live.enter("/window new")
        await until(lambda: live.windows.current == 2, "window 2")
        # One write, so the screen reads both lines before it handles either.
        live._pipe.send_text("/window 1\rfor the main chat\r")
        await until(lambda: prompts or sent, "the prompt to arrive")
        live._pipe.send_text("/window 2\rfor window two\r")
        await until(lambda: sent, "the prompt to arrive")
        # Each prompt shows in the window it went to.
        main, second = (live.windows.view(number).scrollback.text for number in (1, 2))
        assert "for the main chat" in main and "for the main chat" not in second
        assert "for window two" in second and "for window two" not in main

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == ["for the main chat"]
    assert sent == [(2, "for window two")]


def test_a_prompt_waits_for_the_command_sent_before_it(monkeypatch, cfg, prompts, slow):
    started, release = slow

    async def script(live):
        live._pipe.send_text("/stats\r")
        await thread_event(started, "the command to start")
        live._pipe.send_text("after\r")
        await asyncio.sleep(0.2)
        assert prompts == []
        assert "after" not in live.scrollback.text
        release.set()
        await until(lambda: prompts, "the prompt to run")
        assert "after" in live.scrollback.text

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == ["after"]


def test_lines_sent_in_one_write_are_not_joined(monkeypatch, cfg, prompts):
    async def script(live):
        live._pipe.send_text("one\rtwo\r")
        await until(lambda: len(prompts) == 2, "both prompts to run")

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == ["one", "two"]


@pytest.mark.parametrize("quit_line", ["/quit", "/quit see you"])
def test_quitting_skips_the_line_that_waits(monkeypatch, cfg, prompts, slow, quit_line):
    started, release = slow
    # A note is saved before /quit ends the session, and the command that ran
    # has returned meanwhile.
    monkeypatch.setattr(repl_session_commands, "_append_closing_note", lambda *args: time.sleep(0.3))

    async def script(live):
        scrollback = live.scrollback
        live._pipe.send_text("/stats\rnever runs\r")
        await thread_event(started, "the command to start")
        live._pipe.send_text(f"{quit_line}\r")
        # A slash command waits for the running one's hold on the live state.
        await asyncio.sleep(0.1)
        release.set()
        await until(lambda: not live.app.is_running, "the screen to close")
        assert "never runs" not in scrollback.text

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == []


def test_exit_does_not_wait_for_a_running_command(monkeypatch, cfg, prompts, slow):
    started, release = slow

    async def script(live):
        live._pipe.send_text("/stats\rnever runs\r")
        await thread_event(started, "the command to start")
        live._pipe.send_text("exit\r")
        await until(lambda: not live.app.is_running, "the screen to close")
        assert not release.is_set()
        release.set()

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == []


@pytest.mark.parametrize(("line", "ends"), [
    ("exit", True), ("quit", True), (":q", True), ("/quit", True), ("/quit see you", True), ("/bye", True),
    ("/stats", False), ("/later", False), ("quit smoking", False), ("/usr/bin/quit is broken", False),
])
def test_which_lines_quit(cfg, line, ends):
    state, _ = repl_state(cfg)
    state.aliases.update(bye="quit", later="stats")

    assert repl._quits(line, state) is ends


@pytest.mark.parametrize("steer_mode", ["now", "one"])
def test_a_prompt_typed_during_a_turn_is_taken_at_once(monkeypatch, cfg, steer_mode):
    started, release = asyncio.Event(), asyncio.Event()
    ran: list[str] = []
    steered: list[str] = []

    async def turn(cfg, system, messages, *args, steer=None, **kwargs):
        ran.append(messages[-1]["content"])
        if len(ran) > 1:
            return
        started.set()
        while not release.is_set():
            if steer_mode == "now" and (message := await steer()):
                steered.append(message["content"])
            await asyncio.sleep(0.01)

    monkeypatch.setattr(runtime, "run_turn_async", turn)

    async def script(live):
        live.session.state.settings["STEER_MODE"] = steer_mode
        live._pipe.send_text("first\r")
        await within(started.wait(), "the turn to start")
        live._pipe.send_text("second\r")
        # Taken while the first turn still runs: nothing has released it.
        await until(lambda: steered or live.session._queue.qsize(), "the line to be taken")
        assert ran == ["first"]
        release.set()
        await live.idle()

    run_on_screen(monkeypatch, cfg, script)

    assert (steered, ran) == ((["second"], ["first"]) if steer_mode == "now" else ([], ["first", "second"]))


def test_what_is_typed_while_a_reply_streams_never_splits_it(monkeypatch, cfg):
    streaming, go_on = threading.Event(), threading.Event()
    stock = repl_commands.COMMANDS["stats"]
    monkeypatch.setitem(repl_commands.COMMANDS, "stats", replace(stock, run=lambda *args: print("THE STATS")))

    async def turn(cfg, system, messages, telemetry, **kwargs):
        sink, stream = output.sink_of(telemetry), output.Key()

        def say(text: str) -> None:
            sink.emit(output.event("answer", stream=stream, text=text, markdown=True, suppressed=False))

        sink.emit(output.event("stream_open", stream=stream))
        say("First paragraph.\n\nSecond paragraph, ")
        streaming.set()
        await thread_event(go_on, "the rest of the reply")
        say("to its end.\n\nThird paragraph.\n")
        sink.emit(output.event("answer_end", stream=stream, suppressed=False))
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    shown = []

    async def script(live):
        live._pipe.send_text("a prompt\r")
        await thread_event(streaming, "the reply to start")
        live._pipe.send_text("/stats\r")
        await until(lambda: "THE STATS" in live.scrollback.text, "the command's output")
        go_on.set()
        await live.idle()
        shown.append(fset.plain(live.scrollback.text))

    run_on_screen(monkeypatch, cfg, script)

    places = [shown[0].index(part) for part in (
        "a prompt", "THE STATS", "First paragraph.", "Second paragraph, to its end.", "Third paragraph.")]
    assert places == sorted(places)
