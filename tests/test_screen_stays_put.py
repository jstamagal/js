"""What moves the owner's screen. At the bottom the view follows everything
that arrives, whoever started the turn, and a fold does not end that. Scrolled
up, nothing moves it until he comes back to the bottom or sends a line, and
the status bar says new output is below. What js does by itself (a task's
end, a board message, a changed settings file, an idle compaction, a title, a
cache refresh) prints nothing: the chat gets the agent's answer to it.

The run line shows when the run starts and again when what it runs on
changes, while DEBUG is on.

Each test runs the whole REPL on its real screen, 200 columns by 50 rows (the
owner's terminal is that wide), typed into key by key (`run_on_screen`), with
only the model's network call stood in for."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import re
import threading
import types

import pytest
from repl_driver import pane_on, run_on_screen, until, within
from test_runtime_offline_integration import offline_config
from turn_driver import reply

from js import (
    board,
    compaction,
    console,
    messages as msgs,
    model_roles,
    output,
    runtime,
    screen,
    screen_scrollback,
    settings_watch,
    snippets,
    stream_transport,
)
from js.control_sequences import SGR
from js.screen import capture_stdio
from js.toolkit import subagents

# A long answer: several screens of it at 200 columns by 50 rows.
ANSWER = "\n\n".join(f"{n}. Point number {n} of the answer, a line of prose." for n in range(1, 151))
# The snippets that start the turns js starts itself.
WAKES = ("board-wake", "background-task-wake")
NOTED = "Noted, " + ANSWER


def _config(tmp_path, **settings):
    cfg = offline_config(tmp_path, settings=settings)
    cfg.prompts_dir.mkdir(parents=True, exist_ok=True)
    (cfg.prompts_dir / "01-prompt.md").write_text("sys\n", encoding="utf-8")
    return cfg


def _model(monkeypatch, *, wake=None) -> list[list[dict]]:
    """Stand in for the model: it thinks, then answers each typed line with
    ANSWER and each wake with NOTED, or as ``wake(on_text)`` does; the
    messages of each call."""
    calls: list[list[dict]] = []

    async def stream(**kwargs):
        calls.append(list(kwargs["messages"]))
        last = "".join(getattr(part, "text", "") for part in calls[-1][-1].parts)
        if kwargs.get("on_reasoning") is not None:
            kwargs["on_reasoning"]("Thinking it over.")
        woken = any(snippets.render(name).strip() in last for name in WAKES)
        if woken and wake is not None:
            return await wake(kwargs["on_text"])
        text = NOTED if woken else ANSWER
        kwargs["on_text"](text)
        return reply(text=text)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    return calls


async def _board_wake(screen, calls) -> None:
    """Something comes for the main agent on the board, as `js say` sends it,
    and the wake turn it starts ends."""
    before = len(calls)
    _say()
    await until(lambda: len(calls) > before, "the board wake's turn")
    await screen.idle()


def _say() -> None:
    runtime.T.STOCK_CONTEXT.seat.room.send(board.OWNER, board.MAIN, "the build is green")


class _Worker:
    """A background task's worker that ends when released."""

    def __init__(self) -> None:
        self.release = threading.Event()

    async def run(self, idx, total, item, *args, **kwargs):
        while not self.release.is_set():
            await asyncio.sleep(0.01)
        return f"result of {item}"


async def _task_result(screen, calls, worker) -> None:
    """A background task of the main agent finishes, and the turn that
    hands the agent its result ends."""
    before = len(calls)
    # The main agent's context, its agents found anywhere.
    context = copy.copy(runtime.T.STOCK_CONTEXT)
    context.config = types.SimpleNamespace(lock_subagent_model=False, prompt_roots=None)
    await subagents.task_async(tasks=["alpha"], agent_id="do", background=True, context=context)
    worker.release.set()
    await until(lambda: len(calls) > before, "the task result's turn")
    await screen.idle()


def _at_the_bottom(screen) -> bool:
    """Whether the last frame shows the last line, with no mark saying more is below."""
    screen.paint()
    return screen.shown()[1] == screen.scrollback.line_count - 1 and msgs.STATUS_BELOW.text() not in screen.status()


