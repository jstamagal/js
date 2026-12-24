"""A kill of a background job: it cancels one that runs and leaves the result
of one that has finished."""

import asyncio

from js.toolkit import ToolContext, task_jobs


def test_kill_of_a_finished_job_preserves_its_result():
    async def worker(index, item):
        return f"done {item}"

    async def scenario():
        job = task_jobs.start(ToolContext(), [(1, "a")], worker, lambda results: results[0], agent_id="worker")
        await task_jobs.wait_async(job, 2)
        job.kill()
        await asyncio.sleep(0)
        assert job.result() == "done a"
        assert not job.cancelled()

    asyncio.run(scenario())


def test_kill_cancels_a_running_job():
    async def scenario():
        entered, stopped = asyncio.Event(), asyncio.Event()

        async def worker(index, item):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        job = task_jobs.start(ToolContext(), [(1, "a")], worker, lambda results: "done", agent_id="worker")
        await asyncio.wait_for(entered.wait(), 2)
        job.kill()
        await task_jobs.wait_async(job, 2)
        assert stopped.is_set()
        assert job.cancelled()

    asyncio.run(scenario())
