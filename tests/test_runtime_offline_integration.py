from __future__ import annotations

import json
import re
import time
from dataclasses import replace
from types import SimpleNamespace

import ai
import ai.models
import ai.types.messages
import ai.types.usage
import pytest
from tool_loading import after_loading
from turn_driver import (
    ExchangeConsole,
    config as turn_config,
    one_turn,
    registry as scripted_registry,
    run as run_scripted_turn,
)

from js import (
    compaction,
    compaction_summary,
    events,
    history_record,
    runtime,
    settings,
    tool_display,
    toolkit as runtime_tools,
)
from js.config import Config
from js.model_client import ModelStreamResult, ModelToolCall
from js.toolkit import Tool, ToolContext
from js.toolkit.registry import ToolRegistry, build_default_registry


def _make_assistant_msg(
    text: str,
    tool_calls: list[ModelToolCall] | None = None,
    reasoning: str = "",
) -> ai.types.messages.Message:
    """Build an assistant ``Message`` matching the parts the runtime expects."""
    parts: list[ai.types.messages.Part] = []
    if reasoning:
        parts.append(ai.thinking(reasoning))
    if text:
        parts.append(ai.types.messages.TextPart(text=text))
    if tool_calls:
        for tc in tool_calls:
            parts.append(
                ai.types.messages.ToolCallPart(
                    tool_call_id=tc.id,
                    tool_name=tc.name,
                    tool_args=tc.arguments,
                )
            )
    # Parts must be non-empty for valid Message construction.
    if not parts:
        parts.append(ai.types.messages.TextPart(text=""))
    return ai.types.messages.Message(role="assistant", parts=parts)


def model_text_result(text: str, reasoning: str = "") -> ModelStreamResult:
    """Build a ``ModelStreamResult`` that simulates a text-only assistant turn."""
    tool_calls: list[ModelToolCall] = []
    assistant_msg = _make_assistant_msg(text, tool_calls, reasoning)
    return ModelStreamResult(
        text=text,
        tool_calls=tool_calls,
        reasoning=reasoning,
        usage=ai.types.usage.Usage(input_tokens=10, output_tokens=len(text)),
        finish_reason="stop",
        assistant_message=assistant_msg,
    )


def model_tool_call_result(
    name: str,
    args_chunks: list[str],
    call_id: str = "call_test",
    reasoning: str = "",
) -> ModelStreamResult:
    """Build a ``ModelStreamResult`` that simulates a single tool-call assistant turn."""
    args = "".join(args_chunks)
    tool_calls = [ModelToolCall(id=call_id, name=name, arguments=args)]
    assistant_msg = _make_assistant_msg("", tool_calls, reasoning)
    return ModelStreamResult(
        text="",
        tool_calls=tool_calls,
        reasoning=reasoning,
        usage=ai.types.usage.Usage(input_tokens=5, output_tokens=len(args)),
        finish_reason="tool_calls",
        assistant_message=assistant_msg,
    )


def model_incomplete_tool_call_result(
    name: str,
    args: str,
    call_id: str = "call_cut",
    reason: str = "max_output_tokens",
) -> ModelStreamResult:
    tool_calls = [ModelToolCall(id=call_id, name=name, arguments=args)]
    provider_metadata = {"incomplete": True, "incomplete_reason": reason}
    assistant_msg = _make_assistant_msg("", tool_calls).model_copy(
        update={"provider_metadata": provider_metadata}
    )
    return ModelStreamResult(
        text="",
        tool_calls=tool_calls,
        reasoning="",
        usage=ai.types.usage.Usage(input_tokens=5, output_tokens=len(args)),
        finish_reason=f"incomplete:{reason}",
        assistant_message=assistant_msg,
        provider_metadata=provider_metadata,
        incomplete_reason=reason,
    )


def model_parallel_tool_calls_result(
    calls: list[tuple[str, str, str]],
) -> ModelStreamResult:
    """Build a ``ModelStreamResult`` with parallel tool calls.

    Each element is ``(call_id, name, args_json)``.
    """
    tool_calls = [ModelToolCall(id=cid, name=n, arguments=a) for cid, n, a in calls]
    assistant_msg = _make_assistant_msg("", tool_calls)
    return ModelStreamResult(
        text="",
        tool_calls=tool_calls,
        reasoning="",
        usage=ai.types.usage.Usage(input_tokens=5, output_tokens=10),
        finish_reason="tool_calls",
        assistant_message=assistant_msg,
    )


def offline_config(tmp_path, model: str = "offline-test-model", settings: dict | None = None) -> Config:
    return Config(
        agent_id="test-agent",
        agent_dir=tmp_path / ".js" / "var" / "sessions" / "test-agent",
        model=model,
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=None,
        max_tool_iterations=5,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=65536,
        fetch_timeout_s=5,
        debug_log=None,
        trace=False,
        history_file=tmp_path / ".history",
        sessions_dir=tmp_path / ".js" / "var" / "sessions" / "test-agent",
        session_file=tmp_path / ".js" / "var" / "sessions" / "test-agent" / "runtime.jsonl",
        prompts_dir=tmp_path / "prompts",
        settings=settings or {},
    )


def _budget_config(tmp_path, *, context_window: int, buffer_tokens: int = 0) -> Config:
    return offline_config(
        tmp_path,
        settings={
            "CONTEXT_SIZE": context_window, "COMPACTION_HEADROOM_TOKENS": buffer_tokens, "COMPACTION_KEEP_RECENT_TOKENS": 40, "COMPACTION_MIN_SAVINGS_TOKENS": 1
        },
    )


def _text_parts(messages: list[ai.types.messages.Message]) -> list[str]:
    texts: list[str] = []
    for message in messages:
        for part in message.parts:
            if getattr(part, "kind", None) == "text":
                texts.append(part.text)
            elif getattr(part, "kind", None) == "tool_result":
                texts.append(str(getattr(part, "result", "")))
    return texts


_CLAUDE_ALIAS_SETTINGS = {
    "TOOL_ALIASES": [
            {"match": ["claude"], "aliases": {"read": "Read", "write": "Write", "task": "Task"}},
        ]
}


class RecordingHooks(events.EventHooks):
    def __init__(self) -> None:
        super().__init__()
        self.emitted: list[tuple[str, dict]] = []
        self.emissions: list[events.EventEmission] = []

    def emit(self, event: str, **payload):
        self.emitted.append((event, payload))
        emission = super().emit(event, **payload)
        self.emissions.append(emission)
        return emission