def test_a_view_at_the_bottom_follows_the_answers_to_a_wake_and_a_task_result(monkeypatch, tmp_path):
    calls = _model(monkeypatch)
    worker = _Worker()
    monkeypatch.setattr(subagents, "_run_one_task_async", worker.run)

    async def script(screen):
        await screen.enter("tell me")
        assert _at_the_bottom(screen)
        await _board_wake(screen, calls)
        assert _at_the_bottom(screen)
        await _task_result(screen, calls, worker)
        assert _at_the_bottom(screen)
        assert screen.scrollback.text.count(NOTED[:30]) == 2

    # The board panel's own rows are `test_board_panel`'s: here the window has the screen.
    run_on_screen(monkeypatch, _config(tmp_path, BOARD_LINES_MAX=0), script)


def test_a_scrolled_up_view_stays_put_until_a_line_is_sent(monkeypatch, tmp_path):
    calls = _model(monkeypatch)
    worker = _Worker()
    monkeypatch.setattr(subagents, "_run_one_task_async", worker.run)

    async def script(screen):
        await screen.enter("tell me")
        screen.press("scroll_up")
        screen.press("scroll_up")
        before = screen.shown(), screen.rows()
        assert msgs.STATUS_BELOW.text() not in screen.status()

        await _board_wake(screen, calls)
        screen.paint()
        assert (screen.shown(), screen.rows()) == before
        await _task_result(screen, calls, worker)
        screen.paint()
        assert (screen.shown(), screen.rows()) == before
        assert msgs.STATUS_BELOW.text() in screen.status()

        await screen.enter("more")
        assert _at_the_bottom(screen)

        # PageDown to the end follows again too.
        screen.press("scroll_up")
        screen.press("scroll_up")
        await _board_wake(screen, calls)
        while not screen.scrollback.following():
            screen.press("scroll_down")
        assert _at_the_bottom(screen)
        await _board_wake(screen, calls)
        assert _at_the_bottom(screen)

    run_on_screen(monkeypatch, _config(tmp_path, BOARD_LINES_MAX=0), script)


@pytest.mark.parametrize("scrolled", [False, True])
def test_the_answer_to_a_line_sent_during_a_turn_js_started_is_on_screen(monkeypatch, tmp_path, scrolled):
    woken, release = asyncio.Event(), asyncio.Event()

    async def wake(on_text):
        on_text(NOTED)
        woken.set()
        await release.wait()
        return reply(text=NOTED)

    calls = _model(monkeypatch, wake=wake)

    async def script(screen):
        await screen.enter("tell me")
        _say()
        await within(woken.wait(), "the wake's turn")
        if scrolled:
            screen.press("scroll_up")
        screen._pipe.send_text("and now?\r")
        await until(lambda: "and now?" in screen.scrollback.text, "the line to be sent")
        assert _at_the_bottom(screen)
        release.set()
        await until(lambda: "and now?" in str(calls[-1]), "the line to reach the model")
        await screen.idle()
        assert _at_the_bottom(screen)

    run_on_screen(monkeypatch, _config(tmp_path, BOARD_LINES_MAX=0), script)


@pytest.mark.parametrize("scrolled", [False, True])
def test_a_fold_in_the_middle_of_an_answer_keeps_its_row_until_more_of_it_comes(monkeypatch, tmp_path, scrolled):
    begun, more = asyncio.Event(), asyncio.Event()

    async def wake(on_text):
        on_text("Begun.\n\n")
        begun.set()
        await more.wait()
        on_text(ANSWER)
        return reply(text="Begun.\n\n" + ANSWER)

    _model(monkeypatch, wake=wake)

    async def script(screen):
        block = screen.scrollback.exchange()
        block.close("● a command\n", "● a command\n" + "".join(f"  │ out {n}\n" for n in range(80)))
        _say()
        await within(begun.wait(), "the wake's turn")
        await until(lambda: "Begun." in screen.scrollback.text, "the answer to begin")
        if scrolled:
            screen.scrollback.append("".join(f"line {n}\n" for n in range(60)))
        screen.paint()
        start, window = screen.scrollback.first_line(block), screen.windows.view(1).window
        while start not in window.lines:
            screen.press("scroll_up")
        screen.scrollback._mark(block, pinned=True)
        row = window.lines.index(start)
        screen.press("fold_toggle")
        assert window.lines.index(start) == row
        assert not screen.scrollback.following()
        held = screen.shown()
        more.set()
        await screen.idle()
        if scrolled:
            screen.paint()
            assert screen.shown() == held and msgs.STATUS_BELOW.text() in screen.status()
        else:
            assert _at_the_bottom(screen)

    run_on_screen(monkeypatch, _config(tmp_path, BOARD_LINES_MAX=0), script)


