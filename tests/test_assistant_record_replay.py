"""A model reply as a turn records it, and as every later request sends it.

Each case runs one turn against a mock endpoint, so the provider's SDK
parses a real stream body. The turn appends the reply as a history record,
and its next model call sends what `history_to_ai_messages` builds from it. A
resumed session saves and loads the record and sends the same.

`fixtures/assistant_record_replay/<case>.json` pins, for every case, the
record, the live SDK message, the rebuilt SDK message and, when the turn made a
second model call, the assistant entries of that request body next to those of
the body a resumed session sends for the same history. UPDATE_SNAPSHOTS=1
writes them from the current code. The note a cut-off tool call leaves in the
reply is worded here (CUT_OFF), not as js ships it.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path

import ai
import httpx2
import pytest
from turn_driver import one_turn

from js import history_record, memory, model_client, paths, reasoning, runtime
from js.config import Config, InvocationSources, from_env
from js.toolkit import ToolContext

SNAPSHOTS = Path(__file__).parent / "fixtures" / "assistant_record_replay"
SYSTEM = "SYSTEM"
# The home's own `incomplete-tool-call` snippet, so the snapshots hold no shipped wording.
CUT_OFF = ("Response incomplete ({{REASON}}); dropped truncated tool call arguments{{TOOLS}}. "
           "Send large content across several smaller calls.")


def _sse(events: list[tuple[str | None, dict | str]]) -> bytes:
    lines = []
    for name, data in events:
        payload = data if isinstance(data, str) else json.dumps(data)
        lines.append((f"event: {name}\n" if name else "") + f"data: {payload}\n\n")
    return "".join(lines).encode()


# Anthropic Messages -------------------------------------------------------


def _anthropic(blocks: list[dict], stop: str) -> bytes:
    """A reply whose content is ``blocks``, as Anthropic streams it. A
    tool_use block's ``raw`` is its streamed input JSON, cut or whole."""
    events: list[dict] = [{"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5", "content": [],
        "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 1}}}]
    for n, block in enumerate(blocks):
        kind = block["type"]
        if kind == "thinking":
            events.append({"type": "content_block_start", "index": n,
                           "content_block": {"type": "thinking", "thinking": "", "signature": ""}})
            if block["thinking"]:
                events.append({"type": "content_block_delta", "index": n,
                               "delta": {"type": "thinking_delta", "thinking": block["thinking"]}})
            events.append({"type": "content_block_delta", "index": n,
                           "delta": {"type": "signature_delta", "signature": block["signature"]}})
        elif kind == "redacted_thinking":
            events.append({"type": "content_block_start", "index": n, "content_block": block})
        elif kind == "text":
            events += [{"type": "content_block_start", "index": n, "content_block": {"type": "text", "text": ""}},
                       {"type": "content_block_delta", "index": n,
                        "delta": {"type": "text_delta", "text": block["text"]}}]
        else:
            raw = block.get("raw", json.dumps(block.get("input", {})))
            events += [{"type": "content_block_start", "index": n, "content_block": {
                           "type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}},
                       {"type": "content_block_delta", "index": n, "delta": {
                           "type": "input_json_delta", "partial_json": raw}}]
        events.append({"type": "content_block_stop", "index": n})
    events += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 5}},
               {"type": "message_stop"}]
    return _sse([(event["type"], event) for event in events])


def _anthropic_ok() -> bytes:
    return _anthropic([{"type": "text", "text": "ok"}], "end_turn")


# OpenAI chat completions --------------------------------------------------


def _chat(deltas: list[dict], finish: str) -> bytes:
    chunks = [{"id": "chat_1", "object": "chat.completion.chunk", "created": 1, "model": "m",
               "choices": [{"index": 0, "delta": delta, "finish_reason": None}]} for delta in deltas]
    chunks.append({"id": "chat_1", "object": "chat.completion.chunk", "created": 1, "model": "m",
                   "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                   "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10}})
    return _sse([(None, chunk) for chunk in chunks] + [(None, "[DONE]")])


def _chat_ok() -> bytes:
    return _chat([{"role": "assistant", "content": "ok"}], "stop")


def _chat_call(call_id: str, name: str, arguments: str, index: int = 0) -> dict:
    return {"tool_calls": [{"index": index, "id": call_id, "type": "function",
                            "function": {"name": name, "arguments": arguments}}]}


