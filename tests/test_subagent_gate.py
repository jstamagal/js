"""The process-wide subagent gate: a slot is lent while its subagent waits on its own, and taken back."""

from __future__ import annotations

import asyncio

from js.toolkit import subagent_gate


def test_a_slot_is_lent_and_taken_back_through_the_gate():
    async def wait_on_children() -> tuple[bool, bool]:
        await subagent_gate.GATE.acquire(1)
        slot = subagent_gate.Slot(1)
        subagent_gate.SLOT.set(slot)
        async with subagent_gate.lend_slot():
            # A child may take the place while it waits.
            await asyncio.wait_for(subagent_gate.GATE.acquire(1), 1)
            during = slot.held
            subagent_gate.GATE.release()
        after = slot.held
        slot.active = False
        slot.held = False
        subagent_gate.GATE.release()
        return during, after

    running = subagent_gate.GATE.running
    assert asyncio.run(wait_on_children()) == (False, True)
    assert subagent_gate.GATE.running == running


def test_the_main_agent_has_no_slot_to_lend():
    async def main_agent() -> int:
        async with subagent_gate.lend_slot():
            return subagent_gate.GATE.running

    running = subagent_gate.GATE.running
    assert asyncio.run(main_agent()) == running