def test_the_top_of_an_answer_stays_on_screen_when_the_answer_ends(monkeypatch, tmp_path):
    begun, more = asyncio.Event(), asyncio.Event()

    async def wake(on_text):
        on_text(NOTED)
        begun.set()
        await more.wait()
        on_text("\n\nThe end.")
        return reply(text=NOTED + "\n\nThe end.")

    _model(monkeypatch, wake=wake)

    async def script(screen):
        await screen.enter("tell me")
        _say()
        await within(begun.wait(), "the wake's turn")
        await until(lambda: "Noted" in screen.scrollback.text, "the answer to begin")
        # A draft of a few rows, erased once the view is there: the window is taller than when the key moved it.
        screen._pipe.send_text("and " * 200)
        await until(lambda: len(screen.app.current_buffer.text) == 800, "the draft")
        screen.paint()
        screen.press("scroll_reply")
        screen._pipe.send_text("\x15")
        await until(lambda: not screen.app.current_buffer.text, "the draft to go")
        screen.paint()
        held = screen.shown(), screen.rows()[1:]
        assert "Noted" in screen.rows()[0]
        more.set()
        await screen.idle()
        screen.paint()
        assert (screen.shown(), screen.rows()[1:]) == held

        # The key finds the answer under its thinking too.
        screen.press("fold_toggle")
        assert "Thinking it over." in screen.scrollback.text
        screen.press("scroll_reply")
        assert "Noted" in screen.rows()[0]

    run_on_screen(monkeypatch, _config(tmp_path, BOARD_LINES_MAX=0), script)


def test_a_running_commands_clock_does_not_end_a_folds_hold(monkeypatch, tmp_path):
    _model(monkeypatch)

    async def script(screen):
        block = screen.scrollback.exchange()
        block.close("● a command\n", "● a command\n" + "".join(f"  │ out {n}\n" for n in range(80)))
        running = screen.scrollback.exchange("● sleep 9 · 1s\n")
        screen.paint()
        screen.press("fold_toggle")
        held = screen.shown()
        assert not screen.scrollback.following()
        running.update("● sleep 9 · 2s\n")
        screen.paint()
        assert screen.shown() == held
        running.update("● sleep 9 · 3s\n  │ its output\n")
        assert _at_the_bottom(screen)

    run_on_screen(monkeypatch, _config(tmp_path), script)


