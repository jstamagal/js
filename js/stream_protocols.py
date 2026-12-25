"""What js adds to ai's Anthropic Messages and OpenAI Responses protocols. Chat completions are js.chat_completions."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace
from typing import Any, Literal

import ai
import ai.types.messages
from ai.providers.anthropic.protocol import AnthropicMessagesProtocol
from ai.providers.openai.protocol import OpenAIResponsesProtocol

from . import messages as msgs


def _field(value: Any, name: str) -> Any:
    """``value[name]``, or None where the server sent something else than an object."""
    return value.get(name) if isinstance(value, dict) else None


def _with_metadata(message: ai.messages.Message, vendor: str, change: Callable[[Any, dict], dict | None]) -> ai.messages.Message:
    """``message`` with the ``vendor`` metadata of each part as ``change`` gives it, None for as it is."""
    def changed(part: Any) -> Any:
        own = (getattr(part, "provider_metadata", None) or {}).get(vendor)
        new = own and change(part, own)
        return part.model_copy(update={"provider_metadata": {vendor: new}}) if new else part

    return message.model_copy(update={"parts": [changed(part) for part in message.parts]})


async def _anthropic_events(events: Any, redacted: list[Any]):
    """The raw stream ``events``, with the redacted thinking blocks, which ai's
    parser skips, added to ``redacted`` as events of ai's.

    llama-server omits message_start when a reply opens inside a UTF-8 character
    (an emoji); the SDK then has no message to build on and fails at the end."""
    opened = False
    async for event in events:
        if not opened and event.type != "message_start":
            from anthropic.types import RawMessageStartEvent

            yield RawMessageStartEvent.model_validate({
                "type": "message_start", "message": {
                    "id": "", "type": "message", "role": "assistant", "model": "", "content": [],
                    "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 0, "output_tokens": 0}}})
        opened = True
        if event.type == "content_block_start" and event.content_block.type == "redacted_thinking":
            block = event.content_block.model_dump(exclude_none=True)
            redacted += [ai.events.ReasoningStart(block_id=str(event.index)),
                         ai.events.ReasoningEnd(block_id=str(event.index), provider_metadata={
                             "anthropic": {"redacted_thinking": block}})]
        yield event


class AnthropicThinkingProtocol(AnthropicMessagesProtocol):
    protocol_class_id: Literal["js_anthropic_thinking"] = "js_anthropic_thinking"
    explicit_prompt_cache: bool = False

    async def stream(self, client: Any, model: ai.Model, messages: list[ai.messages.Message], **kwargs: Any):
        redacted: list[Any] = []

        @asynccontextmanager
        async def open_message(**api_kwargs: Any):
            for message in api_kwargs["messages"]:
                if isinstance(message["content"], list):
                    message["content"] = [block["signature"] if isinstance(block.get("signature"), dict) else block
                                          for block in message["content"]]
            if self.explicit_prompt_cache and (cache_control := api_kwargs.pop("cache_control", None)):
                # The breakpoint on the last non-thinking block caches tools, system and history up to it.
                for message in reversed(api_kwargs["messages"]):
                    if message["content"] and isinstance(message["content"], str):
                        message["content"] = [{"type": "text", "text": message["content"]}]
                    block = next((block for block in reversed(message["content"])
                                  if block["type"] not in ("thinking", "redacted_thinking")), None)
                    if block:
                        block["cache_control"] = cache_control
                        break
            async with client.messages.stream(**api_kwargs) as stream:
                raw = stream._raw_stream
                raw._iterator = _anthropic_events(raw._iterator, redacted)
                yield stream

        # ai's serializer drops redacted thinking but copies any signature, so the block goes as one until sending.
        sent = [_with_metadata(message, "anthropic", lambda _part, own: (block := own.get("redacted_thinking"))
                               and {"signature": block}) for message in messages]
        view = SimpleNamespace(messages=SimpleNamespace(stream=open_message))
        async with aclosing(super().stream(view, model, sent, **kwargs)) as stream:
            async for event in stream:
                for skipped in redacted:
                    yield skipped
                redacted.clear()
                if isinstance(event, ai.events.StreamEnd) and event.usage and event.usage.reasoning_tokens is None:
                    thinking = _field(_field(event.usage.raw, "output_tokens_details"), "thinking_tokens")
                    if isinstance(thinking, int) and thinking >= 0:
                        usage = event.usage.model_copy(update={"reasoning_tokens": thinking})
                        event = event.model_copy(update={"usage": usage})
                yield event


async def _responses_events(stream: Any, provider: str):
    async with stream:
        async for event in stream:
            kind = getattr(event, "type", None)
            if kind in ("response.failed", "error"):
                # ai's own error would leave out the body, param and type.
                body = event.model_dump(exclude_none=True)
                error = body if kind == "error" else _field(body.get("response"), "error")
                raise ai.ProviderAPIError(
                    _field(error, "message") or msgs.RESPONSES_STREAM_FAILED.words(), provider=provider, body=body,
                    code=_field(error, "code"), param=_field(error, "param"), error_type=_field(error, "type"))
            # ai ends the part here and then skips the finished item with its encrypted_content.
            if kind != "response.reasoning_summary_part.done":
                yield event


def _whole_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drops reasoning the server would look up by id; the SDK repeats items per summary."""
    kept: list[dict[str, Any]] = []
    for item in items:
        if item.get("type") == "reasoning":
            if item.get("encrypted_content"):
                # A proxy's secret scrubber takes the long id for a key.
                item = {key: value for key, value in item.items() if key != "id"}
            if not (item.get("encrypted_content") or item.get("content")) or item in kept[-1:]:
                continue
        kept.append(item)
    return kept


def _phase_item(part: Any, own: dict) -> dict | None:
    """A text whose item had a ``phase`` goes back as that item."""
    phase = (own.get("raw_item") or {}).get("phase")
    return phase and {"raw_item": {"type": "message", "role": "assistant", "phase": phase,
                                   "content": [{"type": "output_text", "text": part.text}]}}


class ResponsesProtocol(OpenAIResponsesProtocol):
    protocol_class_id: Literal["js_openai_responses"] = "js_openai_responses"

    def stream(self, client: Any, model: ai.Model, messages: list[ai.messages.Message], **kwargs: Any):
        async def create(**api_kwargs: Any):
            stream = await client.responses.create(**{**api_kwargs, "input": _whole_items(api_kwargs["input"])})
            return _responses_events(stream, kwargs["provider"])

        view = SimpleNamespace(responses=SimpleNamespace(create=create))
        return super().stream(view, model, [_with_metadata(message, "openai", _phase_item) for message in messages], **kwargs)
