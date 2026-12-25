"""A turn is saved at every tool boundary, so a killed js keeps what it did."""

from __future__ import annotations

import os
import signal
from pathlib import Path

import pytest
from repl_driver import turn_stub
from turn_driver import config, js, one_turn, reply

from js import console, runtime, session_store
from js.memory import load_replay_messages
from js.toolkit import ToolContext
from js.toolkit.core import Tool
from js.toolkit.registry import ToolRegistry

EXCHANGE = [
    {"role": "assistant", "content": "", "tool_calls": [{
        "id": "read-1", "type": "function", "function": {"name": "read", "arguments": "{}"},
    }]},
    {"role": "tool", "tool_call_id": "read-1", "name": "read", "content": "engines/basalt"},
]


def test_checkpoint_runs_after_each_tool_batch_with_its_results(monkeypatch, tmp_path):
    calls = 0

    async def model(**kwargs):
        nonlocal calls
        calls += 1
        return reply((f"call_{calls}", "probe", "{}")) if calls < 3 else reply(text="done")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    registry = ToolRegistry(tools=(Tool("probe", "Probe.", lambda: "probed", {}),), aliases={})
    messages = [{"role": "user", "content": "go"}]
    seen: list[list[str]] = []

    one_turn(
        config(tmp_path), "SYS", messages, runtime.Telemetry(),
        tool_registry=registry, tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
        checkpoint=lambda: seen.append([m["role"] for m in messages]),
    )

    assert seen == [
        ["user", "assistant", "tool"],
        ["user", "assistant", "tool", "assistant", "tool"],
    ]


def test_a_cut_off_answer_is_saved_before_turn_end_is_raised(monkeypatch, tmp_path):
    async def model(*, on_text, **kwargs):
        on_text("half an ans")
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    messages = [{"role": "user", "content": "go"}]
    seen: list[str] = []

    with pytest.raises(KeyboardInterrupt):
        one_turn(
            config(tmp_path), "SYS", messages, runtime.Telemetry(),
            tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
            checkpoint=lambda: seen.append(messages[-1]["content"]),
            event_sink=lambda event, payload: seen.append(event),
        )

    assert seen.index("half an ans") < seen.index("turn_end")


def test_prompt_mode_turn_is_on_disk_before_the_run_ends(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    on_disk: list[list[dict]] = []

    def turn(cfg, system, messages, telemetry, checkpoint=None, **kwargs):
        messages.extend(EXCHANGE)
        checkpoint()
        # What a SIGKILL here would leave behind.
        on_disk.append(load_replay_messages(cfg.session_file))
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(turn))
    assert js(monkeypatch, "--session", "kept", "-p", "look") == 0
    assert on_disk == [[{"role": "user", "content": "look"}, *EXCHANGE]]


def test_prompt_mode_sigterm_keeps_the_turn(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))

    def turn(cfg, system, messages, telemetry, **kwargs):
        messages.extend(EXCHANGE)
        os.kill(os.getpid(), signal.SIGTERM)

    monkeypatch.setattr(runtime, "run_turn_async", turn_stub(turn))
    monkeypatch.setattr(console, "end_within_limit", lambda: None)
    before = signal.getsignal(signal.SIGTERM)
    assert js(monkeypatch, "--session", "termed", "-p", "look") == 130
    session = session_store.folder_for(Path.cwd()) / "termed" / "session.jsonl"
    assert load_replay_messages(session)[:3] == [{"role": "user", "content": "look"}, *EXCHANGE]
    assert signal.getsignal(signal.SIGTERM) is before


def test_conversation_turn_is_on_disk_before_it_ends(monkeypatch, tmp_path):
    import asyncio

    from js.config import Config
    from js.conversation import Conversation

    cfg = Config(model="offline-test-model", session_file=tmp_path / "sessions" / "chat.jsonl",
                 settings={"COMPACTION_AUTO": False})
    on_disk: list[list[str]] = []

    async def turn(cfg, system, messages, telemetry, checkpoint=None, **kwargs):
        messages.extend(EXCHANGE)
        checkpoint()
        on_disk.append([m["role"] for m in load_replay_messages(cfg.session_file)])
        messages.append({"role": "assistant", "content": "done"})

    monkeypatch.setattr(runtime, "run_turn_async", turn)
    chat = Conversation(cfg, "SYS")
    assert asyncio.run(chat.ask("look")) == "done"
    assert on_disk == [["user", "assistant", "tool"]]
