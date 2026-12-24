"""The wire protocols of the models js reaches through a provider SDK: Anthropic thinking and redacted thinking, and a Responses stream checked as it goes. Chat completions are js.chat_completions."""

from __future__ import annotations

import uuid
from contextlib import aclosing, asynccontextmanager
from types import SimpleNamespace
from typing import Any, Literal

import ai
import ai.types.messages
from ai.providers.anthropic.protocol import AnthropicMessagesProtocol
from ai.providers.openai.protocol import OpenAIResponsesProtocol

from . import messages as msgs


def _field(obj: Any, name: str) -> Any:
    """``obj[name]`` for a dict, else the attribute (a pydantic extra is one)."""
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


class _RedactedThinkingStream:
    """Expose the native snapshot and queue redacted blocks the ai parser skips."""

    def __init__(self, stream: Any, pending: list[Any]) -> None:
        self._stream = stream
        self._pending = pending

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)

    async def __aiter__(self):
        async for event in self._stream:
            if event.type == "content_block_start" and event.content_block.type == "redacted_thinking":
                block = event.content_block.model_dump(exclude_none=True)
                self._pending.extend([
                    ai.events.ReasoningStart(block_id=str(event.index)),
                    ai.events.ReasoningEnd(block_id=str(event.index), provider_metadata={
                        "anthropic": {"redacted_thinking": block}}),
                ])
            yield event


class _OpenedRawStream:
    """The raw Anthropic events with a `message_start` ahead of them when the
    server sent none. llama-server sends it only with the first generated
    token, and holds a token back while it ends inside a UTF-8 character, so
    a reply that opens with an emoji streams without one; the SDK then has no
    message to build on and fails at the end of the reply."""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)

    async def __aiter__(self):
        opened = False
        async for event in self._raw:
            if not opened and event.type != "message_start":
                from anthropic.types import RawMessageStartEvent

                yield RawMessageStartEvent.model_validate({
                    "type": "message_start", "message": {
                        "id": "", "type": "message", "role": "assistant", "model": "", "content": [],
                        "stop_reason": None, "stop_sequence": None,
                        "usage": {"input_tokens": 0, "output_tokens": 0}}})
            opened = True
            yield event


class AnthropicThinkingProtocol(AnthropicMessagesProtocol):
    """Round-trip redacted thinking blocks and expose reported thinking tokens."""

    protocol_class_id: Literal["js_anthropic_thinking"] = "js_anthropic_thinking"
    explicit_prompt_cache: bool = False

    async def stream(self, client: Any, model: ai.Model, messages: list[ai.messages.Message], **kwargs: Any):
        redacted: dict[str, dict] = {}
        projected = []
        for message in messages:
            parts = []
            for part in message.parts:
                metadata = getattr(part, "provider_metadata", None) or {}
                block = (metadata.get("anthropic") or {}).get("redacted_thinking")
                if isinstance(part, ai.types.messages.ReasoningPart) and isinstance(block, dict):
                    # Let the SDK place the part through its normal serializer;
                    # replace this request-local marker before sending the body.
                    marker = uuid.uuid4().hex
                    redacted[marker] = block
                    part = ai.thinking("", provider_metadata={"anthropic": {"signature": marker}})
                parts.append(part)
            projected.append(message.model_copy(update={"parts": parts}))

        pending: list[Any] = []

        @asynccontextmanager
        async def open_message(**api_kwargs: Any):
            # An explicit message breakpoint covers the tools, system and history
            # prefix. CPA counts block breakpoints when enforcing its cache limit.
            cache_control = api_kwargs.pop("cache_control", None)
            if cache_control is not None and not self.explicit_prompt_cache:
                api_kwargs["extra_body"] = {
                    "cache_control": cache_control,
                    **(api_kwargs.get("extra_body") or {}),
                }
            elif cache_control is not None:
                for message in reversed(api_kwargs["messages"]):
                    content = message.get("content")
                    if isinstance(content, str) and content:
                        content = [{"type": "text", "text": content}]
                        message["content"] = content
                    if isinstance(content, list):
                        block = next((block for block in reversed(content)
                                      if block.get("type") not in {"thinking", "redacted_thinking"}), None)
                        if block is not None:
                            block["cache_control"] = cache_control
                            break
            for message in api_kwargs["messages"]:
                content = message.get("content")
                if isinstance(content, list):
                    message["content"] = [redacted.get(block.get("signature"), block)
                                          if block.get("type") == "thinking" else block for block in content]
            async with client.messages.stream(**api_kwargs) as stream:
                stream._raw_stream = _OpenedRawStream(stream._raw_stream)
                yield _RedactedThinkingStream(stream, pending)

        view = SimpleNamespace(messages=SimpleNamespace(stream=open_message))
        async with aclosing(super().stream(view, model, projected, **kwargs)) as stream:
            async for event in stream:
                for redacted_event in pending:
                    yield redacted_event
                pending.clear()
                if isinstance(event, ai.events.StreamEnd) and event.usage is not None:
                    usage = event.usage
                    details = (usage.raw or {}).get("output_tokens_details")
                    thinking = _field(details, "thinking_tokens")
                    if usage.reasoning_tokens is None and type(thinking) is int and thinking >= 0:
                        usage = usage.model_copy(update={"reasoning_tokens": thinking})
                        event = event.model_copy(update={"usage": usage})
                yield event