# OpenAI Responses ---------------------------------------------------------


def _responses(items: list[dict], *, partial_images: tuple[tuple[str, str], ...] = ()) -> bytes:
    """A Responses stream whose output is ``items``, each added then done.
    ``partial_images`` are (item id, base64) partial images streamed for an
    image_generation_call item."""
    response = {"id": "resp_1", "object": "response", "created_at": 1, "model": "m", "status": "in_progress",
                "output": [], "usage": None}
    events: list[dict] = [{"type": "response.created", "sequence_number": 0, "response": response}]
    seq = 1
    for index, item in enumerate(items):
        added = {**item, "status": "in_progress"}
        if item["type"] == "message":
            added["content"] = []
        events.append({"type": "response.output_item.added", "sequence_number": seq,
                       "output_index": index, "item": added})
        seq += 1
        if item["type"] == "message":
            for part in item["content"]:
                events.append({"type": "response.output_text.delta", "sequence_number": seq,
                               "item_id": item["id"], "output_index": index, "content_index": 0,
                               "delta": part["text"], "logprobs": []})
                seq += 1
        for item_id, image in partial_images:
            if item_id == item.get("id"):
                events.append({"type": "response.image_generation_call.partial_image", "sequence_number": seq,
                               "item_id": item_id, "output_index": index, "partial_image_index": 0,
                               "partial_image_b64": image})
                seq += 1
        events.append({"type": "response.output_item.done", "sequence_number": seq,
                       "output_index": index, "item": {**item, "status": "completed"}})
        seq += 1
    done = {**response, "status": "completed", "output": [{**item, "status": "completed"} for item in items],
            "usage": {"input_tokens": 5, "output_tokens": 5, "total_tokens": 10,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}}}
    events.append({"type": "response.completed", "sequence_number": seq, "response": done})
    return _sse([(event["type"], event) for event in events])


