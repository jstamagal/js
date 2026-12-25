"""Leaf module: imports nothing from cli or runtime."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any


@dataclass
class Job:
    id: int
    kind: str
    label: str
    task: asyncio.Task


class Supervisor:
    """Registry of running jobs on a single event loop. Not thread-safe by
    design: it is read and changed on the loop thread only."""

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self._jobs: dict[int, Job] = {}
        self._ids = itertools.count(1)

    def spawn(self, coro: Coroutine[Any, Any, Any], *, kind: str, label: str = "") -> Job:
        """Call only on the loop thread; asyncio task creation is not thread-safe."""
        job = Job(id=next(self._ids), kind=kind, label=label, task=self.loop.create_task(coro))
        self._jobs[job.id] = job
        job.task.add_done_callback(lambda _t, _id=job.id: self._jobs.pop(_id, None))
        return job

    def cancel(self, job_id: int) -> bool:
        job = self._jobs.get(job_id)
        if job is None or job.task.done() or job.task.cancelling():
            return False
        job.task.cancel()
        return True

    def cancel_kind(self, kind: str) -> int:
        return sum(self.cancel(job.id) for job in self.jobs(kind))

    def jobs(self, kind: str | None = None) -> list[Job]:
        return [j for j in sorted(self._jobs.values(), key=lambda j: j.id)
                if (kind is None or j.kind == kind) and not j.task.done()]

    async def ended(self, kind: str) -> None:
        """Return once no job of ``kind`` runs."""
        while tasks := [job.task for job in self.jobs(kind)]:
            await asyncio.wait(tasks)

    def turn_active(self) -> bool:
        return bool(self.jobs("turn"))


_current: Supervisor | None = None


def get_current() -> Supervisor | None:
    """The running REPL's supervisor; None when no REPL runs, as with `-p`."""
    return _current


def set_current(sup: Supervisor | None) -> None:
    global _current
    _current = sup
