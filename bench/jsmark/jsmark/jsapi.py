"""The js under test, as the marks that call into it in-process see it.

Every reach into js internals the in-process marks make goes through here,
so a renamed function in js breaks this module and nothing else.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any


def load() -> SimpleNamespace:
    from js import (
        paths,
        result_caps,
        run_assembly,
        runtime,
        settings,
        tool_calls,
        tool_errors,
        turn_dispatch,
        turn_settings,
    )
    from js.config import InvocationSources, from_env
    from js.tool_calls import PendingToolCall
    from js.toolkit import STOCK_CONTEXT, ToolContext, call_tool, registry, tool_screen

    ns = SimpleNamespace(paths=paths, result_caps=result_caps, run_assembly=run_assembly, runtime=runtime,
                         settings=settings, tool_calls=tool_calls, tool_errors=tool_errors,
                         turn_dispatch=turn_dispatch, turn_settings=turn_settings, InvocationSources=InvocationSources, from_env=from_env,
                         PendingToolCall=PendingToolCall, STOCK_CONTEXT=STOCK_CONTEXT, ToolContext=ToolContext,
                         call_tool=call_tool, registry_module=registry, tool_screen=tool_screen)
    ns.schema_enum = schema_enum
    ns.skill_names = skill_names
    ns.lazy_surface = lazy_surface
    ns.setting = setting
    ns.make_vault = make_vault
    ns.inbox_unit = inbox_unit
    ns.swarm_agent = swarm_agent
    ns.newest_task = newest_task
    ns.agents = {}
    return ns


def settle(js: SimpleNamespace, cwd: Path) -> tuple[Any, Any]:
    """The settled config a run in ``cwd`` starts from, and the full
    registry of the home's agent roots."""
    cfg = js.from_env(save_session=False, sources=js.InvocationSources(), cwd=cwd)
    cfg = js.run_assembly.settle(cfg, model="fake").config
    registry = js.registry_module.build_default_registry(js.paths.agent_roots())
    return cfg, registry


def schema_enum(registry, tool: str, param: str) -> list[str]:
    found = registry.resolve(tool)
    if found is None:
        return []
    spec = found.openai_spec()["function"]["parameters"]["properties"].get(param, {})
    return list(spec.get("enum") or [])


def skill_names() -> list[str]:
    """Every skill the model can load in the bench home (stock skills)."""
    from js.skills import discover_skills

    return sorted(skill.name for skill in discover_skills(Path.cwd()).model_skills)


def setting(name: str) -> Any:
    from js import settings

    return settings.live_value(name) if hasattr(settings, "live_value") else settings.default_value(name)


def lazy_surface(env) -> Any:
    """A turn surface over the full registry with every tool but ``read``
    lazy: what tool_discovery indexes, searches and loads."""
    allowed = replace(env.registry, lazy=frozenset(t.name for t in env.registry.tools if t.name != "read"))
    return allowed.lazy_surface(env.ws)


def make_vault(root: Path) -> None:
    for sub in ("inbox", "Clippings", "wiki/source", "wiki/entity", "wiki/concept", "wiki/synthesis", "assets"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / "PURPOSE.md").write_text("# JS Mark vault\n")
    (root / "log.md").write_text("# log\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "vault"], check=True)


def inbox_unit(vault: Path) -> None:
    unit = vault / "inbox" / "unit"
    unit.mkdir(parents=True, exist_ok=True)
    (unit / "source.md").write_text("# source\n\n" + "text of the source\n" * 50)


def swarm_agent(path: Path) -> Any:
    from js.swarm import Agent

    key = str(path)
    import js.swarm as swarm

    cache = getattr(swarm, "_jsmark_agents", None)
    if cache is None:
        cache = swarm._jsmark_agents = {}
    if key not in cache:
        path.parent.mkdir(parents=True, exist_ok=True)
        cache[key] = Agent(path)
    return cache[key]


def newest_task(_ctx) -> int:
    """The highest task number on the bench's bus board."""
    import js.swarm as swarm

    agents = getattr(swarm, "_jsmark_agents", {})
    if not agents:
        return 1
    board = swarm.board(next(iter(agents.values())).room)
    numbers = [int(n) for n in re.findall(r"#(\d+)", board)]
    return max(numbers) if numbers else 1
