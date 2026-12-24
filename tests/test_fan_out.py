"""The task tool's fan-out has two ramps. Existing subagent tests cover the
no-supervisor ramp (asyncio.run gather). This covers the supervisor ramp: when
a non-blocking REPL loop is live, subagents schedule onto it as cancelable jobs
via run_coroutine_threadsafe, called from an off-loop (tool-dispatch) thread."""

from __future__ import annotations

import asyncio
import threading
import types

from js import supervisor
from js.toolkit import ToolContext, subagents


def _loop_in_thread() -> tuple[asyncio.AbstractEventLoop, threading.Thread]:
    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, name="js-repl-loop", daemon=True)
    t.start()
    return loop, t


def _task(tasks: list[str], worker) -> str:
    """The result of the task tool running ``worker(idx, item)`` as each
    subagent, called off the loop as a tool dispatch thread calls it."""
    async def subagent(idx, total, item, *args, **kwargs):
        return await worker(idx, item)

    context = ToolContext()
    context.config = types.SimpleNamespace(lock_subagent_model=False, prompt_roots=None)
    context.subagent_worker = subagent
    return subagents.task(tasks=tasks, agent_id="do", context=context)


def test_supervisor_ramp_runs_subagents_as_jobs_off_loop():
    loop, thread = _loop_in_thread()
    sup = supervisor.Supervisor(loop)
    supervisor.set_current(sup)
    seen_kinds: list[str] = []
    try:
        async def work(idx, item):
            # Snapshot our job kind from the registry while we run.
            seen_kinds.extend(j.kind for j in sup.jobs())
            await asyncio.sleep(0.01)
            return item.upper()

        # Called from the MAIN thread — off the loop, exactly like a tool
        # dispatch worker calling task().
        text = _task(["alpha", "beta", "gamma"], work)
        assert text.index("ALPHA") < text.index("BETA") < text.index("GAMMA")
        # A job of kind "turn" would hold what is typed in the queue.
        assert seen_kinds and "turn" not in seen_kinds
    finally:
        supervisor.set_current(None)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)


def test_supervisor_ramp_reports_per_task_errors():
    loop, thread = _loop_in_thread()
    sup = supervisor.Supervisor(loop)
    supervisor.set_current(sup)
    try:
        async def work(idx, item):
            if idx == 2:
                raise RuntimeError("boom")
            return "went well"

        text = _task(["a", "b"], work)
        assert text.index("went well") < text.index("ERROR") < text.index("boom")
    finally:
        supervisor.set_current(None)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
