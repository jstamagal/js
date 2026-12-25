"""Cluster coverage for the subagents/registry fan-out fixes:

- session_id + multiple tasks is rejected cleanly (never silently shares a file).
- subagents never run more workers than the cap, across the whole tree.
- a subagent's task tool never offers a `model` override, locked or not.
- a typo'd exact tool selector warns instead of silently shrinking the surface.
"""

from __future__ import annotations

import asyncio
import time
import types

import pytest
from task_loop import result_of

from js import settings
from js.toolkit import ToolContext, registry as registry_mod, subagent_gate, subagents
from js.toolkit.registry import build_default_registry

# --------------------------------------------------------------------------
# Item 2 — session_id + multiple tasks
# --------------------------------------------------------------------------

async def _echo(idx, total, item, *args, **kwargs):
    return f"ran {item}"


def _ctx(worker=_echo) -> ToolContext:
    """A context whose subagents are ``worker``, called as the task tool calls
    a subagent turn."""
    ctx = ToolContext()
    ctx.config = types.SimpleNamespace(lock_subagent_model=False, prompt_roots=None)
    ctx.subagent_worker = worker
    return ctx


def _task(context: ToolContext, tasks: list[str], session_id: str | None = None) -> str:
    """What the task tool returns for ``tasks`` run as `worker` agents."""
    return asyncio.run(subagents.task_async(tasks=tasks, agent_id="do", session_id=session_id, context=context))


def test_session_id_with_multiple_tasks_is_rejected():
    error = _task(_ctx(), ["one", "two"], session_id="s1")
    assert error.startswith("ERROR:") and "session_id" in error


def test_session_id_with_single_task_is_allowed():
    assert _task(_ctx(), ["only"], session_id="s1") == "ran only"


def test_multiple_tasks_without_session_id_is_allowed():
    result = _task(_ctx(), ["one", "two", "three"])
    assert not result.startswith("ERROR")
    assert all(f"ran {item}" in result for item in ("one", "two", "three"))


# --------------------------------------------------------------------------
# Item 3 — width cap on the fan-out
# --------------------------------------------------------------------------

