from __future__ import annotations

import asyncio
import http
import json
import random
from pathlib import Path
from types import SimpleNamespace

import ai
import httpx2
import pytest

from js import (
    cache_keepalive,
    chat_completions,
    history_record,
    model_client,
    providers,
    turn_budget,
    usage,
)


def _anthropic_reply():
    events = [
        {"type": "message_start", "message": {
            "id": "msg_1", "type": "message", "role": "assistant", "model": "test",
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 5, "output_tokens": 0},
        }},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 1}},
        {"type": "message_stop"},
    ]
    return httpx2.Response(
        200, headers={"content-type": "text/event-stream"},
        content="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
    )


def _stream(monkeypatch, provider, respond, messages, *, api_key="fixture", **kwargs):
    async def drive():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            monkeypatch.setattr(model_client, "_shared_http_client", lambda _sdk: client)
            return await model_client.stream_model_async(
                model_id="test", provider_id=provider, provider_base_url="https://offline.test/v1",
                provider_api_key=api_key, messages=messages, tools=None,
                max_output_tokens=None, reasoning_effort=None, on_text=lambda chunk: None,
                **kwargs,
            )

    return asyncio.run(drive())


def test_custom_anthropic_stream_records_reported_thinking_tokens(monkeypatch, tmp_path):
    stream = (Path(__file__).parent / "fixtures" / "cpa_sonnet_stream.sse").read_bytes()

    def respond(_request):
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=stream)

    result = _stream(monkeypatch, "anthropic-custom", respond, [ai.user_message("ping")])
    session = tmp_path / "session.jsonl"
    usage.record(result.usage, model="claude-sonnet-5-5", provider_id="anthropic-custom", session_file=session)
    call = json.loads(session.read_text())["call"]
    assert (call["reasoning_tokens"], call["output_tokens"]) == (3530, 8333)


@pytest.mark.parametrize("enabled", [True, False])
def test_cpa_anthropic_cache_stream_reaches_transport(monkeypatch, enabled):
    from anthropic.resources.messages import AsyncMessages

    sdk_stream = AsyncMessages.stream

    def stream_without_cache_keyword(self, **kwargs):
        # Older Anthropic clients accept new API fields only through extra_body.
        if "cache_control" in kwargs:
            raise TypeError("AsyncMessages.stream() got an unexpected keyword argument 'cache_control'")
        return sdk_stream(self, **kwargs)

    monkeypatch.setattr(AsyncMessages, "stream", stream_without_cache_keyword)

    def respond(request):
        wire = json.loads(request.content)
        # CPA adds block breakpoints itself; a top-level automatic breakpoint
        # can become a fifth one on the second turn and reject the request.
        assert "cache_control" not in wire
        content = wire["messages"][-1]["content"]
        if enabled:
            assert content[-1]["cache_control"] == {"type": "ephemeral"}
        else:
            assert content == "ping"
        assert "prompt_cache_key" not in wire
        return _anthropic_reply()

    provider = providers.ProviderDef(
        id="cpa-ant", display_name="CPA Anthropic", transport="http",
        sdk_provider_id="anthropic",
    )
    monkeypatch.setitem(providers._BUILTIN_BY_ID, "cpa-ant", provider)
    monkeypatch.setitem(providers._ALIAS, "cpa-ant", "cpa-ant")
    result = _stream(
        monkeypatch, "cpa-ant", respond,
        [ai.user_message("yo"), ai.assistant_message("hello"), ai.user_message("ping")],
        cache_key="js-session", settings={"ANTHROPIC_PROMPT_CACHE": enabled},
    )
    assert result.text == "ok"


def test_anthropic_tool_continuation_omits_empty_text_blocks(monkeypatch):
    messages = [
        ai.user_message("read"),
        ai.assistant_message(
            ai.types.messages.TextPart(text=""),
            ai.types.messages.ToolCallPart(tool_call_id="call_1", tool_name="read", tool_args="{}"),
        ),
        ai.tool_message(tool_call_id="call_1", tool_name="read", result="data"),
    ]
    original = [message.model_dump() for message in messages]

    def respond(request):
        wire = json.loads(request.content)["messages"]
        assert all(
            block.get("type") != "text" or block["text"]
            for message in wire if isinstance(message["content"], list)
            for block in message["content"]
        )
        assert wire[1]["content"] == [{"type": "tool_use", "id": "call_1", "name": "read", "input": {}}]
        assert wire[2]["content"] == [{"type": "tool_result", "tool_use_id": "call_1", "content": "data"}]
        return _anthropic_reply()

    assert _stream(monkeypatch, "anthropic", respond, messages).text == "ok"
    assert [message.model_dump() for message in messages] == original


