"""Thinking on the Anthropic Messages wire, and signed thinking across turns.

Every provider on the anthropic SDK takes the reasoning setting as thinking.
The HTTP body is captured from the SDK's own request builder through a mock
transport, so these pin what reaches the endpoint.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace

import ai
import httpx2
import pytest
from turn_driver import one_turn

from js import (
    compaction_summary,
    history_record,
    logins,
    memory,
    microcompact,
    model_client,
    request_params,
    resume_view,
    runtime,
    session_text,
    tool_calls,
)
from js.config import InvocationSources, from_env
from js.logins import Login
from js.sampling import Sampling
from js.toolkit import ToolContext

_THOUGHT = "weigh the two options"
_SIGNATURE = "SIG-opaque-1"


def _sse(events: list[dict]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


def _anthropic_events(model: str, *, thought: str = _THOUGHT, signature: str = _SIGNATURE,
                      text: str = "ok", tool: tuple[str, str] | None = None,
                      redacted: str | None = None) -> list[dict]:
    events: list[dict] = [
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 1}}},
    ]
    n = 0
    if redacted is not None:
        # A redacted_thinking block arrives whole in its start event.
        events += [
            {"type": "content_block_start", "index": n, "content_block": {"type": "redacted_thinking", "data": redacted}},
            {"type": "content_block_stop", "index": n},
        ]
        n += 1
    events += [
        {"type": "content_block_start", "index": n, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
        {"type": "content_block_delta", "index": n, "delta": {"type": "thinking_delta", "thinking": thought}},
        {"type": "content_block_delta", "index": n, "delta": {"type": "signature_delta", "signature": signature}},
        {"type": "content_block_stop", "index": n},
    ]
    n += 1
    if tool is None:
        events += [
            {"type": "content_block_start", "index": n, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": n, "delta": {"type": "text_delta", "text": text}},
            {"type": "content_block_stop", "index": n},
        ]
        stop = "end_turn"
    else:
        call_id, name = tool
        events += [
            {"type": "content_block_start", "index": n,
             "content_block": {"type": "tool_use", "id": call_id, "name": name, "input": {}}},
            {"type": "content_block_delta", "index": n, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
            {"type": "content_block_stop", "index": n},
        ]
        stop = "tool_use"
    events += [
        {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return events


def _reply_events(model: str, *, blocks: list[dict], stop: str) -> list[dict]:
    """The stream of a reply whose content is ``blocks``, as Anthropic sends it."""
    events: list[dict] = [
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
            "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 1}}},
    ]
    for n, block in enumerate(blocks):
        if block["type"] == "thinking":
            events.append({"type": "content_block_start", "index": n,
                           "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            if block["thinking"]:
                events.append({"type": "content_block_delta", "index": n,
                               "delta": {"type": "thinking_delta", "thinking": block["thinking"]}})
            events.append({"type": "content_block_delta", "index": n,
                           "delta": {"type": "signature_delta", "signature": block["signature"]}})
        elif block["type"] == "text":
            events += [{"type": "content_block_start", "index": n, "content_block": {"type": "text", "text": ""}},
                       {"type": "content_block_delta", "index": n,
                        "delta": {"type": "text_delta", "text": block["text"]}}]
        elif block["type"] == "redacted_thinking":
            events.append({"type": "content_block_start", "index": n, "content_block": block})
        else:
            events += [{"type": "content_block_start", "index": n, "content_block": {
                           "type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}},
                       {"type": "content_block_delta", "index": n, "delta": {
                           "type": "input_json_delta", "partial_json": json.dumps(block["input"])}}]
        events.append({"type": "content_block_stop", "index": n})
    events += [
        {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}},
        {"type": "message_stop"},
    ]
    return events


class _Wire:
    """A mock Anthropic endpoint: records each request body, answers from a script."""

    def __init__(self, model: str, script: list[dict] | None = None):
        self.model = model
        self.script = list(script or [])
        self.bodies: list[dict] = []
        self.headers: list[httpx2.Headers] = []
        self.original_replies: dict[str, list[dict]] = {}
        self.latest_reply: list[dict] | None = None

    refuse: frozenset[int] = frozenset()
    # A body this returns true for is refused too.
    refuse_when: Callable[[dict], bool] | None = None
    # Anthropic's 400 for a thinking block bound to another conversation.
    refusal = ("messages.1.content.0: Invalid `signature` in `thinking` block. "
               "The block is bound to a different conversation.")

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.headers.append(request.headers)
        body = json.loads(request.content)
        assistants = _assistant_blocks(body)
        if assistants:
            latest = assistants[-1]
            original = next((self.original_replies[b["id"]] for b in latest
                             if b["type"] == "tool_use" and b["id"] in self.original_replies), self.latest_reply)
            if original is not None:
                def thinking_positions(blocks):
                    return [(n, b) for n, b in enumerate(blocks)
                            if b["type"] in {"thinking", "redacted_thinking"}]

                if thinking_positions(latest) != thinking_positions(original):
                    self.bodies.append(body)
                    return httpx2.Response(400, json={"type": "error", "error": {
                        "type": "invalid_request_error", "message":
                        "`thinking` or `redacted_thinking` blocks in the latest assistant message cannot be modified"}})
        if len(self.bodies) in self.refuse or (self.refuse_when is not None and self.refuse_when(body)):
            self.bodies.append(json.loads(request.content))
            return httpx2.Response(400, json={"type": "error", "error": {
                "type": "invalid_request_error", "message": self.refusal}})
        self.bodies.append(json.loads(request.content))
        kwargs = self.script.pop(0) if self.script else {}
        events = (_reply_events(self.model, **kwargs) if "blocks" in kwargs
                  else _anthropic_events(self.model, **kwargs))
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content=_sse(events))

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = httpx2.AsyncClient(transport=httpx2.MockTransport(self.respond))
        monkeypatch.setattr(model_client, "_shared_http_client", lambda _sdk: client)


def _send(monkeypatch, *, provider: str, model: str, effort: str | None,
          max_out: int | None, base: str | None = None,
          extra: dict | None = None, sampling: Sampling | None = None,
          budget: int | None = None) -> dict:
    wire = _Wire(model)
    wire.install(monkeypatch)

    async def drive():
        return await model_client.stream_model_async(
            model_id=model, provider_id=provider, provider_base_url=base,
            provider_api_key="fixture", messages=[ai.user_message("hi")], tools=None,
            max_output_tokens=max_out, reasoning_effort=effort, on_text=lambda _c: None,
            provider_extra=extra, sampling=sampling, thinking_budget=budget,
        )

    asyncio.run(drive())
    assert len(wire.bodies) == 1
    return wire.bodies[0]


def _thinking_fields(body: dict) -> dict:
    return {k: body[k] for k in ("thinking", "output_config", "max_tokens") if k in body}


@pytest.mark.parametrize(("provider", "base", "model"), [
    ("opencode-go-anthropic", "https://opencode.ai/zen/go", "qwen3.7-plus"),
    ("minimax", "https://api.minimax.io/anthropic/v1", "MiniMax-M2"),
])
def test_a_model_other_than_claude_gets_the_effort_word_and_no_invented_budget(
        monkeypatch, provider, base, model):
    body = _send(monkeypatch, provider=provider, base=base, model=model, effort="high", max_out=32000)

    assert _thinking_fields(body) == {"output_config": {"effort": "high"}, "max_tokens": 32000}


def test_a_saved_login_on_the_anthropic_sdk_sends_the_effort_word(monkeypatch, tmp_path):
    monkeypatch.setattr(logins, "_CONFIG_DIR_OVERRIDE", tmp_path / "login-store")
    logins.save_login(Login(
        provider_id="myclaude", sdk_provider_id="anthropic",
        provider_base_url="http://claude.test", provider_api_key="x",
    ))

    body = _send(monkeypatch, provider="myclaude", base="http://claude.test", model="some-model",
                 effort="spoon", max_out=8000)

    assert _thinking_fields(body) == {"output_config": {"effort": "spoon"}, "max_tokens": 8000}


@pytest.mark.parametrize("model", ["claude-haiku-5-5", "MiniMax-M2", "claude-opus-4-8"])
def test_the_thinking_budget_is_sent_only_when_set(monkeypatch, model):
    body = _send(monkeypatch, provider="anthropic", model=model, effort="high", max_out=64000, budget=5000)

    assert body["thinking"] == {"type": "enabled", "budget_tokens": 5000}


def test_off_on_an_unrecognized_model_is_sent_as_typed(monkeypatch):
    body = _send(monkeypatch, provider="opencode-go-anthropic", base="https://opencode.ai/zen/go",
                 model="qwen3.7-plus", effort="off", max_out=32000)

    assert _thinking_fields(body) == {"output_config": {"effort": "off"}, "max_tokens": 32000}


@pytest.mark.parametrize("model", ["claude-opus-5-5-high", "claude-sonnet-5-5", "claude-fable-5-2"])
def test_an_unset_output_cap_sends_the_models_known_limit(monkeypatch, model):
    monkeypatch.setattr(request_params.model_metadata, "resolve_max_output", lambda _m, _p=None: 128000)
    monkeypatch.setattr(request_params.model_metadata, "context_window", lambda _m, _p=None: 1_000_000)

    body = _send(monkeypatch, provider="anthropic", model=model, effort="max", max_out=None)

    assert body["max_tokens"] == 128000


def test_an_output_limit_as_large_as_the_window_sends_the_anthropic_output_setting(monkeypatch):
    from js import settings

    monkeypatch.setattr(request_params.model_metadata, "resolve_max_output", lambda _m, _p=None: 1_048_576)
    monkeypatch.setattr(request_params.model_metadata, "context_window", lambda _m, _p=None: 1_048_576)

    body = _send(monkeypatch, provider="opencode-go-anthropic", base="https://opencode.ai/zen/go",
                 model="kimi-k3", effort="high", max_out=None)

    assert body["max_tokens"] == settings.default_value("ANTHROPIC_OUTPUT_TOKENS_MAX")


def test_an_unset_output_cap_on_an_unknown_model_sends_the_anthropic_output_setting(monkeypatch):
    from js import settings

    monkeypatch.setattr(request_params.model_metadata, "resolve_max_output", lambda _m, _p=None: None)

    body = _send(monkeypatch, provider="opencode-go-anthropic", base="https://opencode.ai/zen/go",
                 model="qwen3.7-plus", effort="medium", max_out=None)

    assert body["max_tokens"] == settings.default_value("ANTHROPIC_OUTPUT_TOKENS_MAX")


def test_an_unset_effort_sends_no_thinking(monkeypatch):
    body = _send(monkeypatch, provider="anthropic", model="claude-sonnet-5-5", effort=None, max_out=32000)

    assert "thinking" not in body
    assert "output_config" not in body


@pytest.mark.parametrize(("model", "effort", "sent"), [
    ("claude-opus-4-8", "high", "high"),
    ("claude-opus-4-8", "xhigh", "xhigh"),
    ("claude-opus-4-8", "minimal", "low"),
    ("claude-sonnet-4-6", "xhigh", "high"),
    ("claude-opus-5-5", "max", "max"),
    ("claude-fable-5-1", "medium", "medium"),
    ("claude-opus-5-5", "spoon", "spoon"),
    ("claude-sonnet-5-5", "high", "high"),
    ("claude-opus-6-high", "max", "max"),
    ("claude-7", "xhigh", "xhigh"),
])
def test_an_adaptive_model_gets_adaptive_thinking_and_an_effort(monkeypatch, model, effort, sent):
    body = _send(monkeypatch, provider="anthropic", model=model, effort=effort, max_out=64000)

    assert _thinking_fields(body) == {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": sent},
        "max_tokens": 64000,
    }


@pytest.mark.parametrize(("model", "effort"), [("claude-opus-4-8", "off"), ("claude-haiku-5-5", "none")])
def test_off_disables_thinking_where_the_model_accepts_it(monkeypatch, model, effort):
    body = _send(monkeypatch, provider="anthropic", model=model, effort=effort, max_out=64000)

    assert body["thinking"] == {"type": "disabled"}
    assert "output_config" not in body


@pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1",
                                   "claude-opus-6", "claude-7-high"])
def test_off_is_the_required_effort_on_a_model_that_always_thinks(monkeypatch, model):
    body = _send(monkeypatch, provider="anthropic", model=model, effort="off", max_out=64000)

    assert "thinking" not in body
    assert body["output_config"] == {"effort": "low"}


_MINIMAX = "https://api.minimax.io/anthropic/v1"


@pytest.mark.parametrize(("effort", "sent"), [
    ("high", "high"), ("max", "max"), ("minimal", "low"), ("off", "low"), ("spoon", "spoon"),
])
def test_minimax_m3_1_flash_always_thinks_with_an_effort(monkeypatch, effort, sent):
    body = _send(monkeypatch, provider="minimax", base=_MINIMAX, model="MiniMax-M3.1-Flash",
                 effort=effort, max_out=8000)

    assert _thinking_fields(body) == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": sent}, "max_tokens": 8000}


def test_minimax_m3_thinks_adaptively_with_the_effort_word(monkeypatch):
    body = _send(monkeypatch, provider="minimax", base=_MINIMAX, model="MiniMax-M3", effort="high", max_out=8000)

    assert _thinking_fields(body) == {
        "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}, "max_tokens": 8000}


def test_off_turns_minimax_m3_thinking_off(monkeypatch):
    body = _send(monkeypatch, provider="minimax", base=_MINIMAX, model="MiniMax-M3", effort="off", max_out=8000)

    assert body["thinking"] == {"type": "disabled"}
    assert "output_config" not in body


def test_thinking_in_provider_extra_wins(monkeypatch):
    mine = {"type": "enabled", "budget_tokens": 5000}
    body = _send(monkeypatch, provider="anthropic", model="claude-sonnet-5-5", effort="high",
                 max_out=32000, extra={"thinking": mine})

    assert body["thinking"] == mine


@pytest.mark.parametrize(("budget", "thinking"), [(4000, "enabled"), (None, "adaptive")])
def test_a_thinking_request_sends_no_temperature_or_top_k(monkeypatch, budget, thinking):
    sampling = Sampling(temperature=0.2, top_k=40, top_p=0.95)
    body = _send(monkeypatch, provider="anthropic", model="claude-sonnet-4-6", effort="high",
                 max_out=32000, sampling=sampling, budget=budget)

    assert body["thinking"]["type"] == thinking
    assert "temperature" not in body and "top_k" not in body
    assert body["top_p"] == 0.95


@pytest.mark.parametrize("effort", [None, "off"])
@pytest.mark.parametrize("model, sent", [("claude-sonnet-4-6", {"temperature": 0.2, "top_p": 0.9, "top_k": 40}),
                                         ("claude-opus-4-7", {}), ("claude-sonnet-5-5", {})])
def test_a_claude_gets_only_the_sampling_it_takes(monkeypatch, effort, model, sent):
    body = _send(monkeypatch, provider="anthropic", model=model, effort=effort,
                 max_out=32000, sampling=Sampling(temperature=0.2, top_k=40, top_p=0.9))

    assert {name: body[name] for name in ("temperature", "top_p", "top_k") if name in body} == sent


_BASES = {"opencode-go-anthropic": "https://opencode.ai/zen/go", "minimax": "https://api.minimax.io/anthropic/v1"}


def _session_headers(monkeypatch, provider: str, cache_key: str | None) -> list[str | None]:
    wire = _Wire("qwen3.8-flash")
    wire.install(monkeypatch)

    async def drive():
        for _ in range(2):
            await model_client.stream_model_async(
                model_id="qwen3.8-flash", provider_id=provider, provider_base_url=_BASES[provider],
                provider_api_key="fixture", messages=[ai.user_message("hi")], tools=None,
                max_output_tokens=32000, reasoning_effort="low", on_text=lambda _c: None,
                cache_key=cache_key,
            )

    asyncio.run(drive())
    return [h.get("x-opencode-session") for h in wire.headers]


def test_opencode_go_gets_the_session_key_as_its_session_header(monkeypatch):
    assert _session_headers(monkeypatch, "opencode-go-anthropic", "js-agent-s1") == ["js-agent-s1"] * 2


def test_opencode_go_without_a_session_key_still_gets_a_session_header(monkeypatch):
    sent = _session_headers(monkeypatch, "opencode-go-anthropic", None)
    assert all(sent)


def test_other_anthropic_wire_providers_get_no_opencode_session_header(monkeypatch):
    assert _session_headers(monkeypatch, "minimax", "js-agent-s1") == [None, None]


# --- signatures -------------------------------------------------------------


@pytest.fixture
def claude(monkeypatch, tmp_path):
    cfg = from_env(
        agent_id="thinking",
        session="thinking",
        sources=InvocationSources(extras=(
            "MODEL=claude-sonnet-5-5",
            "PROVIDER=anthropic",
            "API_KEY=fixture",
            "EFFORT=high",
            "VISION=off",
            "CONTEXT_SIZE=200000",
            "OUTPUT_TOKENS_MAX=32000",
        )),
    )
    prompts = tmp_path / ".js" / "etc" / "agents" / "thinking"
    prompts.mkdir(parents=True)
    (prompts / "01-prompt.md").write_text("SYSTEM\n")
    cfg = replace(cfg, prompts_dir=prompts, project_dir=tmp_path)
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", context)
    wire = _Wire("claude-sonnet-5-5")
    wire.install(monkeypatch)
    return cfg, wire, context


def _turn(cfg, messages, context, **kwargs):
    one_turn(cfg, "SYSTEM", messages, runtime.Telemetry(None),
                     tool_context=context, trace=False, suppress_output=True, **kwargs)


class _Killed(Exception):
    pass


def _first_round(cfg, messages, context):
    """One model call and its tool results: the history a process killed
    after its first batch of tool calls leaves."""
    def killed():
        raise _Killed

    with pytest.raises(_Killed):
        _turn(cfg, messages, context, checkpoint=killed)


def _assistant_blocks(body: dict) -> list[list[dict]]:
    return [m["content"] for m in body["messages"] if m["role"] == "assistant"]


_SIGNED_BLOCK = {"type": "thinking", "thinking": _THOUGHT, "signature": _SIGNATURE}


def test_the_history_record_keeps_the_signature_and_its_origin(claude):
    cfg, _wire, context = claude
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)

    record = messages[-1]
    assert record["reasoning_parts"] == [
        {"text": _THOUGHT, "provider_metadata": {"anthropic": {"signature": _SIGNATURE}}},
    ]
    assert record["reasoning_from"] == {"provider": "anthropic", "model": "claude-sonnet-5-5"}


def test_the_next_turn_replays_the_signed_thinking_block(claude):
    cfg, wire, context = claude
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    messages.append({"role": "user", "content": "next"})
    _turn(cfg, messages, context)

    assert _assistant_blocks(wire.bodies[1]) == [[_SIGNED_BLOCK, {"type": "text", "text": "ok"}]]


def test_a_resumed_session_replays_the_signed_thinking_block(claude):
    cfg, wire, context = claude
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    memory.persist_messages(cfg.session_file, messages,
                            memory.stamp_for("claude-sonnet-5-5", "anthropic", "high"))

    resumed = memory.load_replay_messages(cfg.session_file)
    resumed.append({"role": "user", "content": "next"})
    _turn(cfg, resumed, context)

    assert _assistant_blocks(wire.bodies[1]) == [[_SIGNED_BLOCK, {"type": "text", "text": "ok"}]]


def test_signed_thinking_stays_with_its_tool_call_inside_one_turn(claude):
    cfg, wire, context = claude
    wire.script = [{"tool": ("toolu_1", "no_such_tool")}, {}]
    messages = [{"role": "user", "content": "go"}]
    _turn(cfg, messages, context)

    blocks = _assistant_blocks(wire.bodies[1])[0]
    assert blocks[0] == _SIGNED_BLOCK
    assert blocks[1]["type"] == "tool_use"


def test_signed_thinking_is_not_sent_to_another_model(claude):
    cfg, wire, context = claude
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    messages.append({"role": "user", "content": "next"})
    _turn(replace(cfg, model="claude-haiku-5-5"), messages, context)

    assert _assistant_blocks(wire.bodies[1]) == [[{"type": "text", "text": "ok"}]]


def test_replay_puts_each_signed_part_back_between_its_tool_calls():
    calls = [
        {"id": f"call_{n}", "type": "function", "function": {"name": "read", "arguments": "{}"}}
        for n in (1, 2)
    ]
    record = {
        "role": "assistant", "content": "", "tool_calls": calls,
        "reasoning_content": "ab",
        "reasoning_parts": [
            {"text": "a", "provider_metadata": {"anthropic": {"signature": "S1"}}},
            {"text": "b", "provider_metadata": {"anthropic": {"signature": "S2"}}},
        ],
        "reasoning_layout": ["reasoning", "tool_call", "reasoning", "tool_call"],
        "reasoning_from": {"provider": "anthropic", "model": "claude-opus-5-5"},
    }
    message = history_record.history_to_ai_messages(
        "", [record], provider_id="anthropic", model_id="claude-opus-5-5",
    )[0]

    shape = [
        (p.text, p.provider_metadata["anthropic"]["signature"]) if p.kind == "reasoning" else p.tool_call_id
        for p in message.parts
    ]
    assert shape == [("a", "S1"), "call_1", ("b", "S2"), "call_2"]


# --- edits to earlier history -------------------------------------------------
#
# A thinking signature is bound to the history before it. After js edits an
# earlier message, the signed thinking after the edit is not replayed.


def _signed_call(n: int) -> dict:
    return {
        "role": "assistant", "content": "",
        "tool_calls": [{"id": f"call_{n}", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
        "reasoning_content": f"t{n}",
        "reasoning_parts": [{"text": f"t{n}", "provider_metadata": {"anthropic": {"signature": f"S{n}"}}}],
        "reasoning_layout": ["reasoning", "tool_call"],
        "reasoning_from": {"provider": "anthropic", "model": "claude-opus-5-5"},
    }


def _result(n: int) -> dict:
    return {"role": "tool", "tool_call_id": f"call_{n}", "name": "read", "content": f"body {n} " * 100}


def _three_tool_rounds() -> list[dict]:
    return [{"role": "user", "content": "go"},
            _signed_call(1), _result(1), _signed_call(2), _result(2), _signed_call(3), _result(3)]


def _wire_signatures(monkeypatch, messages: list[dict]) -> list[list[str]]:
    """The thinking signatures of each assistant turn as the Anthropic body carries them."""
    wire = _Wire("claude-opus-5-5")
    wire.install(monkeypatch)

    async def drive():
        return await model_client.stream_model_async(
            model_id="claude-opus-5-5", provider_id="anthropic", provider_base_url=None,
            provider_api_key="fixture",
            messages=history_record.history_to_ai_messages(
                "SYSTEM", messages, provider_id="anthropic", model_id="claude-opus-5-5"),
            tools=None, max_output_tokens=4096, reasoning_effort="high", on_text=lambda _c: None,
        )

    asyncio.run(drive())
    return [[b["signature"] for b in blocks if b["type"] == "thinking"]
            for blocks in _assistant_blocks(wire.bodies[0])]


def test_signed_thinking_after_a_cleared_tool_result_is_not_replayed(monkeypatch):

    messages = _three_tool_rounds()
    cleared, _ = microcompact.microcompact(messages, keep_recent=1)

    assert cleared == 2
    assert _wire_signatures(monkeypatch, messages) == [["S1"], [], []]


def test_a_keep_tail_compaction_drops_the_signed_thinking_it_keeps(monkeypatch, tmp_path):
    from turn_driver import config

    from js import compaction

    cfg = config(tmp_path, {"COMPACTION_KEEP_RECENT_TOKENS": 1})

    async def summarize(*_a, **_kw):
        return "summary"

    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    messages = _three_tool_rounds()
    messages[0] = {"role": "user", "content": "go " * 2000}
    asyncio.run(compaction.compact_now(cfg, "SYSTEM", messages, forced=True, preserve_from=3,
                                        context=ToolContext(cwd=tmp_path)))

    assert [m["role"] for m in messages] == ["user", "assistant", "tool", "assistant", "tool"]
    assert _wire_signatures(monkeypatch, messages) == [[], []]
    resumed = memory.load_replay_messages(cfg.session_file)
    assert resumed == messages


def test_a_refused_signature_is_retried_once_without_signed_thinking(claude):
    cfg, wire, context = claude
    wire.refuse = frozenset({1})
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    messages.append({"role": "user", "content": "next"})
    _turn(cfg, messages, context)

    assert len(wire.bodies) == 3
    assert _assistant_blocks(wire.bodies[1]) == [[_SIGNED_BLOCK, {"type": "text", "text": "ok"}]]
    assert _assistant_blocks(wire.bodies[2]) == [[{"type": "text", "text": "ok"}]]
    assert "reasoning_parts" not in messages[1]
    assert messages[-1]["reasoning_parts"]


def test_a_second_refusal_in_one_request_is_raised(claude):
    cfg, wire, context = claude
    wire.refuse = frozenset({1, 2})
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    messages.append({"role": "user", "content": "next"})

    with pytest.raises(ai.ProviderBadRequestError):
        _turn(cfg, messages, context)
    assert len(wire.bodies) == 3


# The js Anthropic adapter carries opaque blocks through the SDK as signed
# reasoning parts, including their positions among text and calls.

_REDACTED = "REDACTED-opaque-1"


def test_a_redacted_thinking_block_is_kept_and_replayed(claude):
    cfg, wire, context = claude
    wire.script = [{"redacted": _REDACTED}, {}]
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    messages.append({"role": "user", "content": "next"})
    _turn(cfg, messages, context)

    assert messages[1]["reasoning_parts"] == [
        {"text": "", "provider_metadata": {"anthropic": {"redacted_thinking": {
            "type": "redacted_thinking", "data": _REDACTED}}}},
        {"text": _THOUGHT, "provider_metadata": {"anthropic": {"signature": _SIGNATURE}}},
    ]
    assert _assistant_blocks(wire.bodies[1]) == [[
        {"type": "redacted_thinking", "data": _REDACTED}, _SIGNED_BLOCK, {"type": "text", "text": "ok"},
    ]]


def test_a_refused_replay_without_its_redacted_block_is_resent_without_signed_thinking(claude):
    cfg, wire, context = claude
    wire.script = [{"redacted": _REDACTED}, {}]
    wire.refuse = frozenset({1})
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    messages.append({"role": "user", "content": "next"})
    _turn(cfg, messages, context)

    assert len(wire.bodies) == 3
    assert _assistant_blocks(wire.bodies[2]) == [[{"type": "text", "text": "ok"}]]
    assert "reasoning_parts" not in messages[1]
    assert messages[-1]["content"] == "ok"


def test_a_latest_message_the_provider_calls_modified_is_restarted_with_its_visible_context(claude):
    cfg, wire, context = claude
    wire.script = [{"redacted": _REDACTED}, {}]
    wire.latest_reply = [{"type": "redacted_thinking", "data": _REDACTED},
                         _SIGNED_BLOCK, {"type": "text", "text": "ok"}]
    messages = [{"role": "user", "content": "first"}]
    _turn(cfg, messages, context)
    messages[1] = {**messages[1], "reasoning_parts": messages[1]["reasoning_parts"][1:]}
    messages.append({"role": "user", "content": "next"})
    _turn(cfg, messages, context)

    assert len(wire.bodies) == 3
    assert _assistant_blocks(wire.bodies[2]) == []
    user_parts = wire.bodies[2]["messages"][-1]["content"]
    previous = json.loads(user_parts[1]["text"].split("\n", 1)[1])
    assert previous == [{"role": "assistant", "content": "ok"}]
    assert user_parts[-1] == {"type": "text", "text": "next"}
    assert "reasoning_parts" not in messages[1]


@pytest.mark.parametrize("lost_redacted", [False, True])
def test_a_tool_continuation_keeps_original_thinking_or_restarts_with_completed_results(claude, lost_redacted):
    cfg, wire, context = claude
    reply = [
        {"type": "redacted_thinking", "data": _REDACTED},
        _SIGNED_BLOCK,
        {"type": "text", "text": "A"},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
        {"type": "redacted_thinking", "data": "second opaque block"},
        {"type": "thinking", "thinking": "", "signature": "S2"},
        {"type": "text", "text": "B"},
    ]
    wire.script = [{"blocks": reply, "stop": "tool_use"}, {}]
    wire.original_replies["toolu_1"] = reply
    messages = [{"role": "user", "content": "go"}]
    _first_round(cfg, messages, context)
    if lost_redacted:
        # A record from a session whose parser lost the opaque blocks.
        messages[1]["reasoning_parts"] = [p for p in messages[1]["reasoning_parts"]
                                           if "redacted_thinking" not in p.get("provider_metadata", {}).get("anthropic", {})]
    memory.persist_messages(cfg.session_file, messages, memory.stamp_for(cfg.model, cfg.provider_id, cfg.reasoning_effort))
    messages = memory.load_replay_messages(cfg.session_file)
    completed_result = messages[-1]["content"]
    _turn(cfg, messages, context)

    assert messages[-1]["content"] == "ok"
    assert len(wire.bodies) == (3 if lost_redacted else 2)
    if lost_redacted:
        assert _assistant_blocks(wire.bodies[-1]) == []
        recovered = wire.bodies[-1]["messages"][-1]["content"]
        completed = json.loads(recovered[-1]["text"].split("\n", 1)[1])
        assert completed[-1]["content"] == completed_result
        assert completed[-1]["tool_call_id"] == "toolu_1"
        assert json.loads(completed[0]["tool_calls"][0]["function"]["arguments"]) == {"path": "a"}
    else:
        assert _assistant_blocks(wire.bodies[-1]) == [reply]


def _signed(text: str, sig: str) -> ai.types.messages.ReasoningPart:
    return ai.thinking(text, provider_metadata={"anthropic": {"signature": sig}})


def _call(call_id: str) -> ai.types.messages.ToolCallPart:
    return ai.types.messages.ToolCallPart(tool_call_id=call_id, tool_name="read", tool_args="{}")


def _sent(message, calls) -> list[str]:
    """The signature or call id of each part the reply ``message`` is sent back as."""
    record = history_record.assistant_record(
        message, calls, reasoning_content="", reasoning_blocks=None, provider_metadata=None,
        incomplete_reason=None, provider_id="anthropic", model_id="m")
    [sent] = history_record.history_to_ai_messages("", [record], provider_id="anthropic", model_id="m")
    return [p.provider_metadata["anthropic"]["signature"] if p.kind == "reasoning" else p.tool_call_id
            for p in sent.parts]


def test_a_normalized_batch_keeps_each_signed_part_between_its_calls():
    message = ai.assistant_message(_signed("a", "S1"), _call("c1"), _signed("b", "S2"), _call("c2"))
    calls = [tool_calls.PendingToolCall(id=c, name="read", arg_chunks=["{}"], source_index=n) for n, c in enumerate(("c1", "c2"))]
    assert _sent(message, calls) == ["S1", "c1", "S2", "c2"]


def test_a_signed_part_after_a_dropped_call_is_left_out():
    message = ai.assistant_message(_signed("a", "S1"), _call("c1"), _call("dup"), _signed("b", "S2"), _call("c2"))
    calls = [tool_calls.PendingToolCall(id=c, name="read", arg_chunks=["{}"], source_index=n) for n, c in ((0, "c1"), (2, "c2"))]
    assert _sent(message, calls) == ["S1", "c1", "c2"]


def test_text_between_signed_thinking_blocks_replays_in_the_order_it_came(monkeypatch):
    live = ai.assistant_message(
        ai.thinking("a", provider_metadata={"anthropic": {"signature": "S1"}}),
        ai.types.messages.TextPart(text="checking"),
        ai.thinking("b", provider_metadata={"anthropic": {"signature": "S2"}}),
        ai.types.messages.ToolCallPart(tool_call_id="call_1", tool_name="read", tool_args="{}"),
    )
    call = tool_calls.PendingToolCall(id="call_1", name="read", arg_chunks=["{}"], source_index=0)
    record = history_record.assistant_record(
        live, [call], reasoning_content="ab", reasoning_blocks=None, provider_metadata=None,
        incomplete_reason=None, provider_id="anthropic", model_id="claude-opus-5-5")
    wire = _Wire("claude-opus-5-5")
    wire.install(monkeypatch)
    asyncio.run(model_client.stream_model_async(
        model_id="claude-opus-5-5", provider_id="anthropic", provider_base_url=None,
        provider_api_key="fixture",
        messages=history_record.history_to_ai_messages(
            "SYSTEM", [{"role": "user", "content": "go"}, record, _result(1)],
            provider_id="anthropic", model_id="claude-opus-5-5"),
        tools=None, max_output_tokens=4096, reasoning_effort="high", on_text=lambda _c: None,
    ))

    assert [b["type"] for b in _assistant_blocks(wire.bodies[0])[0]] == ["thinking", "text", "thinking", "tool_use"]


def test_a_reply_cut_off_after_its_tool_calls_replays_with_its_blocks_in_order(claude):
    cfg, wire, context = claude
    reply = [
        {"type": "thinking", "thinking": "", "signature": "S1"},
        {"type": "text", "text": "Reading the first file."},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
        {"type": "text", "text": "Now the second."},
        {"type": "thinking", "thinking": "progress note", "signature": "S2"},
        {"type": "tool_use", "id": "toolu_2", "name": "no_such_tool", "input": {"path": "b"}},
    ]
    wire.script = [{"blocks": reply, "stop": "tool_use"}, {}]
    messages = [{"role": "user", "content": "go"}]
    _first_round(cfg, messages, context)
    messages.append({"role": "user", "content": "go on"})
    _turn(cfg, messages, context)

    assert _assistant_blocks(wire.bodies[1])[-1] == reply


def _signature(kind: bytes) -> str:
    """A signature with the header Claude's carry: its length, versions and, as field 8, what kind of block it signs."""
    return base64.b64encode(b"\x08\x04\x12\x90\x09\x0a\x11\x08$\x18\x028\x01B" + bytes([len(kind)]) + kind
                            + b"\x12\x0c" + bytes(range(80))).decode()