class _CheckedResponsesStream:
    def __init__(self, stream: Any, provider: str) -> None:
        self._stream = stream
        self._provider = provider

    async def __aiter__(self):
        async with self._stream:
            async for event in self._stream:
                kind = _field(event, "type")
                # The SDK ends the reasoning part here, and then never reads
                # the finished item, which alone holds the encrypted content.
                if kind == "response.reasoning_summary_part.done":
                    continue
                if kind in {"response.failed", "error"}:
                    error = (_field(_field(event, "response"), "error")
                             if kind == "response.failed" else event)
                    code = _field(error, "code")
                    body = event if isinstance(event, dict) else event.model_dump(exclude_none=True)
                    raise ai.ProviderAPIError(
                        _field(error, "message") or msgs.RESPONSES_STREAM_FAILED.words(),
                        provider=self._provider, body=body, code=code,
                        param=_field(error, "param"), error_type=_field(error, "type"),
                    )
                yield event


def _with_phase(message: ai.messages.Message) -> ai.messages.Message:
    """``message`` with each text whose item had a ``phase`` as that item again."""
    def item(part: Any) -> Any:
        own = (getattr(part, "provider_metadata", None) or {}).get("openai") or {}
        phase = (own.get("raw_item") or {}).get("phase")
        return part if phase is None else part.model_copy(update={"provider_metadata": {"openai": {"raw_item": {
            "type": "message", "role": "assistant", "phase": phase,
            "content": [{"type": "output_text", "text": part.text}]}}}})

    return message.model_copy(update={"parts": [item(part) for part in message.parts]})


def _whole_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``items`` without the reasoning the server would look up by id, and
    with the rest once: the SDK repeats an item for each of its summaries."""
    kept: list[dict[str, Any]] = []
    for item in items:
        if item.get("type") == "reasoning":
            if item.get("encrypted_content"):
                # A proxy's secret scrubber takes the long id for a key.
                item = {key: value for key, value in item.items() if key != "id"}
            elif not item.get("content"):
                continue
            if item in kept[-1:]:
                continue
        kept.append(item)
    return kept


class ResponsesProtocol(OpenAIResponsesProtocol):
    """Send the items of earlier replies whole, and keep stream failures
    intact before SDK event normalization."""

    protocol_class_id: Literal["js_openai_responses"] = "js_openai_responses"

    def stream(self, client: Any, model: ai.Model, messages: list[ai.messages.Message], **kwargs: Any):
        async def create(**api_kwargs: Any):
            api_kwargs["input"] = _whole_items(api_kwargs["input"])
            stream = await client.responses.create(**api_kwargs)
            return _CheckedResponsesStream(stream, kwargs["provider"])

        view = SimpleNamespace(responses=SimpleNamespace(create=create))
        return super().stream(view, model, [_with_phase(message) for message in messages], **kwargs)
