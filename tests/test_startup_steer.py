"""A line typed while the agent's startup exchanges run is not lost."""

from __future__ import annotations

import asyncio

from repl_driver import run_async, within
from test_agent_messages import _agent
from turn_driver import reply

from js import runtime
from js.config import from_env


def test_a_line_typed_during_startup_exchanges_is_sent_when_they_end(monkeypatch, tmp_path):
    _agent(tmp_path, monkeypatch, {"01-user.md": "opening"})
    monkeypatch.setenv("JS_STEER_MODE", "now")
    started, release = asyncio.Event(), asyncio.Event()
    asked: list[str] = []

    async def stream(**kwargs):
        last = kwargs["messages"][-1]
        asked.append("".join(part.text for part in last.parts if part.kind == "text"))
        if len(asked) == 1:
            started.set()
            await release.wait()
        return reply(text="reply")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)

    async def typing(enter):
        await within(started.wait(), "the startup exchange's model call")
        await enter("typed during startup")
        release.set()

    run_async(monkeypatch, from_env(session="seeded"), typing)

    assert asked == ["opening", "typed during startup"]