def test_worker_cap_never_exceeds_configured_width():
    peak = 0
    live = 0

    async def probe(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        nonlocal peak, live
        live += 1
        peak = max(peak, live)
        try:
            await asyncio.sleep(0.02)
        finally:
            live -= 1
        return f"{idx}. done"

    ctx = _ctx(probe)
    ctx.subagent_max_workers = 3
    results = asyncio.run(
        subagents.task_async(tasks=[f"t{n}" for n in range(10)], agent_id="do", context=ctx)
    )

    assert peak <= 3
    assert results.count(". done") == 10


def test_worker_cap_defaults_below_the_dispatch_pool():
    peak = 0
    live = 0

    async def probe(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        nonlocal peak, live
        live += 1
        peak = max(peak, live)
        try:
            await asyncio.sleep(0.02)
        finally:
            live -= 1
        return f"{idx}. done"

    ctx = _ctx(probe)  # no override -> the js/jsrc SUBAGENT_WORKERS_MAX
    asyncio.run(subagents.task_async(tasks=[f"t{n}" for n in range(20)], agent_id="do", context=ctx))

    assert peak <= settings.default_value("SUBAGENT_WORKERS_MAX")


def _nested_probe(cap: int, depth_max: int, width: int, seen: list[int]):
    """A worker that fans out `width` children until `depth_max`, recording how
    many gate slots are taken while it runs."""

    async def probe(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        child = ToolContext()
        child.config = context.config
        child.subagent_worker = context.subagent_worker
        child.subagent_max_workers = cap
        child.task_max_depth = depth_max
        child.subagent_tree_max = 0
        child.task_depth = getattr(context, "task_depth", 0) + 1
        seen.append(subagent_gate.GATE.running)
        await asyncio.sleep(0.005)
        if child.task_depth < depth_max:
            await subagents.task_async(tasks=[f"t{n}" for n in range(width)], agent_id="do", context=child)
        seen.append(subagent_gate.GATE.running)
        return "done"

    return probe


def _tree_ctx(cap: int, depth_max: int, worker=_echo) -> ToolContext:
    """A context whose subagents run at most ``cap`` at once, ``depth_max``
    deep, with no cap on how many start (SUBAGENT_TREE_MAX 0)."""
    ctx = _ctx(worker)
    ctx.subagent_max_workers = cap
    ctx.task_max_depth = depth_max
    ctx.subagent_tree_max = 0
    return ctx


def test_worker_cap_holds_across_the_whole_tree():
    seen: list[int] = []
    context = _tree_ctx(4, 4, _nested_probe(4, 4, 4, seen))

    asyncio.run(subagents.task_async(tasks=[f"t{n}" for n in range(4)], agent_id="do", context=context))

    # 4 + 16 + 64 + 256 subagents ran, two samples each.
    assert len(seen) == 2 * (4 + 16 + 64 + 256)
    assert max(seen) <= 4
    assert subagent_gate.GATE.running == 0


def test_parent_waiting_on_children_lends_its_slot():
    # One slot, three levels: a parent that kept its slot while waiting would
    # leave its child no slot to run in.
    seen: list[int] = []
    context = _tree_ctx(1, 3, _nested_probe(1, 3, 2, seen))

    async def run():
        return await asyncio.wait_for(
            subagents.task_async(tasks=["a", "b"], agent_id="do", context=context), 10)

    assert asyncio.run(run()).count("done") == 2
    assert max(seen) <= 1
    assert subagent_gate.GATE.running == 0


def test_cancelled_waiter_gives_back_nothing_it_did_not_take():
    async def run():
        gate = subagent_gate.SubagentGate()
        await gate.acquire(1)
        waiter = asyncio.ensure_future(gate.acquire(1))
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        gate.release()
        await gate.acquire(1)
        held = gate.running
        gate.release()
        return held, gate.running

    assert asyncio.run(run()) == (1, 0)


def test_a_background_job_that_fails_hands_back_every_slot(loop_sup):
    from js import snippets

    async def probe(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        if item == "boom":
            await asyncio.sleep(0.05)
            raise snippets.SnippetError("missing snippet")
        await asyncio.sleep(30)
        return "slow"

    ctx = _tree_ctx(2, 3, probe)
    started = subagents.task(tasks=["boom", "slow", "slower"], agent_id="do", background=True, context=ctx)
    [job] = subagents.task_jobs.jobs(ctx.task_owner)
    assert job.id in started
    with pytest.raises(snippets.SnippetError):
        result_of(job, 5)
    deadline = time.monotonic() + 5
    while subagent_gate.GATE.running and time.monotonic() < deadline:
        time.sleep(0.02)

    assert subagent_gate.GATE.running == 0


def test_a_timed_wait_returns_on_time_while_its_job_is_queued():
    waited: list[float] = []

    async def probe(idx, total, item, context, parent_cfg, full_registry, agent_id, session_id, model=""):
        if item == "child":
            await asyncio.sleep(0.5)
            return "child done"
        child = ToolContext()
        child.config = context.config
        child.subagent_worker = context.subagent_worker
        child.subagent_max_workers = 1
        child.task_max_depth = 3
        child.task_depth = 1
        started = await subagents.task_async(tasks=["child"], agent_id="do", background=True, context=child)
        [job] = subagents.task_jobs.jobs(child.task_owner)
        assert job.id in started
        await asyncio.sleep(0.1)  # the child is queued behind this slot
        began = time.monotonic()
        await subagents.task_async(action="wait", handle=job.id, timeout=0, context=child)
        waited.append(time.monotonic() - began)
        await subagents.task_async(action="wait", handle=job.id, context=child)
        return "parent done"

    result = asyncio.run(asyncio.wait_for(
        subagents.task_async(tasks=["parent"], agent_id="do", context=_tree_ctx(1, 3, probe)), 10))

    assert result == "parent done"
    assert waited and waited[0] < 0.3
    assert subagent_gate.GATE.running == 0


# --------------------------------------------------------------------------
# Item 4 — a subagent's registry offers no model override
# --------------------------------------------------------------------------

def test_a_subagents_task_tool_offers_no_model_override():
    # Only the main agent picks a subagent's model.
    main = registry_mod.registry_for_roots(None)
    assert "model" in main.resolve("task").params

    task = subagents._own_task_tool(main, None, None).resolve("task")

    assert not {"model", "reasoning"} & task.params.keys()


# --------------------------------------------------------------------------
# Item 5 — typo'd exact selector warns; glob misses stay silent
# --------------------------------------------------------------------------

def test_exact_selector_miss_warns_on_stderr(capsys):
    result = build_default_registry().select(["reed:lazy"])
    assert [tool.name for tool in result.tools] == []
    err = capsys.readouterr().err
    assert "reed" in err


def test_exact_selector_miss_names_the_agent(capsys):
    full = build_default_registry()
    full.select(["fs_read:lazy"], agent_id="myagent")
    err = capsys.readouterr().err
    assert "fs_read" in err
    assert "myagent" in err


def test_glob_selector_miss_stays_silent(capsys):
    result = build_default_registry().select(["zzz_*:lazy"])
    assert [tool.name for tool in result.tools] == []
    assert capsys.readouterr().err == ""


def test_metachar_selector_is_treated_as_glob(capsys):
    # `?` / `[` with no `*` must route through the (silent) glob branch, not the
    # exact-lookup warn branch.
    result = build_default_registry().select(["read?:lazy"])
    assert [tool.name for tool in result.tools] == []
    assert capsys.readouterr().err == ""


def test_good_exact_and_glob_selectors_still_resolve(capsys):
    names = [tool.name for tool in build_default_registry().select(["read:lazy", "terminal_*:lazy"]).tools]
    assert "read" in names
    assert "terminal_session" in names and "terminal_snapshot" in names
    assert capsys.readouterr().err == ""


def test_registry_accepts_assembly_suites_without_stock_agents():
    from js.toolkit import Tool
    from js.toolkit.registry import build_default_registry

    tool = Tool("custom", "custom tool", lambda **kwargs: "ok", {})
    registry = build_default_registry(prompts_root=(), suites=(("assembly", (tool,)),))
    assert tuple(registry.by_name) == ("custom",)
    assert registry.resolve("custom").source == "assembly"


def test_a_parameter_edited_by_hand_reaches_the_next_subagents(tmp_path, monkeypatch):
    # The workers' registry is the main agent's, built once: only while its files are as they were.
    from js import paths
    from js.toolkit import descriptions

    monkeypatch.setenv("JS_HOME", str(tmp_path / "home"))
    text = descriptions._description_path("read").read_text(encoding="utf-8")
    mine = paths.etc_dir() / "tool_descriptions" / "read.md"
    mine.parent.mkdir(parents=True, exist_ok=True)
    mine.write_text(text, encoding="utf-8")
    registry_mod.reload_descriptions()
    try:
        main = registry_mod.registry_for_roots(None)
        assert registry_mod.registry_for_workers(None, ("model_override",)) is main

        mine.write_text(text.replace("### file_path\n", "### file_path\nEdited by hand. ", 1), encoding="utf-8")

        workers = registry_mod.registry_for_workers(None, ("model_override",))
        assert "Edited by hand" in workers.resolve("read").params["file_path"]["description"]
    finally:
        registry_mod.reload_descriptions()
