"""What is sent from the input line is echoed as Enter is read and kept, in
the order typed, in one list: ^C, exit, steering and the wakes all go by it."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import signal
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from repl_driver import repl_state, run_on_screen, thread_event, until, within

from js import (
    attach,
    chat_title,
    console,
    conversation,
    fset,
    memory,
    messages as msgs,
    model_roles,
    output,
    repl,
    repl_session_commands,
    runtime,
    session_catalog,
    session_index,
    session_text,
    settings_watch,
    subagent_windows,
    turn_dispatch,
)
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
    started, release = asyncio.Event(), asyncio.Event()

    async def run(arg, state, cfg):
        started.set()
        await release.wait()

    monkeypatch.setattr(repl_session_commands, "_cmd_stats", run)
    return started, release


def test_a_prompt_sent_with_a_window_command_lands_in_that_window(monkeypatch, cfg, prompts):
    sent: list[tuple[int, str]] = []
    monkeypatch.setattr(subagent_windows.SubagentWindow, "send",
                        lambda window, text, message: sent.append((window.number, text)))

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
        await within(started.wait(), "the command to start")
        live._pipe.send_text("after\r")
        await until(lambda: "after" in live.scrollback.text, "the prompt to be echoed")
        await asyncio.sleep(0.05)
        assert prompts == []
        release.set()
        await until(lambda: prompts, "the prompt to run")

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == ["after"]


def test_a_prompt_typed_during_a_slow_command_shows_at_once_and_ctrl_c_gives_it_back(monkeypatch, cfg, prompts, tmp_path):
    async def script(live):
        live._pipe.send_text(f"/exec cd {tmp_path}; touch started; until [ -e release ]; do sleep 0.01; done\r")
        await until((tmp_path / "started").exists, "the command to start")
        live._pipe.send_text("never mind\r")
        await until(lambda: "never mind" in live.scrollback.text, "the prompt to be echoed")
        live.press("interrupt")
        assert live.app.current_buffer.text == "never mind"
        live.app.current_buffer.reset()
        (tmp_path / "release").touch()
        await live.idle()

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == []


@pytest.mark.parametrize("end", ["quit", "terminal closed", "terminated", "window killed"])
def test_an_exec_ends_with_what_it_was_typed_in(monkeypatch, cfg, tmp_path, end):
    pid = tmp_path / "pid"
    signal.signal(signal.SIGHUP, signal.SIG_DFL)  # `nohup` has it ignored
    limits: list[bool] = []
    monkeypatch.setattr(console, "end_within_limit", lambda _last: limits.append(True))

    async def script(live):
        if end == "window killed":
            await live.enter("/window new")
        # `timeout` moves to a process group of its own.
        live._pipe.send_text(f"/exec cd {tmp_path}; timeout 60 sh -c 'echo $$ > new; mv new pid; sleep 60'\r")
        await until(pid.exists, "the command to start")
        if end in ("terminal closed", "terminated"):
            sent = signal.SIGHUP if end == "terminal closed" else signal.SIGTERM
            assert signal.getsignal(sent) is not signal.SIG_DFL
            signal.raise_signal(sent)
            assert limits  # set before the loop runs again, which a stuck one never does
        else:
            live._pipe.send_text("/quit\r" if end == "quit" else "/window kill\r")
        process = Path("/proc", pid.read_text().strip())
        await until(lambda: not process.exists(), "the command to end")
        assert live.session.state.running == (end == "window killed")

    run_on_screen(monkeypatch, cfg, script)


def test_a_command_goes_on_while_a_slow_one_runs(monkeypatch, cfg, slow):
    started, release = slow

    async def script(live):
        live._pipe.send_text("/stats\r")
        await within(started.wait(), "the command to start")
        live._pipe.send_text("/set STEER_MODE batch\r")
        await until(lambda: live.session.state.settings.get("STEER_MODE") == "batch", "the setting to change")
        assert not release.is_set()
        release.set()

    run_on_screen(monkeypatch, cfg, script)


def test_an_edit_of_a_settings_file_arrives_while_a_slow_command_runs(monkeypatch, cfg, tmp_path, slow):
    started, release = slow
    monkeypatch.setattr(settings_watch, "POLL_S", 0.01)
    path = tmp_path / "settings.json"
    path.write_text('{"x": {"STEER_MODE": "one"}}')

    async def script(live):
        state = live.session.state
        state.settings_watch = settings_watch.SettingsWatch([path])
        live._pipe.send_text("/stats\r")
        await within(started.wait(), "the command to start")
        path.write_text('{"x": {"STEER_MODE": "batch"}}')
        await until(lambda: state.settings.get("STEER_MODE") == "batch", "the edit to arrive")
        assert not release.is_set()
        release.set()

    run_on_screen(monkeypatch, cfg, script)


@pytest.fixture
def reading(monkeypatch):
    """Reading what a message attaches takes until ``release`` is set."""
    started, release = threading.Event(), threading.Event()
    build = attach.build_user_message

    def slow_build(*args, **kwargs):
        started.set()
        assert release.wait(10)
        return build(*args, **kwargs)

    monkeypatch.setattr(attach, "build_user_message", slow_build)
    yield started, release
    release.set()


def test_typing_goes_on_while_a_message_is_built(monkeypatch, cfg, prompts, reading):
    started, release = reading

    async def script(live):
        live._pipe.send_text("look at this\r")
        await thread_event(started, "the message to be built")
        live._pipe.send_text("and more")
        await until(lambda: live.app.current_buffer.text == "and more", "the keys to be read")
        assert not release.is_set() and prompts == []
        live.app.current_buffer.reset()
        release.set()
        await live.idle()

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == ["look at this"]


def test_ctrl_c_stops_a_message_that_is_being_built(monkeypatch, cfg, prompts, reading):
    started, release = reading

    async def script(live):
        await live.enter("/exec echo a note for the next message")
        live._pipe.send_text("look at this\r")
        await thread_event(started, "the message to be built")
        live.press("interrupt")
        await live.idle()
        assert msgs.TURN_ABORTED.words() in live.scrollback.text
        assert live.app.current_buffer.text == "look at this"
        live.app.current_buffer.reset()
        release.set()

    state = run_on_screen(monkeypatch, cfg, script)

    assert prompts == [] and state.messages == []
    # The reminder it would have carried waits for the next message.
    assert len(state.pending_notes) == 1


def test_lines_sent_in_one_write_are_not_joined(monkeypatch, cfg, prompts):
    async def script(live):
        live._pipe.send_text("one\rtwo\r")
        await until(lambda: len(prompts) == 2, "both prompts to run")

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == ["one", "two"]


@pytest.mark.parametrize("quit_line", ["/quit", "/quit see you"])
def test_quitting_skips_the_line_that_waits(monkeypatch, cfg, prompts, slow, quit_line):
    started, _release = slow

    async def script(live):
        scrollback = live.scrollback
        live._pipe.send_text("/stats\rnever runs\r")
        await within(started.wait(), "the command to start")
        live._pipe.send_text(f"{quit_line}\rnor this\r")
        await until(lambda: not live.app.is_running, "the screen to close")
        assert "nor this" not in scrollback.text

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == []


def test_exit_does_not_wait_for_a_running_command(monkeypatch, cfg, prompts, slow):
    started, release = slow

    async def script(live):
        live._pipe.send_text("/stats\rnever runs\r")
        await within(started.wait(), "the command to start")
        live._pipe.send_text("exit\r")
        await until(lambda: not live.app.is_running, "the screen to close")
        assert not release.is_set()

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


@pytest.fixture
def held(monkeypatch):
    """The first turn runs until ``release`` is set and takes what steers it
    meanwhile; ``ran`` and ``steered`` are the prompts of each turn and the
    messages the first one took."""
    turns = SimpleNamespace(started=asyncio.Event(), release=asyncio.Event(), ran=[], steered=[])

    async def turn(cfg, system, messages, *args, steer=None, **kwargs):
        turns.ran.append(messages[-1]["content"])
        if len(turns.ran) > 1:
            return
        turns.started.set()
        while not turns.release.is_set():
            if message := await steer():
                turns.steered.append(message["content"])
            await asyncio.sleep(0.01)

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    return turns


@pytest.mark.parametrize(("steer_mode", "steered", "ran"), [
    ("now", ["second third"], ["first"]),
    ("batch", [], ["first", "second third"]),
    ("one", [], ["first", "second", "third"]),
])
def test_prompts_typed_during_a_turn_go_where_steer_mode_says(monkeypatch, cfg, held, steer_mode, steered, ran):
    def words(taken: list[str]) -> list[str]:
        """Each message on one line, however its prompts are set apart."""
        return [" ".join(text.split()) for text in taken]

    async def script(live):
        live.session.state.settings["STEER_MODE"] = steer_mode
        live._pipe.send_text("first\r")
        await within(held.started.wait(), "the turn to start")
        live._pipe.send_text("second\rthird\r")
        # Taken while the first turn still runs: nothing has released it.
        await until(lambda: "third" in live.scrollback.text and words(held.steered) == steered, "the lines to be taken")
        assert held.ran == ["first"]
        held.release.set()
        await live.idle()

    run_on_screen(monkeypatch, cfg, script)

    assert (words(held.steered), words(held.ran)) == (steered, ran)


@pytest.mark.parametrize("comes", ["wake", "idle compaction"])
def test_what_js_starts_itself_never_overtakes_a_typed_line(monkeypatch, cfg, held, comes):
    due = []
    monkeypatch.setattr(repl, "_wake_due", lambda state, stopped: bool(due))

    async def compact(cfg, state):
        held.ran.append("idle compaction")

    async def wake(turns):
        due.clear()
        held.ran.append("wake")

    monkeypatch.setattr(conversation, "idle_compact_async", compact)
    monkeypatch.setattr(repl.Turns, "_wake", wake)

    async def script(live):
        live.session.state.settings["STEER_MODE"] = "one"
        live._pipe.send_text("first\rsecond\r")
        await within(held.started.wait(), "the turn to start")
        if comes == "wake":
            due.append(True)
            live.session.turns.advance()
        else:
            live.session.turns.compact_when_idle()
        await until(lambda: "second" in live.scrollback.text, "the second prompt to be sent")
        held.release.set()
        await live.idle()

    run_on_screen(monkeypatch, cfg, script)

    assert held.ran == ["first", "second", comes]


def test_what_the_stopped_turn_prints_lands_before_the_screen_closes(monkeypatch, cfg):
    started, closed = asyncio.Event(), []

    async def turn(cfg, system, messages, *args, **kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.05)
            print("the last words")

    monkeypatch.setattr(runtime, "run_turn_async", turn)

    async def script(live):
        scrollback, exit_app = live.scrollback, live.app.exit

        def exit(*args, **kwargs):
            closed.append(scrollback.text)
            exit_app(*args, **kwargs)

        monkeypatch.setattr(live.app, "exit", exit)
        live._pipe.send_text("go\r")
        await within(started.wait(), "the turn to start")
        live._pipe.send_text("exit\r")
        await until(lambda: not live.app.is_running, "the screen to close")

    run_on_screen(monkeypatch, cfg, script)

    [text] = closed
    assert "the last words" in text


@pytest.mark.parametrize("end", ["exit", "terminated"])
def test_a_message_the_model_has_not_answered_stays_in_the_chat_js_ends_in(monkeypatch, cfg, end):
    started = asyncio.Event()

    async def turn(cfg, system, messages, *args, **kwargs):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(console, "end_within_limit", lambda _last: None)

    async def script(live):
        live._pipe.send_text("go\r")
        await within(started.wait(), "the turn to start")
        if end == "exit":
            live._pipe.send_text("exit\r")
        else:
            signal.raise_signal(signal.SIGTERM)
        await until(lambda: not live.app.is_running, "the screen to close")

    run_on_screen(monkeypatch, cfg, script)

    assert [message["content"] for message in memory.load_replay_messages(cfg.session_file)] == ["go"]


def test_a_second_exit_gets_past_a_tool_call_nothing_interrupts(monkeypatch, cfg):
    started, stuck, abandoned = asyncio.Event(), asyncio.Event(), []

    async def turn(cfg, system, messages, *args, **kwargs):
        started.set()
        while not stuck.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await stuck.wait()

    def abandon():
        abandoned.append(True)
        stuck.set()

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(turn_dispatch, "abandon_stuck_calls", abandon)

    async def script(live):
        live._pipe.send_text("go\r")
        await within(started.wait(), "the turn to start")
        live._pipe.send_text("exit\r")
        await asyncio.sleep(0.1)
        assert live.app.is_running and not abandoned
        live._pipe.send_text("exit\r")
        await until(lambda: not live.app.is_running, "the screen to close")

    run_on_screen(monkeypatch, cfg, script)

    assert abandoned == [True]


def test_a_handlers_quit_closes_the_session_at_the_end_of_the_turn(monkeypatch, cfg):
    prompts = []

    async def turn(cfg, system, messages, *args, event_hooks=None, **kwargs):
        prompts.append(messages[-1]["content"])
        event_hooks.emit("turn_end")

    monkeypatch.setattr(runtime, "run_turn_async", turn)

    async def script(live):
        await live.enter("/on turn_end quit")
        live._pipe.send_text("last one\r")
        await until(lambda: not live.app.is_running, "the screen to close")

    run_on_screen(monkeypatch, cfg, script)

    assert prompts == ["last one"]


@pytest.mark.parametrize("sent", ["/name auto", "/on input name auto"])
def test_a_command_goes_on_while_the_model_names_the_chat(monkeypatch, cfg, prompts, sent):
    asked, release = asyncio.Event(), asyncio.Event()

    async def ask(role, prompt, cfg, **kwargs):
        asked.set()
        await release.wait()
        return "Red kites"

    monkeypatch.setattr(model_roles, "ask", ask)
    monkeypatch.setattr(chat_title, "after_turn", lambda cfg, messages: None)

    async def script(live):
        await live.enter("about kites")
        live._pipe.send_text(f"{sent}\r")
        if sent.startswith("/on"):
            live._pipe.send_text("and red ones\r")
        await within(asked.wait(), "the model to be asked")
        live._pipe.send_text("/set STEER_MODE batch\r")
        await until(lambda: live.session.state.settings.get("STEER_MODE") == "batch", "the setting to change")
        release.set()
        await until(lambda: "Red kites" in live.scrollback.text, "the title to be said")

    run_on_screen(monkeypatch, cfg, script)

    assert session_catalog.session_title(cfg.session_file) == "Red kites"
    assert prompts[0] == "about kites"


def test_the_screen_goes_on_while_a_new_title_is_indexed(monkeypatch, cfg):
    started, release, stored = threading.Event(), threading.Event(), []
    store = session_index.store

    def slow_store(*args, **kwargs):
        started.set()
        assert release.wait(10)
        stored.append(store(*args, **kwargs))

    async def script(live):
        await live.enter("hello")
        monkeypatch.setattr(session_index, "store", slow_store)
        # A title alone does not make a chat grow enough to be indexed at once.
        monkeypatch.setattr(session_text, "refresh_soon", functools.partial(session_text.refresh_soon, index=0))
        live._pipe.send_text("/name Red kites\r")
        await thread_event(started, "the index to be written")
        await until(lambda: "Red kites" in live.scrollback.text, "the title to be said")
        assert "Red kites" in live.session.topbar(80)
        assert not stored
        release.set()

    run_on_screen(monkeypatch, cfg, script)

    assert stored


def test_what_is_typed_while_a_reply_streams_never_splits_it(monkeypatch, cfg):
    streaming, go_on = threading.Event(), threading.Event()
    monkeypatch.setattr(repl_session_commands, "_cmd_stats", lambda *args: print("THE STATS"))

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

    parts = ("First paragraph.", "Second paragraph, to its end.", "Third paragraph.")
    places = [shown[0].index(part) for part in parts]
    assert places == sorted(places)
    reply = shown[0][places[0]:places[-1]]
    assert "THE STATS" not in reply and "a prompt" not in reply