def test_run_turn_emits_text_response_events(monkeypatch, tmp_path):
    hooks = RecordingHooks()

    def stream_stub(**kwargs):
        kwargs["on_text"]("OK")
        return model_text_result("OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = offline_config(tmp_path)
    messages = [{"role": "user", "content": "Say OK."}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        suppress_output=True,
        event_hooks=hooks,
    )

    assert [event for event, _payload in hooks.emitted] == [
        "turn_start",
        "prompt",
        "stream",
        "response",
        "turn_end",
    ]
    assert hooks.emitted[1][1]["message_count"] == 2
    assert hooks.emitted[2][1]["text"] == "OK"
    assert hooks.emitted[3][1]["text"] == "OK"
    assert hooks.emitted[-1][1]["reason"] == "stop"


def test_scoped_model_factory_runs_tools_and_summary_compaction(tmp_path):
    import asyncio

    from js import compaction_summary, model_client, routing

    replies = iter([
        _make_assistant_msg("", [ModelToolCall("observe-1", "observe", "{}")]),
        ai.assistant_message("observed"),
        ai.assistant_message("\n".join(f"## {heading}" for heading in compaction_summary._COMPACTION_HEADINGS)
                             + "\nReport the observation to the user."),
    ])
    calls, created, closed, ran = [], [], [], []

    class ScriptedProvider(ai.models.Provider):
        provider_class_id: str = "proof-gaps-scripted"
        name: str = "scripted"
        default_base_url: str = "http://scripted.invalid"

        async def stream(self, model, messages, **kwargs):
            calls.append(messages)
            async with ai.models.Stream.replay_message(next(replies)) as stream:
                async for event in stream:
                    yield event

        async def aclose(self):
            closed.append(self)

    def factory(model_id, **route):
        model = ai.Model(id=model_id, provider=ScriptedProvider())
        created.append(model)
        return model

    cfg = offline_config(tmp_path, settings={"COMPACTION_KEEP_RECENT_TOKENS": 1})
    context = ToolContext(cwd=tmp_path)
    registry = ToolRegistry(
        (Tool("observe", "Record a call", lambda: ran.append(True) or "recorded", {}),), aliases={},
    )
    messages = [{"role": "user", "content": "old context " * 300}]
    hooks = RecordingHooks()

    async def drive():
        with model_client.using_model_factory(factory):
            await runtime.run_turn_async(
                cfg, "system", messages, runtime.Telemetry(None),
                tool_registry=registry, tool_context=context, event_hooks=hooks,
                suppress_output=True,
            )
            assert ran == [True]
            assert messages[-1]["content"] == "observed"
            result = await compaction.compact_now(
                cfg, "system", messages, forced=True, context=context,
                emit=lambda event, **payload: hooks.emitted.append((event, payload)),
            )
            assert compaction.compacted(result)
        with pytest.raises(routing.ProviderNotLoggedInError):
            await model_client.stream_model_async(
                model_id=cfg.model, provider_id=None, provider_base_url=None,
                provider_api_key=None, messages=[ai.user_message("hi")], tools=None,
                max_output_tokens=None, reasoning_effort=None, on_text=lambda text: None,
            )

    asyncio.run(drive())
    assert len(calls) == 3
    assert [model.id for model in created] == [cfg.model] * 3
    assert closed == [model.provider for model in created]
    assert any(event == "stream" for event, _ in hooks.emitted)
    assert any(event == "post_compact" for event, _ in hooks.emitted)


def test_run_turn_surfaces_and_persists_incomplete_responses(monkeypatch, tmp_path):
    hooks = RecordingHooks()
    provider_metadata = {"incomplete": True, "incomplete_reason": "max_output_tokens"}

    def stream_stub(**kwargs):
        kwargs["on_text"]("PARTIAL")
        assistant_message = ai.assistant_message("PARTIAL").model_copy(
            update={"provider_metadata": provider_metadata}
        )
        return ModelStreamResult(
            text="PARTIAL",
            tool_calls=[],
            reasoning="",
            usage=ai.types.usage.Usage(input_tokens=10, output_tokens=7),
            finish_reason="incomplete:max_output_tokens",
            assistant_message=assistant_message,
            provider_metadata=provider_metadata,
            incomplete_reason="max_output_tokens",
        )

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = offline_config(tmp_path)
    messages = [{"role": "user", "content": "Say something long."}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        suppress_output=True,
        event_hooks=hooks,
    )

    response = next(payload for event, payload in hooks.emitted if event == "response")
    assert response["finish_reason"] == "incomplete:max_output_tokens"
    assert response["incomplete_reason"] == "max_output_tokens"
    turn_end = hooks.emitted[-1]
    assert turn_end[0] == "turn_end"
    assert turn_end[1]["reason"] == "incomplete"
    assert turn_end[1]["finish_reason"] == "incomplete:max_output_tokens"
    assert turn_end[1]["incomplete_reason"] == "max_output_tokens"

    assistant_record = messages[-1]
    assert assistant_record["provider_metadata"] == provider_metadata
    assert assistant_record["incomplete_reason"] == "max_output_tokens"

    replay = history_record.history_to_ai_messages("system", messages)
    assert getattr(replay[-1], "provider_metadata", None) == provider_metadata


def test_incomplete_truncated_tool_call_is_not_persisted_or_dispatched(monkeypatch, tmp_path):
    hooks = RecordingHooks()
    truncated_args = '{"file_path":"synthetic.txt","content":"unterminated'

    def stream_stub(**kwargs):
        return model_incomplete_tool_call_result("write", truncated_args)

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    # No resend and no resume nudge: this pins what the cut reply itself records.
    cfg = offline_config(tmp_path, settings={"OUTPUT_TOKENS_RETRY_MAX": 0, "OUTPUT_RESUMES_MAX": 0})
    messages = [{"role": "user", "content": "write a synthetic file"}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
        event_hooks=hooks,
    )

    assert not (tmp_path / "synthetic.txt").exists()
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assistant = messages[-1]
    assert "tool_calls" not in assistant
    assert "dropped truncated tool call arguments" in assistant["content"]
    assert assistant["incomplete_reason"] == "max_output_tokens"
    assert not any(event == "tool_call" for event, _payload in hooks.emitted)
    assert hooks.emitted[-1][1]["reason"] == "incomplete"


def test_preflight_compacts_before_dispatch_when_request_would_overflow(monkeypatch, tmp_path):
    order: list[str] = []
    calls: list[list[ai.types.messages.Message]] = []

    async def summarize_stub(*args, **kwargs):
        order.append("compact")
        return "Summary before current turn"

    def stream_stub(**kwargs):
        order.append("stream")
        calls.append(list(kwargs["messages"]))
        return model_text_result("OK")

    monkeypatch.setattr(compaction_summary, "summarize", summarize_stub)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = _budget_config(tmp_path, context_window=220)
    messages = [
        {"role": "user", "content": "old " * 500},
        {"role": "assistant", "content": "old answer " * 100},
        {"role": "user", "content": "current user turn"},
    ]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_registry=build_default_registry().select([]),
        suppress_output=True,
    )

    assert order == ["compact", "stream"]
    sent_text = "\n".join(_text_parts(calls[0]))
    assert "<compaction-summary>" in sent_text
    assert "Summary before current turn" in sent_text
    assert "current user turn" in sent_text
    assert messages[-1] == {"role": "assistant", "content": "OK"}


