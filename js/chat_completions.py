"""OpenAI chat completions, spoken by js itself over httpx2.

What goes out is byte for byte what the openai SDK sends, its headers
included, and a failure is the `ai` error the SDK's would have become. The SDK
builds a dozen validated objects for each streamed token; js reads a few
fields of each.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import json
import marshal
import os
import ssl
import sys
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import suppress
from typing import Any

import ai
import ai.errors
import anyio
import httpcore2._ssl
import httpx2
from ai.providers import history_utils
from ai.providers.openai.protocol import (
    _FINISH_REASONS,
    _apply_common_openai_params,
    _messages_to_openai,
    _tools_to_openai,
)

from . import history_record, lazy, loading, paths
from .history_record import JS_METADATA_KEY, valid_reasoning_blocks

BASE_URL = "https://api.openai.com/v1"

# The SDK's own client settings; a call's clocks replace connect and read.
_TIMEOUT = httpx2.Timeout(timeout=600, connect=5.0)
_LIMITS = httpx2.Limits(max_connections=1000, max_keepalive_connections=100)

_TRANSPORT_ERRORS = (httpx2.RequestError, ssl.SSLError, anyio.EndOfStream)

# The fields of a reasoning block a stream sends in fragments.
_REASONING_BLOCK_STRINGS = ("thinking", "signature", "data")


class ReasoningBlocks:
    """Collects `reasoning_blocks` from a chat-completions reply: fragments
    in stream deltas joined by index like tool-call deltas, or the whole list
    on a non-streaming message."""

    def __init__(self) -> None:
        self._parts: dict[int, dict[str, Any]] = {}
        self._whole: list[dict[str, Any]] | None = None

    def observe(self, choice: dict[str, Any]) -> None:
        for fragment in (choice.get("delta") or {}).get("reasoning_blocks") or ():
            self._add(fragment)
        whole = (choice.get("message") or {}).get("reasoning_blocks")
        if isinstance(whole, list):
            self._whole = [{k: v for k, v in b.items() if k != "index"} for b in whole if isinstance(b, dict)]

    def _add(self, fragment: Any) -> None:
        if not isinstance(fragment, dict):
            return
        index = fragment.get("index", 0)
        block = self._parts.setdefault(index if isinstance(index, int) else 0, {})
        for key, value in fragment.items():
            if key == "index":
                continue
            if key in _REASONING_BLOCK_STRINGS and isinstance(value, str):
                block[key] = block.get(key, "") + value
            else:
                block.setdefault(key, value)

    @property
    def later(self) -> bool:
        """Whether the reply is past its first block."""
        return len(self._parts) > 1

    def blocks(self) -> list[dict[str, Any]] | None:
        if self._whole is not None:
            return valid_reasoning_blocks(self._whole)
        return valid_reasoning_blocks([self._parts[i] for i in sorted(self._parts)])


# The collector of the `stream_model_async` call running in this context.
reasoning_blocks_sink: contextvars.ContextVar[ReasoningBlocks | None] = contextvars.ContextVar(
    "js_reasoning_blocks_sink", default=None,
)


class _TLS:
    """httpx2's own TLS context, one for all clients: made for the first https
    connection, since that reads every CA certificate and costs more than a
    request, and again for the next one after they changed. While they cannot
    be read, as when a file is being replaced, the last context stays."""

    _made: tuple[Any, ssl.SSLContext | None] = None, None

    def __getattr__(self, name: str) -> Any:
        default = ssl.get_default_verify_paths()
        places = (os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR"), default.openssl_cafile,
                  default.openssl_capath, *httpcore2._ssl.CA_FILE_CANDIDATES)
        certificates = [(place, paths.file_stamp(place)) for place in places if place]
        if self._made[0] != certificates:
            try:
                self._made = certificates, httpx2.create_ssl_context()
            except OSError:
                if self._made[1] is None:
                    raise
        return getattr(self._made[1], name)


TLS: Any = _TLS()


def new_http_client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(timeout=_TIMEOUT, limits=_LIMITS, follow_redirects=True, verify=TLS)


@functools.cache
def _sdk_headers() -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """The headers the openai SDK adds to a request: its own ahead of the
    login's, those of $OPENAI_CUSTOM_HEADERS, and its own after the login's."""
    custom = [line.partition(":") for line in os.environ.get("OPENAI_CUSTOM_HEADERS", "").split("\n")]
    system = {"linux": "Linux", "darwin": "MacOS", "win32": "Windows", "android": "Android"}.get(sys.platform)
    if hasattr(sys, "getandroidapilevel"):
        system = "Android"
    elif system is None:
        system = next((name for name in ("FreeBSD", "OpenBSD") if sys.platform.startswith(name.lower())), "Unknown")
    machine = os.uname().machine.lower() if hasattr(os, "uname") else os.environ.get("PROCESSOR_ARCHITECTURE", "").lower()
    arch = {"arm64": "arm64", "aarch64": "arm64", "arm": "arm", "x86_64": "x64", "amd64": "other:amd64"}.get(machine)
    sdk = lazy.version("openai")
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": f"AsyncOpenAI/Python {sdk}",
        "X-Stainless-Lang": "python",
        "X-Stainless-Package-Version": sdk,
        "X-Stainless-OS": system,
        "X-Stainless-Arch": arch or ("x32" if sys.maxsize <= 2**32 else f"other:{machine}" if machine else "unknown"),
        "X-Stainless-Runtime": {"cpython": "CPython", "pypy": "PyPy"}.get(sys.implementation.name, sys.implementation.name),
        "X-Stainless-Runtime-Version": sys.version.split()[0],
    }, {name.strip(): value.strip() for name, colon, value in custom if colon}, {
        "X-Stainless-Async": "async:asyncio",
        **{name: os.environ[variable] for name, variable in (
            ("OpenAI-Organization", "OPENAI_ORG_ID"), ("OpenAI-Project", "OPENAI_PROJECT_ID")) if variable in os.environ},
    }


def _json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def _tools_json(tools: Any) -> bytes:
    """The JSON of a tool list, kept: a chat sends the same one with every
    request, and so do the workers it starts."""
    try:
        return _unpacked_json(marshal.dumps(tools))
    except ValueError:  # marshal takes no enum member, and nothing 2000 deep, as a server's schema may be
        return _json(tools)


@functools.lru_cache(4)
def _unpacked_json(packed: bytes) -> bytes:
    return _json(marshal.loads(packed))


class _Written:
    """What a turn's requests have written of its messages: the first
    ``count`` of them as ``json``, for a provider of this ``shape``, and the
    tool call and result ids in them."""

    def __init__(self, shape: tuple[bool, bool]) -> None:
        self.shape = shape
        self.count = 0
        self.json = bytearray()
        self.ids: set[tuple[str, str]] = set()


def _call_ids(messages: list[ai.messages.Message]) -> set[tuple[str, str]]:
    return {(message.role, part.tool_call_id) for message in messages for part in message.parts
            if isinstance(part, (ai.types.messages.ToolCallPart, ai.types.messages.ToolResultPart))}


class ChatProvider:
    """One login's chat-completions endpoint: the provider of the model
    `model_client.resolve_model` returns (`ai`'s ModelLike shape).

    ``reasoning_content`` sends replayed thinking under that name, which
    llama.cpp parses before it applies its chat template, and not as
    `reasoning`. ``reasoning_blocks`` is for a CLIProxyAPI route: an assistant
    message that carries Claude's thinking blocks sends them back as
    `reasoning_blocks` instead. ``sent`` is the turn's list of the messages
    the next `stream` is given a copy of."""

    name = "openai"
    sent: history_record.SentMessages | None = None

    def __init__(self, *, base_url: str | None, api_key: str | None, headers: dict[str, str],
                 http_client: httpx2.AsyncClient | None, reasoning_content: bool = False,
                 reasoning_blocks: bool = False) -> None:
        self.base_url = base_url or os.environ.get("OPENAI_BASE_URL") or BASE_URL
        self.api_key = os.environ.get("OPENAI_API_KEY") if api_key is None else api_key
        self.headers = headers
        self.http_client = http_client or new_http_client()
        self._owns_client = http_client is None
        self.reasoning_content = reasoning_content
        self.reasoning_blocks = reasoning_blocks

    async def aclose(self) -> None:
        if self._owns_client:
            await self.http_client.aclose()

    def _request(self, body: bytes, extra_headers: dict[str, Any] | None) -> httpx2.Request:
        before, custom, after = _sdk_headers()
        auth = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        if self.api_key == "" or "authorization" in map(str.lower, self.headers):
            custom = {name: value for name, value in custom.items() if name.lower() != "authorization"}
        headers = {name.lower(): (name.lower(), value) for name, value in (*auth.items(), *before.items(), *{
            **custom, **self.headers, **after, "x-stainless-retry-count": "0", "x-stainless-read-timeout": "600",
            **(extra_headers or {})}.items())}
        if self.api_key is None and "authorization" not in headers:
            # As the SDK says it; `provider_errors` knows the words.
            raise TypeError("Could not resolve authentication method")
        if self.headers:
            # Each name goes out once, the login's value over the SDK's and the key over both.
            headers.update((name.lower(), (name, value)) for name, value in {**self.headers, **auth}.items())
        base, mark, query = self.base_url.partition("?")
        client = self.http_client
        # `client.build_request`, which merges these headers one at a time.
        return httpx2.Request(
            "POST", f"{base.rstrip('/')}/chat/completions{mark}{query}", cookies=client.cookies, content=body,
            headers=[*(sent for sent in client.headers.raw if sent[0].decode().lower() not in headers), *headers.values()],
            extensions={"timeout": _TIMEOUT.as_dict()})

    async def _body(self, model_id: str, messages: list[ai.messages.Message],
                    tools: Sequence[ai.types.tools.Tool] | None, params: Any) -> bytes:
        """The request's JSON, its fields in the order the SDK writes them."""
        fields: dict[str, Any] = {}
        if params is not None:
            _apply_common_openai_params(fields, params, provider=self.name, responses=False)
        extra = fields.pop("extra_body", None) or {}
        fields["stream_options"] = {"include_usage": True}
        if tools:
            fields["tools"] = _tools_to_openai(tools)
        head = {"model": model_id, "stream": True}
        if "service_tier" in fields:
            head["service_tier"] = fields.pop("service_tier")
        body = {**head, "messages": None, **{name: fields[name] for name in sorted(fields)}, **extra}
        written = [(name, b"[%b]" % await self._written(messages) if name == "messages" and value is None
                    else _tools_json(value) if name == "tools" else _json(value)) for name, value in body.items()]
        return b"{%b}" % b",".join(b"%b:%b" % (_json(name), value) for name, value in written)

    async def _written(self, messages: list[ai.messages.Message]) -> bytes:
        """The entries of ``messages`` as JSON, a comma between two.

        Of a turn's `history_record.SentMessages`, what an earlier request
        wrote is kept and not converted again: all before the newest user or
        assistant message. That one closes the tool calls ahead of it, so no
        later message changes how they are sent."""
        sent = self.sent
        if sent is None:
            return await self._entries(messages)
        shape = self.reasoning_content, self.reasoning_blocks
        if sent.written is None or sent.written.shape != shape:
            sent.written = _Written(shape)
        kept = sent.written
        end = next((at for at in range(len(messages) - 1, kept.count, -1)
                    if messages[at].role in ("user", "assistant")), kept.count)
        closed, open_ = messages[kept.count:end], messages[end:]
        closed_ids, open_ids = _call_ids(closed), _call_ids(open_)
        if closed_ids & open_ids or not kept.ids.isdisjoint(closed_ids | open_ids):
            return await self._entries(messages)  # refuses the repeated id
        if closed:
            entries = await self._entries(closed)
            kept.json += b"," + entries if kept.json and entries else entries
            kept.ids |= closed_ids
            kept.count = end
        return b",".join(filter(None, (kept.json, await self._entries(open_))))

    async def _entries(self, messages: list[ai.messages.Message]) -> bytes:
        with loading.growing():
            entries = await _messages_to_openai(messages)
            if self.reasoning_content:
                self._name_reasoning(entries, messages)
            # Loaded for a long chat (`session_store.records`), it writes the bytes of `_json` at half the work.
            if fast := sys.modules.get("pydantic_core"):
                with suppress(ValueError):
                    return fast.to_json(entries)[1:-1]
            return _json(entries)[1:-1]

    def _name_reasoning(self, entries: list[dict[str, Any]], messages: list[ai.messages.Message]) -> None:
        # Each assistant message the history keeps is one assistant entry, in
        # order, so the n-th entry is the n-th message.
        assistants = [entry for entry in entries if entry["role"] == "assistant"]
        stored: list[list[dict[str, Any]] | None] = []
        if self.reasoning_blocks:
            kept, _issues = history_utils.drop_internal(messages)
            stored = [stored_reasoning_blocks(m) for m in kept if m.role == "assistant"]
        if len(stored) != len(assistants):
            stored = [None] * len(assistants)
        for entry, blocks in zip(assistants, stored, strict=True):
            if blocks is not None:
                entry["reasoning_blocks"] = blocks
                entry.pop("reasoning", None)
            elif "reasoning" in entry:
                entry["reasoning_content"] = entry.pop("reasoning")

    async def stream(self, model: Any, messages: list[ai.messages.Message], *,
                     tools: Sequence[ai.types.tools.Tool] | None = None, output_type: Any = None,
                     params: Any = None) -> AsyncGenerator[ai.events.Event]:
        headers = getattr(params, "extra_headers", None)
        request = self._request(await self._body(model.id, messages, tools, params), headers)
        # httpx2 lays a login in the URL over the header; a login with headers of its own sends what they or its key say.
        named = self.headers and (self.api_key or "authorization" in map(str.lower, self.headers))
        try:
            response = await self.http_client.send(
                request, stream=True, auth=httpx2.Auth() if named else httpx2.USE_CLIENT_DEFAULT)
        except _TRANSPORT_ERRORS as exc:
            raise self._lost(exc) from exc
        try:
            if not response.is_success:
                await response.aread()
                raise self._refused(response, model.id)
            yield ai.events.StreamStart()
            chunks = self._chunks(response, model.id)
            try:
                async for event in _reply_events(chunks, reasoning_blocks_sink.get() if self.reasoning_content else None):
                    yield event
            finally:
                await chunks.aclose()
        finally:
            await response.aclose()

    async def _chunks(self, response: httpx2.Response, model_id: str) -> AsyncGenerator[dict[str, Any]]:
        """The JSON of each event of the reply, up to `[DONE]`."""
        body = response.aiter_bytes()
        events = _event_data(body)
        try:
            async for data in events:
                if data.startswith("[DONE]"):
                    # The rest of the body has to be read for the connection to serve the
                    # next request. The reply is whole, whatever is wrong with the rest.
                    with suppress(Exception):
                        async with asyncio.timeout(0.1):
                            async for _rest in body:
                                pass
                    return
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError as exc:
                    raise ai.ProviderResponseError(str(exc), provider=self.name) from exc
                if error := chunk.get("error"):
                    message = error.get("message") if isinstance(error, dict) else None
                    if not (message and isinstance(message, str)):
                        message = "An error occurred during streaming"
                    raise self._failure(message, error, model_id)
                yield chunk
        except _TRANSPORT_ERRORS as exc:
            raise self._lost(exc) from exc
        finally:
            await events.aclose()

    def _lost(self, exc: Exception) -> ai.ProviderAPIError:
        if isinstance(exc, httpx2.TimeoutException):
            return ai.ProviderTimeoutError("Request timed out.", provider=self.name)
        return ai.ProviderConnectionError("Connection error.", provider=self.name)

    def _refused(self, response: httpx2.Response, model_id: str) -> ai.ProviderAPIError:
        message, body = f"Error code: {response.status_code}", response.text.strip()
        with suppress(ValueError, RecursionError):
            body = json.loads(body)
        if isinstance(body, dict):
            body = body.get("error", body)
            if isinstance(body, dict) and isinstance(body.get("message"), str) and body["message"]:
                message += f" - {body['message']}"
        return self._failure(message, body, model_id, response)

    def _failure(self, message: str, body: Any, model_id: str,
                 response: httpx2.Response | None = None) -> ai.ProviderAPIError:
        """The `ai` error for a refused request (``response``) or an error
        event in the stream."""
        said = body if isinstance(body, dict) else {}
        code = None if said.get("code") is None else str(said["code"])
        fields = {"provider": self.name, "body": body, "code": code, "param": said.get("param"),
                  "error_type": said.get("type")}
        status = None
        if response is not None:
            status = response.status_code
            # The error outlives the call and may be shown: it keeps no key.
            for hop in (*response.history, response):
                for name in ("api-key", "authorization", "x-amz-security-token"):
                    hop.request.headers.pop(name, None)
            fields["request_id"] = response.headers.get("x-request-id")
            fields["http_context"] = ai.errors.HTTPErrorContext(status, request=response.request, response=response)
        if code == "rate_limit_exceeded":
            return ai.ProviderRateLimitError(message, **fields)
        if status == 404:
            return ai.ProviderModelNotFoundError(message, model_id=model_id, **fields)
        if status is not None:
            return ai.errors.http_status_to_provider_status_error_class(status)(message, **fields)
        if code == "invalid_api_key":
            return ai.ProviderAuthenticationError(message, **fields)
        if said.get("type") == "invalid_request_error":
            return ai.ProviderBadRequestError(message, **fields)
        return ai.ProviderInternalServerError(message, **fields)


def stored_reasoning_blocks(message: ai.messages.Message) -> list[dict[str, Any]] | None:
    metadata = getattr(message, "provider_metadata", None) or {}
    return valid_reasoning_blocks((metadata.get(JS_METADATA_KEY) or {}).get("reasoning_blocks"))


async def _event_data(body: AsyncIterator[bytes]) -> AsyncGenerator[str]:
    """The `data` of each server-sent event in ``body``. js reads no other field."""
    part: list[bytes] = []  # a line whose end has not come yet
    data: list[str] = []
    halved = False  # the last line ended in \r, which may be half of a \r\n
    async for received in body:
        if halved and received:
            halved = False
            received = received.removeprefix(b"\n")
        part.append(received)
        if b"\n" not in received and b"\r" not in received:
            continue
        # bytes.splitlines, unlike str's, ends a line only where the format does.
        whole = b"".join(part)
        lines = whole.splitlines()
        halved = whole.endswith(b"\r")
        part = [] if halved or whole.endswith(b"\n") else [lines.pop()]
        for line in lines:
            if line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" ").decode())
            elif data and not line:
                yield "\n".join(data)
                data = []


