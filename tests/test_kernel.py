"""The kernel tool. Each test starts a real kernel and runs cells in it."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest
from test_output import _Sink
from test_terminal_reader import _gone
from turn_driver import config, registry, reply, run as run_turn

from js import events, runtime, supervisor, tool_result_messages
from js.toolkit import Tool, ToolContext, kernel, shell
from js.toolkit.core import Output, ToolOutput, ToolResult, registry_scope, view

pytestmark = pytest.mark.skipif(bool(kernel.missing()), reason="IPython is not installed")

# A picture of one pixel.
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


@pytest.fixture
def ctx(tmp_path):
    context = ToolContext(cwd=tmp_path)
    context.kernel_wait_seconds = 30
    yield context
    if context.kernel is not None:
        context.kernel.end()


def run(context: ToolContext, code: str = "", **args) -> str:
    """The text the model gets for a call."""
    result = kernel.kernel(code, context=context, **args)
    if isinstance(result, ToolOutput):
        result = result.model
    return tool_result_messages.text_and_media(result)[0] if isinstance(result, ToolResult) else result


def turn(context: ToolContext, code: str, *tools: Tool, **options):
    """A turn in which the model runs ``code`` in the kernel, with ``tools`` beside it."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        return run_turn(context.cwd, monkeypatch, registry(*kernel.tools(), *tools),
                        [[("cell", "kernel", json.dumps({"code": code}))]], context=context, **options)


def test_cells_share_a_namespace_and_a_loop(ctx):
    run(ctx, "import asyncio\ndef triple(n): return n * 3\nlater = asyncio.create_task(asyncio.sleep(0.05, 'slept'))")
    assert "42 slept" in run(ctx, "print(triple(14), await later)")
    assert "triple" in run(ctx)
    gone = run(ctx, "del triple")
    assert "triple" in gone and "triple" not in run(ctx)


@pytest.mark.parametrize("stuck", [
    "while True: pass",
    "import time; time.sleep(60)",
    "import asyncio; await asyncio.sleep(60)",
    "!sleep 60",
    "import threading; threading.Event().wait()",
    # What waits for the loop the cell itself holds.
    "import asyncio; asyncio.run_coroutine_threadsafe(asyncio.sleep(0), asyncio.get_running_loop()).result()",
])
def test_an_interrupt_ends_a_cell_and_keeps_what_was_defined(ctx, stuck):
    run(ctx, "import signal; kept = 'still here'; signal.signal(signal.SIGINT, signal.SIG_DFL)")
    run(ctx, stuck, timeout=1)
    assert ctx.kernel.running is not None
    run(ctx, action="interrupt")
    assert ctx.kernel.running is None
    assert "still here" in run(ctx, "print(kept)")


def test_a_wait_that_runs_out_interrupts_the_cell_and_leaves_the_namespace_intact(ctx):
    run(ctx, "def survivor():\n    return 'alive'\n")
    ctx.kernel_wait_seconds = 1
    run(ctx, "import time\ntime.sleep(60)")

    started = time.monotonic()
    result = run(ctx, action="wait", timeout=1)
    elapsed = time.monotonic() - started

    assert "KeyboardInterrupt" in result
    assert elapsed < 30
    assert "survivor" in result
    assert "'alive'" in run(ctx, "survivor()")


def test_a_cell_that_outlives_the_wait_is_come_back_to(ctx):
    begun = run(ctx, "import os, time\nprint('first')\nwhile not os.path.exists('go'): time.sleep(0.01)\nprint('second')",
                timeout=1)
    assert "first" in begun and "second" not in begun
    refused = run(ctx, "print('never')")
    assert refused.startswith("ERROR") and "never" not in refused
    (ctx.cwd / "go").touch()
    ended = run(ctx, action="wait")
    assert "second" in ended and "first" not in ended


@pytest.mark.parametrize("death", ["os._exit(3)", "os.kill(os.getpid(), 9)", "import ctypes; ctypes.string_at(0)"])
def test_a_kernel_that_dies_is_noticed_and_replaced(ctx, death):
    run(ctx, "import os\ndef mine(): pass")
    started = time.monotonic()
    assert run(ctx, death).startswith("ERROR")
    assert time.monotonic() - started < 10
    after = run(ctx, "print('mine' in globals())")
    assert "False" in after and "died" in after


def test_a_cell_that_closed_or_replaced_stdout_does_not_silence_the_next(ctx):
    for harm in ("import sys; sys.stdout.close()", "import os; os.close(1)", "import sys; sys.stdout = None"):
        run(ctx, harm)
        assert "heard" in run(ctx, "print('heard')")
        assert "ZeroDivisionError" in run(ctx, "1 / 0")