def test_midturn_compacts_after_fat_tool_result_before_followup(monkeypatch, tmp_path):
    order: list[str] = []
    calls: list[list[ai.types.messages.Message]] = []

    def bigtool(context=None):
        return "Z" * 2000

    registry = ToolRegistry(
        tools=(Tool(name="bigtool", description="return a big result", handler=bigtool, params={}),),
        aliases={},
    )

    async def summarize_stub(*args, **kwargs):
        order.append("compact")
        return "Summary before active tool turn"

    def stream_stub(**kwargs):
        calls.append(list(kwargs["messages"]))
        if len(calls) == 1:
            order.append("first_stream")
            return replace(
                model_tool_call_result("bigtool", ["{}"], call_id="call_big"),
                usage=ai.types.usage.Usage(input_tokens=500, output_tokens=10),
            )
        order.append("second_stream")
        return model_text_result("DONE")

    monkeypatch.setattr(compaction_summary, "summarize", summarize_stub)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = _budget_config(tmp_path, context_window=800)
    messages = [
        {"role": "user", "content": "old context " * 150},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "current tool turn"},
    ]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_registry=registry,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    assert order == ["first_stream", "compact", "second_stream"]
    sent_text = "\n".join(_text_parts(calls[1]))
    assert "Summary before active tool turn" in sent_text
    assert "current tool turn" in sent_text
    assert "Z" * 100 in sent_text
    assert messages[-1] == {"role": "assistant", "content": "DONE"}


def test_context_overflow_error_forces_compaction_and_retries_once(monkeypatch, tmp_path):
    order: list[str] = []
    calls: list[list[ai.types.messages.Message]] = []

    async def summarize_stub(*args, **kwargs):
        order.append("compact")
        return "Overflow recovery summary"

    def stream_stub(**kwargs):
        calls.append(list(kwargs["messages"]))
        if len(calls) == 1:
            order.append("overflow")
            raise ai.ProviderAPIError(
                "context_length_exceeded: prompt too long",
                provider="test",
                is_retryable=False,
            )
        order.append("retry")
        return model_text_result("RECOVERED")

    monkeypatch.setattr(compaction_summary, "summarize", summarize_stub)
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = _budget_config(tmp_path, context_window=100_000)
    messages = [
        {"role": "user", "content": "old " * 500},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "do not lose this request"},
    ]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_registry=build_default_registry().select([]),
        suppress_output=True,
    )

    assert order == ["overflow", "compact", "retry"]
    retry_text = "\n".join(_text_parts(calls[1]))
    assert "Overflow recovery summary" in retry_text
    assert "do not lose this request" in retry_text
    assert messages[-2]["content"] == "do not lose this request"
    assert messages[-1] == {"role": "assistant", "content": "RECOVERED"}


def test_repaired_tool_call_replays_clean_after_execution(monkeypatch, tmp_path):
    from ai.providers import history_utils

    calls: list[list[ai.messages.Message]] = []
    first_turn_calls = {"count": 0}

    def first_stream_stub(**kwargs):
        history_utils.validate(kwargs["messages"])
        calls.append(kwargs["messages"])
        first_turn_calls["count"] += 1
        if first_turn_calls["count"] == 1:
            return model_tool_call_result(
                "write",
                ['{"file_path":"repaired.txt","content":"ok",}'],
                call_id="call_repair",
            )
        return model_text_result("done")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(first_stream_stub, "write"))
    cfg = offline_config(tmp_path)
    messages = [{"role": "user", "content": "write repaired"}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    assert (tmp_path / "repaired.txt").read_text(encoding="utf-8") == "ok"
    tool_call = next(call for m in messages for call in m.get("tool_calls", [])
                     if call["id"] == "call_repair")
    assert json.loads(tool_call["function"]["arguments"]) == {"file_path": "repaired.txt", "content": "ok"}

    def second_stream_stub(**kwargs):
        history_utils.validate(kwargs["messages"])
        calls.append(kwargs["messages"])
        return model_text_result("clean")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", second_stream_stub)
    messages.append({"role": "user", "content": "continue"})
    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    assert calls
    assert messages[-1] == {"role": "assistant", "content": "clean"}


def test_persisted_truncated_tool_call_history_does_not_reerror_while_new_tool_runs(
    monkeypatch, tmp_path
):
    from ai.providers import history_utils

    poisoned_args = '{"file_path":"old.txt","content":"cut'
    messages = [
        {"role": "user", "content": "old request"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "call_old",
                    "type": "function",
                    "function": {"name": "write", "arguments": poisoned_args},
                }
            ],
            "provider_metadata": {"incomplete": True, "incomplete_reason": "max_output_tokens"},
            "incomplete_reason": "max_output_tokens",
        },
        {
            "role": "tool",
            "tool_call_id": "call_old",
            "name": "write",
            "content": "ERROR: synthetic prior parse failure",
        },
        {"role": "user", "content": "new request"},
    ]
    calls = {"count": 0}

    def stream_stub(**kwargs):
        history_utils.validate(kwargs["messages"])
        calls["count"] += 1
        if calls["count"] == 1:
            return model_tool_call_result(
                "write",
                [json.dumps({"file_path": "new.txt", "content": "new"})],
                call_id="call_new",
            )
        return model_text_result("clean")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "write"))
    cfg = offline_config(tmp_path)
    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    assert calls["count"] == 2
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "new"
    assert messages[-1] == {"role": "assistant", "content": "clean"}


def test_run_turn_dispatches_registered_command_handler(monkeypatch, tmp_path):
    from repl_driver import run_async

    from js.config import from_env

    monkeypatch.chdir(tmp_path)
    emissions: list[events.EventEmission] = []
    emit = events.EventHooks.emit

    def recording_emit(self, event, **payload):
        emission = emit(self, event, **payload)
        emissions.append(emission)
        return emission

    monkeypatch.setattr(events.EventHooks, "emit", recording_emit)

    def stream_stub(**kwargs):
        kwargs["on_text"]("OK")
        return model_text_result("OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    live_settings = settings.seed_defaults()
    assert settings.get_dotted(live_settings, ("COMPACTION_AUTO",)) is not False

    run_async(monkeypatch, from_env(), ["/on turn_start set COMPACTION_AUTO off", "Say OK."], wait=True,
              live_settings=live_settings)

    assert settings.get_dotted(live_settings, ("COMPACTION_AUTO",)) is False
    turn_start = next(emission for emission in emissions if emission.event == "turn_start")
    assert turn_start.results[0].error is None


def test_run_turn_emits_tool_call_and_result_events(monkeypatch, tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("needle\n", encoding="utf-8")
    hooks = RecordingHooks()
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return model_tool_call_result("read", [json.dumps({"file_path": "note.txt"})])
        return model_text_result("DONE")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "read"))
    cfg = offline_config(tmp_path)
    messages = [{"role": "user", "content": "Read note.txt."}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
        event_hooks=hooks,
    )

    emitted = [(event, payload) for event, payload in hooks.emitted]
    tool_call = next(payload for event, payload in emitted if event == "tool_call" and payload["name"] == "read")
    tool_result = next(payload for event, payload in emitted if event == "tool_result" and payload["name"] == "read")
    assert tool_call["name"] == "read"
    assert tool_call["id"] == "call_test"
    assert tool_result["name"] == "read"
    assert "needle" in tool_result["result"]
    assert emitted[-1][0] == "turn_end"
    assert emitted[-1][1]["reason"] == "stop"


