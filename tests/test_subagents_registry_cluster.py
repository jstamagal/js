"""Cluster coverage for the subagents/registry fan-out fixes:

- session_id + multiple tasks is rejected cleanly (never silently shares a file).
- subagents never run more workers than the cap, across the whole tree.
- a subagent's task tool never offers a `model` override, locked or not.
- a typo'd exact tool selector warns instead of silently shrinking the surface.
"""

from __future__ import annotations

import asyncio
import re
import time

import pytest
from scripted_subagents import main_context, task_call, tool_call
from task_loop import result_of

from js import settings
from js.toolkit import registry as registry_mod, subagent_gate, subagents
from js.toolkit.registry import build_default_registry

# --------------------------------------------------------------------------
# Item 2 — session_id + multiple tasks
# --------------------------------------------------------------------------

async def _echo(task, _results):
    return f"ran {task}"


def _task(context, tasks: list[str], session_id: str | None = None) -> str:
    """What the task tool returns for ``tasks`` run as `do` agents."""
    return asyncio.run(subagents.task_async(tasks=tasks, agent_id="do", session_id=session_id, context=context))


def test_session_id_with_multiple_tasks_is_rejected(monkeypatch, tmp_path):
    error = _task(main_context(monkeypatch, tmp_path, _echo), ["one", "two"], session_id="s1")
    assert error.startswith("ERROR:") and "session_id" in error


def test_session_id_with_single_task_is_allowed(monkeypatch, tmp_path):
    assert "ran only" in _task(main_context(monkeypatch, tmp_path, _echo), ["only"], session_id="s1")


def test_multiple_tasks_without_session_id_is_allowed(monkeypatch, tmp_path):
    result = _task(main_context(monkeypatch, tmp_path, _echo), ["one", "two", "three"])
    assert not result.startswith("ERROR")
    assert all(f"ran {item}" in result for item in ("one", "two", "three"))


# --------------------------------------------------------------------------
# Item 3 — width cap on the fan-out
# --------------------------------------------------------------------------

@pytest.mark.parametrize("cap", [3, None])
def test_worker_cap_never_exceeds_configured_width(monkeypatch, tmp_path, cap):
    seen: list[int] = []

    async def model(_task, _results):
        seen.append(subagent_gate.GATE.running)
        await asyncio.sleep(0.02)
        return "done"

    given = {} if cap is None else {"subagent_max_workers": cap}
    context = main_context(monkeypatch, tmp_path, model, **given)
    cap = cap or settings.default_value("SUBAGENT_WORKERS_MAX")
    _task(context, [f"t{n}" for n in range(cap + 5)])

    assert len(seen) == cap + 5
    assert max(seen) == cap


def _tree(monkeypatch, tmp_path, model, cap: int, depth_max: int):
    """A context whose subagents run at most ``cap`` at once, ``depth_max``
    deep, with no cap on how many start (SUBAGENT_TREE_MAX 0)."""
    return main_context(monkeypatch, tmp_path, model, subagent_max_workers=cap, task_max_depth=depth_max,
                        subagent_tree_max=0)


# One slot, three levels: a parent that kept its slot while waiting would leave its child no slot to run in.
@pytest.mark.parametrize(("cap", "width"), [(4, 3), (1, 2)])
def test_worker_cap_holds_across_the_whole_tree(monkeypatch, tmp_path, cap, width):
    seen: list[int] = []

    async def model(task, results):
        """A subagent told `2` starts ``width`` told `1`, and each of those as many told `0`."""
        seen.append(subagent_gate.GATE.running)
        await asyncio.sleep(0.005)
        below = int(task) - 1
        return "done" if results or below < 0 else task_call([str(below)] * width)

    context = _tree(monkeypatch, tmp_path, model, cap, 3)

    async def run():
        return await asyncio.wait_for(
            subagents.task_async(tasks=["2"] * width, agent_id="do", context=context), 60)

    assert len(re.findall(r"^\d+\. done", asyncio.run(run()), re.MULTILINE)) == width
    # Each of the first two levels asked its model again with its results.
    assert len(seen) == 2 * width + 2 * width ** 2 + width ** 3
    assert max(seen) <= cap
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


def test_a_background_job_that_fails_hands_back_every_slot(loop_sup, monkeypatch, tmp_path):
    from js import snippets

    async def model(task, _results):
        if task == "boom":
            await asyncio.sleep(0.05)
            raise snippets.SnippetError("missing snippet")
        await asyncio.sleep(30)
        return "slow"

    ctx = _tree(monkeypatch, tmp_path, model, 2, 3)
    started = subagents.task(tasks=["boom", "slow", "slower"], agent_id="do", background=True, context=ctx)
    [job] = subagents.task_jobs.jobs(ctx.task_owner)
    assert job.id in started
    with pytest.raises(snippets.SnippetError):
        result_of(job, 5)
    deadline = time.monotonic() + 5
    while subagent_gate.GATE.running and time.monotonic() < deadline:
        time.sleep(0.02)

    assert subagent_gate.GATE.running == 0


def test_a_timed_wait_returns_on_time_while_its_job_is_queued(monkeypatch, tmp_path):
    asked: list[float] = []

    async def model(task, results):
        if task == "child":
            await asyncio.sleep(0.5)
            return "child done"
        asked.append(time.monotonic())
        if not results:
            return task_call(["child"], background=True)
        # The child is queued behind this subagent's slot.
        return [tool_call(action="wait", timeout=0), tool_call(action="wait"), "parent done"][len(results) - 1]

    result = _task(_tree(monkeypatch, tmp_path, model, 1, 3), ["parent"])

    assert "parent done" in result
    assert asked[2] - asked[1] < 0.3 < asked[3] - asked[2]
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

        mine.write_text(text.replace("### path\n", "### path\nEdited by hand. ", 1), encoding="utf-8")

        workers = registry_mod.registry_for_workers(None, ("model_override",))
        assert "Edited by hand" in workers.resolve("read").params["path"]["description"]
    finally:
        registry_mod.reload_descriptions()