def test_anthropic_retains_all_system_instructions(monkeypatch):
    messages = history_record.history_to_ai_messages("primary system", [
        {"role": "system", "content": "history system"},
        {"role": "user", "content": "ping"},
    ], provider_id="anthropic")
    original = [message.model_dump() for message in messages]

    def respond(request):
        wire = json.loads(request.content)
        assert "primary system" in wire["system"]
        assert "history system" in wire["system"]
        assert all(message["role"] != "system" for message in wire["messages"])
        return _anthropic_reply()

    assert _stream(monkeypatch, "anthropic", respond, messages).text == "ok"
    assert [message.model_dump() for message in messages] == original


@pytest.mark.parametrize("provider", ["openai", "openai-responses"])
def test_content_filter_marks_the_reply_incomplete(monkeypatch, provider):
    def respond(request):
        if provider == "openai":
            events = [{
                "id": "reply", "object": "chat.completion.chunk", "created": 1, "model": "test",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "content_filter"}],
            }]
        else:
            events = [{"type": "response.incomplete", "sequence_number": 0, "response": {
                "id": "reply", "object": "response", "created_at": 1, "model": "test",
                "status": "incomplete", "output": [], "error": None,
                "incomplete_details": {"reason": "content_filter"},
            }}]
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"},
            content="".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n",
        )

    result = _stream(monkeypatch, provider, respond, [ai.user_message("ping")])
    assert result.incomplete_reason == "content_filter"
    assert result.finish_reason == "incomplete:content_filter"


def test_responses_failure_retains_the_provider_error(monkeypatch):
    error = {"code": "server_error", "message": "fixture failure cause"}
    event = {"type": "response.failed", "sequence_number": 0, "response": {
        "id": "reply", "object": "response", "created_at": 1, "model": "test",
        "status": "failed", "output": [], "error": error,
    }}

    def respond(request):
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n",
        )

    with pytest.raises(ai.ProviderAPIError) as caught:
        _stream(monkeypatch, "openai-responses", respond, [ai.user_message("ping")])
    assert caught.value.code == "server_error"
    assert caught.value.body["response"]["error"] == error
    assert not caught.value.is_retryable          # server_error stands for a 500


@pytest.mark.parametrize("fields", [{}, {"response": None}, {"response": {"error": "overloaded"}}])
def test_a_responses_failure_without_details_is_still_the_providers(monkeypatch, fields):
    def respond(request):
        return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                               content=f"data: null\n\ndata: {json.dumps({'type': 'response.failed', **fields})}\n\n")

    with pytest.raises(ai.ProviderAPIError):
        _stream(monkeypatch, "openai-responses", respond, [ai.user_message("ping")])