def test_records_persisted_at_turn_end_carry_the_time_each_message_happened(monkeypatch, tmp_path):
    """A turn is persisted when it ends; each record's ts is when its message
    happened: the tool call when the model sent it, the result when the tool
    finished, the reply when it came."""
    from js import memory

    (tmp_path / "note.txt").write_text("needle\n", encoding="utf-8")
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        time.sleep(0.05)
        if len(calls) == 1:
            return model_tool_call_result("read", [json.dumps({"file_path": "note.txt"})])
        return model_text_result("DONE")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "read"))
    cfg = offline_config(tmp_path)
    messages = [{"role": "user", "content": "Read note.txt."}]

    one_turn(cfg, "system", messages, runtime.Telemetry(None), trace_override=False,
                     tool_context=ToolContext(cwd=tmp_path), suppress_output=True)
    time.sleep(0.05)
    written_after = time.time()
    memory.persist_messages(cfg.session_file, messages)

    records = [json.loads(line) for line in cfg.session_file.read_text(encoding="utf-8").splitlines()]
    turn = [record for record in records if record.get("kind") == "message"
            and record["message"]["role"] != "user"]
    call = next(r for r in turn if any(c["id"] == "call_test" for c in r["message"].get("tool_calls") or ()))
    result = next(r for r in turn if r["message"].get("tool_call_id") == "call_test")
    reply = next(r for r in turn if r["message"]["role"] == "assistant" and r["message"]["content"] == "DONE")
    assert call["ts"] <= result["ts"] < reply["ts"]
    assert reply["ts"] - result["ts"] >= 0.04
    assert all(record["ts"] < written_after for record in turn)


def test_run_turn_emits_turn_end_after_fatal_error(monkeypatch, tmp_path):
    hooks = RecordingHooks()

    def stream_stub(**kwargs):
        raise ValueError("bad request")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = offline_config(tmp_path)
    messages = [{"role": "user", "content": "Break."}]

    with pytest.raises(ValueError, match="bad request"):
        one_turn(
            cfg,
            "system",
            messages,
            runtime.Telemetry(None),
            trace_override=False,
            suppress_output=True,
            event_hooks=hooks,
        )

    assert [event for event, _payload in hooks.emitted] == [
        "turn_start",
        "prompt",
        "error",
        "turn_end",
    ]
    assert hooks.emitted[-1][1]["reason"] == "error"


def test_run_turn_applies_config_alias_profile_to_outgoing_tool_specs(monkeypatch, tmp_path):
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        return model_text_result("OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "read", "write", "fs_search", "shell", "task", aliases={"read": "Read", "write": "Write", "task": "Task"}))
    cfg = offline_config(tmp_path, model="openai/proxy-claude-sonnet-4", settings=_CLAUDE_ALIAS_SETTINGS)
    messages = [{"role": "user", "content": "Use tools if needed."}]
    registry = build_default_registry().select(["read:lazy", "write:lazy", "task:lazy", "fs_search:lazy", "shell:lazy"])

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_registry=registry,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    assert len(calls) == 1
    actual = [spec.name for spec in calls[0]["tools"]]
    expected = ["Read", "Write", "fs_search", "shell", "Task"]
    assert set(actual) == {*expected, "tool_discovery"}
    assert messages[-1] == {"role": "assistant", "content": "OK"}


def test_run_turn_without_alias_profile_keeps_default_tool_names(monkeypatch, tmp_path):
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        return model_text_result("OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "read", "write", "fs_search", "shell", "task"))
    # Same model id that the old implicit magic would have capitalized; with no
    # configured profile the default lowercase names must be sent verbatim.
    cfg = offline_config(tmp_path, model="openai/proxy-claude-sonnet-4")
    messages = [{"role": "user", "content": "Use tools if needed."}]
    registry = build_default_registry().select(["read:lazy", "write:lazy", "task:lazy", "fs_search:lazy", "shell:lazy"])

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_registry=registry,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    actual = [spec.name for spec in calls[0]["tools"]]
    assert set(actual) == {"read", "write", "fs_search", "shell", "task", "tool_discovery"}


def test_run_turn_streams_fs_search_tool_call_returns_content_before_final_text(monkeypatch, tmp_path):
    target = tmp_path / "notes.txt"
    target.write_text("alpha\nsecret_token=42\nomega\n", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            args = json.dumps(
                {
                    "pattern": "secret_token",
                    "path": ".",
                    "glob": "*.txt",
                    "output_mode": "content",
                }
            )
            return model_tool_call_result("fs_search", [args[:35], args[35:]])
        assert any(
            msg.role == "tool"
            and any(
                getattr(p, "result", None) and "secret_token=42" in str(p.result)
                for p in msg.parts
            )
            for msg in kwargs["messages"]
        )
        return model_text_result("DONE")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "fs_search"))
    cfg = offline_config(tmp_path)
    messages = [{"role": "user", "content": "Find the secret token."}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=context,
        suppress_output=True,
    )

    assert len(calls) == 2
    exchange = [m for m in messages if m.get("name") == "fs_search"
                or any(c["function"]["name"] == "fs_search" for c in m.get("tool_calls", []))]
    assert [m["role"] for m in exchange] == ["assistant", "tool"]
    assert exchange[0]["tool_calls"][0]["id"] == exchange[1]["tool_call_id"]
    assert "notes.txt:2:secret_token=42" in exchange[1]["content"]
    assert messages[-1] == {"role": "assistant", "content": "DONE"}


def test_alias_profile_tool_call_dispatches_to_canonical_and_persists_lowercase(monkeypatch, tmp_path):
    target = tmp_path / "note.txt"
    target.write_text("hello\n", encoding="utf-8")
    calls = 0

    def stream_stub(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            sent_names = [spec.name for spec in kwargs["tools"]]
            assert "Read" in sent_names
            return model_tool_call_result("Read", [json.dumps({"file_path": "note.txt"})])
        return model_text_result("READ_OK")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "read", aliases={"read": "Read"}))
    cfg = offline_config(tmp_path, model="openai/proxy-claude-sonnet-4", settings=_CLAUDE_ALIAS_SETTINGS)
    registry = build_default_registry().select(["read:lazy"])
    messages = [{"role": "user", "content": "read note"}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_registry=registry,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    read_call = next(c for m in messages for c in m.get("tool_calls", []) if c["id"] == "call_test")
    assert read_call["function"]["name"] == "read"
    assert next(m for m in messages if m.get("tool_call_id") == "call_test")["name"] == "read"
    assert messages[-1] == {"role": "assistant", "content": "READ_OK"}


def test_duplicate_invalid_tool_batch_is_retained_once_without_handler_side_effect(
    monkeypatch, tmp_path
):
    from ai.providers import history_utils

    handler_calls = 0

    def patch_handler(**_kwargs):
        nonlocal handler_calls
        handler_calls += 1
        return "patched"

    patch_tool = Tool(
        name="patch",
        description="Apply one patch operation.",
        handler=patch_handler,
        params={
            "path": {"type": "string"},
            "patch": {"type": "string"},
        },
        aliases=("apply_patch",),
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "patch": {"type": "string"},
            },
            "oneOf": [
                {"required": ["patch"]},
                {"required": ["path"]},
            ],
            "additionalProperties": False,
        },
    )
    registry = ToolRegistry(
        tools=(patch_tool,),
        aliases={"patch": "patch", "apply_patch": "patch"},
    )
    model_calls = 0

    def stream_stub(**kwargs):
        nonlocal model_calls
        model_calls += 1
        if model_calls == 1:
            return model_parallel_tool_calls_result(
                [(f"call_{idx}", "patch", "{}") for idx in range(200)]
            )
        history_utils.validate(kwargs["messages"])
        return model_text_result("recovered")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "patch"))
    debug_log = tmp_path / "debug.jsonl"
    messages = [{"role": "user", "content": "apply patch"}]
    one_turn(
        offline_config(tmp_path),
        "system",
        messages,
        runtime.Telemetry(debug_log),
        trace_override=False,
        tool_registry=registry,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    assert handler_calls == 0
    assistant = next(message for message in messages
                     if any(call["id"] == "call_0" for call in message.get("tool_calls", [])))
    assert [call["id"] for call in assistant["tool_calls"]] == ["call_0"]
    tool_results = [message for message in messages if message.get("role") == "tool" and message.get("name") == "patch"]
    assert len(tool_results) == 1
    assert "invalid arguments for patch" in tool_results[0]["content"]
    assert messages[-1] == {"role": "assistant", "content": "recovered"}

    records = [json.loads(line) for line in debug_log.read_text(encoding="utf-8").splitlines()]
    normalized = next(record for record in records if record["kind"] == "tool_call_batch_normalized" and record["received"] == 200)
    assert {
        key: normalized[key]
        for key in ("received", "retained", "duplicate", "invalid", "capped")
    } == {"received": 200, "retained": 1, "duplicate": 199, "invalid": 1, "capped": 0}


def test_tool_batch_aliases_and_json_formatting_deduplicate_before_cap(monkeypatch, tmp_path):
    ran: list[dict] = []
    tool = Tool(
        name="write",
        description="write",
        handler=lambda **kwargs: ran.append(kwargs) or "ok",
        params={"path": {"type": "string"}},
        required=("path",),
        aliases=("Write",),
    )
    cfg = turn_config(tmp_path, {"TOOL_ALIASES": [{"match": ["offline"], "aliases": {"write": "Write"}}]},
                      max_tool_calls_per_message=1)

    turn = run_scripted_turn(tmp_path, monkeypatch, ToolRegistry(tools=(tool,), aliases={"write": "write"}), [[
        ("first", "Write", '{"path":"a"}'),
        ("second", "write", '{ "path": "a" }'),
        ("third", "write", '{"path":"b"}'),
    ]], cfg=cfg)

    assert turn.calls() == [("first", "write", '{"path":"a"}')]
    assert ran == [{"path": "a"}]
    (normalized,) = turn.events("tool_call_batch_normalized")
    assert {
        key: normalized[key]
        for key in ("received", "retained", "duplicate", "invalid", "capped")
    } == {"received": 3, "retained": 1, "duplicate": 1, "invalid": 0, "capped": 1}


def test_distinct_tool_batch_cap_executes_limit_and_reports_one_diagnostic(
    monkeypatch, tmp_path
):
    from dataclasses import replace

    from ai.providers import history_utils

    executed: list[int] = []

    def numbered(value: int):
        executed.append(value)
        return f"done {value}"

    tool = Tool(
        name="numbered",
        description="record a number",
        handler=numbered,
        params={"value": {"type": "integer"}},
        required=("value",),
    )
    registry = ToolRegistry(tools=(tool,), aliases={"numbered": "numbered"})
    model_calls = 0

    def stream_stub(**kwargs):
        nonlocal model_calls
        model_calls += 1
        if model_calls == 1:
            return model_parallel_tool_calls_result(
                [
                    (f"call_{value}", "numbered", json.dumps({"value": value}))
                    for value in range(5)
                ]
            )
        history_utils.validate(kwargs["messages"])
        assert "retained 2 distinct calls and rejected 3" in kwargs["messages"][-3].text
        return model_text_result("done")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = replace(offline_config(tmp_path), max_tool_calls_per_message=2)
    messages = [{"role": "user", "content": "record numbers"}]
    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_registry=registry,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
    )

    assert executed == [0, 1]
    assistant = next(message for message in messages if message.get("tool_calls"))
    assert len(assistant["tool_calls"]) == 2
    assert "retained 2 distinct calls and rejected 3" in assistant["content"]
    assert len([message for message in messages if message.get("role") == "tool"]) == 2


