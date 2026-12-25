"""A message for the turn ends what its tool call waits on, so the model reads
it at once. What the call waited on goes on, and is still the turn's: ^C stops
it with the turn."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace

import pytest
from repl_driver import run_on_screen, until, within
from test_terminal_reader import _gone
from turn_driver import config, reply

from js import runtime
from js.config import from_env
from js.toolkit import kernel, outcome, shell, subagents, terminal
from js.toolkit.core import MESSAGE_CAME, ToolContext, call_scope
from js.toolkit.registry import _registry_from_tools


@pytest.fixture
def context(tmp_path):
    context = ToolContext(cwd=tmp_path)
    context.came = []
    context.stops.message_waits = lambda: bool(context.came)
    yield context
    for job in [job for job in shell._JOBS.values() if job.owner == context.task_owner and job.running()]:
        job.process.kill()
    if context.kernel is not None:
        context.kernel.end()


def tell(context, after: float = 0.0) -> None:
    """A message comes for the turn of ``context`` in ``after`` seconds."""
    def come() -> None:
        context.came.append("hello")
        context.stops.wake()

    threading.Timer(after, come).start()


def job_of(context):
    return next(job for job in shell._JOBS.values() if job.owner == context.task_owner)


def tells_of_a_running_job(result, context) -> bool:
    """Whether ``result`` names, by its pid, a job of ``context`` that runs."""
    return any(job.running() and str(job.process.pid) in result
               for job in shell._JOBS.values() if job.owner == context.task_owner)


def timed(call, *args, **kwargs):
    started = time.monotonic()
    return call(*args, **kwargs), time.monotonic() - started


@pytest.mark.parametrize("kill_unfinished", [False, True])
def test_it_ends_the_wait_on_a_command_and_not_the_command(context, kill_unfinished):
    context.shell_kill_unfinished = kill_unfinished
    tell(context, 0.3)
    result, took = timed(shell.shell, "echo begun; sleep 30", timeout=20, context=context)
    assert took < 5
    assert result.startswith(MESSAGE_CAME) and "begun" in result
    assert tells_of_a_running_job(result, context)

    tell(context, 0.3)
    result, took = timed(shell.shell, action="wait", timeout=20, context=context)
    assert took < 5 and result.startswith(MESSAGE_CAME)
    assert job_of(context).running()


def test_a_wait_that_runs_out_is_no_message(context):
    result = shell.shell("sleep 30", timeout=1, context=context)
    assert MESSAGE_CAME not in result and tells_of_a_running_job(result, context)


def test_a_call_behind_it_in_the_batch_still_ends_a_short_command(context, monkeypatch):
    monkeypatch.setattr(shell, "MESSAGE_WAIT_S", 0.5)
    tell(context)
    time.sleep(0.05)
    assert outcome.shell_exit(shell.shell("echo short", timeout=20, context=context)) == (0, "short\n")
    result, took = timed(shell.shell, "sleep 30", timeout=20, context=context)
    assert took < 5 and tells_of_a_running_job(result, context)


def test_a_cells_call_gets_the_whole_command(context):
    """Its result goes to code, which has no message to read."""
    tell(context, 0.1)
    with call_scope("cell", for_model=False):
        assert outcome.shell_exit(shell.shell("sleep 1", timeout=20, context=context)) == (0, "")


@pytest.mark.skipif(bool(kernel.missing()), reason="IPython is not installed")
def test_it_ends_the_wait_on_a_cell_and_not_the_cell(context):
    tell(context, 0.3)
    result, took = timed(kernel.kernel, "import os, time\nwhile not os.path.exists('go'): time.sleep(0.01)\nprint('over')",
                         timeout=20, context=context)
    assert took < 10 and MESSAGE_CAME in result and context.kernel.running
    tell(context, 0.1)
    result, took = timed(kernel.kernel, action="wait", timeout=20, context=context)
    assert took < 10 and MESSAGE_CAME in result and context.kernel.running
    context.came.clear()
    (context.cwd / "go").touch()
    result = kernel.kernel(action="wait", timeout=20, context=context)
    assert "over" in result


@pytest.mark.parametrize("cancelled", [True, False])
def test_what_it_left_running_ends_with_a_turn_that_is_stopped(monkeypatch, tmp_path, context, cancelled):
    answering = asyncio.Event()

    async def model(**kwargs):
        if kwargs["messages"][-1].role == "user":
            return reply(("c1", "shell", json.dumps({"command": "sleep 30"})))
        answering.set()
        if cancelled:
            await asyncio.Event().wait()
        return reply(text="ok")

    async def drive() -> None:
        turn = asyncio.create_task(runtime.run_turn_async(
            config(tmp_path), "system", [{"role": "user", "content": "go"}], runtime.Telemetry(None),
            tool_registry=_registry_from_tools(shell.tools()), tool_context=context, suppress_output=True))
        await until(context.stops.waiting_on, "the command to be waited on")
        tell(context)
        await within(answering.wait(), "the model to be asked again")
        assert job_of(context).running()
        if cancelled:
            turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    asyncio.run(drive())
    job = job_of(context)
    if cancelled:
        assert job.process.wait(5).returncode == -9
    else:
        assert job.running()
    assert context.stops.cut == []


def test_a_typed_line_reaches_the_model_while_the_command_runs(monkeypatch, tmp_path):
    asked = []
    registry = _registry_from_tools(shell.tools())
    run_turn = runtime.run_turn_async

    async def turn(*args, **kwargs):
        await run_turn(*args, **{**kwargs, "tool_registry": registry})

    def model(**kwargs):
        asked.append((time.monotonic(), kwargs["messages"][-1]))
        return reply(("c1", "shell", json.dumps({"command": "sleep 30"}))) if len(asked) == 1 else reply(text="ok")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(runtime, "run_turn_async", turn)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    context = runtime.T.STOCK_CONTEXT

    async def script(live):
        live._pipe.send_text("go\r")
        await until(context.stops.waiting_on, "the command to be waited on")
        sent = time.monotonic()
        live._pipe.send_text("and this\r")
        await until(lambda: len(asked) == 2, "the model to be asked again")
        assert asked[1][0] - sent < 5
        assert "and this" in str(asked[1][1].parts)
        await live.idle()
        assert shell.shell(action="kill", context=context).startswith(outcome.KILLED)

    run_on_screen(monkeypatch, from_env(), script)


def test_it_ends_a_subagents_wait_on_its_own_subagents(context):
    context.task_depth = 1

    async def drive() -> bool:
        work = asyncio.ensure_future(asyncio.sleep(30))
        asyncio.get_running_loop().call_later(0.1, context.came.append, "hello")
        try:
            return await within(subagents._until_done_or_told(work, context), "the wait to end")
        finally:
            work.cancel()

    assert asyncio.run(drive()) is False


def test_a_line_typed_in_a_subagents_window_wakes_its_wait(context):
    from js import subagent_windows

    woken = []
    window = SimpleNamespace(benchmark=False, busy=lambda: True, inbox=[], context=context, agent="a",
                             writing=lambda: context.stoppable(lambda: None))
    with context.stoppable(lambda: None, wake=lambda: woken.append(list(window.inbox))):
        subagent_windows.SubagentWindow.send(window, "hello", "hello")
    assert woken == [[("hello", "hello")]]


@pytest.mark.parametrize("stopped", [False, True])
def test_a_terminal_sessions_wait_is_left_and_the_program_goes_on(context, stopped):
    def session(action, **args):
        return timed(terminal.ptyd, action, context=context, **args)

    session("start", command="cat", timeout_ms=2000)
    try:
        if stopped:
            threading.Timer(0.3, context.stops.stop).start()
        else:
            tell(context, 0.3)
        left, took = session("do", actions=[{"text": "one\n"}], until={"regex": "never shown"}, timeout_ms=3000)
        assert took < 2 and "main" in left
        assert left.startswith(MESSAGE_CAME) is not stopped
        context.came.clear()
        context.stops.rearm()
        # The reply to the wait that was left is not taken for this one's.
        shown, _ = session("do", actions=[{"text": "two\n"}], until={"regex": "two"}, timeout_ms=5000)
        assert "two" in shown and "never shown" not in shown
    finally:
        terminal.close_terminal_sessions(context)


def test_a_terminal_sessions_start_that_is_left_keeps_the_session(context):
    tell(context, 0.3)
    left, took = timed(terminal.ptyd, "start", command="echo up; sleep 30", until={"regex": "never shown"},
                       timeout_ms=3000, context=context)
    try:
        assert took < 2 and left.startswith(MESSAGE_CAME)
        context.came.clear()
        assert "up" in terminal.ptyd("view", context=context)
        assert context.terminal_sessions["main"].pid > 1
    finally:
        terminal.close_terminal_sessions(context)


def test_a_terminal_session_whose_wait_was_left_lists_and_closes_at_once(context):
    terminal.ptyd("start", command="sleep 60", timeout_ms=2000, context=context)
    pid = context.terminal_sessions["main"].pid
    tell(context, 0.2)
    terminal.ptyd("do", until={"regex": "never shown"}, timeout_ms=30000, view="full", context=context)
    listed, took = timed(terminal.ptyd, "list", context=context)
    assert took < 3 and "sleep 60" in listed
    assert context.terminal_sessions["main"].process.poll() is None
    _, took = timed(terminal.close_terminal_sessions, context)
    assert took < 3
    assert _gone(pid)
