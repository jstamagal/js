"""What window 1 shows while subagents work: a subagent's kernel cells land in
its own window, or nowhere when it has none; window 1 has each subagent line
once; a subagent's line waits for a reply
streaming in its window to end."""

from __future__ import annotations

import asyncio
import io
import re

import pytest
from repl_driver import run_async

from js import (
    cli,
    console,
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


class _App:
    def invalidate(self) -> None:
        pass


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
        monkeypatch.setattr("sys.stderr", screen._ScreenStdout(loop, main_sb, None))
        with screen.writing(child):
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


def _reply(markdown: bool, notice_at: int, chunks: list[str]) -> str:
    """A reply streamed in window 1 through the console, a subagent's line
    arriving after chunk ``notice_at``; what window 1 shows."""
    async def main():
        loop = asyncio.get_running_loop()
        sb = screen_scrollback.Scrollback()
        out = screen._ScreenStdout(loop, sb, None)
        telemetry = runtime.Telemetry()
        telemetry.display_factory = lambda md: screen.reply_display(loop, sb, _App(), md, out.write, out.flush)
        sink = console.ConsoleSink(telemetry)
        stream = output.Key()
        sink.emit(output.event("stream_open", stream=stream))
        for n, chunk in enumerate(chunks):
            sink.emit(output.event("answer", stream=stream, text=chunk, markdown=markdown, suppressed=False))
            await asyncio.sleep(0.15)  # past the Display's redraw interval
            if n == notice_at:
                out.write_notice("*** NOTICE\n")
                await _settle()
        sink.emit(output.event("answer_end", stream=stream, suppressed=False))
        await _settle()
        return _text(sb)

    return asyncio.run(main())


@pytest.mark.parametrize("markdown", [True, False])
def test_a_subagent_line_waits_for_the_streaming_reply_to_end(markdown):
    shown = _reply(markdown, 0, ["First paragraph of the reply.\n\n", "Second paragraph", " ends here.\n"])

    reply, _sep, after = shown.partition("NOTICE")
    assert "First paragraph" in reply and "ends here." in reply
    assert after.strip() == ""


def test_a_notice_with_no_reply_streaming_is_shown_at_once():
    sb = screen_scrollback.Scrollback()

    sb.notice("*** one\n")
    sb.reply_open()
    sb.notice("*** two\n")
    held = _text(sb)
    sb.reply_close()

    assert "one" in held and "two" not in held
    assert _text(sb).index("one") < _text(sb).index("two")


def test_the_tee_passes_the_screens_folds_on_so_a_kernel_cell_folds(monkeypatch):
    folds: list[tuple[str, str]] = []

    class Screen(io.StringIO):
        def write_folded(self, folded: str, whole: str) -> None:
            folds.append((folded, whole))

        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stderr", Screen())
    # KERNEL_LINES_MAX is a display setting, read from the operator's store.
    settings.bind_screen_settings({"KERNEL_LINES_MAX": 2})
    context = ToolContext()
    console.ConsoleSink(None).emit(output.event(
        "kernel_execution", context=context, level="normal", code="x = 1", stdout="".join(f"{n}\n" for n in range(20)),
        stderr="", display="", error="", elapsed=0.1, cell=1, added=[], removed=[], namespace=[], images=[]))

    (folded, whole), = folds
    assert "19" in whole and "19" not in folded