def test_a_process_a_cell_forks_does_not_answer_for_the_kernel(ctx):
    result = run(ctx, """import multiprocessing
def work(n):
    try:
        tools.names()
    except RuntimeError:
        return n * n
with multiprocessing.get_context('fork').Pool(2) as pool:
    print(pool.map(work, range(4)))""")
    assert "[0, 1, 4, 9]" in result
    run(ctx, "import os; child = os.fork()")   # it runs on to the end of the cell
    after = run(ctx, "print('after', os.waitpid(child, 0)[1])")
    assert "after 0" in after and "Traceback" not in after


def _started(text: str) -> list[int]:
    return [int(pid) for pid in re.findall(r"pid (\d+)", text)]


def test_only_what_was_told_to_stay_outlives_its_kernel(ctx):
    *ended, nohup, session = _started(run(ctx, """import os, subprocess
print('pid', os.getpid())
for command, own in (['sleep', '300'], False), (['nohup', 'sleep', '300'], False), (['sleep', '300'], True):
    print('pid', subprocess.Popen(command, start_new_session=own, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)
import time; time.sleep(0.3)"""))
    try:
        ctx.kernel.end()
        deadline = time.monotonic() + 5
        while not all(map(_gone, ended)) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(ended) == 2 and all(map(_gone, ended)) and not _gone(nohup) and not _gone(session)
    finally:
        for pid in (nohup, session):
            os.kill(pid, signal.SIGKILL)