def _responses_message(item_id: str, text: str) -> dict:
    return {"type": "message", "id": item_id, "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}]}


def _responses_ok() -> bytes:
    return _responses([_responses_message("msg_ok", "ok")])


# The cases ----------------------------------------------------------------


@dataclass(frozen=True)
class Case:
    provider: str
    model: str
    base: str | None
    replies: tuple[bytes, ...]
    extras: tuple[str, ...] = ()
    # The text a body carries the conversation in.
    conversation_key: str = "messages"
    settings: dict = field(default_factory=dict)


_ANTHROPIC = ("anthropic", "claude-sonnet-5-5", None)
_LLAMA = ("llama.cpp", "qwen-test", "http://127.0.0.1:8080/v1")
_DEEPSEEK = ("deepseek", "deepseek-chat", "https://api.deepseek.com")
_CPA = ("cliproxyapi", "claude-sonnet-5-5", "http://cpa.test/v1")
_RESPONSES = ("openai-responses", "gpt-test", "http://responses.test/v1")


def _case(route: tuple, *replies: bytes, **kwargs) -> Case:
    provider, model, base = route
    return Case(provider, model, base, replies, **kwargs)


CASES: dict[str, Case] = {
    "anthropic_text_signed": _case(_ANTHROPIC, _anthropic([
        {"type": "thinking", "thinking": "weigh it", "signature": "S1"},
        {"type": "text", "text": "the answer"},
    ], "end_turn")),
    "anthropic_tool_call_signed": _case(_ANTHROPIC, _anthropic([
        {"type": "thinking", "thinking": "weigh it", "signature": "S1"},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
    ], "tool_use"), _anthropic_ok()),
    "anthropic_text_before_tool_call": _case(_ANTHROPIC, _anthropic([
        {"type": "thinking", "thinking": "weigh it", "signature": "S1"},
        {"type": "text", "text": "Reading the file."},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
    ], "tool_use"), _anthropic_ok()),
    "anthropic_interleaved": _case(_ANTHROPIC, _anthropic([
        {"type": "thinking", "thinking": "", "signature": "S1"},
        {"type": "text", "text": "Reading the first file."},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
        {"type": "text", "text": "Now the second."},
        {"type": "thinking", "thinking": "progress note", "signature": "S2"},
        {"type": "tool_use", "id": "toolu_2", "name": "no_such_tool", "input": {"path": "b"}},
    ], "tool_use"), _anthropic_ok()),
    "anthropic_redacted_thinking": _case(_ANTHROPIC, _anthropic([
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "thinking", "thinking": "weigh it", "signature": "S1"},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
    ], "tool_use"), _anthropic_ok()),
    "anthropic_duplicate_batch": _case(_ANTHROPIC, _anthropic([
        {"type": "thinking", "thinking": "weigh it", "signature": "S1"},
        {"type": "text", "text": "A"},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "input": {"path": "a"}},
        {"type": "text", "text": "B"},
        {"type": "tool_use", "id": "toolu_2", "name": "no_such_tool", "input": {"path": "a"}},
    ], "tool_use"), _anthropic_ok()),
    "anthropic_cut_off_text": _case(_ANTHROPIC, _anthropic([
        {"type": "thinking", "thinking": "weigh it", "signature": "S1"},
        {"type": "text", "text": "the first half"},
    ], "max_tokens"), _anthropic_ok()),
    "anthropic_cut_off_tool_args": _case(_ANTHROPIC, _anthropic([
        {"type": "thinking", "thinking": "weigh it", "signature": "S1"},
        {"type": "text", "text": "Writing it."},
        {"type": "tool_use", "id": "toolu_1", "name": "no_such_tool", "raw": '{"path": "a'},
    ], "max_tokens"), _anthropic_ok()),
    "chat_text_reasoning": _case(_LLAMA, _chat([
        {"role": "assistant", "reasoning_content": "weigh it"},
        {"content": "the answer"},
    ], "stop")),
    "chat_tool_call_reasoning": _case(_LLAMA, _chat([
        {"role": "assistant", "reasoning_content": "weigh it"},
        {"content": "Reading the file."},
        _chat_call("call_1", "no_such_tool", '{"path": "a"}'),
    ], "tool_calls"), _chat_ok()),
    "chat_tool_call_bad_arguments": _case(_LLAMA, _chat([
        {"role": "assistant", "content": ""},
        _chat_call("call_1", "no_such_tool", '{"path": "a",}'),
    ], "tool_calls"), _chat_ok()),
    "chat_cut_off_text": _case(_LLAMA, _chat([
        {"role": "assistant", "reasoning_content": "weigh it"},
        {"content": "the first half"},
    ], "length"), _chat_ok()),
    "deepseek_cut_off_text": _case(_DEEPSEEK, _chat([
        {"role": "assistant", "reasoning_content": "weigh it"},
        {"content": "the first half"},
    ], "length"), _chat_ok()),
    "deepseek_tool_call_reasoning": _case(_DEEPSEEK, _chat([
        {"role": "assistant", "reasoning_content": "weigh it"},
        _chat_call("call_1", "no_such_tool", '{"path": "a"}'),
    ], "tool_calls"), _chat_ok()),
    "cpa_reasoning_blocks_tool_call": _case(_CPA, _chat([
        {"role": "assistant", "reasoning_content": "weigh it",
         "reasoning_blocks": [{"index": 0, "type": "thinking", "thinking": "weigh it"}]},
        {"reasoning_blocks": [{"index": 0, "type": "thinking", "signature": "S1"}]},
        _chat_call("call_1", "no_such_tool", '{"path": "a"}'),
    ], "tool_calls"), _chat_ok()),
    "responses_encrypted_reasoning_tool_call": _case(_RESPONSES, _responses([
        {"type": "reasoning", "id": "rs_1", "summary": [{"type": "summary_text", "text": "weigh it"}],
         "encrypted_content": "ENC1"},
        {**_responses_message("msg_1", "Reading the file."), "phase": "commentary"},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "no_such_tool",
         "arguments": '{"path": "a"}'},
    ]), _responses_ok(), conversation_key="input"),
    "responses_image_part_tool_call": _case(_RESPONSES, _responses([
        {"type": "image_generation_call", "id": "ig_1", "result": None},
        {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "no_such_tool",
         "arguments": '{"path": "a"}'},
    ], partial_images=(("ig_1", "aW1hZ2U="),)), _responses_ok(), conversation_key="input"),
}


# The harness --------------------------------------------------------------


