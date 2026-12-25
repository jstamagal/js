"""Tests for the ai-python SDK boundary in js/model_client.py.

No network calls. All model interactions use a public ``ai.models.Stream``.
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace

import ai
import ai.models
import ai.types.events
import ai.types.messages
import ai.types.tools
import ai.types.usage
import httpx2
import pydantic
import pytest
from turn_driver import one_turn

from js import (
    chat_completions,
    history_record,
    messages as msgs,
    model_client,
    provider_errors,
    setting_values,
    settings,
    tool_result_messages,
)
from js.sampling import Sampling


class _FakeStreamFactory:
    """Returns a public SDK stream over scripted events and captures inputs."""

    def __init__(self, events):
        self.events = events
        self.kwargs = None

    def __call__(self, **kwargs):
        self.kwargs = kwargs

        async def generate():
            for event in self.events:
                yield event

        return ai.models.Stream(generate())


def _use_fake_stream(monkeypatch, events) -> _FakeStreamFactory:
    factory = _FakeStreamFactory(events)
    monkeypatch.setattr(model_client, "_open_stream", factory)
    return factory


@pytest.mark.parametrize("max_output_tokens", [None, 64])
def test_stream_model_optional_params_reaches_sdk(monkeypatch, max_output_tokens):
    asked = {}

    async def stream(_self, _model, _messages, **kwargs):
        asked.update(kwargs)
        for event in _text_events("ok"):
            yield event

    # Exercise _stream_async -> _open_stream; replace only the request.
    monkeypatch.setattr(chat_completions.ChatProvider, "stream", stream)
    emitted = []
    result = model_client.stream_model(
        model_id="test",
        provider_id="openai",
        provider_base_url="http://llamacpp.test/v1",
        provider_api_key="fixture",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=max_output_tokens,
        reasoning_effort=None,
        on_text=emitted.append,
    )
    assert result.text == "ok"
    assert emitted == ["ok"]
    if max_output_tokens is None:
        assert asked["params"] is None
    else:
        assert _pview(asked["params"]) == {"max_tokens": max_output_tokens}


def test_sync_stream_finalizes_generator_before_event_loop_shutdown(monkeypatch):
    finalized = False

    async def generate():
        nonlocal finalized
        try:
            for event in _text_events("done"):
                yield event
        finally:
            finalized = True

    def open_stream(**_kwargs):
        return ai.models.Stream(generate())

    monkeypatch.setattr(model_client, "_open_stream", open_stream)
    result = model_client.stream_model(
        model_id="test",
        provider_id="openai",
        provider_base_url="http://localhost:11434/v1",
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort=None,
        on_text=lambda _text: None,
    )

    assert result.text == "done"
    assert finalized


def _text_events(text: str) -> list[ai.types.events.Event]:
    return [
        ai.types.events.StreamStart(),
        ai.types.events.TextStart(block_id="text"),
        ai.types.events.TextDelta(chunk=text, block_id="text"),
        ai.types.events.TextEnd(block_id="text"),
        ai.types.events.StreamEnd(),
    ]


def _pview(p) -> dict:
    """Flatten an ai>=0.2.1 InferenceRequestParams back to a plain dict so the
    param-shaping tests stay readable. Only set fields appear."""
    from ai.models.core import params as ap

    out: dict = {}
    if p is None:
        return out
    if p.output is not None and p.output.max_tokens is not None:
        out["max_tokens"] = p.output.max_tokens
    if isinstance(p.reasoning, ap.ReasoningParams):
        out["reasoning_effort"] = p.reasoning.effort
    samp = p.sampling
    if not isinstance(samp, ap.ModelProviderDefault):
        for cls, key in (
            (ap.TemperatureSamplerParams, "temperature"),
            (ap.TopPSamplerParams, "top_p"),
            (ap.TopKSamplerParams, "top_k"),
        ):
            if cls in samp:
                out[key] = getattr(samp[cls], key)
        rep = samp.get(ap.RepetitionPenaltyParams)
        if rep is not None:
            if not isinstance(rep.repetition_penalty, ap.ModelProviderDefault) and rep.repetition_penalty is not None:
                out["repetition_penalty"] = rep.repetition_penalty
            if not isinstance(rep.presence_penalty, ap.ModelProviderDefault) and rep.presence_penalty is not None:
                out["presence_penalty"] = rep.presence_penalty
    if p.extra_body:
        out["extra_body"] = dict(p.extra_body)
    return out


def test_resolve_model_gateway_needs_explicit_base_else_errors(monkeypatch):
    from js.routing import ProviderNotLoggedInError

    captured = {}

    def fake_get_model(model_id: str) -> ai.Model:
        captured["model_id"] = model_id
        return ai.Model(id="fake-id", provider=ai.get_provider("openai", api_key="x"))

    monkeypatch.setattr(ai, "get_model", fake_get_model)

    # No provider AND no base URL: refuse to ride the SDK's own env keys.
    with pytest.raises(ProviderNotLoggedInError):
        model_client.resolve_model(
            "deepseek/deepseek-v4-flash",
            provider_id=None,
            provider_base_url=None,
            provider_api_key=None,
        )
    assert "model_id" not in captured

    # An explicit base URL is a deliberate endpoint choice: it is honoured as an
    # OpenAI-compatible endpoint with the given key, never the SDK gateway.
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "gw-decoy")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env-decoy")
    result = model_client.resolve_model(
        "deepseek/deepseek-v4-flash",
        provider_id=None,
        provider_base_url="http://127.0.0.1:9/v1",
        provider_api_key="sk-explicit",
        provider_headers={"X-Test": "1"},
    )
    assert "model_id" not in captured
    assert result.id == "deepseek/deepseek-v4-flash"
    assert result.provider.base_url == "http://127.0.0.1:9/v1"
    assert result.provider.api_key == "sk-explicit"
    assert result.provider.headers.get("X-Test") == "1"
    assert "gateway" not in type(result.provider).__name__.lower()
    assert result.provider.reasoning_content and not result.provider.reasoning_blocks

    # No key given: keyless local endpoint, never the env decoy.
    keyless = model_client.resolve_model(
        "local-model", provider_id=None, provider_base_url="http://127.0.0.1:9/v1", provider_api_key=None,
    )
    assert keyless.provider.base_url == "http://127.0.0.1:9/v1"
    assert keyless.provider.api_key == ""


def test_stream_model_maps_unknown_sdk_provider_id(monkeypatch):
    def raise_unknown_provider(*_args, **_kwargs):
        raise ValueError("unknown provider id: 'stale'")

    monkeypatch.setattr(model_client, "resolve_model", raise_unknown_provider)

    with pytest.raises(provider_errors.FriendlyProviderError) as excinfo:
        model_client.stream_model(
            model_id="test",
            provider_id="stale",
            provider_base_url=None,
            provider_api_key=None,
            messages=[ai.user_message("hi")],
            tools=None,
            max_output_tokens=64,
            reasoning_effort=None,
            on_text=lambda _s: None,
        )

    assert str(excinfo.value) == msgs.PROVIDER_UNKNOWN.text(provider="stale")


def test_resolve_model_uses_explicit_provider_verbatim():
    result = model_client.resolve_model(
        "gemma4:e4b",
        provider_id="openai",
        provider_base_url="http://127.0.0.1:11434/v1",
        provider_api_key="ollama",
    )
    assert result.id == "gemma4:e4b"
    assert result.provider.name == "openai"
    assert result.provider.base_url == "http://127.0.0.1:11434/v1"


def test_resolve_model_allows_model_outside_static_allowlist():
    # allowed_models is a curated hint for filtering /models noise, not a gate.
    # A model absent from the static tuple (the endpoint may serve ids the list
    # has not caught up to, e.g. a new glm-5.2) must still resolve — the provider
    # is the authority and will reject genuinely-unknown ids itself.
    result = model_client.resolve_model(
        "glm-5.2",
        provider_id="opencode-go",
        provider_base_url="https://opencode.ai/zen/go/v1",
        provider_api_key="sk-test",
    )
    assert result.id == "glm-5.2"


def test_tool_specs_to_ai_tools_converts_spec():
    specs = [
        {
            "type": "function",
            "function": {
                "name": "fs_search",
                "description": "Search files",
                "parameters": {"type": "object", "properties": {"q": {"type": "string"}}},
            },
        }
    ]
    tools = model_client.tool_specs_to_ai_tools(specs)
    assert len(tools) == 1
    tool = tools[0]
    assert isinstance(tool, ai.types.tools.Tool)
    assert tool.name == "fs_search"
    assert isinstance(tool.spec, ai.types.tools.ToolSpec)
    assert tool.spec.description == "Search files"
    assert tool.spec.params["type"] == "object"


def test_history_to_ai_messages_preserves_roles():
    msgs = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello", "reasoning_content": "stripped"},
        {
            "role": "assistant",
            "content": "call",
            "reasoning_content": "needed",
            "tool_calls": [
                {
                    "id": "tc1",
                    "type": "function",
                    "function": {"name": "fs_search", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "tc1", "name": "fs_search", "content": "42"},
    ]
    out = history_record.history_to_ai_messages("sys", msgs, provider_id="anthropic")
    assert [m.role for m in out] == [
        "system",
        "user",
        "assistant",
        "assistant",
        "tool",
    ]
    # Off chat completions, tool-free assistant reasoning is not replayed.
    assert [p.kind for p in out[2].parts] == ["text"]
    # Assistant reasoning is replayed when the same assistant turn carried tool calls.
    tc_parts = out[3].parts
    assert [p.kind for p in tc_parts] == ["reasoning", "text", "tool_call"]
    assert tc_parts[2].tool_name == "fs_search"


def test_stream_model_collects_text_reasoning_tool_calls_and_usage(monkeypatch):
    events = [
        ai.types.events.StreamStart(),
        ai.types.events.TextStart(block_id="text"),
        ai.types.events.TextDelta(chunk="DONE", block_id="text"),
        ai.types.events.TextEnd(block_id="text"),
        ai.types.events.ReasoningStart(block_id="reasoning"),
        ai.types.events.ReasoningDelta(chunk="thinking", block_id="reasoning"),
        ai.types.events.ReasoningEnd(block_id="reasoning"),
        ai.types.events.ToolStart(tool_call_id="tc1", tool_name="fs_search"),
        ai.types.events.ToolDelta(chunk='{"q":"x"}', tool_call_id="tc1"),
        ai.types.events.ToolEnd(
            tool_call_id="tc1",
            tool_call=ai.types.messages.DUMMY_TOOL_CALL,
        ),
        ai.types.events.StreamEnd(
            usage=ai.types.usage.Usage(
                input_tokens=100,
                output_tokens=10,
                cache_read_tokens=25,
            )
        ),
    ]
    factory = _use_fake_stream(monkeypatch, events)
    emitted_text: list[str] = []
    result = model_client.stream_model(
        model_id="test",
        provider_id="openai",
        provider_base_url="http://localhost:11434/v1",
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=100,
        reasoning_effort=None,
        on_text=emitted_text.append,
    )
    assert result.text == "DONE"
    assert result.reasoning == "thinking"
    assert result.finish_reason == "tool_calls"
    assert len(result.tool_calls) == 1
    tc = result.tool_calls[0]
    assert tc.id == "tc1"
    assert result.usage.output_tokens == 10
    assert emitted_text == ["DONE"]
    assert factory.kwargs is not None
    assert _pview(factory.kwargs["params"]) == {"max_tokens": 100}


@pytest.mark.parametrize("first", [
    ai.types.events.TextDelta(chunk="DONE", block_id="text"),
    ai.types.events.ReasoningDelta(chunk="thinking", block_id="reasoning"),
    ai.types.events.ToolDelta(chunk='{"q":"x"}', tool_call_id="tc1"),
])
def test_the_first_token_of_any_kind_starts_the_clock(monkeypatch, first):
    _use_fake_stream(monkeypatch, [ai.types.events.StreamStart(), first, ai.types.events.StreamEnd()])
    result = model_client.stream_model(
        model_id="test", provider_id="openai", provider_base_url="http://localhost:11434/v1", provider_api_key="x",
        messages=[ai.user_message("hi")], tools=None, max_output_tokens=100, reasoning_effort=None,
        on_text=lambda _chunk: None)
    assert result.first_token_s is not None and result.first_token_s <= result.elapsed_s


def _written(monkeypatch, usage, *came):
    """`_Pieces.written` of a reply whose events came ``came``: each the
    seconds js waited for its bytes, then the event."""
    now = 0.0
    monkeypatch.setattr(model_client, "time", SimpleNamespace(perf_counter=lambda: now))
    pieces = model_client._Pieces()
    for waited, event in came:
        now += waited
        pieces.read(waited)
        pieces.came(event)
    return pieces.written(usage)


def test_the_speed_leaves_out_waiting_and_a_reply_that_was_held_back(monkeypatch):
    events, usage = ai.types.events, ai.types.usage.Usage(output_tokens=100, reasoning_tokens=60)
    text = [(0.5, events.TextDelta(chunk="four", block_id="t")) for _ in range(10)]
    thought = [(3.0, events.ReasoningStart(block_id="r")), (3.0, events.ReasoningEnd(block_id="r"))]
    # A thought nobody saw a piece of was written while js waited; one whose block was seen is in the time.
    assert _written(monkeypatch, usage, *text) == pytest.approx((36.0, 4.5))
    assert _written(monkeypatch, usage, *thought, *text) == pytest.approx((100.0, 8.0))
    # The bytes were there before js asked for them.
    assert _written(monkeypatch, usage, *((0.0, event) for _, event in text)) is None
    assert _written(monkeypatch, None, *text) is None


def test_stream_model_passes_reasoning_effort(monkeypatch):
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="test",
        provider_id="openai",
        provider_base_url="http://localhost:11434/v1",
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort="low",
        on_text=lambda _s: None,
    )
    assert _pview(factory.kwargs["params"]) == {"max_tokens": 64, "reasoning_effort": "low"}


def test_stream_model_sends_an_effort_word_as_typed_to_an_unrecognized_model(monkeypatch):
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="test",
        provider_id="openai",
        provider_base_url="http://localhost:11434/v1",
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort="off",
        on_text=lambda _s: None,
    )
    assert _pview(factory.kwargs["params"]) == {"max_tokens": 64, "reasoning_effort": "off"}


@pytest.mark.parametrize(("provider_id", "include", "sent"), [
    ("cliproxyapi", True, True),
    ("cliproxyapi", False, False),
    ("openai", True, False),
    ("vllm", True, False),
])
def test_include_reasoning_goes_only_to_cliproxyapi(monkeypatch, provider_id, include, sent):
    # Claude hides its thinking unless the request asks for it; behind
    # CLIProxyAPI the model may be any alias, so the provider decides.
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="opus",
        settings={"CLAUDE_PROXY_INCLUDE_REASONING": include},
        provider_id=provider_id,
        provider_base_url="http://localhost:8999/v1",
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort=None,
        on_text=lambda _s: None,
    )
    expected = {"max_tokens": 64, "extra_body": {"include_reasoning": True}} if sent else {"max_tokens": 64}
    assert _pview(factory.kwargs["params"]) == expected


def test_stream_model_puts_deepseek_reasoning_budget_in_extra_body(monkeypatch):
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="deepseek-chat",
        provider_id="deepseek",
        provider_base_url=None,
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort=None,
        on_text=lambda _s: None,
    )
    budget = settings.default_value("DEEPSEEK_REASONING_TOKENS_MAX")
    assert _pview(factory.kwargs["params"]) == {"max_tokens": 64, "extra_body": {"max_reasoning_tokens": budget}}


def test_a_minimax_model_name_alone_does_not_drop_the_effort(monkeypatch):
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="minimax:text-01",
        provider_id=None,
        # Explicit base URL is the deliberate-endpoint escape hatch: with no
        # provider AND no base URL the model boundary now refuses to ride the SDK's
        # own env keys.
        provider_base_url="http://gateway.test/v1",
        provider_api_key=None,
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort="high",
        on_text=lambda _s: None,
    )
    assert _pview(factory.kwargs["params"]) == {"max_tokens": 64, "reasoning_effort": "high"}


def test_stream_model_applies_sampling_for_openai(monkeypatch):
    """OpenAI's own fields go top level and the rest in extra_body."""
    sampling = Sampling(temperature=1.1, top_p=0.96, top_k=64, repetition_penalty=1.05, presence_penalty=1.5)
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="test",
        provider_id="openai",
        provider_base_url="http://localhost:11434/v1",
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort=None,
        on_text=lambda _s: None,
        sampling=sampling,
    )
    assert _pview(factory.kwargs["params"]) == {
        "max_tokens": 64,
        "temperature": 1.1,
        "top_p": 0.96,
        "presence_penalty": 1.5,
        "extra_body": {"top_k": 64, "repetition_penalty": 1.05},
    }


