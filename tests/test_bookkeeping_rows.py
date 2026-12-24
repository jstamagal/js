"""The calls an agent makes to look at or steer its own work are counted in the
row of their run like any other call, and Ctrl-O shows what each returned.
Through the REPL a `task` list made while tasks run and their results arrive is
drawn once."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types

import pytest
from repl_driver import pane_on, run_async
from test_runtime_offline_integration import model_text_result, model_tool_call_result

from js import cli, fset, runtime, screen_scrollback
from js.config import from_env
from js.console import ToolTrace
from js.control_sequences import SGR
from js.toolkit import ToolContext, subagents, task_jobs
from js.toolkit.tool_screen import tool_output

# A worker's label no other text on the screen holds.
LABEL = "zebra-label-7"


class Workers:
    """Stands in for the child turns: each runs until its item is released."""

    def __init__(self) -> None:
        self.release: dict[str, threading.Event] = {}

    def gate(self, item: str) -> threading.Event:
        return self.release.setdefault(item, threading.Event())

    async def run(self, idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        while not self.gate(item).is_set():
            await asyncio.sleep(0.01)
        return f"result of {item}"


@pytest.fixture
def workers(monkeypatch, loop_sup):
    fake = Workers()
    monkeypatch.setattr(subagents, "_run_one_task_async", fake.run)
    yield fake
    for gate in list(fake.release.values()):
        gate.set()


def _context(*, main: bool = True) -> ToolContext:
    ctx = ToolContext()
    ctx.config = types.SimpleNamespace(lock_subagent_model=False, prompt_roots=None)
    ctx.delivers_task_results = main
    return ctx


def _launched_handle(receipt: str, ctx: ToolContext) -> str:
    return next(job.id for job in task_jobs.jobs(ctx.task_owner) if job.id in receipt)


def _until(check, what: str) -> None:
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def test_every_task_action_is_counted_in_one_row_with_its_result_folded(workers):
    ctx = _context()
    first = subagents.task(tasks=["alpha", LABEL], agent_id="do", context=ctx)
    second = subagents.task(tasks=["gamma"], agent_id="look", context=ctx)
    job, other = _launched_handle(first, ctx), _launched_handle(second, ctx)
    workers.gate("gamma").set()
    _until(lambda: not task_jobs.find(other, ctx.task_owner).running(), "the second task to finish")

    calls = [
        {"action": "list"},
        {"action": "poll", "handle": job},
        {"action": "poll", "handle": f"{job}.2"},
        {"action": "poll", "handle": other},
        {"action": "send", "handle": f"{job}.1", "message": "also run the tests\nand report back"},
        {"action": "pause", "handle": job},
        {"action": "resume", "handle": job},
        {"action": "kill", "handle": other},
    ]
    scroll = screen_scrollback.Scrollback()
    trace = ToolTrace(runtime.Telemetry(None, pane=pane_on(scroll)))
    results = []
    for args in calls:
        results.append(subagents.task(context=ctx, **args))
        trace.result(ctx, "task", results[-1], args=args, malformed=False, opened=None)
    trace.settle()

    def rows() -> list[str]:
        return [row for row in SGR.sub("", scroll.text).split("\n") if row.strip()]

    [row] = rows()
    assert str(len(calls)) in row and "failed" not in row
    # Behind the fold is every line of every result.
    scroll.toggle_all()
    whole = "".join("".join(rows()).replace(fset.setting_value("EXCHANGE_RAIL"), "").split())
    assert all("".join(line.split()) in whole for result in results for line in result.split("\n"))
    # A call that names no task failed.
    assert tool_output("task", subagents.task(action="poll", handle="t99.0", context=ctx)).failed


@pytest.mark.parametrize("action", ["poll", "wait"])
def test_a_finished_tasks_result_shows_on_stdout_while_debugging(workers, capsys, action):
    ctx = _context(main=False)
    ctx.config.settings = {"DEBUG": True}
    job = _launched_handle(subagents.task(tasks=["alpha"], agent_id="do", background=True, context=ctx), ctx)
    workers.gate("alpha").set()
    _until(lambda: not task_jobs.find(job, ctx.task_owner).running(), "the task to finish")
    args = {"action": action, "handle": job}
    result = subagents.task(context=ctx, **args)

    ToolTrace(runtime.Telemetry(None)).result(ctx, "task", result, args=args, malformed=False, opened=None)

    assert "result of alpha" in SGR.sub("", capsys.readouterr().out)


def test_a_task_call_that_failed_shows_its_error_on_stdout(capsys):
    ctx = _context()
    ctx.config.settings = {}
    args = {"action": "wait"}
    result = subagents.task(context=ctx, **args) + "\nThe caller can continue in a new turn."

    shown = ToolTrace(runtime.Telemetry(None))
    shown.result(ctx, "task", result, args=args, malformed=False, opened=None)
    shown.settle()

    trace = SGR.sub("", capsys.readouterr().out)
    assert result[:30] in trace
    assert "The caller can continue in a new turn." in trace


def test_a_task_list_through_the_repl_is_one_row_and_drawn_once(workers, monkeypatch, tmp_path):
    # The main agent lists its tasks while three run and one finishes as the
    # call is made; the operator interrupts the model call after it.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    calls: list = []
    hang = asyncio.Event()

    async def stream(**kwargs):
        calls.append(kwargs)
        kwargs["on_reasoning"]("look at what runs\n")
        if len(calls) == 1:
            workers.gate("beta").set()
            return model_tool_call_result("task", [json.dumps({"action": "list"})], call_id="list")
        if len(calls) == 2:
            await hang.wait()
        kwargs["on_text"]("all fine")
        return model_text_result("all fine")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    monkeypatch.setattr(cli.runtime, "run_turn_async", runtime.run_turn_async)
    seen: dict[str, str] = {}
    parts: dict = {}

    def text(scrollback) -> str:
        scrollback.flush()
        return SGR.sub("", scrollback.text)

    async def script(on_line):
        ctx = runtime.T.STOCK_CONTEXT
        for item in ("alpha", "beta", LABEL):
            receipt = await subagents.task_async(tasks=[item], agent_id="do", context=ctx)
            assert not receipt.startswith("ERROR"), receipt
        await on_line("what is running")
        while len(calls) < 2:
            await asyncio.sleep(0.01)
        main = subagents.window_opener.get().__self__.windows.view(1).scrollback
        parts["on_interrupt"]()
        hang.set()
        await on_line("and now")
        while len(calls) < 3:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        seen["folded"] = text(main)
        main.toggle_all()
        seen["unfolded"] = text(main)
        main.toggle_all()
        seen["folded again"] = text(main)

    run_async(monkeypatch, from_env(), script, screen_parts=parts)

    assert len([row for row in seen["folded"].split("\n") if "task" in row]) == 1
    assert LABEL not in seen["folded"] and seen["folded again"] == seen["folded"]
    assert seen["unfolded"].count(LABEL) == 1, seen["unfolded"]
