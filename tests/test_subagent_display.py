"""What window 1 shows while subagents work: a subagent's kernel cells land in
its own window, or nowhere when it has none; window 1 has each subagent line
once; what is drawn while a reply streams lands above it, whole and in order."""

from __future__ import annotations

import asyncio
import contextlib
import re

import pytest
from repl_driver import pane_on, run_async

from js import (
    cli,
    console,
    demo,
    fset,
    output,
    runtime,
    screen,
    screen_scrollback,
    settings,
    tool_errors,
    turn_dispatch,
)
from js.config import from_env
from js.tool_calls import PendingToolCall
from js.toolkit import ToolContext, python_kernel, subagents
from js.toolkit.core import Tool
from js.toolkit.registry import _registry_from_tools

SGR = re.compile(r"\x1b\[[0-9;]*m")
CELL_CODE = "print('drawn by the child')"


def _text(scrollback: screen_scrollback.Scrollback) -> str:
    scrollback.flush()
    return SGR.sub("", scrollback.text)


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def _until(check, timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


def _kernel_cell(context: ToolContext | None = None) -> str:
    """A tool that draws a kernel cell, as the kernel tool does at the end of a call."""
    python_kernel.render_execution(
        context, level="normal", code=CELL_CODE, stdout="out\n", stderr="", display="", error="",
        elapsed=0.1, cell=1, added=[], removed=[], namespace=[], images=[])
    return "ran"


async def _run_cell(telemetry, context) -> None:
    registry = _registry_from_tools((Tool("cell", "draws a kernel cell", _kernel_cell, {}),))
    await turn_dispatch.dispatch_batch(
        [PendingToolCall("1", "cell", ["{}"])], telemetry, 0, False, tool_errors.ToolErrorTracker(),
        registry, context, asyncio.get_running_loop())


def test_a_tool_call_draws_in_the_window_of_the_turn_that_made_it(monkeypatch):
    async def main():
        loop = asyncio.get_running_loop()
        main_sb, child = screen_scrollback.Scrollback(), screen_scrollback.Scrollback()
        panes = [screen.Pane(loop, scrollback, demo.Unseen(80)) for scrollback in (main_sb, child)]
        monkeypatch.setattr("sys.stderr", screen._ScreenStdout(panes[0], None))
        with screen.writing(panes[1]):
            await _run_cell(runtime.Telemetry(), ToolContext())
        await _settle()
        return _text(main_sb), _text(child)

    main_text, child_text = asyncio.run(main())

    assert CELL_CODE in child_text
    assert CELL_CODE not in main_text


def _worker(tmp_path) -> None:
    agent = tmp_path / ".js" / "etc" / "agents" / "subagents" / "worker"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")


@pytest.mark.parametrize("window_max", ["9", "1"])
def test_a_subagents_kernel_cell_never_draws_in_window_1(monkeypatch, tmp_path, window_max):
    """With a window the cell lands there; with none free (WINDOW_MAX 1) it is
    drawn nowhere, as the subagent's answers and tool calls are not."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("JS_WINDOW_MAX", window_max)
    monkeypatch.setenv("JS_WINDOW_CLOSE", "never")
    monkeypatch.setenv("JS_TOOLS_DISPLAY", "2")  # at 1 a cell is only counted
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    _worker(tmp_path)
    seen: dict = {}

    async def turn(cfg, system, messages, telemetry, **kwargs):
        if cfg.agent_id == "subagents/worker":
            seen["child_session"] = cfg.session_file
            await _run_cell(telemetry, kwargs.get("tool_context") or ToolContext(cwd=tmp_path))
            messages.append({"role": "assistant", "content": "child done"})
            return
        context = ToolContext(cwd=tmp_path)
        context.config = cfg
        seen["result"] = await subagents.task_async(tasks=["work"], agent_id="worker", context=context)
        messages.append({"role": "assistant", "content": "main done"})

    async def script(on_line):
        windows = subagents.window_opener.get().__self__
        await on_line("launch a worker")
        await _until(lambda: "result" in seen)
        await _settle()
        seen["main"] = _text(windows.windows.view(1).scrollback)
        child = windows.windows.view(2)
        seen["child"] = _text(child.scrollback) if child is not None else None

    monkeypatch.setattr(cli.runtime, "run_turn_async", turn)
    run_async(monkeypatch, from_env(), script)

    assert CELL_CODE not in seen["main"]
    if window_max == "9":
        assert CELL_CODE in seen["child"]
    else:
        assert seen["child"] is None
    # The subagent's start and end lines, each once.
    handle = seen["child_session"].parent.name
    assert len([line for line in seen["main"].splitlines() if handle in line]) == 2


PARAGRAPHS = ["First paragraph of the reply.\n\n", "Second paragraph", " ends here.\n\nThe third.\n"]


def _streamed(draw, markdown: bool = True) -> str:
    """A reply streamed in a window through the console, ``draw`` called with
    the window's pane between two of its chunks; what the window shows."""
    async def main():
        pane = screen.Pane(asyncio.get_running_loop(), screen_scrollback.Scrollback(), demo.Unseen(80))
        pane.print("printed before\n")
        await _settle()
        assert "printed before" in _text(pane.scrollback)
        sink = console.ConsoleSink(runtime.Telemetry(pane=pane))
        stream = output.Key()
        sink.emit(output.event("stream_open", stream=stream))
        for n, chunk in enumerate(PARAGRAPHS):
            sink.emit(output.event("answer", stream=stream, text=chunk, markdown=markdown, suppressed=False))
            await asyncio.sleep(0.15)  # past the Display's redraw interval
            if n == 0:
                draw(pane)
                await _settle()
                # It shows at once, and not when the reply has ended.
                assert "DRAWN" in _text(pane.scrollback)
        sink.emit(output.event("answer_end", stream=stream, suppressed=False))
        pane.print("printed after\n")
        await _settle()
        return _text(pane.scrollback)

    return asyncio.run(main())


def _print(pane) -> None:
    with screen.writing(pane):
        screen._ScreenStdout(pane, None).write("DRAWN\n")


def _start_subagent(pane) -> None:
    with screen.writing(pane), contextlib.redirect_stderr(screen._ScreenStdout(pane, None)):
        console.ConsoleSink(None).emit(output.event(
            "subagent_start", agent="w", index=1, total=1, label="DRAWN", model="m", effort="", window=2))


def _think(pane) -> None:
    block = pane.reasoning(2)
    block.append("DRAWN")
    block.finish()


@pytest.mark.parametrize("markdown", [True, False])
@pytest.mark.parametrize("draw", [_print, _start_subagent, _think, lambda pane: pane.exchange().open("DRAWN\n"),
                                  lambda pane: pane.folded("DRAWN\n", "DRAWN\nwhole\n")])
def test_what_is_drawn_while_a_reply_streams_lands_above_it(draw, markdown):
    shown = _streamed(draw, markdown)

    before, _drawn, reply = shown.partition("DRAWN")
    assert "printed before" in before and "paragraph" not in before
    first, second, third, after = (reply.index(part) for part in (
        "First paragraph", "Second paragraph ends here.", "The third.", "printed after"))
    assert first < second < third < after


def test_a_tool_row_opened_above_a_reply_finishes_where_it_stands():
    rows = []

    def draw(pane) -> None:
        row = pane.exchange()
        row.open("running\n")
        rows.append(row)
        pane.print("then a line\n")
        row.close("DRAWN\n")

    lines = [line for line in _streamed(draw).splitlines() if line]
    assert lines[:4] == ["printed before", "DRAWN", "then a line", "● First paragraph of the reply."]


def test_a_line_not_yet_ended_waits_for_its_end_or_the_replys():
    scrollback = screen_scrollback.Scrollback()
    reply = scrollback.reply()
    reply.update("the reply\n")
    scrollback.append("half ")
    scrollback.flush()
    assert _text(scrollback) == "the reply\n"
    scrollback.append("a line\nmore")
    scrollback.flush()
    assert _text(scrollback) == "half a line\nthe reply\n"
    reply.commit("the whole reply\n")
    reply.end()
    assert _text(scrollback) == "half a line\nthe whole reply\nmore"


def test_a_reply_longer_than_the_scrollback_keeps_its_end():
    fset.bind_settings({"SCROLLBACK_LINES_MAX": 5})
    try:
        scrollback = screen_scrollback.Scrollback()
        reply = scrollback.reply()
        for n in range(9):
            reply.commit(f"row {n}\n")
            reply.update("live\n" * (n % 3))
            scrollback.append(f"printed {n}\n")
        reply.commit("the end\n")
        # The two live rows under row 8 were on screen, and counted, before the end replaced them.
        assert _text(scrollback) == "row 7\nrow 8\nthe end\n"
    finally:
        fset.bind_settings(None)


def test_a_cleared_window_goes_on_with_the_reply_that_streams():
    scrollback = screen_scrollback.Scrollback()
    reply = scrollback.reply()
    reply.commit("one\n")
    scrollback.clear()
    assert scrollback.text == ""
    reply.commit("two\n")
    scrollback.append("printed\n")
    assert _text(scrollback) == "printed\ntwo\n"


def test_a_kernel_cell_folds_in_a_window_and_prints_whole_elsewhere(monkeypatch, capsys):
    # KERNEL_LINES_MAX is a display setting, read from the operator's store.
    settings.bind_screen_settings({"KERNEL_LINES_MAX": 2})
    scrollback = screen_scrollback.Scrollback()
    cell = output.event(
        "kernel_execution", context=ToolContext(), level="normal", code="x = 1",
        stdout="".join(f"{n}\n" for n in range(20)), stderr="", display="", error="", elapsed=0.1, cell=1,
        added=[], removed=[], namespace=[], images=[])

    with monkeypatch.context() as patched:
        patched.setattr("sys.stderr", screen._ScreenStdout(pane_on(scrollback), None))
        console.ConsoleSink(None).emit(cell)
    folded = _text(scrollback)
    scrollback.toggle_all()
    assert "19" in _text(scrollback) and "19" not in folded

    console.ConsoleSink(None).emit(cell)
    assert "19" in capsys.readouterr().err
