"""Run one real `js.runtime.run_turn_async` turn offline and show what it does.

The model is a script: its first reply makes four tool calls (look, look,
change, look: a read-only tool and a writing one), its second reply answers. Nothing touches the network and no
credentials are needed. The tools sleep, so the timings show how dispatch
groups a batch: consecutive read-only calls run together, a writing call
runs alone. Every event the turn hands its `event_sink` is printed in order,
then the history the turn appended.

Run from the root of a js checkout:

    uv run python defaults/lib/skills/js-runtime-loop/scripts/offline_turn.py

Swap the scripted replies or the tools to probe other behaviour.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

import ai
import ai.types.messages
import ai.types.usage

from js import model_client, owning_loop, runtime
from js.config import Config
from js.model_client import ModelStreamResult, ModelToolCall
from js.toolkit.core import Tool, ToolContext
from js.toolkit.registry import ToolRegistry

START = time.monotonic()


def reply(*calls: tuple[str, str, str], text: str = "") -> ModelStreamResult:
    """A model reply making ``calls`` (id, tool name, arguments JSON), or answering ``text``."""
    tool_calls = [ModelToolCall(id=i, name=n, arguments=a) for i, n, a in calls]
    parts: list = [ai.types.messages.ToolCallPart(tool_call_id=c.id, tool_name=c.name, tool_args=c.arguments)
                   for c in tool_calls]
    if text or not parts:
        parts.append(ai.types.messages.TextPart(text=text))
    return ModelStreamResult(
        text=text, tool_calls=tool_calls, reasoning="",
        usage=ai.types.usage.Usage(input_tokens=100, output_tokens=1),
        finish_reason="tool_calls" if tool_calls else "stop",
        assistant_message=ai.messages.Message(role="assistant", parts=parts),
    )


def timed(name: str):
    def handler(label: str) -> str:
        began = time.monotonic() - START
        time.sleep(0.3)
        print(f"  {name}({label}) ran {began:.2f}s-{time.monotonic() - START:.2f}s "
              f"on {threading.current_thread().name}")
        return f"{name} {label} ok"
    return handler


PARAMS = {"label": {"type": "string"}}
TOOLS = (
    Tool("look", "a read-only tool", timed("look"), PARAMS, required=("label",), read_only=True),
    Tool("change", "a tool that writes", timed("change"), PARAMS, required=("label",)),
)
REGISTRY = ToolRegistry(tools=TOOLS, aliases={t.name: t.name for t in TOOLS})

REPLIES = [
    reply(("c1", "look", '{"label": "a"}'), ("c2", "look", '{"label": "b"}'),
          ("c3", "change", '{"label": "c"}'), ("c4", "look", '{"label": "d"}')),
    reply(text="All four calls ran."),
]


async def scripted_model(**kwargs) -> ModelStreamResult:
    # The seam tests patch (tests/turn_driver.py `script`): every model call
    # goes through model_client.stream_model_async, looked up at call time.
    return REPLIES.pop(0)


def event_sink(event: str, payload: dict) -> None:
    shown = {k: v for k, v in payload.items() if k in ("reason", "name", "id", "result", "text")}
    print(f"event {event:<12} {shown}")


async def main() -> None:
    model_client.stream_model_async = scripted_model
    cfg = Config(model="offline-test", trace=False, session_file=Path(os.devnull), settings={})
    messages = [{"role": "user", "content": "go"}]
    await runtime.run_turn_async(
        cfg, "SYSTEM PROMPT", messages, runtime.Telemetry(None),
        tool_registry=REGISTRY, tool_context=ToolContext(cwd=Path.cwd()),
        suppress_output=True, event_sink=event_sink,
    )
    print("history:", [m["role"] for m in messages])
    print("answer:", messages[-1]["content"])


if __name__ == "__main__":
    owning_loop.run_owning_loop(main())