def test_stream_model_sampling_topk_merges_with_provider_extra_body(monkeypatch):
    """On the openai-compatible family top_k rides as RAW extra_body (the OpenAI
    protocol hard-rejects a TopKSamplerParams class) and merges with, not clobbers,
    an existing extra_body."""
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="deepseek-chat",
        provider_id="deepseek",
        provider_base_url=None,
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=64,
        reasoning_effort=None,
        on_text=lambda _s: None,
        sampling=Sampling(top_k=40),
    )
    assert _pview(factory.kwargs["params"]) == {
        "max_tokens": 64,
        "extra_body": {"top_k": 40, "max_reasoning_tokens": settings.default_value("DEEPSEEK_REASONING_TOKENS_MAX")},
    }


def test_openai_compatible_topk_reppen_never_become_structured_params(monkeypatch):
    """Regression: the openai-compatible family (ollama/llama.cpp/vLLM/deepseek)
    must forward top_k/repetition_penalty as raw extra_body, NEVER as
    TopK/RepetitionPenalty sampler classes — the OpenAIChatCompletionsProtocol
    those providers are pinned to raises ValueError the moment it sees them."""
    from ai.models.core import params as ap

    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="test",
        provider_id="openai",
        provider_base_url="http://localhost:11434/v1",
        provider_api_key="x",
        messages=[ai.user_message("hi")],
        tools=None,
        max_output_tokens=None,
        reasoning_effort=None,
        on_text=lambda _s: None,
        sampling=Sampling(temperature=0.5, top_k=40, repetition_penalty=1.2, presence_penalty=0.3),
    )
    params = factory.kwargs["params"]
    samp = params.sampling
    assert ap.TopKSamplerParams not in samp
    rep = samp.get(ap.RepetitionPenaltyParams)
    assert rep is None or isinstance(rep.repetition_penalty, ap.ModelProviderDefault) or rep.repetition_penalty is None
    assert dict(params.extra_body) == {"top_k": 40, "repetition_penalty": 1.2}
    # temperature/presence_penalty stay top-level structured (the wire accepts them)
    assert ap.TemperatureSamplerParams in samp


