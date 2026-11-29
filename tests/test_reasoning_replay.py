"""Reasoning survives live turns and session resume through the real SDK serializer."""

from __future__ import annotations

import json
from dataclasses import replace

import ai
import pytest
from ai.providers.openai.protocol import _messages_to_openai
from repl_driver import run_async
from turn_driver import js, one_turn

from js import history_record, memory, model_client, run_assembly, runtime
from js.config import InvocationSources, from_env
from js.toolkit import ToolContext

_THOUGHT = " first thought\n  keep spacing and Unicode: λ\n"


@pytest.fixture
def replay(monkeypatch, tmp_path):
    cfg = from_env(
        agent_id="replay",
        session="replay",
        sources=InvocationSources(extras=(
            "MODEL=qwen3.8-27b",
            "PROVIDER=openai",
            "BASE_URL=http://llamacpp.test/v1",
            "API_KEY=fixture",
            "VISION=off",
            "CONTEXT_SIZE=262144",
            "OUTPUT_TOKENS_MAX=64",
            "REQUEST_LOG=off",
            "TRANSCRIPT_LOG=off",
        )),
    )
    prompts = tmp_path / ".js" / "etc" / "agents" / "replay"
    prompts.mkdir(parents=True)
    (prompts / "01-prompt.md").write_text("SYSTEM\n")
    cfg = replace(cfg, prompts_dir=prompts, project_dir=tmp_path)
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", context)
    monkeypatch.setattr(run_assembly, "from_env", lambda *args, **kwargs: cfg)
    wire = []

    async def capture(**kwargs):
        wire.append(await _messages_to_openai(kwargs["messages"]))
        assistant = ai.assistant_message(ai.thinking(_THOUGHT), "answer")
        return model_client.ModelStreamResult(
            text="answer", tool_calls=[], reasoning=_THOUGHT, usage=None,
            finish_reason="stop", assistant_message=assistant,
        )

    # Only the network/response boundary is replaced. Production runtime,
    # message reconstruction and the SDK's OpenAI serializer all execute.
    monkeypatch.setattr(model_client, "_stream_async", capture)
    return cfg, wire, context


def test_live_next_turn_retains_tool_free_reasoning(replay):
    cfg, wire, context = replay
    messages = [{"role": "user", "content": "first"}]
    for prompt in (None, "next"):
        if prompt is not None:
            messages.append({"role": "user", "content": prompt})
        one_turn(
            cfg, "SYSTEM", messages, runtime.Telemetry(None),
            tool_context=context, trace_override=False, suppress_output=True,
        )

    prior = next(m for m in wire[1] if m["role"] == "assistant")
    assert prior["reasoning"] == _THOUGHT
    assert prior["content"] == "answer"
    assert wire[1][:len(wire[0])] == wire[0]


@pytest.mark.parametrize("mode", ["prompt", "repl"])
def test_resume_retains_reasoning_without_rewriting_the_journal(replay, mode, monkeypatch, tmp_path):
    cfg, wire, _context = replay
    memory.append_message(cfg.session_file, {"role": "user", "content": "first"})
    memory.append_message(cfg.session_file, {
        "role": "assistant", "content": "answer", "reasoning_content": _THOUGHT,
    })
    original = cfg.session_file.read_bytes()
    if mode == "prompt":
        monkeypatch.chdir(tmp_path)
        assert js(monkeypatch, "-p", "next") == 0
    else:
        run_async(monkeypatch, cfg, ["next", "exit"], wait=True)
    prior = next(m for m in wire[0] if m["role"] == "assistant")
    assert prior["reasoning"] == _THOUGHT
    assert prior["content"] == "answer"
    assert cfg.session_file.read_bytes().startswith(original)
    records = [json.loads(line) for line in cfg.session_file.read_text().splitlines()]
    assert not any(r.get("marker", "").startswith("rollback_to:") for r in records)
    reloaded = memory.load_messages(cfg.session_file, preserve_reasoning=True)
    assert [m["reasoning_content"] for m in reloaded if m["role"] == "assistant"] == [
        _THOUGHT, _THOUGHT,
    ]
    saved = cfg.session_file.read_bytes()
    memory.persist_messages(cfg.session_file, reloaded)
    assert cfg.session_file.read_bytes() == saved


@pytest.mark.parametrize(("provider_id", "full_replay"), [
    ("openai", True), ("openai-completions", True), ("ollama", True), ("mimo", True),
    ("deepseek", False), ("anthropic", False), ("openai-responses", False),
])
def test_reasoning_replay_policy_is_transport_specific(provider_id, full_replay):
    messages = history_record.history_to_ai_messages("SYSTEM", [
        {"role": "assistant", "content": "answer", "reasoning_content": _THOUGHT},
        {"role": "assistant", "content": "", "reasoning_content": _THOUGHT,
         "tool_calls": [{"id": "call_1", "type": "function",
                         "function": {"name": "read", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_1", "name": "read", "content": "ok"},
    ], provider_id=provider_id)
    assert bool(messages[1].reasoning) is full_replay
    assert messages[2].reasoning == _THOUGHT
