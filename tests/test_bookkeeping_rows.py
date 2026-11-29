"""An agent's bookkeeping, the calls it makes only to look at or steer its
own work, is one row at TOOLS_DISPLAY 1: what the call did and how it came
out, its result folded behind the reasoning_toggle key. Through the REPL a
`task` list made while tasks run and their results arrive is drawn once."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types

import pytest
from repl_driver import run_async
from test_runtime_offline_integration import model_text_result, model_tool_call_result

from js import cli, runtime, settings, tool_display
from js.config import from_env
from js.control_sequences import SGR
from js.toolkit import ToolContext, subagents, task_jobs
from js.toolkit.registry import build_default_registry
from js.toolkit.tool_screen import _declarations, call_kind, tool_output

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
def workers(monkeypatch):
    fake = Workers()
    monkeypatch.setattr(subagents, "_run_one_task_async", fake.run)
    monkeypatch.setattr(task_jobs, "_JOBS", {})
    yield fake
    for gate in list(fake.release.values()):
        gate.set()


def _context(*, main: bool = True) -> ToolContext:
    ctx = ToolContext()
    ctx.config = types.SimpleNamespace(lock_subagent_model=False, prompt_roots=None)
    ctx.delivers_task_results = main
    return ctx


def _rows(name: str, args: dict, result, level: int = 1, width: int = 120) -> list[str]:
    shown = tool_display.render_exchange(name, args, result, level=level, plain=True, width=width)
    return [row for row in SGR.sub("", shown).split("\n") if row.strip()]


def _until(check, what: str) -> None:
    deadline = time.monotonic() + 5
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def test_each_task_action_is_one_row_naming_its_handle_with_its_result_folded(workers):
    ctx = _context()
    first = task_jobs.STARTED_LINE.match(subagents.task(tasks=["alpha", LABEL], agent_id="coder", context=ctx))
    second = task_jobs.STARTED_LINE.match(subagents.task(tasks=["gamma"], agent_id="reader", context=ctx))
    job, other = first.group(1), second.group(1)
    workers.gate("gamma").set()
    _until(lambda: not task_jobs.find(other, ctx.task_owner).running(), "the second task to finish")

    calls = [
        ({"action": "list"}, ""),
        ({"action": "poll", "handle": job}, job),
        ({"action": "poll", "handle": f"{job}.2"}, f"{job}.2"),
        ({"action": "poll", "handle": other}, other),
        ({"action": "send", "handle": f"{job}.1", "message": "also run the tests\nand report back"}, f"{job}.1"),
        ({"action": "pause", "handle": job}, job),
        ({"action": "resume", "handle": job}, job),
        ({"action": "kill", "handle": other}, other),
        ({"action": "wait", "handle": job}, job),
        ({"action": "poll", "handle": "t99"}, "t99"),
    ]
    for args, handle in calls:
        result = subagents.task(context=ctx, **args)
        [row] = _rows("task", args, result)
        assert args["action"] in row and handle in row
        # The result is behind the fold: its whole form holds every line of it.
        whole = "\n".join(_rows("task", args, result, level=3, width=2000))
        assert all(line.strip() in whole for line in result.split("\n") if line.strip())
    listed = subagents.task(action="list", context=ctx)
    assert LABEL in listed and LABEL not in _rows("task", {"action": "list"}, listed)[0]
    # A call that failed is one row too, marked as an error.
    assert tool_output("task", subagents.task(action="poll", handle="t99", context=ctx)).failed


def test_a_running_bookkeeping_call_is_one_row():
    assert len(_rows("task", {"action": "list"}, None)) == 1


def test_a_task_call_that_started_subagents_is_one_row_of_its_handles(workers):
    ctx = _context()
    for name, args in (("task", {"tasks": ["alpha", "beta"], "agent_id": "coder"}),
                       ("coder", {"tasks": ["alpha", "beta"]})):
        started = subagents.task(context=ctx, agent_id="coder", tasks=args["tasks"])
        job = task_jobs.STARTED_LINE.match(started).group(1)
        [row] = _rows(name, args, started)
        assert job in row and f"{job}.1" in row and f"{job}.2" in row and "coder" in row


def test_a_task_call_that_waited_still_shows_what_its_subagents_answered(workers):
    workers.gate("alpha").set()
    args = {"tasks": ["alpha"], "agent_id": "coder"}
    result = subagents.task(context=_context(main=False), **args)
    assert result == "result of alpha"
    assert any("result of alpha" in row for row in _rows("task", args, result))


def test_the_stock_setup_shows_every_bookkeeping_tool_as_its_own_row():
    stock = settings.seed_defaults()
    bookkeeping = {name for name, shown in _declarations().items() if shown.row is not None}
    assert bookkeeping == {"task", "tasks", "who", "tool_discovery", "skill", "subscribe", "wake_me"}
    names = {tool.name for tool in build_default_registry(()).tools} | {"tool_discovery"}
    assert bookkeeping <= names
    for name in bookkeeping:
        args = {"action": "list"} if name == "task" else {}
        assert call_kind(name, args, stock) == "bookkeeping", name


def test_a_tool_the_operator_lists_in_tools_quiet_folds_instead():
    assert call_kind("task", {"action": "list"}, {"TOOLS_QUIET": ["task"]}) == "quiet"


def test_a_task_list_through_the_repl_is_one_row_and_drawn_once(workers, monkeypatch, tmp_path):
    # The main agent lists its tasks while three run and one finishes as the
    # call is made; the operator interrupts the model call after it.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("JS_DEFAULT_AGENT", raising=False)
    monkeypatch.delenv("JS_SESSION", raising=False)
    monkeypatch.chdir(tmp_path)
    agent = tmp_path / ".js" / "etc" / "agents" / "worker"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")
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
            subagents.task(tasks=[item], agent_id="worker", context=ctx)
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
        main.toggle_reasoning()
        seen["unfolded"] = text(main)
        main.toggle_reasoning()
        seen["folded again"] = text(main)

    run_async(monkeypatch, from_env(), script, screen_parts=parts)

    rows = [row for row in seen["folded"].split("\n") if "task" in row and "list" in row]
    assert len(rows) == 1
    assert LABEL not in seen["folded"] and seen["folded again"] == seen["folded"]
    assert seen["unfolded"].count(LABEL) == 1