def test_image_tool_result_becomes_user_file_message_without_persisting_base64(tmp_path):
    image = tmp_path / "img.png"
    image.write_bytes(b"\x89PNGfake")
    result = f"IMAGE_RESULT\t{image}\timage/png\tvisual stub"
    messages = tool_result_messages.build_tool_result_messages("tc1", "read_visual", result)
    assert [m.role for m in messages] == ["tool", "user"]
    tool_part = messages[0].parts[0]
    assert tool_part.kind == "tool_result"
    assert tool_part.tool_call_id == "tc1"
    assert tool_part.result == "visual stub"
    user_parts = messages[1].parts
    assert isinstance(user_parts[0], ai.types.messages.TextPart)
    # The stub goes once, in the tool message; the media message has the label.
    assert user_parts[0].text == history_record.media_label("tc1", "visual stub")
    assert isinstance(user_parts[1], ai.types.messages.FilePart)
    assert user_parts[1].media_type == "image/png"
    assert isinstance(user_parts[1].data, bytes)

def test_each_media_message_of_a_batch_names_its_own_tool_call(tmp_path):
    # A batch's media messages all follow its tool messages, so each one must
    # say which call it belongs to.
    labels = []
    for call_id, name in (("call_a", "a.png"), ("call_b", "b.png")):
        image = tmp_path / name
        image.write_bytes(b"\x89PNGfake")
        marker = f"IMAGE_RESULT\t{image}\timage/png\tVISUAL_FILE {image} mime=image/png"
        user = tool_result_messages.build_tool_result_messages(call_id, "read", marker)[1]
        labels.append(user.parts[0].text)
    assert "call_a" in labels[0] and "a.png" in labels[0]
    assert "call_b" in labels[1] and "b.png" in labels[1]