# A longer remark before a tool call, as claude-opus-5-6 sends it: no text block, but a second thinking block that sums it up.
_NARRATED = [
    {"type": "thinking", "thinking": "Which file first?", "signature": _signature(b"thinking")},
    {"type": "thinking", "thinking": "The log points at the parser. I'm reading it next.\n\n", "signature": _signature(b"narration")},
    {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
]
_THOUGHT_TWICE = [_NARRATED[0], {**_NARRATED[1], "signature": _signature(b"thinking")}, _NARRATED[2]]


@pytest.mark.parametrize(("reply", "spoken"), [(_NARRATED, True), (_THOUGHT_TWICE, False)], ids=["narration", "thinking"])
@pytest.mark.parametrize("debug", [False, True])
def test_narration_is_shown_as_the_agents_words_and_goes_back_as_it_came(claude, reply, spoken, debug):
    cfg, wire, context = claude
    cfg.settings["DEBUG"] = debug
    wire.script = [{"blocks": reply, "stop": "tool_use"}, {"blocks": [{"type": "text", "text": "ok"}], "stop": "end_turn"}]
    messages, events = [{"role": "user", "content": "go"}], []
    telemetry = runtime.Telemetry(None)
    telemetry.sink = SimpleNamespace(emit=events.append)
    one_turn(cfg, "SYSTEM", messages, telemetry, tool_context=context, trace=False)

    shown = {name: "".join(event.fields["text"] for event in events if event.name == name) for name in ("answer", "reasoning")}
    remark = reply[1]["thinking"]
    assert shown == {"answer": (remark if spoken else "") + "ok", "reasoning": "Which file first?" + ("" if spoken else remark)}
    # The provider gets its blocks back byte for byte, signatures included.
    assert _assistant_blocks(wire.bodies[1])[0] == reply
    assert messages[1]["content"] == ""


def test_what_js_keeps_of_a_narration_is_what_the_agent_said(claude, monkeypatch, tmp_path):
    cfg, wire, context = claude
    wire.script = [{"blocks": _NARRATED, "stop": "tool_use"}, {}]
    messages = [{"role": "user", "content": "go"}]
    _first_round(cfg, messages, context)
    remark = _NARRATED[1]["thinking"]
    record = messages[1]
    assert history_record.said(record) == remark and record["reasoning_content"] == "Which file first?"
    assert history_record.turn_answer(messages[:2]) == remark
    assert remark.strip() in "".join(part for kind, part in resume_view.resume_parts(messages, 1) if kind == "answer")
    memory.persist_messages(cfg.session_file, messages, memory.stamp_for("claude-sonnet-5-5", "anthropic", "high"))
    assert any(remark.strip() in "\n".join([row.label, *row.lines]) for row in session_text.current(cfg.session_file).rows())
    summary = compaction_summary.serialize_conversation(messages, tool_result_chars=1000)
    # Written as a plain reply of those words is, and not among the reasoning too.
    as_reply = compaction_summary.serialize_conversation([{"role": "assistant", "content": remark}], tool_result_chars=1000)
    assert as_reply in summary and summary.count(remark.strip()) == 1

    # Another model cannot take the signed block: it gets the words as text, and so does this one once js drops signatures.
    dropped = [dict(message) for message in messages]
    history_record.drop_signed_reasoning(dropped)
    for history, model in ((messages, "claude-opus-5-5"), (dropped, "claude-sonnet-5-5")):
        [reply] = [m for m in history_record.history_to_ai_messages("SYSTEM", history, provider_id="anthropic", model_id=model)
                   if m.role == "assistant"]
        assert reply.text == remark


def test_a_deduplicated_batch_stores_text_in_the_same_order_as_its_call_offsets(claude):
    cfg, wire, context = claude
    reply = [
        _SIGNED_BLOCK,
        {"type": "text", "text": "A"},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
        {"type": "text", "text": "B"},
        {"type": "tool_use", "id": "toolu_2", "name": "no_such_tool", "input": {"path": "a"}},
    ]
    wire.script = [{"blocks": reply, "stop": "tool_use"}, {}]
    messages = [{"role": "user", "content": "go"}]
    _first_round(cfg, messages, context)
    record = messages[1]
    messages.append({"role": "user", "content": "go on"})
    _turn(cfg, messages, context)

    replayed = _assistant_blocks(wire.bodies[1])[0]
    assert [b["type"] for b in replayed] == ["thinking", "text", "tool_use", "text"]
    assert replayed[-1] == {"type": "text", "text": "B"}
    assert record["content"] == replayed[1]["text"] + "B"
    assert replayed[1]["text"].startswith("A")
    assert replayed[2] == reply[2]


def test_a_drop_of_signed_reasoning_on_a_final_answer_survives_resume(tmp_path):
    session = tmp_path / "session.jsonl"
    answer = {**_signed_call(1), "content": "done"}
    del answer["tool_calls"]
    messages = [{"role": "user", "content": "go"}, answer, {"role": "user", "content": "more"},
                _signed_call(2), _result(2)]
    memory.persist_messages(session, messages)

    assert history_record.drop_signed_reasoning(messages) == 2
    memory.persist_messages(session, messages)

    assert memory.load_replay_messages(session) == messages



def test_the_thinking_budget_setting_replaces_the_effort_budget(claude):
    cfg, wire, context = claude
    tuned = from_env(agent_id="thinking", session="thinking",
                     sources=InvocationSources(extras=("THINKING_BUDGET=4000", "PROVIDER=anthropic", "MODEL=claude-sonnet-5-5")))
    assert tuned.thinking_budget == 4000
    # A turn resolves its settings from the layers: the budget rides the flag layer.
    flagged = replace(cfg, layer_flag={**(cfg.layer_flag or {}), "THINKING_BUDGET": tuned.thinking_budget})
    _turn(flagged, [{"role": "user", "content": "first"}], context)

    assert wire.bodies[0]["thinking"] == {"type": "enabled", "budget_tokens": 4000}
    assert wire.bodies[0]["max_tokens"] == 32000


def test_resume_preserves_adjacent_text_blocks_and_drops_empty_ones_before_thinking(claude):
    # Anthropic refuses an empty text block, so replay leaves it out; every
    # thinking block still goes back unchanged and in its order.
    cfg, wire, context = claude
    reply = [
        _SIGNED_BLOCK,
        {"type": "text", "text": "A"},
        {"type": "text", "text": "B"},
        {"type": "thinking", "thinking": "next", "signature": "S2"},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {}},
        {"type": "text", "text": ""},
        {"type": "thinking", "thinking": "", "signature": "S3"},
    ]
    sent = [block for block in reply if block != {"type": "text", "text": ""}]
    wire.script = [{"blocks": reply, "stop": "tool_use"}, {}]
    wire.original_replies = {"toolu_1": sent}
    messages = [{"role": "user", "content": "go"}]
    _first_round(cfg, messages, context)
    memory.persist_messages(cfg.session_file, messages)
    resumed = memory.load_replay_messages(cfg.session_file)

    _turn(cfg, resumed, context)

    assert len(wire.bodies) == 2
    assert _assistant_blocks(wire.bodies[-1]) == [sent]