def test_tool_retry_limit_appends_assistant_error_instead_of_silent_no_response(monkeypatch, tmp_path):
    registry = ToolRegistry(
        (Tool("failing_tool", "Fails after dispatch",
              lambda **kwargs: "ERROR: deliberate handler failure",
              {"attempt": {"type": "integer"}}),),
        {},
    )
    calls = 0

    def stream_stub(**kwargs):
        nonlocal calls
        calls += 1
        return model_tool_call_result("failing_tool", ["{}"], call_id=f"failure_{calls}")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = offline_config(tmp_path, settings={"TOOL_ERRORS_MAX": 3})
    messages = [{"role": "user", "content": "call failing tool repeatedly"}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
        tool_registry=registry,
    )

    # Three repeats steer the model once; the fourth repeat ends the turn.
    assert calls == 4
    assert sum(1 for m in messages if m.get("steered")) == 1
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"].startswith("ERROR: tool retry limit reached")
    assert "failing_tool" in messages[-1]["content"]
    assert "deliberate handler failure" in messages[-1]["content"]


def test_parallel_failing_calls_all_get_tool_messages_before_retry_limit_failure(monkeypatch, tmp_path):
    """Regression: 3 parallel calls of one tool can saturate the error tracker inside a
    single batch. The old code returned after appending only the FIRST tool message,
    orphaning the other tool_call_ids — DeepSeek/OpenAI then 400 the whole session.
    The first batch reaches the limit and steers; the second batch ends the turn."""
    registry = ToolRegistry(
        (Tool("failing_tool", "Fails after dispatch",
              lambda **kwargs: "ERROR: deliberate handler failure",
              {"attempt": {"type": "integer"}}),),
        {},
    )
    calls = 0

    def stream_stub(**kwargs):
        nonlocal calls
        calls += 1
        return model_parallel_tool_calls_result([
            ("orphan_1", "failing_tool", '{"attempt":1}'),
            ("orphan_2", "failing_tool", '{"attempt":2}'),
            ("orphan_3", "failing_tool", '{"attempt":3}'),
        ])

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    # Three parallel failures reach a limit of three inside one batch.
    cfg = offline_config(tmp_path, settings={"TOOL_ERRORS_MAX": 3})
    messages = [{"role": "user", "content": "fire three bad calls at once"}]

    one_turn(
        cfg,
        "system",
        messages,
        runtime.Telemetry(None),
        trace_override=False,
        tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True,
        tool_registry=registry,
    )

    assert calls == 2
    for batch in (m for m in messages if m.get("tool_calls")):
        call_ids = [c["id"] for c in batch["tool_calls"]]
        assert call_ids == ["orphan_1", "orphan_2", "orphan_3"]
        batch_idx = messages.index(batch)
        following = messages[batch_idx + 1:batch_idx + 4]
        assert [m.get("tool_call_id") for m in following] == call_ids
        assert all(m["role"] == "tool" for m in following)
    assert sum(1 for m in messages if m.get("steered")) == 1
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"].startswith("ERROR: tool retry limit reached")