def test_plain_tool_result_message():
    msg = tool_result_messages.build_tool_result_messages("tc1", "fs_search", "42")[0]
    assert msg.role == "tool"
    assert msg.parts[0].kind == "tool_result"
    assert msg.parts[0].tool_call_id == "tc1"
    assert msg.parts[0].result == "42"
    assert msg.parts[0].tool_name == "fs_search"
    assert not msg.parts[0].is_error


def test_error_tool_result_message():
    msg = tool_result_messages.build_tool_result_messages("tc1", "fs_search", "ERROR: disk full")[0]
    assert msg.parts[0].is_error
    assert msg.parts[0].result == "ERROR: disk full"


def test_history_becomes_provider_messages():
    msgs = [
        {"role": "assistant", "content": "hello", "reasoning_content": "hmm"},
        {"role": "tool", "tool_call_id": "tc1", "name": "fs_search", "content": "42"},
    ]
    out = history_record.history_to_ai_messages("sys", msgs)
    roles = [m.role for m in out]
    assert roles == ["system", "assistant", "tool"]
    assert any("sys" in str(part) for part in out[0].parts)
    assert any("hello" in str(part) for part in out[1].parts)
    assert any("42" in str(part) for part in out[2].parts)


@pytest.mark.parametrize("target", ["reasoning.anthropic_thinking", "request_params.build_request_params", "stream_transport.begin_call"])
def test_provider_is_closed_when_request_setup_fails(monkeypatch, target):
    """The provider owns an HTTP client from resolve_model on; a failure while
    the request is assembled must still close it."""
    import asyncio

    class Provider:
        closed = False

        async def aclose(self):
            Provider.closed = True

    def fail(*_args, **_kwargs):
        raise ValueError("forced setup failure")

    monkeypatch.setattr(model_client, "resolve_model", lambda *a, **k: SimpleNamespace(provider=Provider()))
    owner_name, _, attr = target.rpartition(".")
    owner = getattr(model_client, owner_name) if owner_name else model_client
    monkeypatch.setattr(owner, attr, fail)
    with pytest.raises(ValueError, match="forced setup failure"):
        asyncio.run(model_client.stream_model_async(
            model_id="claude-opus-4", provider_id="anthropic", provider_base_url=None,
            provider_api_key="test", messages=[], tools=None, max_output_tokens=4096,
            reasoning_effort="high", on_text=lambda _text: None,
        ))
    assert Provider.closed