def test_what_js_does_by_itself_prints_nothing_in_the_chat(monkeypatch, tmp_path):
    calls = _model(monkeypatch)
    worker = _Worker()
    monkeypatch.setattr(subagents, "_run_one_task_async", worker.run)
    monkeypatch.setattr(settings_watch, "POLL_S", 0.01)
    path = tmp_path / "settings.json"
    path.write_text('{"x": {"STEER_MODE": "one"}}')
    asked = []

    async def refused(*args, **kwargs):
        """A request that is refused and tried again."""
        asked.append(args)
        error = OSError("the service is down")
        output.emit(output.event("retry_wait", n=1, attempts=3, delay=0.0, error=error, label=""))
        stream_transport.say(stream_transport.Failure(error))
        raise error

    async def compact_now(*args, **kwargs):
        with contextlib.suppress(OSError):
            await refused("compaction")
        kwargs["emit"]("compaction_notice", stage="start", id="1", operation="summary", detail="")
        return msgs.COMPACTED.said(keep_from=2, total=4, model="m")

    monkeypatch.setattr(model_roles, "ask", refused)
    monkeypatch.setattr(compaction, "compact_now", compact_now)

    async def script(screen):
        screen.scrollback.toggle_key = ""
        await screen.enter("tell me")
        await until(lambda: asked, "a title to be asked for")
        answered = screen.scrollback.text
        assert "the service is down" not in answered
        keepalive = screen.session._keepalive
        keepalive._send = refused
        await keepalive._refresh(runtime.T.STOCK_CONTEXT.cached_request, 0.0)
        screen.session.turns.compact_when_idle()
        await until(lambda: len(asked) == 3, "the idle compaction")
        await screen.idle()
        state = screen.session.state
        state.settings_watch = settings_watch.SettingsWatch([path])
        path.write_text('{"x": {"STEER_MODE": "batch"}}')
        await until(lambda: state.settings.get("STEER_MODE") == "batch", "the edit to arrive")
        await screen.idle()
        assert screen.scrollback.text == answered
        await _task_result(screen, calls, worker)
        after = screen.scrollback.text.removeprefix(answered).split("Noted, ")[0]
        # Between the two answers stands no word of js's own, only what marks the first answer too.
        words, marked = (set(re.findall(r"\w+", SGR.sub("", text))) for text in (after, answered.split("Point")[0]))
        assert words <= marked

    run_on_screen(monkeypatch, _config(tmp_path, AUTO_TITLE=True), script)


def test_a_worker_that_finished_is_said_in_its_window_and_one_that_failed_in_the_main_chat_too():
    main, own = screen_scrollback.Scrollback(), screen_scrollback.Scrollback()
    fields = {"agent": "coder", "handle": "t1", "index": 1, "total": 1, "label": "the parser", "elapsed_s": 3.0,
              "prompt_tokens": 1, "output_tokens": 1, "calls": 1}

    def ends(scrollback, outcome):
        pane = pane_on(scrollback)
        with capture_stdio(pane), screen.writing(pane) if scrollback is own else contextlib.nullcontext():
            console.ConsoleSink(types.SimpleNamespace(pane=pane)).emit(
                output.event("subagent_end", **fields, outcome=outcome))
        return scrollback.text.count("the parser")

    assert ends(main, "ok") == 0
    assert ends(own, "ok") == 1
    assert ends(main, "error") == 1


def test_the_run_line_while_debugging_shows_once_until_what_it_runs_on_changes(monkeypatch, tmp_path):
    _model(monkeypatch)
    seen = {}

    async def script(screen):
        for line in ("one", "two", "three"):
            await screen.enter(line)
        seen["three turns"] = screen.scrollback.text
        await screen.enter("/set EFFORT high")
        await screen.enter("four")
        seen["after effort"] = screen.scrollback.text

    run_on_screen(monkeypatch, _config(tmp_path, DEBUG=True), script)

    run = max(msgs.RUN_LINE.text(fields="\0").split("\0"), key=len).strip()
    assert seen["three turns"].count(run) == 1
    assert seen["after effort"].count(run) == 2
    assert "high" in seen["after effort"].rpartition(run)[2]


class _Convo:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    def append(self, message: dict) -> None:
        self.messages.append(message)


def test_what_js_hands_over_at_a_tool_boundary_is_not_announced_and_a_typed_line_is(monkeypatch):
    said = []
    monkeypatch.setattr(runtime, "_notice", lambda telemetry, message, **fields: said.append(message))
    convo, telemetry = _Convo(), runtime.Telemetry()

    asyncio.run(runtime._take_steer(lambda: board.handover(["On the board for you: hi"]), convo, telemetry, False))
    assert said == []
    assert convo.messages[-1]["steered"] and board.HANDOVER not in convo.messages[-1]

    typed = {"role": "user", "content": "do this instead", "steered": True}
    asyncio.run(runtime._take_steer(lambda: typed, convo, telemetry, False))
    assert said == [msgs.STEERED]
