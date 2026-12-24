"""The js under test, as the marks that call into it in-process see it.

Every reach into js internals the in-process marks make goes through here,
so a renamed function in js breaks this module and nothing else.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import re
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
    ns.telemetry = telemetry
    ns.attach_chat = attach_chat
    ns.schema_enum = schema_enum
    ns.skill_names = skill_names
    ns.lazy_surface = lazy_surface
    ns.setting = setting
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


def telemetry() -> Any:
    """A turn's telemetry. Up to 0d9fbf24, the js 100 stands for, it had to be given a debug log."""
    from js.runtime import Telemetry

    return Telemetry(**({"debug_log": None} if "debug_log" in Telemetry.__dataclass_fields__ else {}))


def attach_chat(context, session_file: Path) -> None:
    """``context`` working for the chat of ``session_file`` (`configure_snapshot_store` up to 0d9fbf24)."""
    attach = getattr(context, "attach_chat", None) or context.configure_snapshot_store
    attach(session_file)


def repl_commands() -> dict[str, Any]:
    """The REPL's commands by verb. Up to 9d9fe389 they had a table of their own; now one table names a shell's too."""
    if commands_were_flags():
        from js import repl_commands as commands
    else:
        from js import commands
    return {verb: c for verb, c in commands.COMMANDS.items() if getattr(c, "in_repl", True)}


def commands_were_flags() -> bool:
    """Up to 9d9fe389 `js agents` was `js --list-agents`, and so on (`marks/cli.py`)."""
    from js import commands

    return not hasattr(commands, "Command")


def stock_agents_dir() -> Path:
    """Where js ships its agents: `defaults/agents` up to 9d9fe389, `defaults/etc/agents` since."""
    from js import paths

    return paths.stock_agents_dir() if hasattr(paths, "stock_agents_dir") else paths.defaults_dir() / "agents"


def help_page(verb: str) -> str:
    """What `js VERB --help` prints; for a command only the REPL has, what `/VERB --help` does."""
    from js import commands

    command = commands.COMMANDS[verb]
    if not command.in_shell:
        return "\n".join(commands.help_lines(verb))
    made = importlib.import_module(f"js.{command.shell}").parser()
    return (made[0] if isinstance(made, tuple) else made).format_help()


@functools.cache
def has_setting(name: str) -> bool:
    from js import settings

    return any(spec.key.upper() == name for spec in settings.REGISTRY)


def control_word(user: str, text: str, prompt: str) -> str | None:
    """The control word user file ``user``, expanded to ``text``, ends in (up to 0d9fbf24 read from ``text`` alone)."""
    from js import agent_messages

    if "user" in inspect.signature(agent_messages.control_word).parameters:
        return agent_messages.control_word(user, text, prompt)
    return agent_messages.control_word(text)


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