@pytest.mark.parametrize("saved_key", [None, "proxy-only-key"])
def test_saved_proxy_auth_is_scoped_to_its_login(monkeypatch, saved_key):
    from js import logins, routing

    monkeypatch.setenv("OPENAI_API_KEY", "direct-openai-only-key")
    logins.save_login(logins.Login(provider_id="test-proxy", sdk_provider_id="openai",
                                   provider_base_url="https://offline-proxy.test/v1",
                                   provider_api_key=saved_key))
    route = routing.require(routing.resolve([routing.Ask("stock", model='test-proxy/test')]))
    requests = []

    def respond(request):
        requests.append(request)
        body = ('data: {"id":"offline","object":"chat.completion.chunk","created":1,"model":"test",'
                '"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                'data: [DONE]\n\n')
        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    async def drive():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            monkeypatch.setattr(model_client, "_shared_http_client", lambda _sdk: client)
            return await model_client.stream_model_async(
                model_id=route.model, provider_id=route.provider_id, provider_base_url=route.base_url,
                provider_api_key=route.api_key, messages=[ai.user_message("ping")], tools=None,
                max_output_tokens=None, reasoning_effort=None, on_text=lambda _chunk: None,
            )

    assert asyncio.run(drive()).text == "ok"
    [request] = requests
    assert request.url.host == "offline-proxy.test"
    assert request.headers.get("authorization") == (f"Bearer {saved_key}" if saved_key else None)


@pytest.mark.parametrize(("sdk", "provider", "shape", "saved"), [
    ("openai", "test-proxy", "openai-completions", True),
    ("openai", "test-proxy", "openai-completions", False),
    ("anthropic", "test-proxy", "anthropic-custom", True),
    ("openai", "openai", None, False),
    ("anthropic", "anthropic", None, False),
])
@pytest.mark.parametrize("key", [None, "proxy-only-key"])
def test_model_listing_uses_only_the_route_key(monkeypatch, sdk, provider, shape, saved, key):
    from js import logins

    monkeypatch.setenv("OPENAI_API_KEY", "direct-openai-only-key")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "direct-anthropic-only-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "direct-anthropic-only-token")
    if provider == "test-proxy" and key is None:
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "Authorization: Bearer direct-header")
    login = logins.Login(provider_id=provider, sdk_provider_id=sdk, shape_provider_id=shape,
                         provider_base_url="https://offline-proxy.test/v1", provider_api_key=key)
    if saved:
        logins.save_login(login)
    sdk_factory = ai.get_provider
    requests = []

    def respond(request):
        requests.append(request)
        if sdk == "anthropic":
            return httpx2.Response(200, json={"data": [{"id": "local-model", "type": "model",
                "display_name": "Local model", "created_at": "2025-01-01T00:00:00Z"}], "has_more": False})
        return httpx2.Response(200, json={"object": "list", "data": [
            {"id": "local-model", "object": "model", "owned_by": "proxy", "created": 0},
        ]})

    async def drive():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
            monkeypatch.setattr(ai, "get_provider", lambda *args, **kwargs: sdk_factory(
                *args, **kwargs, client=client))
            return (await logins.fetch_models_with_metadata(login))[0]

    assert asyncio.run(drive()) == ["local-model"]
    [request] = requests
    assert request.url.host == "offline-proxy.test"
    expected = key or (f"direct-{sdk}-only-key" if provider == sdk else None)
    assert request.headers.get("authorization") == (f"Bearer {expected}" if sdk == "openai" and expected else None)
    assert request.headers.get("x-api-key") == (expected if sdk == "anthropic" else None)


@pytest.mark.parametrize(("provider", "key", "expected"), [
    ("test-proxy", None, None),
    ("test-proxy", "proxy-only-key", "proxy-only-key"),
    ("anthropic", None, "direct-anthropic-only-key"),
])
def test_anthropic_inference_uses_only_its_route_key(monkeypatch, provider, key, expected):
    from js import logins

    monkeypatch.setenv("ANTHROPIC_API_KEY", "direct-anthropic-only-key")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "direct-anthropic-only-token")
    if provider == "test-proxy" and key is None:
        monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "Authorization: Bearer direct-header")
    logins.save_login(logins.Login(provider_id="test-proxy", sdk_provider_id="anthropic",
                                   provider_base_url="https://offline.test/v1", provider_api_key=key))
    requests = []

    def respond(request):
        requests.append(request)
        return _anthropic_reply()

    result = _stream(monkeypatch, provider, respond, [ai.user_message("ping")], api_key=key)
    assert result.text == "ok"
    [request] = requests
    assert request.headers.get("x-api-key") == expected
    if provider == "test-proxy":
        assert "authorization" not in request.headers


def test_an_anthropic_stream_without_message_start_still_completes(monkeypatch):
    # llama-server sends no message_start when the reply opens with an emoji.
    events = [
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "🦍 ok"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ]

    def respond(_request):
        return httpx2.Response(
            200, headers={"content-type": "text/event-stream"},
            content="".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events),
        )

    result = _stream(monkeypatch, "anthropic-custom", respond, [ai.user_message("ping")])
    assert result.text == "🦍 ok"
    assert result.usage.output_tokens == 3


