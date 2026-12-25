"""The process-wide subagent gate: how many subagents run at once (SUBAGENT_WORKERS_MAX), and the slot a subagent lends its own subagents while it waits on them."""

from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass


class SubagentGate:
    """How many subagents run at once, held to SUBAGENT_WORKERS_MAX. Waiters
    are served in arrival order. Each acquire carries the limit its caller's
    settings give."""

    def __init__(self) -> None:
        self.running = 0
        self._waiters: deque[tuple[asyncio.Future[None], int]] = deque()

    @property
    def waiting(self) -> int:
        """Subagents waiting for a slot."""
        return len(self._waiters)

    async def acquire(self, limit: int) -> None:
        if not self._waiters and self.running < limit:
            self.running += 1
            return
        waiter = (asyncio.get_running_loop().create_future(), limit)
        self._waiters.append(waiter)
        try:
            await waiter[0]
        except asyncio.CancelledError:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
                self._wake()
            elif not waiter[0].cancelled():
                # It had the slot when it was cancelled.
                self.release()
            raise

    def release(self) -> None:
        self.running -= 1
        self._wake()

    def _wake(self) -> None:
        while self._waiters and self.running < self._waiters[0][1]:
            granted, _limit = self._waiters.popleft()
            if not granted.done():
                self.running += 1
                granted.set_result(None)


GATE = SubagentGate()


@dataclass
class Slot:
    """The gate slot one running subagent holds. While it waits on its own
    subagents it lends the slot to them, so a parent blocked on its children
    never holds a place they need."""

    limit: int
    held: bool = True
    lent: int = 0
    # False once its subagent run is over: what that run started and left
    # running has no slot to lend.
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
