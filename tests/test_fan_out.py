"""The task tool's fan-out while a REPL's loop runs: called off that loop, as a
tool's thread calls it, its subagents run on the loop as jobs that can be
stopped. Without such a loop it is tested in test_subagents_cancelled_fanout.py."""

from __future__ import annotations

import asyncio

from scripted_subagents import main_context

from js.toolkit import subagents


def test_supervisor_ramp_runs_subagents_as_jobs_off_loop(loop_sup, monkeypatch, tmp_path):
    _loop, sup = loop_sup
    seen_kinds: list[str] = []

    async def model(task, _results):
        seen_kinds.extend(job.kind for job in sup.jobs())
        await asyncio.sleep(0.01)
        return task.upper()

    text = subagents.task(tasks=["alpha", "beta", "gamma"], agent_id="do",
                          context=main_context(monkeypatch, tmp_path, model))
    assert text.index("ALPHA") < text.index("BETA") < text.index("GAMMA")
    # A job of kind "turn" would hold what is typed in the queue.
    assert seen_kinds and "turn" not in seen_kinds


def test_supervisor_ramp_reports_per_task_errors(loop_sup, monkeypatch, tmp_path):
    async def model(task, _results):
        if task == "b":
            raise RuntimeError("boom")
        return "went well"

    text = subagents.task(tasks=["a", "b"], agent_id="do", context=main_context(monkeypatch, tmp_path, model))
    assert text.index("went well") < text.index("ERROR") < text.index("boom")