def _sent_headers(tmp_path, monkeypatch, cfg) -> dict | None:
    """The headers a turn on ``cfg`` sends with its model request."""
    from turn_driver import one_turn, registry, reply

    from js import runtime
    from js.toolkit import ToolContext

    sent = []

    async def model(**kwargs):
        sent.append(kwargs["provider_headers"])
        return reply(text="ok")

    monkeypatch.setattr(runtime.model_client, "stream_model_async", model)
    one_turn(cfg, "SYS", [{"role": "user", "content": "go"}], runtime.Telemetry(None), suppress_output=True,
             tool_registry=registry(), tool_context=ToolContext(cwd=tmp_path))
    [headers] = sent
    return headers


def test_extra_headers_go_on_the_turn_request_over_the_login_headers(tmp_path, monkeypatch):
    from js import turn_settings
    from js.config import Config

    cfg = Config(
        agent_id="a", agent_dir=tmp_path, model="m", provider_id=None,
        provider_base_url="http://x", provider_api_key=None, reasoning_effort=None,
        history_file=tmp_path / "h", sessions_dir=tmp_path,
        session_file=tmp_path / "s.jsonl", prompts_dir=tmp_path,
        provider_headers={"x-pool": "login", "X-Keep": "1"},
        **turn_settings.project({"EXTRA_HEADERS": "X-Pool: fofa; X-JS-Scrub: on"}),
    )
    assert _sent_headers(tmp_path, monkeypatch, cfg) == {"X-Keep": "1", "X-Pool": "fofa", "X-JS-Scrub": "on"}


def test_set_refuses_extra_headers_without_a_colon():
    value, error = setting_values.coerce_value(settings.SPEC_BY_KEY["EXTRA_HEADERS"], "X-Ok: 1; broken")
    assert value is None and error


def test_every_model_request_sends_the_scrub_header(tmp_path, monkeypatch):
    from js import turn_settings
    from js.config import Config

    cfg = Config(
        agent_id="a", agent_dir=tmp_path, model="m", provider_id=None,
        provider_base_url="http://x", provider_api_key=None, reasoning_effort=None,
        history_file=tmp_path / "h", sessions_dir=tmp_path,
        session_file=tmp_path / "s.jsonl", prompts_dir=tmp_path,
        **turn_settings.project({"PARANOID_MODE": "off"}),
    )
    assert _sent_headers(tmp_path, monkeypatch, cfg) == {"X-JS-Scrub": "on"}


def _cpa_chunk(delta: dict, finish: str | None = None) -> dict:
    return {
        "id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "claude",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def _answering(monkeypatch, chunks) -> list[dict]:
    """Have a chat-completions server that streams ``chunks``; the bodies it is sent."""
    sent = []

    def answer(request):
        sent.append(json.loads(request.content))
        body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content=body.encode())

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(answer))
    monkeypatch.setattr(model_client, "_shared_http_client", lambda _key: client)
    return sent


def test_a_call_sent_with_no_arguments_is_a_call(monkeypatch):
    _answering(monkeypatch, [_cpa_chunk({"tool_calls": [{"index": 0, "id": "t1", "function": {"name": "ping", "arguments": ""}}]}),
                             _cpa_chunk({}, "tool_calls")])
    result = model_client.stream_model(
        model_id="m", provider_id="cliproxyapi", provider_base_url="http://cpa.test/v1", provider_api_key="k",
        messages=[ai.user_message("go")], tools=None, max_output_tokens=100, reasoning_effort=None, on_text=lambda _: None)
    assert [(call.name, call.arguments) for call in result.tool_calls] == [("ping", "{}")]


def test_streamed_reasoning_block_fragments_join_by_index():
    collected = chat_completions.ReasoningBlocks()
    for delta in (
        {"reasoning_blocks": [{"index": 0, "type": "thinking", "thinking": "Let me "}]},
        {"reasoning_blocks": [{"index": 0, "type": "thinking", "thinking": "think."}]},
        {"reasoning_blocks": [{"index": 0, "type": "thinking", "signature": "sig-"},
                              {"index": 1, "type": "redacted_thinking", "data": "opaque"}]},
        {"reasoning_blocks": [{"index": 0, "type": "thinking", "signature": "123"}]},
    ):
        collected.observe({"delta": delta})
    assert collected.blocks() == [
        {"type": "thinking", "thinking": "Let me think.", "signature": "sig-123"},
        {"type": "redacted_thinking", "data": "opaque"},
    ]