def test_a_tool_continuation_whose_earlier_signature_is_refused_recovers_in_one_retry(claude):
    cfg, wire, context = claude
    wire.refuse_when = lambda body: '"S0"' in json.dumps(body)
    origin = {"provider": "anthropic", "model": "claude-sonnet-5-5"}
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "earlier", "reasoning_from": origin,
         "reasoning_parts": [{"text": "t0", "provider_metadata": {"anthropic": {"signature": "S0"}}}],
         "reasoning_layout": ["reasoning", 7]},
        {"role": "user", "content": "go"},
        {**_signed_call(1), "reasoning_from": origin},
        _result(1),
    ]

    _turn(cfg, messages, context)

    assert len(wire.bodies) == 2
    assert messages[-1]["content"] == "ok"


def test_a_legacy_tool_turn_without_stored_blocks_recovers_missing_thinking(claude):
    cfg, wire, context = claude
    wire.refuse = frozenset({0})
    wire.refusal = (
        "messages.1.content.0: Expected `thinking` or `redacted_thinking`, but found `tool_use`. "
        "When `thinking` is enabled, a final `assistant` message must start with a thinking block."
    )
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "old_call", "type": "function",
            "function": {"name": "no_such_tool", "arguments": '{"path":"old"}'},
        }]},
        {"role": "tool", "tool_call_id": "old_call", "name": "no_such_tool", "content": "already done"},
    ]
    memory.persist_messages(cfg.session_file, messages)
    resumed = memory.load_replay_messages(cfg.session_file)

    _turn(cfg, resumed, context)

    assert len(wire.bodies) == 2
    assert _assistant_blocks(wire.bodies[1]) == []
    recovered = json.loads(wire.bodies[1]["messages"][-1]["content"][-1]["text"].split("\n", 1)[1])
    assert recovered == messages[1:]
    assert resumed[-1]["content"] == "ok"
    memory.persist_messages(cfg.session_file, resumed)
    assert memory.load_replay_messages(cfg.session_file) == resumed
