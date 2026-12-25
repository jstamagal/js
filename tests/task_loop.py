"""What a test off the loop its subagents run on (conftest's `loop_sup`) needs
to call on it and to wait for them."""

from __future__ import annotations

import asyncio
import time
from concurrent.futures import Future

from js.toolkit import ToolContext, task_jobs


def on_loop(loop, coro, timeout: float = 10):
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=timeout)


def until(check, what: str, timeout: float = 10) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def result_of(job, timeout: float = 10) -> str:
    """What ``job`` came to, once it has finished on its loop."""
    until(lambda: not job.running(), f"{job.id} to finish", timeout)
    return job.result()


def finish(job, text: str = "synthetic result") -> None:
    """End ``job``, opened and never run, with ``text`` as its result."""
    job.task = Future()
    job.task.set_result(text)
    for worker in job.workers:
        worker.fate = "done"
    task_jobs._settled(job, ToolContext())
