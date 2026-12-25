"""Subagents that run for real, by their own worker, turn and tools, on a
model the test scripts."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path

from turn_driver import config, reply

from js import context_window, model_metadata, runtime, turn_settings
from js.toolkit import ToolContext


def task_call(tasks: list[str], **arguments) -> list[tuple[str, str, str]]:
    """What a model answers to run ``tasks`` as `do` subagents."""
    return tool_call(tasks=tasks, agent_id="do", **arguments)


def tool_call(**arguments) -> list[tuple[str, str, str]]:
    """What a model answers to call its `task` tool with ``arguments``."""
    return [(f"task_{json.dumps(arguments)}", "task", json.dumps(arguments))]


def main_context(monkeypatch, tmp_path: Path, model: Callable[[str, list[str]], Awaitable[str | list]],
                 **fields) -> ToolContext:
    """The main agent's context, ``fields`` of its Config replaced. Each time a `do` subagent asks its model, the
    answer is ``await model(task, results)``: its task, and what its tool calls
    gave so far."""
    agent = tmp_path / "agents" / "subagents" / "do"
    agent.mkdir(parents=True)
    (agent / "agent.yaml").write_text("tools:\n  - task:eager\n", encoding="utf-8")
    (agent / "01-prompt.md").write_text("WORKER\n", encoding="utf-8")

    async def stream(**kwargs):
        messages = kwargs["messages"]
        task = next(message for message in messages if message.role == "user").parts[0].text
        results = [part.result for message in messages for part in message.parts if part.kind == "tool_result"]
        answer = await model(task, results)
        return reply(text=answer) if isinstance(answer, str) else reply(*answer)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 4096)
    context = ToolContext(cwd=tmp_path)
    context.config = config(tmp_path, prompt_roots=(tmp_path / "agents",), **fields)
    turn_settings.install(context, context.config)
    return context