def test_run_turn_streams_tool_call_dispatches_real_read_then_final_text(monkeypatch, tmp_path):
    target = tmp_path / "worker.py"
    target.write_text("def task_backend():\n    return 'ready'\n", encoding="utf-8")
    runtime_tools.STOCK_CONTEXT = ToolContext(cwd=tmp_path)
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        assert any(spec.name == "read" for spec in kwargs["tools"])
        if len(calls) == 1:
            return model_tool_call_result(
                "read",
                [
                    '{"file_path":"worker.py",',
                    '"show_line_numbers":false}',
                ],
            )
        return model_text_result("FOUND")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", after_loading(stream_stub, "read"))
    cfg = Config(
        agent_id="test-agent",
        agent_dir=tmp_path / ".js" / "var" / "sessions" / "test-agent",
        model="offline-test-model",
        provider_id=None,
        provider_base_url=None,
        provider_api_key=None,
        reasoning_effort=None,
        max_output_tokens=None,
        max_tool_iterations=5,
        max_bash_output_bytes=65536,
        max_tool_result_bytes=65536,
        fetch_timeout_s=5,
        debug_log=None,
        trace=False,
        history_file=tmp_path / ".history",
        sessions_dir=tmp_path / ".js" / "var" / "sessions" / "test-agent",
        session_file=tmp_path / ".js" / "var" / "sessions" / "test-agent" / "runtime.jsonl",
        prompts_dir=tmp_path / "prompts",
    )
    messages = [{"role": "user", "content": "Find task backend."}]

    one_turn(cfg, "system", messages, runtime.Telemetry(None), trace_override=False)

    assert len(calls) == 2
    exchange = [m for m in messages if m.get("name") == "read"
                or any(c["function"]["name"] == "read" for c in m.get("tool_calls", []))]
    assert [m["role"] for m in exchange] == ["assistant", "tool"]
    assert exchange[0]["tool_calls"][0]["id"] == exchange[1]["tool_call_id"]
    assert "task_backend" in exchange[1]["content"]
    assert messages[-1] == {"role": "assistant", "content": "FOUND"}


# ---------------------------------------------------------------------------
# reasoning_content echo rule: attached to outgoing convo ONLY when the same
# assistant message carries tool_calls (DeepSeek token-efficiency fix). JSONL
# always keeps the field (archive value, costs nothing on disk).
# ---------------------------------------------------------------------------


def test_assistant_turn_with_tool_calls_keeps_reasoning_in_next_convo(monkeypatch, tmp_path):
    """DeepSeek requires reasoning_content on the assistant turn that carried
    tool_calls (HTTP 400 without it). It MUST ride on the convo sent next call
    AND on the persisted JSONL line (archive value, costs nothing on disk)."""
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            args = json.dumps({"pattern": "x", "path": ".", "glob": "*.txt", "output_mode": "content"})
            return model_tool_call_result("fs_search", [args[:35], args[35:]], reasoning="thinking-1")
        return model_text_result("DONE", reasoning="thinking-2")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    cfg = offline_config(tmp_path)
    target = tmp_path / "x.txt"
    target.write_text("x", encoding="utf-8")
    context = ToolContext(cwd=tmp_path)
    messages = [{"role": "user", "content": "find x"}]

    one_turn(
        cfg, "system", messages, runtime.Telemetry(None),
        trace_override=False, tool_context=context, suppress_output=True,
    )

    assert len(calls) == 2
    # The in-memory record for the tool-call assistant turn carries reasoning_content.
    tool_call_assistant = next(m for m in messages if m.get("role") == "assistant" and m.get("tool_calls"))
    assert tool_call_assistant.get("reasoning_content") == "thinking-1"
    # Second call's outgoing messages MUST echo that reasoning_content on the
    # prior assistant turn — DeepSeek will 400 otherwise.
    prior_in_second_call = next(
        m for m in calls[1]["messages"]
        if m.role == "assistant" and any(p.kind == "tool_call" for p in m.parts)
    )
    assert prior_in_second_call.reasoning == "thinking-1"
    # And it persists to disk too: simulate the CLI's append and reload.
    from js import memory as _mem
    _mem.append_message(cfg.session_file, tool_call_assistant)
    raw = cfg.session_file.read_text(encoding="utf-8").splitlines()
    persisted = json.loads(raw[-1])
    assert persisted["message"]["reasoning_content"] == "thinking-1"
    assert persisted["message"].get("tool_calls")


def test_assistant_turn_without_tool_calls_strips_reasoning_from_next_convo(monkeypatch, tmp_path):
    """DeepSeek IGNORES AND BILLS reasoning_content on assistant messages without
    tool_calls (~500 wasted prompt tokens per turn). Two checks:
      (1) the on-disk JSONL line for that turn STILL has reasoning_content
          (archive value, costs nothing on disk);
      (2) the convo sent to the provider on the next call does NOT have it
          (achieved by the loader's _strip_orphan_reasoning step — the production
          path is: write to JSONL, reload, then build the next convo)."""
    cfg = offline_config(tmp_path)
    from js import memory as _mem

    # --- Simulate the in-memory -> JSONL -> reload -> next-turn path ---
    # The runtime's "history" form of a tool-free assistant turn ALWAYS carries
    # reasoning_content (it's the JSONL archive copy). Write one such line.
    history_record = {
        "role": "assistant",
        "content": "INTERIM",
        "reasoning_content": "wasted-thoughts",  # what the runtime would persist
    }
    _mem.append_message(cfg.session_file, history_record)

    # Reload through load_messages, the tool-call-only reasoning projection.
    # cli.py replays through M.load_replay_messages, and
    # history_record.history_to_ai_messages applies the transport's replay policy.
    reloaded = _mem.load_messages(cfg.session_file)
    # (1) the JSONL line on disk has reasoning_content
    raw = cfg.session_file.read_text(encoding="utf-8").splitlines()
    on_disk = json.loads(raw[-1])
    assert on_disk["message"]["reasoning_content"] == "wasted-thoughts"
    assert on_disk["message"]["content"] == "INTERIM"
    # (2) the reloaded convo sent to the provider does NOT have it
    assert reloaded[0]["role"] == "assistant"
    assert reloaded[0]["content"] == "INTERIM"
    assert "reasoning_content" not in reloaded[0]

    # End-to-end: feed the reloaded convo into a second turn and confirm
    # the outgoing provider call omits reasoning_content on the prior turn.
    calls: list[dict] = []

    def stream_stub(**kwargs):
        calls.append(kwargs)
        return model_text_result("DONE", reasoning="thinking-2")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream_stub)
    messages: list[dict] = list(reloaded)  # fresh list to avoid cross-test pollution

    one_turn(
        cfg, "system", messages, runtime.Telemetry(None),
        trace_override=False, tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
    )

    assert len(calls) == 1
    prior_in_next_call = next(m for m in calls[0]["messages"] if m.role == "assistant")
    assert not prior_in_next_call.reasoning  # stripped by _strip_orphan_reasoning
    assert any(p.kind == "text" and p.text == "INTERIM" for p in prior_in_next_call.parts)