class _Endpoint:
    """A mock provider endpoint: records each request body, answers from a script."""

    def __init__(self, replies: tuple[bytes | httpx2.Response, ...], fallback: bytes):
        self.replies = list(replies)
        self.fallback = fallback
        self.bodies: list[dict] = []

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        self.bodies.append(json.loads(request.content))
        body = self.replies.pop(0) if self.replies else self.fallback
        if isinstance(body, httpx2.Response):
            return body
        return httpx2.Response(200, headers={"Content-Type": "text/event-stream"}, content=body)


def _fallback(case: Case) -> bytes:
    if case.provider == "anthropic":
        return _anthropic_ok()
    return _responses_ok() if case.conversation_key == "input" else _chat_ok()


def _normalized(message) -> dict:
    """An SDK message as data, without the random ids the SDK gives each
    message and part."""
    data = message.model_dump(mode="json", exclude={"id"})
    data["parts"] = [{k: v for k, v in part.items() if k != "id"} for part in data["parts"]]
    return data


def _assistant_entries(body: dict, key: str) -> list:
    entries = body.get(key) or []
    if key == "messages":
        return [entry for entry in entries if entry.get("role") == "assistant"]
    # A Responses input carries a reply as separate items.
    return [entry for entry in entries
            if entry.get("role") not in ("system", "user") and entry.get("type") != "function_call_output"]


@dataclass
class Observed:
    records: list[dict]
    live: list[dict]
    resumed: list[dict]
    live_body: list | None
    resumed_body: list | None


def _config(case: Case, endpoint: _Endpoint, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Config:
    """A config whose calls go to ``endpoint`` as ``case``'s provider and model."""
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(endpoint.respond))
    monkeypatch.setattr(model_client, "_shared_http_client", lambda _sdk: client)
    extras = [f"MODEL={case.model}", f"PROVIDER={case.provider}", "API_KEY=fixture",
              "EFFORT=high", "VISION=off", "CONTEXT_SIZE=200000", "OUTPUT_TOKENS_MAX=32000",
              "OUTPUT_TOKENS_RETRY_MAX=0", *case.extras]
    if case.base:
        extras.append(f"BASE_URL={case.base}")
    cfg = from_env(agent_id="replay", session="replay", sources=InvocationSources(extras=tuple(extras)))
    return replace(cfg, session_file=tmp_path / "session.jsonl", project_dir=tmp_path)


