"""The process-wide subagent gate: how many subagents run at once (SUBAGENT_WORKERS_MAX), across event loops, and the slot a subagent lends its own subagents while it waits on them."""

from __future__ import annotations

import asyncio
import threading
from collections import deque
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(eq=False, slots=True)
class _Waiter:
    loop: asyncio.AbstractEventLoop
    future: asyncio.Future[None]
    limit: int
    granted: bool = False


class SubagentGate:
    """Process-wide count of running subagents, held to SUBAGENT_WORKERS_MAX.

    Subagents run on more than one event loop (the REPL's, a `-p` run's, a
    background job's private loop), so the count sits behind a thread lock and
    a waiter is woken on its own loop. Waiters are served in arrival order.
    Each acquire carries the limit its caller's settings give."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = 0
        self._waiters: deque[_Waiter] = deque()

    @property
    def running(self) -> int:
        return self._running

    @property
    def waiting(self) -> int:
        """Subagents waiting for a slot."""
        return len(self._waiters)

    async def acquire(self, limit: int) -> None:
        loop = asyncio.get_running_loop()
        with self._lock:
            if not self._waiters and self._running < limit:
                self._running += 1
                return
            waiter = _Waiter(loop, loop.create_future(), limit)
            self._waiters.append(waiter)
        try:
            await waiter.future
        except BaseException:
            with self._lock:
                if waiter.granted:
                    self._release_locked()
                elif waiter in self._waiters:
                    self._waiters.remove(waiter)
                    self._wake_locked()
            raise

    def release(self) -> None:
        with self._lock:
            self._release_locked()

    def _release_locked(self) -> None:
        self._running -= 1
        self._wake_locked()

    def _wake_locked(self) -> None:
        while self._waiters and self._running < self._waiters[0].limit:
            waiter = self._waiters.popleft()
            waiter.granted = True
            self._running += 1
            try:
                waiter.loop.call_soon_threadsafe(_grant, waiter.future)
            except RuntimeError:  # its loop is closed: nobody is waiting
                waiter.granted = False
                self._running -= 1


def _grant(future: asyncio.Future[None]) -> None:
    if not future.done():
        future.set_result(None)


GATE = SubagentGate()


@dataclass
class Slot:
    """The gate slot one running subagent holds. While it waits on its own
    subagents it lends the slot to them, so a parent blocked on its children
    never holds a place they need."""

    limit: int
    held: bool = True
    lent: int = 0
    # False once its subagent run is over; a later turn in its window runs
    # outside the gate.
    active: bool = True

    @asynccontextmanager
    async def lend(self):
        """Give up this slot while the body runs; take it back after."""
        if not self.active:
            yield
            return
        self.lent += 1
        if self.held:
            self.held = False
            GATE.release()
        try:
            yield
        except Exception:
            await self._take_back()
            raise
        except BaseException:
            # Cancelled: the subagent is ending, it needs no slot to end.
            self.lent -= 1
            raise
        else:
            await self._take_back()

    async def _take_back(self) -> None:
        self.lent -= 1
        if self.lent == 0 and not self.held and self.active:
            await GATE.acquire(self.limit)
            if self.lent or self.held or not self.active:
                GATE.release()
            else:
                self.held = True


# The slot of the subagent this coroutine runs in; None in the main agent.
SLOT: ContextVar[Slot | None] = ContextVar("js_subagent_slot", default=None)


def lend_slot():
    """Give up this subagent's slot while it waits on subagents it started:
    the async context of its slot's own `lend`, an empty one in the main agent."""
    slot = SLOT.get()
    return nullcontext() if slot is None else slot.lend()


@asynccontextmanager
async def slot(limit: int):
    """Wait for a slot of the gate, held to ``limit``, and run the body as the
    subagent that has it."""
    await GATE.acquire(limit)
    mine = Slot(limit)
    SLOT.set(mine)
    try:
        yield
    finally:
        mine.active = False
        if mine.held:
            mine.held = False
            GATE.release()
