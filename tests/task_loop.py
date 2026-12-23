"""What a test off the loop its subagents run on (conftest's `loop_sup`) needs
to call on it and to wait for them."""

from __future__ import annotations

import asyncio
import time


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
