"""The seams a subagent's run is split at (`subagents.plan_child`,
`run_child`): what `plan_child` settles is plain data that survives JSON, and
the gate's `lend_slot` lends through the slot's own `lend`."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import pytest

from js.config import Config
from js.toolkit import ToolContext, subagent_gate
from js.toolkit.subagents import ChildPlan, plan_child


def _cfg(tmp_path: Path) -> Config:
    sessions = tmp_path / ".js" / "var" / "sessions" / "parent"
    session_file = sessions / "auto" / "session.jsonl"
    session_file.parent.mkdir(parents=True)
    return Config(
        agent_id="parent", agent_dir=sessions, model="offline-test-model", provider_id=None,
        provider_base_url=None, provider_api_key=None, reasoning_effort=None, max_output_tokens=None,
        max_bash_output_bytes=65536, max_tool_result_bytes=65536, fetch_timeout_s=5, debug_log=None,
        trace=False, history_file=sessions / ".history", sessions_dir=sessions, session_file=session_file,
        prompts_dir=tmp_path / "prompts" / "parent")


def _agent(tmp_path: Path, manifest: str) -> None:
    prompts = tmp_path / "prompts" / "subagents" / "worker"
    prompts.mkdir(parents=True)
    (prompts / "agent.yaml").write_text(manifest, encoding="utf-8")
    (prompts / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")


@pytest.mark.parametrize(("depth", "reasoning", "manifest", "effort_from"), [
    (0, "", "tools: []\n", "parent"),
    (0, "high", "tools: []\n", "task"),
    (1, "", "tools: []\nreasoning: low\n", "agent.yaml"),
])
def test_a_plan_survives_json_unchanged(tmp_path, depth, reasoning, manifest, effort_from):
    _agent(tmp_path, manifest)
    parent_cfg = _cfg(tmp_path)
    context = ToolContext(cwd=tmp_path)
    context.task_depth = depth

    planned = plan_child(2, 3, "  the task  ", context, parent_cfg, "subagents/worker", None, "", reasoning)

    plan, cfg, _spec = planned
    assert plan == ChildPlan(idx=2, total=3, depth=depth + 1, prompt="the task", agent_id="subagents/worker",
                             parent_session=str(parent_cfg.session_file), reasoning=reasoning,
                             model_from="parent", effort_from=effort_from)
    # Its chat is reserved under the parent's before it runs.
    assert Path(cfg.session_file).is_relative_to(parent_cfg.session_file.parent / "agents")
    data = asdict(plan)
    assert json.loads(json.dumps(data)) == data
    assert ChildPlan(**json.loads(json.dumps(data))) == plan


def test_an_agent_that_does_not_load_plans_nothing(tmp_path):
    parent_cfg = _cfg(tmp_path)

    planned = plan_child(1, 1, "work", ToolContext(cwd=tmp_path), parent_cfg, "subagents/missing", None)

    assert planned.text.startswith("ERROR could not load agent 'subagents/missing'")
    assert not (parent_cfg.session_file.parent / "agents").exists()


def test_lend_slot_lends_through_the_slots_own_lend():
    lent = []

    class Elsewhere:
        """A slot held somewhere else, which lends it its own way."""

        @asynccontextmanager
        async def lend(self):
            lent.append("lent")
            yield
            lent.append("taken back")

    async def wait_on_children() -> None:
        subagent_gate.SLOT.set(Elsewhere())
        async with subagent_gate.lend_slot():
            lent.append("waiting")

    running = subagent_gate.GATE.running
    asyncio.run(wait_on_children())

    assert lent == ["lent", "waiting", "taken back"]
    assert subagent_gate.GATE.running == running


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