@pytest.mark.parametrize("kind", [b"narration", b"thinking"])
def test_narration_over_chat_completions_is_text_and_its_block_is_kept(monkeypatch, kind):
    def fragment(index, text="", **extra):
        delta = {"reasoning_content": text} if text else {}
        return _cpa_chunk({**delta, "reasoning_blocks": [{"index": index, "type": "thinking", "thinking": text, **extra}]})

    def signature(name):
        return base64.b64encode(b"\x08\x04B" + bytes([len(name)]) + name + bytes(range(60))).decode()

    chunks = [fragment(0, "Which file first?"), fragment(0, signature=signature(b"thinking")),
              fragment(1, "The log points "), fragment(1, "at the parser."), fragment(1, signature=signature(kind)),
              _cpa_chunk({"tool_calls": [{"index": 0, "id": "t1", "type": "function",
                                          "function": {"name": "read", "arguments": "{}"}}]}), _cpa_chunk({}, "tool_calls")]
    _answering(monkeypatch, chunks)
    spoken, thought = [], []
    result = model_client.stream_model(
        model_id="claude-opus-5-6", provider_id="cliproxyapi", provider_base_url="http://cpa.test/v1", provider_api_key="k",
        messages=[ai.user_message("go")], tools=None, max_output_tokens=100, reasoning_effort=None,
        on_text=spoken.append, on_reasoning=thought.append)

    remark = "The log points at the parser."
    assert ("".join(spoken), "".join(thought)) == (
        (remark, "Which file first?") if kind == b"narration" else ("", "Which file first?" + remark))
    assert (result.text, result.reasoning) == ("".join(spoken), "".join(thought))
    assert [block["thinking"] for block in result.reasoning_blocks] == ["Which file first?", remark]
    record = history_record.assistant_record(
        result.assistant_message, [], reasoning_content=result.reasoning, reasoning_blocks=result.reasoning_blocks,
        provider_metadata=None, incomplete_reason=None, provider_id="cliproxyapi", model_id="claude-opus-5-6")
    assert history_record.said(record) == "".join(spoken) and record["content"] == ""


def test_a_non_streaming_reply_gives_its_blocks_whole():
    collected = chat_completions.ReasoningBlocks()
    collected.observe({"message": {"content": "hi", "reasoning_blocks": [
        {"index": 0, "type": "thinking", "thinking": "t", "signature": "s"}]}})
    assert collected.blocks() == [{"type": "thinking", "thinking": "t", "signature": "s"}]


def _wire_messages(monkeypatch, history: list[dict], *, provider_id=None) -> list[dict]:
    """The messages a request that replays ``history`` carries."""
    sent = _answering(monkeypatch, [_cpa_chunk({"content": "ok"}, "stop")])
    model_client.stream_model(
        model_id="claude", provider_id=provider_id, provider_base_url="http://x/v1", provider_api_key="k",
        messages=history_record.history_to_ai_messages("sys", history, provider_id=None, model_id="claude"),
        tools=None, max_output_tokens=None, reasoning_effort=None, on_text=lambda _c: None)
    [body] = sent
    return body["messages"]