def test_container_arguments_serialized_as_strings_are_parsed_before_validation():
    """The right JSON in the wrong type: only a declared array/object is parsed,
    only when the string really is that type, and never over a `string` slot."""
    from js import tool_args

    schema = {
        "type": "object",
        "properties": {
            "edits": {"type": "array", "items": {"type": "object", "properties": {}}},
            "options": {"type": "object"},
            "note": {"type": "string"},
            "either": {"type": ["string", "array"]},
        },
    }
    arguments = {
        "edits": '[{"old_string": "a", "new_string": "b"}]',
        "options": '{"replace_all": true}',
        "note": '["not", "an", "array"]',
        "either": "[1, 2]",
        "unknown": '["left", "alone"]',
    }

    actual = tool_args.coerce_to_schema(arguments, schema)

    assert actual == {
        "edits": [{"old_string": "a", "new_string": "b"}],
        "options": {"replace_all": True},
        "note": '["not", "an", "array"]',
        "either": "[1, 2]",
        "unknown": '["left", "alone"]',
    }


def test_container_coercion_leaves_genuinely_wrong_arguments_to_fail_validation():
    from js import tool_args

    schema = {"type": "object", "properties": {"edits": {"type": "array"}}}

    assert tool_args.coerce_to_schema({"edits": "not json"}, schema) == {"edits": "not json"}
    assert tool_args.coerce_to_schema({"edits": '{"a": 1}'}, schema) == {"edits": '{"a": 1}'}


def test_scalar_strings_are_coerced_to_the_declared_type_before_validation():
    """Regression: shell's timeout=15 arrived as "15" and was rejected with
    `'15' is not of type 'integer'` before the handler's own coercion ran."""
    from js import tool_args

    schema = {
        "type": "object",
        "properties": {
            "timeout": {"type": "integer"},
            "ratio": {"type": "number"},
            "keep_ansi": {"type": "boolean"},
            "name": {"type": "string"},
            "either": {"type": ["string", "integer"]},
            "count": {"type": ["integer", "null"]},
        },
    }
    arguments = {
        "timeout": "15",
        "ratio": "0.5",
        "keep_ansi": "true",
        "name": "42",
        "either": "7",
        "count": "3",
    }

    assert tool_args.coerce_to_schema(arguments, schema) == {
        "timeout": 15,
        "ratio": 0.5,
        "keep_ansi": True,
        "name": "42",
        "either": "7",
        "count": 3,
    }
    assert tool_args.schema_error(tool_args.coerce_to_schema(arguments, schema), schema) is None


def test_scalar_coercion_leaves_genuinely_wrong_arguments_to_fail_validation():
    from js import tool_args

    schema = {
        "type": "object",
        "properties": {"timeout": {"type": "integer"}, "flag": {"type": "boolean"}},
    }

    wrong = {"timeout": "fifteen", "flag": "maybe"}
    assert tool_args.coerce_to_schema(wrong, schema) == wrong
    assert tool_args.coerce_to_schema({"timeout": "1.5"}, schema) == {"timeout": "1.5"}
    assert tool_args.coerce_to_schema({"timeout": True}, schema) == {"timeout": True}
    assert tool_args.schema_error(wrong, schema) is not None


def test_string_serialized_edits_reach_the_patch_handler_as_an_array(monkeypatch, tmp_path):
    """Regression: patch's batch form was rejected as `is not of type 'array'`
    before dispatch, so only one replacement per call ever worked."""
    tool, received = _recording_patch()
    arguments = json.dumps(
        {"file_path": str(tmp_path / "f.txt"), "edits": json.dumps([{"old_string": "a", "new_string": "b"}])}
    )

    turn = run_scripted_turn(tmp_path, monkeypatch, scripted_registry(tool), [[("call_1", "patch", arguments)]])

    assert [event["invalid"] for event in turn.events("tool_call_batch_normalized")] == [0]
    assert [args["edits"] for args in received] == [[{"old_string": "a", "new_string": "b"}]]


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _trace_lines(capsys) -> list[str]:
    """What was printed, without colour or the exchange rail."""
    return [ANSI_RE.sub("", line).removeprefix(tool_display.RAIL).removeprefix(" ")
            for line in capsys.readouterr().out.splitlines()]


def _trace_registry():
    def big(**_kwargs):
        return "\n".join(f"line {index} with some words in it" for index in range(200))

    def boom(**_kwargs):
        return "ERROR: tool_discovery found no native tool matching 'bash terminal command'"

    async def slow(**_kwargs):
        return "async result"

    tools = (
        Tool("big", "big", big, {}),
        Tool("boom", "boom", boom, {}),
        Tool("slow", "slow", slow, {}),
    )
    return ToolRegistry(tools=tools, aliases={name: name for name in ("big", "boom", "slow")})


def _tools_context(level: int) -> ToolContext:
    context = ToolContext(cwd="/tmp")
    context.config = SimpleNamespace(settings={"TOOLS_DISPLAY": level, "TOOLS_PREVIEW_LINES": 3})
    return context


def _marker_lines(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith((tool_display.MARK, tool_display.OK, tool_display.FAIL))]


def _traced_turn(tmp_path, monkeypatch, registry: ToolRegistry, batch: list[tuple[str, str, str]],
                 level: int) -> None:
    """Run one turn of ``batch`` with the exchanges drawn on stdout at TOOLS_DISPLAY ``level``."""
    cfg = turn_config(tmp_path, {"TOOLS_DISPLAY": level, "TOOLS_PREVIEW_LINES": 3})
    run_scripted_turn(tmp_path, monkeypatch, registry, [batch], cfg=cfg, sink=ExchangeConsole(), trace=True)


def test_trace_prints_a_result_line_for_success_and_for_error(capsys, monkeypatch, tmp_path):
    """The trace used to print only the call half of every exchange, so a run
    could show `tool_discovery {...}` and never whether it returned anything."""
    _traced_turn(tmp_path, monkeypatch, _trace_registry(), [("c1", "big", "{}"), ("c2", "boom", "{}")], 1)

    markers = _marker_lines(_trace_lines(capsys))
    assert len(markers) == 2
    assert markers[0].startswith(tool_display.OK) and "big" in markers[0]
    assert markers[1].startswith(tool_display.FAIL) and "boom" in markers[1]


def test_trace_result_line_covers_the_unknown_tool_and_invalid_argument_paths(capsys, monkeypatch, tmp_path):
    big = Tool("big", "big", lambda **_kwargs: "big", {"path": {"type": "string"}}, required=("path",))
    registry = ToolRegistry(tools=(big,), aliases={"big": "big"})

    _traced_turn(tmp_path, monkeypatch, registry, [("c1", "big", "{}"), ("c2", "nope", "{}")], 2)

    lines = _trace_lines(capsys)
    markers = _marker_lines(lines)
    assert len(markers) == 2
    assert "big" in markers[0] and "nope" in markers[1]
    assert any("invalid arguments for big" in line for line in lines)
    assert any("unknown tool" in line and "nope" in line for line in lines)