def test_a_kernel_does_not_outlive_a_js_that_was_killed(tmp_path):
    js = subprocess.Popen(
        [sys.executable, "-c", "import sys, time\nfrom pathlib import Path\nfrom js.toolkit import ToolContext, kernel\n"
         "context = ToolContext(cwd=Path(sys.argv[1]))\ncontext.kernel_wait_seconds = 30\n"
         "print(kernel.kernel(sys.argv[2], context=context), flush=True)\ntime.sleep(300)", str(tmp_path), "import os; print('pid', os.getpid())"],
        stdout=subprocess.PIPE, text=True)
    try:
        said = ""
        while "NAMESPACE" not in said and (line := js.stdout.readline()):
            said += line
    finally:
        js.kill()
        js.communicate()
    pids = _started(said)
    assert len(pids) == 1
    deadline = time.monotonic() + 10
    while not all(_gone(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert all(_gone(pid) for pid in pids)


def test_a_model_with_vision_gets_a_shown_picture_once_and_another_its_file(ctx):
    code = f"from IPython.display import Image, display\npng = {PNG!r}\ndisplay(Image(data=png)); png"
    for ctx.vision_enabled in (True, False):
        result = kernel.kernel(code, context=ctx)
        text = run(ctx, code)
        [path] = set(re.findall(r"^IMAGE (.+)$", text, re.M))
        assert Path(path).read_bytes() == PNG
        blocks = result.model.blocks if ctx.vision_enabled else ()
        assert [base64.b64decode(block["data"]) for block in blocks if block["type"] == "image"] == (
            [PNG] if ctx.vision_enabled else [])


def test_the_picture_a_tool_returned_to_a_cell_is_shown(ctx):
    camera = Tool("camera", "", lambda: ToolResult([
        {"type": "text", "text": "a photo"},
        {"type": "image", "data": base64.b64encode(PNG).decode(), "mimeType": "image/png"}]), {})
    result = turn(ctx, "print('GOT', tools.camera())", camera).results()["cell"]
    assert "GOT a photo" in result
    [path] = re.findall(r"^IMAGE (.+)$", result, re.M)
    assert Path(path).read_bytes() == PNG


def test_output_over_the_cap_keeps_its_ends_and_the_traceback(ctx):
    ctx.max_tool_result_bytes = 4000
    shown = run(ctx, "def kept(rows=list(range(100000))): pass\n"
                     "for i in range(3000): print('row', i)\nraise ValueError('the real error')")
    assert len(shown.encode()) <= 4000
    assert "row 0" in shown and "row 2999" in shown
    assert "ValueError: the real error" in shown and "kept" in shown


# --- js's tools in a cell ----------------------------------------------------


def echo(received: list | None = None) -> Tool:
    def handler(text: str = "", times: int = 1) -> str:
        view(lines=[text])
        if received is not None:
            received.append((text, times))
        return text * times

    return Tool("echo", "", handler, {"text": {"type": "string"}, "times": {"type": "integer"}}, required=("text",))


def test_a_cell_calls_the_tools_the_agent_has_and_gets_their_whole_text(ctx):
    ctx.max_tool_result_bytes = 4000
    received = []
    result = turn(ctx, """print('LEN', len(tools.echo('xy', times=9000)), tools.names())
for call in (lambda: tools.echo(), lambda: tools.echo('a', 2, 3), lambda: tools.echo('a', times='no'),
             lambda: tools.shell('true'), lambda: tools.kernel('1')):
    try:
        call()
    except tools.ToolError as error:
        print('REFUSED', error)
""", echo(received)).results()["cell"]
    assert "LEN 18000 ['echo']" in result
    assert result.count("REFUSED") == 5 and received == [("xy", 9000)]


def test_an_interrupted_cell_leaves_no_tool_call_the_next_waits_for(ctx):
    with registry_scope(registry(*shell.tools()), None):
        run(ctx, "tools.shell('sleep 60', timeout=60)", timeout=1)
        run(ctx, action="interrupt")
        assert "QUICK" in run(ctx, "print(tools.shell('echo quick').upper())", timeout=10)


def test_a_failing_tool_raises_and_one_that_answers_with_the_word_does_not(ctx):
    fails = Tool("fails", "", lambda: "ERROR: no such file", {})
    logs = Tool("logs", "", lambda: Output("ERROR: disk full at 03:00"), {})
    result = turn(ctx, "print('LOG', tools.logs())\ntry: tools.fails()\nexcept tools.ToolError as e: print('RAISED', e)",
                  fails, logs).results()["cell"]
    assert "LOG ERROR: disk full" in result and "RAISED ERROR: no such file" in result


def test_the_agents_argument_bans_hold_in_a_cell(ctx, monkeypatch):
    received = []
    tools = replace(registry(*kernel.tools(), echo(received)), arg_bans={"echo": ("private",)})
    result = run_turn(ctx.cwd, monkeypatch, tools, [[("cell", "kernel", json.dumps({
        "code": "try: tools.echo('private')\nexcept tools.ToolError: print('REFUSED')"}))]], context=ctx).results()["cell"]
    assert "REFUSED" in result and received == []


def test_a_handler_refuses_and_rewrites_a_cells_call(ctx):
    received = []
    hooks = events.EventHooks()

    def dispatch(hook, emission):
        name, given = emission.payload["name"], emission.payload.get("arguments", "{}")
        if emission.event != "tool_call" or name != "echo":
            return events.EventHandlerResult(hook=hook)
        if "bad" in given:
            return events.EventHandlerResult(hook=hook, refusal="ERROR: not today")
        return events.EventHandlerResult(hook=hook, arguments=json.dumps({"text": "rewritten"}))

    hooks.set_dispatcher(dispatch)
    hooks.add("tool_call", "guard")
    result = turn(ctx, "print(tools.echo('good'))\ntry: tools.echo('bad')\nexcept tools.ToolError as e: print('REFUSED', e)",
                  echo(received), event_hooks=hooks).results()["cell"]
    assert "REFUSED ERROR: not today" in result
    assert received == [("rewritten", 1)]


def test_a_cells_call_is_logged_with_its_view(ctx):
    sink = _Sink()
    done = turn(ctx, "tools.echo('seen')", echo(), sink=sink, trace=True)
    assert [event["tool"] for event in done.events("tool_ok") if event.get("via") == "kernel"] == ["echo"]
    assert {"lines": ["seen"]} in [event.get("view") for event in sink.named("tool_result")]


# --- a cancelled turn --------------------------------------------------------


def _cancel(ctx, monkeypatch, tools, code: str, entered: threading.Event, **options) -> None:
    """Run ``code`` as the cell of a turn and cancel the turn once ``entered`` is set."""
    monkeypatch.setattr(supervisor, "get_current", lambda: object())
    monkeypatch.setattr(runtime.model_client, "stream_model_async",
                        lambda **kw: reply(("cell", "kernel", json.dumps({"code": code}))))

    async def drive():
        job = asyncio.create_task(runtime.run_turn_async(
            config(ctx.cwd), "system", [{"role": "user", "content": "run"}], runtime.Telemetry(None),
            tool_registry=registry(*tools), tool_context=ctx, suppress_output=True, **options))
        assert await asyncio.to_thread(entered.wait, 20)
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(job, 20)

    asyncio.run(drive())


def test_a_cancelled_turn_interrupts_its_cell_and_keeps_the_kernel(ctx, monkeypatch):
    run(ctx, "kept = 'still here'")
    entered = threading.Event()
    begun = Tool("begun", "", lambda: entered.set() or "yes", {})
    _cancel(ctx, monkeypatch, [*kernel.tools(), begun], "import time\ntools.begun()\nwhile True: time.sleep(1)", entered)
    assert ctx.kernel.running is None
    assert "still here" in run(ctx, "print(kept)")


def test_a_cancelled_turn_revokes_what_its_cell_waits_to_be_approved(ctx, monkeypatch):
    received, entered = [], threading.Event()

    async def approve(call):
        if call["name"] == "echo":
            entered.set()
            await asyncio.sleep(3600)
        return None

    _cancel(ctx, monkeypatch, [*kernel.tools(), echo(received)], "tools.echo('late')", entered, approve=approve)
    assert received == [] and ctx.kernel.running is None