def test_tool_lists_python_calls_equal_each_go_out_as_they_are():
    sent = []
    deep = '{"n": ' * 2100 + "1" + "}" * 2100
    for schema in ({"default": 1, "type": "integer"}, {"default": True, "type": "integer"},
                   {"default": 1.0, "type": "integer"}, {"type": "integer", "default": 1},
                   {"default": http.HTTPStatus.OK}, json.loads(deep)):
        tools = [{"type": "function", "function": {"name": "t", "parameters": {"n": schema}}}]
        provider = chat_completions.ChatProvider(base_url="http://x/v1", api_key="k", headers={}, http_client=object())
        body = asyncio.run(provider._body("m", [ai.user_message("q")], model_client.tool_specs_to_ai_tools(tools), None))
        sent.append(json.dumps(json.loads(body)["tools"][0]["function"]["parameters"]["n"]))
    assert sent == ['{"default": 1, "type": "integer"}', '{"default": true, "type": "integer"}',
                    '{"default": 1.0, "type": "integer"}', '{"type": "integer", "default": 1}', '{"default": 200}', deep]


def test_a_request_that_goes_on_from_the_last_one_is_the_one_written_from_nothing():
    """Turns that fail after a request was written, and go on from a history cut back or grown otherwise."""
    async def body(messages, sent=None):
        provider = chat_completions.ChatProvider(base_url="http://x/v1", api_key="k", headers={}, http_client=object())
        provider.sent = sent
        return await provider._body("m", list(messages), None, None)

    async def life(rng):
        history, context, kept = [], SimpleNamespace(cached_request=None), 0
        for step in range(12):
            if history and rng.random() < .4:
                starts = [at for at, record in enumerate(history) if record["role"] != "tool"]
                del history[rng.choice(starts[-5:]):]
            history.append({"role": "user", "content": f"ask {step} é"})
            last = context.cached_request
            convo = turn_budget.TurnConvo("system", history, provider_id="x", model="m", before=last)
            for call in range(rng.randrange(1, 4)):
                answered = context.cached_request
                cache_keepalive.remember(context, None, messages=convo.ai, tools=None, stream_limits=None,
                                         history=history, render=convo.render)
                kept += call == 0 and convo.ai.written is not None
                fresh = turn_budget.TurnConvo("system", history, provider_id="x", model="m")
                assert await body(convo.ai, convo.ai) == await body(fresh.ai)
                if rng.random() < .3:
                    context.cached_request = answered
                    break
                ids = [f"c{step}-{call}-{n}" for n in range(rng.randrange(3))]
                convo.append({"role": "assistant", "content": f"does {rng.random()}", "tool_calls": [
                    {"id": i, "type": "function", "function": {"name": "t", "arguments": "{}"}} for i in ids]})
                convo.append(*({"role": "tool", "tool_call_id": i, "name": "t", "content": i} for i in ids))
                if rng.random() < .4:
                    convo.append({"role": "user", "content": f"steers {rng.random()}"})
        return kept

    assert sum(asyncio.run(life(random.Random(seed))) for seed in range(40)) > 100


def _chat_reply():
    chunk = {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "test",
             "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}
    return httpx2.Response(200, headers={"content-type": "text/event-stream"},
                           content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")


@pytest.mark.parametrize(("key", "headers", "sent"), [
    ("k", {"X-Team": "a"}, "Bearer k"),
    ("", {"Authorization": "Bearer mine"}, "Bearer mine"),
    ("k", {}, "Basic dXNlcjpwdw=="),
    ("", {"X-Team": "a"}, "Basic dXNlcjpwdw=="),
])
def test_a_login_in_the_url_does_not_replace_the_key_of_a_login_with_headers(key, headers, sent):
    requests = []

    async def drive():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: requests.append(r) or _chat_reply())) as client:
            provider = chat_completions.ChatProvider(
                base_url="http://user:pw@offline.test/v1", api_key=key, headers=headers, http_client=client)
            return [event async for event in provider.stream(SimpleNamespace(id="m"), [ai.user_message("q")])]

    assert asyncio.run(drive())
    assert [request.headers.get_list("authorization") for request in requests] == [[sent]]