def test_trace_result_line_is_printed_by_the_async_dispatch_path_too(capsys, monkeypatch, tmp_path):
    _traced_turn(tmp_path, monkeypatch, _trace_registry(), [("c1", "slow", "{}")], 3)

    lines = _trace_lines(capsys)
    markers = _marker_lines(lines)
    assert len(markers) == 1 and "slow" in markers[0]
    assert any("async result" in line for line in lines)


def test_an_approval_callable_holds_each_call_until_it_decides(monkeypatch, tmp_path):
    import asyncio

    ran: list[str] = []

    def tool(name: str) -> Tool:
        return Tool(name=name, description=name, handler=lambda text: ran.append(name) or f"{name} ran",
                    params={"text": {"type": "string"}}, required=("text",))

    registry = ToolRegistry(tools=(tool("shell"), tool("read")), aliases={"shell": "shell", "read": "read"})
    calls = [ModelToolCall(id="c1", name="shell", arguments='{"text": "rm"}'),
             ModelToolCall(id="c2", name="read", arguments='{"text": "a"}')]
    batch = ModelStreamResult(text="", tool_calls=calls, reasoning="",
                              usage=ai.types.usage.Usage(input_tokens=5, output_tokens=5),
                              finish_reason="tool_calls", assistant_message=_make_assistant_msg("", calls))
    replies = iter([batch, model_text_result("done")])
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **_kw: next(replies))
    asked: list[dict] = []

    async def approve(call: dict) -> str | None:
        asked.append(call)
        decided = asyncio.Event()
        # The screen decides later, on the same loop the turn runs on.
        asyncio.get_running_loop().call_later(0.05, decided.set)
        await decided.wait()
        assert ran == []
        return "ERROR: the user refused shell" if call["name"] == "shell" else None

    messages = [{"role": "user", "content": "go"}]
    asyncio.run(runtime.run_turn_async(
        offline_config(tmp_path), "system", messages, runtime.Telemetry(None),
        trace_override=False, tool_registry=registry, tool_context=ToolContext(cwd=tmp_path),
        suppress_output=True, approve=approve,
    ))

    assert [(c["id"], c["name"], json.loads(c["arguments"])) for c in asked] == [
        ("c1", "shell", {"text": "rm"}), ("c2", "read", {"text": "a"})]
    assert ran == ["read"]
    results = {m["tool_call_id"]: m["content"] for m in messages if m.get("role") == "tool"}
    assert results["c1"].splitlines()[0] == "ERROR: the user refused shell"
    assert results["c2"] == "read ran"


@pytest.mark.parametrize("decision", ["", False, 0, {}, []])
def test_only_none_is_an_approval(monkeypatch, tmp_path, decision):
    import asyncio

    ran = []
    registry = ToolRegistry((Tool("probe", "test", lambda: ran.append(True) or "ran", {}),), {})
    replies = iter([model_tool_call_result("probe", ['{}']), model_text_result("done")])
    monkeypatch.setattr(runtime.model_client, "stream_model_async", lambda **kw: next(replies))
    messages = [{"role": "user", "content": "go"}]

    asyncio.run(runtime.run_turn_async(
        offline_config(tmp_path), "system", messages, runtime.Telemetry(None),
        tool_registry=registry, tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
        approve=lambda call: decision,
    ))

    assert ran == []
    [result] = [message for message in messages if message["role"] == "tool"]
    assert isinstance(result["content"], str)


@pytest.mark.parametrize("options", [
    {"you_are": ""}, {"you_are": "be brief"}, {"no_tools": True}, {"chat": True},
])
def test_a_tool_call_under_zero_tools_runs_nothing_and_returns_the_unknown_tool_error(tmp_path, monkeypatch, options):
    from js.cli_options import RunOptions

    ran = []
    tools = (Tool("shell", "shell", lambda **kwargs: ran.append(kwargs) or "ran", {}),)
    stock = ToolRegistry(tools=tools, aliases={"shell": "shell"})
    entries = RunOptions(**options).selectors(("shell:eager",))
    surface = stock.select(entries, warn=False).lazy_surface(tmp_path)
    assert surface.openai_specs() == []

    calls = [("c1", "nope", '{"cmd": "id"}'), ("c2", "shell", '{"cmd": "id"}')]
    turn = run_scripted_turn(tmp_path, monkeypatch, stock.select(entries, warn=False), [calls],
                             context=_tools_context(0))

    assert ran == []
    outputs = [turn.results()[call_id] for call_id in ("c1", "c2")]
    assert "unknown tool" in outputs[0] and "nope" in outputs[0]
    assert outputs[1].startswith("ERROR") and "shell" in outputs[1]


def test_tool_batch_keeps_the_models_argument_text_for_replay(monkeypatch, tmp_path):
    """A server's prompt cache holds the tokens the model wrote. Arguments
    replayed with their keys sorted re-render a different prefix, and a
    hybrid-attention server then recomputes the whole prompt."""
    from js.toolkit import fs_tools

    tool = next(item for item in fs_tools.tools() if item.name == "write")
    raw = '{"file_path":"hello.txt","content":"hi\\n"}'

    turn = run_scripted_turn(tmp_path, monkeypatch, scripted_registry(tool), [[("call_1", "write", raw)]])

    assert turn.calls() == [("call_1", "write", raw)]
    assert turn.replayed_calls() == [("call_1", "write", raw)]


def test_coerced_tool_arguments_keep_the_models_key_order(monkeypatch, tmp_path):
    tool, received = _recording_patch()
    raw = json.dumps({"file_path": "f.txt", "edits": json.dumps([{"old_string": "a", "new_string": "b"}])})

    turn = run_scripted_turn(tmp_path, monkeypatch, scripted_registry(tool), [[("call_1", "patch", raw)]])

    assert len(received) == 1
    for _call_id, _name, replayed in turn.calls() + turn.replayed_calls():
        assert list(json.loads(replayed)) == ["file_path", "edits"]
        assert list(json.loads(replayed)["edits"][0]) == ["old_string", "new_string"]


def test_duplicate_tool_calls_still_match_across_key_order(monkeypatch, tmp_path):
    ran: list[dict] = []
    tool = Tool(
        name="write",
        description="write",
        handler=lambda **kwargs: ran.append(kwargs) or "ok",
        params={"path": {"type": "string"}, "content": {"type": "string"}},
        required=("path",),
    )

    turn = run_scripted_turn(tmp_path, monkeypatch, scripted_registry(tool), [[
        ("first", "write", '{"path":"a","content":"x"}'),
        ("second", "write", '{"content":"x","path":"a"}'),
    ]])

    assert [call_id for call_id, _name, _args in turn.calls()] == ["first"]
    assert len(ran) == 1
    assert [event["duplicate"] for event in turn.events("tool_call_batch_normalized")] == [1]


def _recording_patch() -> tuple[Tool, list[dict]]:
    """fs's patch tool, schema and all, with a handler that records the
    arguments it receives and changes nothing."""
    from js.toolkit import fs_tools

    received: list[dict] = []
    tool = next(item for item in fs_tools.tools() if item.name == "patch")
    return replace(tool, handler=lambda **kwargs: received.append(kwargs) or "patched"), received
