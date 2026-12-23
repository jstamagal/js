import asyncio

import pytest

from js.toolkit import ToolContext, subagents, task_jobs


@pytest.mark.parametrize(("value", "expected"), [(None, [None]), (0, []), (-2, []), (2, [2.0])])
def test_wait_limit_only_omitted_is_indefinite(monkeypatch, value, expected):
    context = ToolContext()
    limits = []

    async def worker(index, item):
        return "done"

    async def waited(_job, limit):
        limits.append(limit)

    async def scenario():
        job = task_jobs.start(context, [(1, "work")], worker, lambda results: results[0], agent_id="worker")
        await task_jobs.wait_async(job, 2)
        monkeypatch.setattr(task_jobs, "wait_async", waited)
        await subagents.task_async(action="wait", handle=job.id, timeout=value, context=context)

    asyncio.run(scenario())

    assert limits == expected


@pytest.mark.parametrize("timeout", [0, -1])
def test_zero_wait_returns_live_background_handle(timeout):
    context = ToolContext()

    async def scenario():
        release = asyncio.Event()

        async def worker(index, item):
            await release.wait()
            return "completed worker"

        job = task_jobs.start(context, [(1, "work")], worker, lambda results: results[0], agent_id="worker")
        report = await asyncio.wait_for(
            subagents.task_async(action="wait", handle=job.id, timeout=timeout, context=context), 2)
        assert job.running()
        assert job.id in report
        release.set()
        await task_jobs.wait_async(job, 2)
        assert job.result() == "completed worker"

    asyncio.run(scenario())