_BLOCKS = [{"type": "thinking", "thinking": "plan", "signature": "sig"}]
_FROM = {"provider": None, "model": "claude"}
_HISTORY = [
    {"role": "user", "content": "go"},
    {"role": "assistant", "content": "", "reasoning_content": "plan", "reasoning_blocks": _BLOCKS,
     "reasoning_from": _FROM,
     "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
    {"role": "tool", "tool_call_id": "t1", "name": "read", "content": "ok"},
]


def test_a_cpa_route_sends_stored_blocks_back_instead_of_reasoning_content(monkeypatch):
    sent = _wire_messages(monkeypatch, _HISTORY, provider_id="cliproxyapi")
    assistant = next(m for m in sent if m["role"] == "assistant")
    assert assistant["reasoning_blocks"] == _BLOCKS
    assert "reasoning_content" not in assistant and "reasoning" not in assistant


def test_blocks_are_never_sent_off_cpa(monkeypatch):
    sent = _wire_messages(monkeypatch, _HISTORY)
    assistant = next(m for m in sent if m["role"] == "assistant")
    assert "reasoning_blocks" not in assistant
    assert assistant["reasoning_content"] == "plan"


@pytest.mark.parametrize("provider_id", [None, "cliproxyapi"])
def test_a_growing_turn_sends_what_its_history_sent_whole_would(monkeypatch, provider_id):
    """Each request of a turn keeps the JSON of the messages before; a call
    left without its result, a second result and thinking blocks included."""
    from ai.providers import history_utils

    from js.turn_budget import TurnConvo

    def calls(*ids):
        return {"role": "assistant", "content": "", "reasoning_content": "plan", "reasoning_blocks": _BLOCKS,
                "reasoning_from": {"provider": provider_id, "model": "claude"},
                "tool_calls": [{"id": i, "type": "function", "function": {"name": "read", "arguments": "{}"}} for i in ids]}

    def result(i):
        return {"role": "tool", "tool_call_id": i, "name": "read", "content": f"é {i}"}

    convo = TurnConvo("sys", [{"role": "user", "content": "go"}], provider_id=provider_id, model="claude")
    sent = _answering(monkeypatch, [_cpa_chunk({"content": "ok"}, "stop")])
    for batch in ([], [calls("a", "b"), result("a")], [result("b")], [calls("c")], [{"role": "user", "content": "on"}],
                  [calls("d"), result("d"), {"role": "user", "content": "and"}], [{"role": "assistant", "content": "done"}]):
        convo.append(*batch)
        for messages in (convo.ai, list(convo.ai)):
            model_client.stream_model(
                model_id="claude", provider_id=provider_id, provider_base_url="http://x/v1", provider_api_key="k",
                messages=messages, tools=None, max_output_tokens=None, reasoning_effort=None, on_text=lambda _c: None)
        assert sent[-2] == sent[-1]
    # An id used again is refused before it goes out: one of a call long sent, and one of the newest.
    for repeated in ("a", "e"):
        if repeated == "e":
            convo = TurnConvo("sys", [{"role": "user", "content": "go"}, calls("e"), result("e")],
                              provider_id=provider_id, model="claude")
        convo.append(calls(repeated), result(repeated))
        before = len(sent)
        with pytest.raises(history_utils.IntegrityError, match="duplicate-tool-call"):
            model_client.stream_model(
                model_id="claude", provider_id=provider_id, provider_base_url="http://x/v1", provider_api_key="k",
                messages=convo.ai, tools=None, max_output_tokens=None, reasoning_effort=None, on_text=lambda _c: None)
        assert len(sent) == before


def _reply(monkeypatch, chunks, **kwargs):
    """What js makes of a chat-completions reply of ``chunks``."""
    _answering(monkeypatch, chunks)
    return model_client.stream_model(
        model_id="claude", provider_base_url="http://box:8999/v1", provider_api_key="k",
        messages=[ai.user_message("hi")], tools=None, max_output_tokens=None, reasoning_effort=None,
        **{"provider_id": None, "on_text": lambda _c: None, **kwargs})


def test_content_sent_as_typed_chunks_streams_as_text_and_reasoning(monkeypatch):
    """Mistral reasoning sends `delta.content` as a list; the thinking chunk is
    reasoning, the text chunks are the reply."""
    text, reasoning = [], []
    _reply(monkeypatch, [
        _cpa_chunk({"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "17*23"}]}]}),
        _cpa_chunk({"content": [{"type": "thinking", "thinking": [{"type": "text", "text": "=391"}], "closed": True},
                                {"type": "text", "text": "39"}]}),
        _cpa_chunk({"content": "1"}, finish="stop"),
    ], on_text=text.append, on_reasoning=reasoning.append)
    assert ("".join(reasoning), "".join(text)) == ("17*23=391", "391")


@pytest.mark.parametrize("content", [[], [{"type": "text", "text": "ok"}]])
def test_reasoning_beside_a_content_list_is_kept(monkeypatch, content):
    result = _reply(monkeypatch, [_cpa_chunk({"content": content, "reasoning": "why"}), _cpa_chunk({}, finish="stop")])
    assert (result.reasoning, result.text) == ("why", "ok" if content else "")


@pytest.mark.parametrize(("sent", "field"), [
    ({"id": "c", "function": {"name": "shell", "arguments": {"command": "ls"}}}, "chunk"),
    ({"id": "c", "function": {"name": 7, "arguments": "{}"}}, "tool_name"),
])
def test_a_reply_with_a_wrong_type_is_refused_by_the_name_of_the_field(monkeypatch, sent, field):
    with pytest.raises(pydantic.ValidationError) as refused:
        _reply(monkeypatch, [_cpa_chunk({"tool_calls": [{"index": 0, **sent}]}), _cpa_chunk({}, finish="tool_calls")])
    assert [error["loc"] for error in refused.value.errors()] == [(field,)]


def test_the_reply_blocks_reach_the_stream_result(monkeypatch):
    result = _reply(monkeypatch, [
        _cpa_chunk({"content": "hi", "reasoning_blocks": [{"index": 0, "type": "thinking", "thinking": "x"}]}),
        _cpa_chunk({"reasoning_blocks": [{"index": 0, "type": "thinking", "signature": "s"}]}, finish="stop"),
    ], provider_id="cliproxyapi")
    assert result.reasoning_blocks == [{"type": "thinking", "thinking": "x", "signature": "s"}]


@pytest.mark.parametrize("ends", [None, b"\r", b"\r\n"])
@pytest.mark.parametrize("size", [1, 7, 10_000])
def test_a_chat_reply_reads_the_same_however_the_network_cuts_it(size, ends):
    """Line ends of every kind, a comment, a line separator inside the JSON
    and a character split between two reads."""
    import asyncio

    body = (": ping\r\n\r\ndata: {\"a\": \"h\u00e9\u2028\u0085\"}\r\n\r\n"
            "event: x\ndata: 1\ndata: 2\n\ndata:[DONE]\n\n").encode()
    if ends is not None:
        body = body.replace(b"\r\n", b"\n").replace(b"\n", ends)

    async def received():
        for start in range(0, len(body), size):
            yield body[start:start + size]

    async def read():
        return [data async for data in chat_completions._event_data(received())]

    assert asyncio.run(read()) == ['{"a": "h\u00e9\u2028\u0085"}', "1\n2", "[DONE]"]


def test_bytes_after_done_do_not_cost_the_reply(monkeypatch):
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in (_cpa_chunk({"content": "whole"}), _cpa_chunk({}, "stop")))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(
        lambda _request: httpx2.Response(200, content=body.encode() + b"data: [DONE]\n\ndata: \xff\xfe\n\n")))
    monkeypatch.setattr(model_client, "_shared_http_client", lambda _key: client)
    result = model_client.stream_model(
        model_id="m", provider_id=None, provider_base_url="http://x/v1", provider_api_key="k",
        messages=[ai.user_message("hi")], tools=None, max_output_tokens=None, reasoning_effort=None, on_text=lambda _c: None)
    assert (result.text, result.finish_reason) == ("whole", "stop")


def test_a_turn_stores_the_reply_blocks_on_its_assistant_message(monkeypatch, tmp_path):
    import ai.types.usage
    from turn_driver import config

    from js import runtime

    blocks = [{"type": "thinking", "thinking": "x", "signature": "s"}]

    async def fake_stream(**_kwargs):
        return model_client.ModelStreamResult(
            text="done", tool_calls=[], reasoning="x",
            usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1), finish_reason="stop",
            assistant_message=history_record.with_reasoning_blocks(ai.assistant_message("done"), blocks),
            reasoning_blocks=blocks,
        )

    monkeypatch.setattr(runtime.model_client, "stream_model_async", fake_stream)
    messages = [{"role": "user", "content": "go"}]
    one_turn(config(tmp_path), "sys", messages, runtime.Telemetry(None), suppress_output=True)
    assert messages[-1]["reasoning_blocks"] == blocks