def _observe(name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Observed:
    case = CASES[name]
    snippet = paths.home() / "etc" / "snippets" / "incomplete-tool-call.md"
    snippet.parent.mkdir(parents=True, exist_ok=True)
    snippet.write_text(CUT_OFF)
    endpoint = _Endpoint(case.replies, _fallback(case))
    cfg = _config(case, endpoint, monkeypatch, tmp_path)
    convos: list = []

    class KeptConvo(runtime.TurnConvo):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            convos.append(self)

    monkeypatch.setattr(runtime, "TurnConvo", KeptConvo)
    context = ToolContext(cwd=tmp_path)
    monkeypatch.setattr(runtime.T, "STOCK_CONTEXT", context)

    messages: list[dict] = [{"role": "user", "content": "go"}]
    one_turn(cfg, SYSTEM, messages, runtime.Telemetry(None), tool_context=context,
                     trace=False, suppress_output=True)
    [convo] = convos
    live_bodies = list(endpoint.bodies)

    memory.persist_messages(cfg.session_file, messages)
    loaded = memory.load_replay_messages(cfg.session_file)
    assert list(loaded) == messages
    first_reply = loaded[:2]
    rebuilt = history_record.history_to_ai_messages(
        SYSTEM, first_reply, provider_id=case.provider, model_id=case.model, vision=convo.vision)

    live_body = resumed_body = None
    if len(live_bodies) > 1:
        # The second request of the turn sent the live message. A resumed
        # session sends the same history, up to the reply that request got.
        prefix = loaded[:-1]

        async def resend():
            await model_client.stream_model_async(
                model_id=case.model, provider_id=case.provider, provider_base_url=case.base,
                provider_api_key="fixture",
                messages=history_record.history_to_ai_messages(
                    SYSTEM, prefix, provider_id=case.provider, model_id=case.model, vision=convo.vision),
                tools=None, max_output_tokens=32000, reasoning_effort="high", on_text=lambda _c: None,
            )

        asyncio.run(resend())
        live_body = _assistant_entries(live_bodies[1], case.conversation_key)
        resumed_body = _assistant_entries(endpoint.bodies[-1], case.conversation_key)
    return Observed(
        records=messages[1:2],
        live=[_normalized(m) for m in convo.ai[2:3]],
        resumed=[_normalized(m) for m in rebuilt[2:3]],
        live_body=live_body,
        resumed_body=resumed_body,
    )


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_reply_is_kept_and_rebuilt_as_the_snapshot_shows(name, monkeypatch, tmp_path):
    observed = _observe(name, monkeypatch, tmp_path).__dict__
    snapshot = SNAPSHOTS / f"{name}.json"
    if os.environ.get("UPDATE_SNAPSHOTS"):
        snapshot.parent.mkdir(exist_ok=True)
        snapshot.write_text(json.dumps(observed, indent=1, sort_keys=True) + "\n")
    assert observed == json.loads(snapshot.read_text())


@pytest.mark.parametrize("name", sorted(CASES))
def test_a_live_turn_sends_the_message_a_resumed_session_rebuilds(name, monkeypatch, tmp_path):
    observed = _observe(name, monkeypatch, tmp_path)
    assert observed.live == observed.resumed
    assert observed.live_body == observed.resumed_body


def _not_held(item_id: str) -> httpx2.Response:
    return httpx2.Response(404, json={"error": {
        "message": f"Item with id '{item_id}' not found. Items are not persisted when `store` is set to false. "
                   "Try again with `store` set to true, or remove this item from your input.",
        "type": "invalid_request_error", "param": "input", "code": None}})


class _StoresNothing(_Endpoint):
    """A Responses server that keeps no item: it refuses one it would have to look up by id. Behind it a
    secret scrubber rewrites long ids, so one sent along with its item is refused too."""

    def respond(self, request: httpx2.Request) -> httpx2.Response:
        for item in json.loads(request.content)["input"]:
            if "id" in item:
                self.bodies.append(json.loads(request.content))
                return _not_held(item["id"])
        return super().respond(request)


def _thinks_then_calls(n: int) -> bytes:
    return _responses([
        {"type": "reasoning", "id": f"rs_{n}", "summary": [], "encrypted_content": f"ENC{n}"},
        {**_responses_message(f"msg_{n}", f"Step {n}."), "phase": "commentary"},
        {"type": "function_call", "id": f"fc_{n}", "call_id": f"call_{n}", "name": "no_such_tool",
         "arguments": f'{{"path": "{n}"}}'}])


def test_a_chat_goes_on_with_a_responses_server_that_stores_nothing(monkeypatch, tmp_path):
    """Three calls in one turn, a resumed turn, and a turn on another model: no request is refused."""
    case = _case(_RESPONSES, *map(_thinks_then_calls, (1, 2, 3)), _responses_ok(), _thinks_then_calls(4),
                 conversation_key="input")
    endpoint = _StoresNothing(case.replies, _fallback(case))
    cfg = _config(case, endpoint, monkeypatch, tmp_path)
    messages: list[dict] = []

    def turn(cfg: Config, text: str) -> None:
        messages.append({"role": "user", "content": text})
        one_turn(cfg, SYSTEM, messages, runtime.Telemetry(None), tool_context=ToolContext(cwd=tmp_path),
                 suppress_output=True)

    turn(cfg, "go")
    memory.persist_messages(cfg.session_file, messages)
    messages = list(memory.load_replay_messages(cfg.session_file))
    turn(cfg, "resumed")
    turn(replace(cfg, model="gpt-other"), "on another model")

    sent = [_assistant_entries(body, "input") for body in endpoint.bodies]
    assert len(sent) == 7 and all(body["store"] is False for body in endpoint.bodies)
    whole = [item for n in (1, 2, 3) for item in (
        {"type": "reasoning", "summary": [], "encrypted_content": f"ENC{n}", "status": "completed"},
        {"type": "message", "role": "assistant", "phase": "commentary",
         "content": [{"type": "output_text", "text": f"Step {n}."}]},
        {"type": "function_call", "call_id": f"call_{n}", "name": "no_such_tool", "arguments": f'{{"path": "{n}"}}'})]
    assert sent[1:4] == [whole[:3], whole[:6], whole]
    assert sent[4][:9] == sent[5][:9] == whole
    assert [item["call_id"] for item in sent[6] if item.get("type") == "function_call"] == [
        "call_1", "call_2", "call_3", "call_4"]
    assert not any(item.get("type") == "reasoning" for item in sent[6])


def test_streamed_summaries_keep_the_finished_reasoning_item(monkeypatch, tmp_path):
    """The item a reasoning part starts with holds unfinished encrypted content; two summaries are one item."""
    item = {"type": "reasoning", "id": "rs_1", "encrypted_content": "DONE",
            "summary": [{"type": "summary_text", "text": text} for text in ("first", "second")]}
    call = {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "no_such_tool", "arguments": "{}"}
    events = [("response.output_item.added", {"output_index": 0, "item": {
        **item, "encrypted_content": "BEGUN", "summary": []}})]
    for n, summary in enumerate(item["summary"]):
        at = {"item_id": "rs_1", "output_index": 0, "summary_index": n}
        events += [("response.reasoning_summary_part.added", {**at, "part": {"type": "summary_text", "text": ""}}),
                   ("response.reasoning_summary_text.delta", {**at, "delta": summary["text"]}),
                   ("response.reasoning_summary_part.done", {**at, "part": summary})]
    events.append(("response.output_item.done", {"output_index": 0, "item": item}))
    summaries = _sse([(name, {"type": name, "sequence_number": 0, **data}) for name, data in events])
    case = _case(_RESPONSES, summaries + _responses([call]), conversation_key="input")
    endpoint = _StoresNothing(case.replies, _fallback(case))
    cfg = _config(case, endpoint, monkeypatch, tmp_path)
    messages = [{"role": "user", "content": "go"}]
    one_turn(cfg, SYSTEM, messages, runtime.Telemetry(None), tool_context=ToolContext(cwd=tmp_path),
             suppress_output=True)

    assert messages[1]["reasoning_content"] == "firstsecond"
    assert [entry for entry in endpoint.bodies[1]["input"] if entry.get("type") == "reasoning"] == [
        {key: value for key, value in item.items() if key != "id"}]


def test_an_item_the_server_does_not_hold_is_not_a_missing_model(monkeypatch, tmp_path):
    """The turn goes on without its reasoning; refused again, the error names no model."""
    case = CASES["responses_encrypted_reasoning_tool_call"]
    endpoint = _Endpoint((case.replies[0], _not_held("rs_1"), _responses_ok(), _not_held("fc_1")), _not_held("fc_1"))
    cfg = _config(case, endpoint, monkeypatch, tmp_path)
    messages: list[dict] = [{"role": "user", "content": "go"}]
    one_turn(cfg, SYSTEM, messages, runtime.Telemetry(None), tool_context=ToolContext(cwd=tmp_path),
             suppress_output=True)
    refused, resent = (_assistant_entries(body, "input") for body in endpoint.bodies[1:])
    assert refused[0]["encrypted_content"] == "ENC1"
    assert [entry.get("type") for entry in resent] == [None, "function_call"]
    assert messages[-1]["content"] == "ok"

    messages.append({"role": "user", "content": "again"})
    with pytest.raises(ai.ProviderNotFoundError, match="Item with id 'fc_1' not found") as refusal:
        one_turn(cfg, SYSTEM, messages, runtime.Telemetry(None), tool_context=ToolContext(cwd=tmp_path),
                 suppress_output=True)
    assert not isinstance(refusal.value, ai.ProviderModelNotFoundError)


@pytest.mark.parametrize("damage", [
    {"part_metadata": [None, None]}, {"part_metadata": []}, {"reasoning_layout": [4]},
    {"reasoning_layout": [5, "tool_call"]}, {"reasoning_layout": [5, "reasoning"]},
])
def test_a_record_whose_layout_does_not_fit_it_replays_its_text(damage):
    record = {"role": "assistant", "content": "hello", "reasoning_layout": [5],
              "part_metadata": [{"anthropic": {"id": "item"}}],
              "reasoning_from": reasoning.reasoning_origin("anthropic", "m")}

    def sent(record):
        user = {"role": "user", "content": "hi"}
        _, reply = history_record.history_to_ai_messages("", [user, record], provider_id="anthropic", model_id="m")
        return [(part.text, part.provider_metadata) for part in reply.parts]

    assert sent(record) == [("hello", {"anthropic": {"id": "item"}})]
    assert sent({**record, **damage}) == [("hello", None)]