def _typed_content(content: list[Any]) -> tuple[str, str]:
    """The text and the thinking of a `content` sent as a list of typed
    chunks (Mistral reasoning: `[{"type": "thinking", "thinking": [...]},
    {"type": "text", ...}]`)."""
    def texts(parts: Any) -> str:
        if isinstance(parts, str):
            return parts
        return "".join(p.get("text") or "" for p in parts or () if isinstance(p, dict) and p.get("type") == "text")

    thinking = "".join(texts(p.get("thinking")) for p in content if isinstance(p, dict) and p.get("type") == "thinking")
    return texts(content), thinking


def _without_none(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_none(v) for k, v in value.items() if v is not None}
    return value


def _usage(sent: dict[str, Any]) -> ai.types.usage.Usage:
    completion, prompt = sent.get("completion_tokens_details"), sent.get("prompt_tokens_details")
    return ai.types.usage.Usage(
        input_tokens=sent.get("prompt_tokens") or 0,
        output_tokens=sent.get("completion_tokens") or 0,
        reasoning_tokens=completion.get("reasoning_tokens") if isinstance(completion, dict) else None,
        cache_read_tokens=prompt.get("cached_tokens") if isinstance(prompt, dict) else None,
        raw=_without_none(sent),
    )


async def _reply_events(chunks: AsyncIterator[dict[str, Any]],
                        blocks: ReasoningBlocks | None) -> AsyncGenerator[ai.events.Event]:
    """The reply as `ai` events, its thinking blocks shown to ``blocks``. One that never named its finish reason has no
    `StreamEnd`, which `ai.models.Stream` reports as an incomplete response."""
    events = ai.events
    text_open = reasoning_open = False
    calls: dict[Any, dict[str, Any]] = {}
    usage = finish = response_id = response_model = None
    async for chunk in chunks:
        response_id = chunk.get("id") or response_id
        response_model = chunk.get("model") or response_model
        if chunk.get("usage") is not None:
            usage = _usage(chunk["usage"])
        if not chunk.get("choices"):
            continue
        choice = chunk["choices"][0]
        if blocks is not None:
            blocks.observe(choice)
        delta = choice.get("delta") or {}
        text, thinking = delta.get("content"), delta.get("reasoning") or delta.get("reasoning_content")
        if isinstance(text, list):
            text, typed = _typed_content(text)
            if typed and not delta.get("reasoning"):
                thinking = (thinking or "") + typed
        if thinking:
            if not reasoning_open:
                reasoning_open = True
                yield events.ReasoningStart(block_id="reasoning")
            yield events.ReasoningDelta(chunk=thinking, block_id="reasoning")
        if text:
            if reasoning_open:
                reasoning_open = False
                yield events.ReasoningEnd(block_id="reasoning")
            if not text_open:
                text_open = True
                yield events.TextStart(block_id="text")
            yield events.TextDelta(chunk=text, block_id="text")
        for sent in delta.get("tool_calls") or ():
            call = calls.setdefault(sent.get("index"), {"id": None, "name": "", "open": None})
            call["id"] = sent.get("id") or call["id"]
            function = sent.get("function") or {}
            call["name"] = function.get("name") or call["name"]
            if function.get("arguments") and call["id"]:
                if not call["open"]:
                    call["open"] = True
                    yield events.ToolStart(tool_call_id=call["id"], tool_name=call["name"])
                yield events.ToolDelta(chunk=function["arguments"], tool_call_id=call["id"])
        if choice.get("finish_reason") is not None:
            finish = choice["finish_reason"]
            if reasoning_open:
                reasoning_open = False
                yield events.ReasoningEnd(block_id="reasoning")
            if text_open:
                text_open = False
                yield events.TextEnd(block_id="text")
            for call in calls.values():
                if call["open"] is None and call["id"] and finish != "length":
                    # A tool that takes nothing: some servers send "" for its arguments.
                    call["open"] = True
                    yield events.ToolStart(tool_call_id=call["id"], tool_name=call["name"])
                    yield events.ToolDelta(chunk="{}", tool_call_id=call["id"])
                if call["open"]:
                    call["open"] = False
                    yield events.ToolEnd(tool_call_id=call["id"], tool_call=ai.types.messages.DUMMY_TOOL_CALL)
    if finish is None:
        return
    reason = _FINISH_REASONS.get(finish, "other")
    yield events.StreamEnd(
        usage=usage, finish_reason=reason, response_id=response_id, response_model=response_model,
        provider_metadata={"openai": {"finish_reason": finish}} if reason == "other" else None)