def test_compaction_drops_reasoning_blocks_with_the_signed_reasoning():

    messages = [{"role": "assistant", "content": "a", "reasoning_content": "x",
                 "reasoning_blocks": [{"type": "thinking", "thinking": "x", "signature": "s"}]}]
    assert history_record.drop_signed_reasoning(messages) == 1
    assert messages == [{"role": "assistant", "content": "a", "reasoning_content": "x"}]


def test_blocks_go_back_on_their_own_message_when_answers_repeat(monkeypatch):
    history = [
        {"role": "user", "content": "one"},
        {"role": "assistant", "content": "Done.", "reasoning_content": "first"},
        {"role": "user", "content": "two"},
        {"role": "assistant", "content": "Done.", "reasoning_content": "second", "reasoning_blocks": _BLOCKS,
         "reasoning_from": _FROM},
        {"role": "user", "content": "three"},
    ]
    sent = _wire_messages(monkeypatch, history, provider_id="cliproxyapi")
    first, second = [m for m in sent if m["role"] == "assistant"]
    assert "reasoning_blocks" not in first
    assert second["reasoning_blocks"] == _BLOCKS


def test_reasoning_blocks_count_in_the_token_estimate():
    from js import context_budget

    blocks = [{"type": "thinking", "thinking": "t" * 4000, "signature": "s" * 40000}]
    plain = {"role": "assistant", "content": "done", "reasoning_content": "t" * 4000}
    signed = {**plain, "reasoning_blocks": blocks}

    history_plain = context_budget.estimate_message_tokens(plain)
    history_signed = context_budget.estimate_message_tokens(signed)

    assert history_signed >= history_plain + 10000


def test_blocks_go_back_only_to_the_model_that_wrote_them(monkeypatch, tmp_path):
    import ai.types.usage
    from turn_driver import config

    from js import runtime

    blocks = [{"type": "thinking", "thinking": "x", "signature": "s"}]

    async def fake_stream(**_kwargs):
        return model_client.ModelStreamResult(
            text="done", tool_calls=[], reasoning="x",
            usage=ai.types.usage.Usage(input_tokens=1, output_tokens=1), finish_reason="stop",
            assistant_message=history_record.with_reasoning_blocks(ai.assistant_message("done"), blocks),
            reasoning_blocks=blocks,
        )

    monkeypatch.setattr(runtime.model_client, "stream_model_async", fake_stream)
    cfg = config(tmp_path)
    messages = [{"role": "user", "content": "go"}]
    one_turn(cfg, "sys", messages, runtime.Telemetry(None), suppress_output=True)

    same = history_record.history_to_ai_messages("", messages, provider_id=cfg.provider_id, model_id=cfg.model)
    other = history_record.history_to_ai_messages("", messages, provider_id=cfg.provider_id, model_id="other-model")
    assert chat_completions.stored_reasoning_blocks(same[-1]) == blocks
    assert chat_completions.stored_reasoning_blocks(other[-1]) is None


def test_registered_deepseek_budget_reaches_wire(monkeypatch):
    factory = _use_fake_stream(monkeypatch, _text_events("ok"))
    model_client.stream_model(
        model_id="deepseek-chat", provider_id="deepseek", provider_base_url=None,
        provider_api_key="x", messages=[ai.user_message("hi")], tools=None,
        max_output_tokens=64, reasoning_effort=None, on_text=lambda _s: None,
        settings={"DEEPSEEK_REASONING_TOKENS_MAX": 12000},
    )
    assert _pview(factory.kwargs["params"])["extra_body"]["max_reasoning_tokens"] == 12000


def test_a_tool_image_left_out_for_a_text_only_model_is_named_to_it():
    from js import media
    record = {"role": "tool", "tool_call_id": "c1", "name": "read",
              "content": "VISUAL_FILE red.png mime=image/png size=3 bytes",
              media.MEDIA_KEY: [media.store(b"png", "image/png")]}
    without = history_record.history_to_ai_messages("", [record], vision=False)
    assert len(without) == 1
    told = without[0].parts[0].result
    assert record["content"] in told and told != record["content"]
    with_vision = history_record.history_to_ai_messages("", [record], vision=True)
    assert with_vision[0].parts[0].result == record["content"]
    assert any(isinstance(p, ai.types.messages.FilePart) for m in with_vision for p in m.parts)
