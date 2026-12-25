"""The model I/O boundary over the Vercel AI Python SDK (`ai`).

It resolves a route to an SDK model and streams a request, adapting the SDK's
part-based stream to the records js keeps. Modules that only need the SDK's
types (messages, tools, errors) import `ai` themselves.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import importlib
import sys
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import ai
import ai.models
import ai.types.messages
import ai.types.tools
import ai.types.usage
from ai.models.core import params as ai_params
from ai.providers.anthropic.provider import AnthropicCompatibleProvider
from ai.providers.openai.provider import OpenAICompatibleProvider

from . import (
    chat_completions,
    context_budget,
    debug_trace,
    history_record,
    model_roles,
    owning_loop,
    paranoid,
    provider_errors,
    providers,
    reasoning,
    request_params,
    retry,
    routing,
    run_cap,
    stream_protocols,
    stream_transport,
    tool_result_messages,
    usage as usage_mod,
)
from .reasoning import is_narration, narrates
from .sampling import Sampling


@dataclass(frozen=True)
class ModelToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ModelStreamResult:
    text: str
    tool_calls: list[ModelToolCall]
    reasoning: str
    usage: ai.types.usage.Usage | None
    finish_reason: str  # "tool_calls" when tool_calls is non-empty, otherwise "stop"; incomplete streams use "incomplete:<reason>".
    assistant_message: ai.messages.Message
    # From the request being sent: when the first token of any kind came,
    # text, reasoning or a tool call (None when none did), and the end of the reply.
    first_token_s: float | None = None
    elapsed_s: float = 0.0
    # `_Pieces.written`, which `stats.rate` makes tokens a second of.
    written: tuple[float, float] | None = None
    provider_metadata: dict[str, Any] | None = None
    incomplete_reason: str | None = None
    # Claude's thinking blocks as CLIProxyAPI returns them on the OpenAI wire
    # (`reasoning_blocks`), whole and in order; None when the reply had none.
    reasoning_blocks: list[dict[str, Any]] | None = None


# Headers the request body decides; a configured one is dropped before the
# SDK sees it.
_FRAMING_HEADERS = frozenset({"content-type", "content-length", "transfer-encoding", "host"})


def _without_framing(headers: dict[str, str] | None) -> dict[str, str]:
    return {k: v for k, v in (headers or {}).items() if k.lower() not in _FRAMING_HEADERS}


def with_extra_headers(
    headers: dict[str, str] | None, extra: dict[str, str] | None,
) -> dict[str, str]:
    """``headers`` with ``extra`` laid on top. A name in both (compared
    without case, as HTTP does) takes ``extra``'s value."""
    merged = dict(headers or {})
    for name, value in (extra or {}).items():
        for existing in [key for key in merged if key.lower() == name.lower()]:
            del merged[existing]
        merged[name] = value
    return merged


def turn_headers(headers: dict[str, str] | None, cfg: Any) -> dict[str, str]:
    """The headers a turn's model request sends: the login's ``headers``,
    then ``cfg``'s EXTRA_HEADERS, then the secret-scrub header."""
    merged = with_extra_headers(headers, getattr(cfg, "extra_headers", None))
    return with_extra_headers(merged, paranoid.wire_headers())


_model_factory: contextvars.ContextVar[Callable[..., ai.Model] | None] = contextvars.ContextVar(
    "js_model_factory", default=None,
)


@contextmanager
def using_model_factory(factory: Callable[..., ai.Model]) -> Iterator[None]:
    """Build streamed models with ``factory`` in this scope and its child tasks.

    The factory takes the same arguments as ``resolve_model``: positional
    ``model_id`` and keyword provider id, base URL, API key and headers.
    Each call transfers a model to js, which closes its provider after streaming.
    Turns and summary compaction share this scope; nested scopes restore it.
    """
    token = _model_factory.set(factory)
    try:
        yield
    finally:
        _model_factory.reset(token)


def resolve_model(
    model_id: str,
    *,
    provider_id: str | None,
    provider_base_url: str | None,
    provider_api_key: str | None,
    provider_headers: dict[str, str] | None = None,
    request_defaults: dict[str, str] | None = None,
) -> ai.models.ModelLike:
    """Return a model, optionally bound to an explicit js provider.

    ``provider_id`` is a user-facing js id; `routing.resolve_wire` translates
    it to the SDK and protocol, and the model id is passed through verbatim.
    With no provider, an explicit base URL is a deliberate endpoint choice:
    an anonymous OpenAI-compatible endpoint on chat completions, like every
    custom base. `ai.get_model` takes neither a base URL nor a key and would
    route a bare id to the Vercel gateway.
    """
    wire = routing.resolve_wire(provider_id, base_url=provider_base_url)
    if provider_id is None and not provider_base_url:
        # With neither a provider nor a base URL, riding the SDK's own env keys
        # (AI_GATEWAY_API_KEY, OPENAI_API_KEY, ...) is exactly the env-farming
        # the login gate forbids: fail with the same actionable not-logged-in
        # message instead.
        raise routing.ProviderNotLoggedInError(routing.unconfigured_model_message(model_id))
    # No client-side allowlist gate: ``allowed_models`` is a curated hint used to
    # filter noisy /models listings, NOT an authority on what the endpoint serves.
    # It goes stale the moment a provider ships a new id (e.g. opencode-go's
    # glm-5.2), so refusing here only blocks a model the server happily answers.
    # Let the request through; the provider is the one source of truth and will
    # 400 with its own message if the id is genuinely unknown.
    if wire.provider is not None:
        providers.assert_endpoint_configured(wire.provider, provider_base_url)

    # Folds names that differ only in case: the last one is sent.
    headers = _without_framing(with_extra_headers(None, provider_headers))
    route_headers = tuple(sorted((name.lower(), value) for name, value in headers.items()))
    client_key = wire.sdk, wire.provider_id, provider_base_url, provider_api_key, route_headers
    client = _shared_http_client(client_key)
    headers = _without_framing(with_extra_headers(request_defaults, headers))
    api_key = providers.sdk_api_key(wire.sdk, wire.provider, provider_api_key)
    if wire.chat_completions:
        return SimpleNamespace(id=model_id, provider=chat_completions.ChatProvider(
            base_url=provider_base_url, api_key=api_key, headers=headers, http_client=client,
            reasoning_content=wire.reasoning_content,
            # Only a CLIProxyAPI route sends `reasoning_blocks`: its plugin
            # takes them; a direct endpoint would not know the field.
            reasoning_blocks=wire.reasoning_content and wire.transport == "cliproxyapi"))
    protocol = None
    if wire.sdk == "anthropic":
        protocol = stream_protocols.AnthropicThinkingProtocol(explicit_prompt_cache=wire.provider_id != "anthropic")
    elif wire.responses:
        protocol = stream_protocols.ResponsesProtocol()
    settings = {"base_url": provider_base_url, "api_key": api_key, "headers": headers or None, "protocol": protocol}
    provider = providers.sdk_provider(wire.sdk, client=client, **settings)
    if not provider.api_key and client is not None:
        # ai streams from a provider with no key only through an SDK client the
        # caller hands it. A keyless route (llama-server, a local proxy) is
        # deliberate: hand it the SDK client it built on the shared HTTP client,
        # which js closes, as before, with the loop's other clients.
        provider = ai.get_provider(wire.sdk, client=provider.sdk_client, **settings)
    return ai.Model(id=model_id, provider=provider)


# Each event loop reuses HTTP connections and cookies within a login route.
# The route includes credential headers for logins that authenticate via headers.
# Request hooks remain local to the call (stream_transport.own_responses).
_HttpClientKey = tuple[str, str | None, str | None, str | None, tuple[tuple[str, str], ...]]
_shared_clients: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[_HttpClientKey, Any]
] = weakref.WeakKeyDictionary()


def _shared_http_client(key: _HttpClientKey) -> Any:
    """Return the running loop's HTTP client for the login route."""
    sdk = key[0]
    if sdk not in ("openai", "anthropic"):
        return None
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None
    # A loop that was closed without `close_shared_http_clients` is let go
    # here: its clients' connections hold it, so the weak key alone never does.
    for closed in [known for known in _shared_clients if known.is_closed()]:
        _shared_clients.pop(closed, None)
    clients = _shared_clients.setdefault(loop, {})
    client = clients.get(key)
    if client is None or client.is_closed:
        # The openai SDK's own client is this one: it is not imported for it.
        client = clients[key] = (chat_completions.new_http_client() if sdk == "openai"
                                 else importlib.import_module(sdk).DefaultAsyncHttpxClient(verify=chat_completions.TLS))
    return client


async def close_shared_http_clients() -> None:
    """Close the running loop's shared HTTP clients."""
    for client in _shared_clients.pop(asyncio.get_running_loop(), {}).values():
        with contextlib.suppress(Exception):
            await client.aclose()


def tool_specs_to_ai_tools(specs: list[dict]) -> list[ai.types.tools.Tool]:
    """Convert OpenAI-shaped tool schemas to ``ai.types.tools.Tool``.

    ``specs`` come from the harness registry's ``openai_specs()`` and have
    shape ``{"type": "function", "function": {"name": ..., "description": ...,
    "parameters": ...}}``.
    """
    return [
        ai.types.tools.Tool(kind="function", name=fn["name"], spec=ai.types.tools.ToolSpec(
            description=fn.get("description") or "",
            params=fn.get("parameters") or {"type": "object"},
        ))
        for fn in (spec["function"] for spec in specs)
    ]


def _own_headers(model: ai.Model, sdk_client: Any) -> dict[str, str]:
    """The headers a request to ``model`` goes out with over the SDK's own:
    the login's and EXTRA_HEADERS replace the SDK's defaults under any
    spelling, then the SDK's auth header from the login's key replaces any
    configured one. Each name goes out once. js.chat_completions lays its own."""
    headers = {} if sdk_client is None else dict(getattr(model.provider, "headers", None) or {})
    if not headers:
        return {}
    return with_extra_headers(headers, {
        name: value for name, value in dict(getattr(sdk_client, "auth_headers", None) or {}).items() if value})


def _sdk_client(model: ai.Model) -> Any:
    """The OpenAI or Anthropic SDK client of ``model``'s provider, built on
    first use; None for any other provider. Building the first one in a
    process imports the provider SDK, about a second of blocking work."""
    if (not isinstance(model.provider, chat_completions.ChatProvider)  # the others import both SDK adapters
            and isinstance(model.provider, (OpenAICompatibleProvider, AnthropicCompatibleProvider))):
        return model.provider.sdk_client
    return None


def _http_client(model: ai.Model) -> Any:
    """The provider's HTTP client when it exposes per-request event hooks."""
    if isinstance(model.provider, chat_completions.ChatProvider):
        return model.provider.http_client
    return getattr(_sdk_client(model), "_client", None)


@asynccontextmanager
async def _open_stream(
    *,
    model: ai.Model,
    messages: list[ai.messages.Message],
    tools: Sequence[ai.types.tools.Tool] | None,
    params: ai_params.InferenceRequestParams | None = None,
    on_request: Callable[[], None] | None = None,
    on_bytes: Callable[[float], None] | None = None,
    connect_timeout: float | None = None,
    call: stream_transport.NetCall | None = None,
) -> AsyncIterator[ai.models.Stream]:
    """Open an SDK stream through one js-owned, patchable boundary.

    ai 0.4 removed the public ``executor=`` argument from :func:`ai.stream`.
    Keeping the test seam here lets offline tests supply a public
    :class:`ai.models.Stream` without reaching into SDK internals.

    ``on_request`` is called as each HTTP request is sent and ``on_bytes`` for
    each response body chunk the transport reads. Each request's handshake is bounded by
    ``connect_timeout`` (None: no limit) and its reads by nothing: the
    first-byte and idle clocks of `_stream_async` bound those silences.
    ``call`` hears of the handshake and the response bytes.
    The OpenAI and Anthropic SDK clients retry nothing themselves: every retry
    runs under js's budget (js/retry.py).
    """
    async with AsyncExitStack() as cleanup:
        sdk_client = _sdk_client(model)
        if sdk_client is not None:
            sdk_client.max_retries = 0
        if sdk_client is not None and model.provider.api_key == "":
            sdk = "openai" if isinstance(model.provider, OpenAICompatibleProvider) else "anthropic"
            params = params or ai_params.InferenceRequestParams()
            extra_headers = params.extra_headers or {}
            omissions = providers.sdk_keyless_headers(sdk, (*model.provider.headers, *extra_headers))
            if omissions:
                params = replace(params, extra_headers={**extra_headers, **omissions})
        http_client = _http_client(model)
        if http_client is not None:
            await cleanup.enter_async_context(stream_transport.own_responses(
                http_client, call,
                on_request=on_request, on_bytes=on_bytes,
                timeout={"connect": connect_timeout, "read": None},
                request_hooks=(stream_transport.stay_home((sdk_client or model.provider).base_url,
                                                          _own_headers(model, sdk_client)),),
            ))
        if isinstance(model.provider, chat_completions.ChatProvider) and isinstance(messages, history_record.SentMessages):
            model.provider.sent = messages
        # `ai.stream` without its telemetry, which nobody listens to.
        async with ai.models.Stream(model.provider.stream(model, list(messages), tools=tools, params=params)) as stream:
            yield stream


# The response events that carry model output.
_OUTPUT_EVENTS = (ai.events.TextDelta, ai.events.ReasoningDelta, ai.events.ToolDelta)
# Fewer tokens, or a shorter time between the first and the last, say more about the network than the model.
_WRITTEN_TOKENS_MIN, _WRITTEN_S_MIN = 10, 0.2


class _Pieces:
    """When the pieces of a reply came: the opening of each thought and tool
    call, and each delta, at the time its bytes were read."""

    def __init__(self) -> None:
        self.start = self.read_at = time.perf_counter()
        self.first: float | None = None
        self.token: float | None = None
        self._last = self._waited = self._waited_to_last = 0.0
        self._chars = self._first_chars = 0
        self._thought_at = 0.0
        self._thought = self._answered = False
        # The Anthropic SDK's stream, which keeps what the reply's start said.
        self.reply: Any = None

    def read(self, waited: float) -> None:
        """Bytes came, for which js waited ``waited`` seconds."""
        self.read_at = time.perf_counter()
        self._waited += waited
        self._answered = True

    def came(self, event: Any) -> None:
        output = isinstance(event, _OUTPUT_EVENTS)
        if output or isinstance(event, ai.events.ToolStart):
            if self.token is None:
                self.token = self.read_at
        elif isinstance(event, ai.events.ReasoningStart):
            self._thought_at = self.read_at
        else:
            if isinstance(event, ai.events.ReasoningEnd) and self.read_at > self._thought_at:
                self._thought = True
            return
        if self.first is None:
            self.first, self._waited = self.read_at, 0.0
        self._last, self._waited_to_last = self.read_at, self._waited
        if output:
            self._chars += len(event.chunk)
            if self.read_at == self.first:
                self._first_chars += len(event.chunk)

    def written(self, usage: Any) -> tuple[float, float] | None:
        """The output tokens that came after the first piece, and the seconds
        they took; None when that is not the speed of the model. The first
        piece was written before it came, and so was a thought no piece of
        which was seen. A reply js hardly waited for had been held back."""
        counted = context_budget.usage_from_provider(usage)
        tokens = counted.output_tokens - (0 if self._thought else counted.reasoning_tokens)
        seconds = self._last - (self.first or 0.0)
        if (not self._chars or tokens < _WRITTEN_TOKENS_MIN or seconds < _WRITTEN_S_MIN
                or self._waited_to_last < seconds / 2):
            return None
        return tokens * (self._chars - self._first_chars) / self._chars, seconds

    def charged(self, error: BaseException | None) -> bool:
        """Whether the provider charges the reply ``error`` ended: it had
        begun, if only with a thought it shows nothing of, and what came was
        no refusal."""
        return self.first is not None or self._answered and (
            not isinstance(error, Exception)
            or isinstance(error, (ai.ProviderConnectionError, ai.ProviderIncompleteResponseError)))

    def prompt(self) -> ai.types.usage.Usage | None:
        """The prompt's tokens, which Anthropic says as the reply starts."""
        try:
            said = self.reply.current_message_snapshot.usage
        except (AttributeError, AssertionError):  # it did not start, or is another provider's
            return None
        read = said.cache_read_input_tokens or 0
        return ai.types.usage.Usage(input_tokens=said.input_tokens + read, cache_read_tokens=read,
                                    cache_write_tokens=said.cache_creation_input_tokens,
                                    raw=said.model_dump(exclude_none=True))


def _keep_reply(messages: Any, pieces: _Pieces) -> None:
    """Put the stream the Anthropic SDK's ``messages`` opens in ``pieces``: `ai`
    passes on what its start said only at the reply's end."""
    opened = messages.stream

    @asynccontextmanager
    async def stream(**request: Any) -> AsyncIterator[Any]:
        async with opened(**request) as pieces.reply:
            yield pieces.reply

    messages.stream = stream


async def _stream_async(
    model: ai.Model,
    messages: list[ai.messages.Message],
    tools: list[ai.types.tools.Tool] | None,
    params: ai_params.InferenceRequestParams | None,
    on_text: Callable[[str], Awaitable[None] | None],
    on_reasoning: Callable[[str], None] | None,
    limits: retry.StreamLimits,
    call: stream_transport.NetCall | None,
    pieces: _Pieces,
) -> ModelStreamResult:
    stream_provider_metadata: dict[str, Any] | None = None
    finish_reason: str | None = None
    provider = getattr(model.provider, "name", None)
    loop = asyncio.get_running_loop()
    # Two clocks share one deadline. From the request being sent to the first
    # response body byte it is FIRST_BYTE_TIMEOUT (the prefill runs here);
    # from that byte on, STREAM_IDLE_TIMEOUT, moved forward on every byte (on
    # every event where js sees no bytes). The SDK's own setup before the request (its first request
    # in a process imports the SDK) is on neither. For a provider whose
    # requests js does not see, the first clock starts at once and the first
    # event is the first byte.
    sees_request = _http_client(model) is not None
    deadline = asyncio.timeout(None)
    waiting = stream_transport.FirstByteWait()
    first_byte = False
    # The text of each reasoning block. Only the end of a Claude block tells
    # whether it is narration, which so far followed a block of reasoning: the
    # first shows as it comes, a later one once it is whole. Over chat
    # completions that is when the reply is (`stream_model_async`).
    thoughts: dict[str, list[str]] = {}
    claude = _sdk_client(model) is not None and isinstance(model.provider, AnthropicCompatibleProvider)
    collected = chat_completions.reasoning_blocks_sink.get()
    if claude:
        _keep_reply(model.provider.sdk_client.messages, pieces)

    def sent() -> None:
        if first_byte:
            return
        pieces.start = time.perf_counter()
        if limits.first_byte is not None and not deadline.expired():
            deadline.reschedule(loop.time() + limits.first_byte)
        waiting.start()

    def alive(waited: float) -> None:
        nonlocal first_byte
        pieces.read(waited)
        if not first_byte:
            first_byte = True
            waiting.end()
        idle_from_now()

    def idle_from_now() -> None:
        if not deadline.expired():
            deadline.reschedule(None if limits.idle is None else loop.time() + limits.idle)

    async def tell(text: str) -> None:
        # The caller may have to wait with it, and that is not the provider's time.
        waits = on_text(text)
        if waits is not None:
            if not deadline.expired():
                deadline.reschedule(None)
            await waits
            idle_from_now()

    try:
        async with deadline:
            if not sees_request:
                sent()
            async with _open_stream(model=model, messages=messages, tools=tools, params=params,
                                    on_request=sent, on_bytes=alive, connect_timeout=limits.connect,
                                    call=call) as stream:
                async for event in stream:
                    # A transport js sees marks each byte itself; an event
                    # before the first (a stream start on the headers) is not one.
                    output_event = isinstance(event, _OUTPUT_EVENTS)
                    if not sees_request or (output_event and not first_byte):
                        alive(time.perf_counter() - pieces.read_at)
                    pieces.came(event)
                    if output_event and call is not None:
                        # For a transport that cannot report its handshake.
                        call.connected()
                    event_metadata = getattr(event, "provider_metadata", None)
                    if isinstance(event_metadata, dict):
                        stream_provider_metadata = event_metadata
                    if isinstance(event, ai.events.TextDelta):
                        await tell(event.chunk)
                    elif isinstance(event, ai.events.ReasoningDelta):
                        thoughts.setdefault(event.block_id, []).append(event.chunk)
                        if on_reasoning is not None and not (len(thoughts) > 1 if claude else collected and collected.later):
                            on_reasoning(event.chunk)
                    elif isinstance(event, ai.events.ReasoningEnd) and event.block_id in thoughts:
                        whole = "".join(thoughts[event.block_id])
                        if narrates(event.provider_metadata):
                            await tell(whole)
                        elif on_reasoning is not None and len(thoughts) > 1 and claude:
                            on_reasoning(whole)
                    elif isinstance(event, ai.events.StreamEnd):
                        finish_reason = event.finish_reason
    except Exception as exc:
        # The expired deadline cancelled the read; asyncio.timeout reports that
        # as TimeoutError, and an SDK may have wrapped it on the way out.
        if deadline.expired():
            if first_byte:
                raise provider_errors.StreamIdleError(limits.idle, provider=provider) from exc
            raise provider_errors.FirstByteTimeoutError(limits.first_byte, provider=provider) from exc
        failure = provider_errors.request_failure(exc, provider=provider, limits=limits, model_id=model.id)
        if failure is exc:
            raise
        raise failure from exc
    finally:
        waiting.end()
    elapsed_s = time.perf_counter() - pieces.start

    text = reasoning = ""
    for part in stream.message.parts:
        thought = isinstance(part, ai.types.messages.ReasoningPart)
        if thought and not narrates(part.provider_metadata):
            reasoning += part.text
        elif thought or isinstance(part, ai.types.messages.TextPart):
            text += part.text
    provider_metadata = (
        getattr(stream.message, "provider_metadata", None)
        or stream_provider_metadata
    )
    incomplete_reason = provider_errors.incomplete_reason_from_metadata(provider_metadata) or {
        provider_errors.OUTPUT_CAP_FINISH: "max_output_tokens", "content_filter": "content_filter"}.get(finish_reason)
    tool_calls = [
        ModelToolCall(
            id=part.tool_call_id,
            name=part.tool_name,
            arguments=part.tool_args,
        )
        for part in stream.message.tool_calls
    ]
    finish = f"incomplete:{incomplete_reason}" if incomplete_reason else ("tool_calls" if tool_calls else "stop")
    return ModelStreamResult(
        text=text,
        tool_calls=tool_calls,
        reasoning=reasoning,
        usage=stream.usage,
        finish_reason=finish,
        assistant_message=stream.message,
        first_token_s=None if pieces.token is None else pieces.token - pieces.start,
        elapsed_s=elapsed_s,
        written=pieces.written(stream.usage),
        provider_metadata=provider_metadata if isinstance(provider_metadata, dict) else None,
        incomplete_reason=incomplete_reason,
    )


def _provider_kind(provider_id: str | None) -> str | None:
    """The provider a request is really going to: a login named `go01` that
    is another opencode-go key answers `opencode-go`."""
    provider = providers.get_provider(provider_id)
    return provider.kind_id if provider is not None else providers.normalize_provider_id(provider_id)


@asynccontextmanager
async def _opened_model(model_id: str, *, provider_id: str | None, provider_base_url: str | None,
                        provider_api_key: str | None, provider_headers: dict[str, str] | None,
                        cache_key: str | None) -> AsyncIterator[ai.Model]:
    """The SDK model of one request. Its provider owns an HTTP client, which
    every way out of the scope closes, a failure while the request is still
    being assembled included."""
    try:
        factory = _model_factory.get() or resolve_model
        if request_params.is_opencode_go(_provider_kind(provider_id), provider_base_url):
            session_header = request_params.opencode_go_headers(cache_key, f"js-{uuid.uuid4().hex}")
            if factory is resolve_model:
                factory = partial(resolve_model, request_defaults=session_header)
            else:
                provider_headers = with_extra_headers(session_header, provider_headers)
        model = factory(
            model_id,
            provider_id=provider_id,
            provider_base_url=provider_base_url,
            provider_api_key=provider_api_key,
            provider_headers=provider_headers,
        )
    except Exception as exc:
        friendly = provider_errors.friendly_provider_error(exc, provider_id=provider_id)
        if friendly is not None:
            raise friendly from exc
        raise
    try:
        yield model
    finally:
        with contextlib.suppress(Exception):
            await model.provider.aclose()


async def stream_model_async(
    *,
    model_id: str,
    provider_id: str | None,
    provider_base_url: str | None,
    provider_api_key: str | None,
    messages: list[ai.messages.Message],
    tools: list[ai.types.tools.Tool] | None,
    max_output_tokens: int | None,
    reasoning_effort: str | None,
    on_text: Callable[[str], None],
    on_reasoning: Callable[[str], None] | None = None,
    thinking_budget: int | None = None,
    provider_headers: dict[str, str] | None = None,
    provider_extra: dict[str, Any] | None = None,
    sampling: Sampling | None = None,
    trace_request: bool = False,
    trace_sink: Any = None,
    trace_request_schemas: bool = True,
    trace_request_from: int = 0,
    cache_key: str | None = None,
    stream_limits: retry.StreamLimits | None = None,
    settings: dict | None = None,
    session_file: Path | None = None,
) -> ModelStreamResult:
    """Async entry point: stream one model turn on the CALLER'S event loop.

    This is the real primitive. It builds the model, streams ``ai.stream``, and
    closes the provider-owned client in ``finally`` — all without owning a loop,
    so many turns/subagents can run concurrently on one shared loop. The sync
    ``stream_model`` below wraps this for callers not yet on the async runtime.

    ``stream_limits`` are the request's clocks (`retry.StreamLimits`; None:
    none): CONNECT_TIMEOUT, FIRST_BYTE_TIMEOUT and STREAM_IDLE_TIMEOUT.
    ``session_file`` is charged a reply that broke off, when no meter runs
    (`usage.record`); a whole one is the caller's to record.
    """
    if model_roles.limited:
        provider_errors.refuse_limited(provider_id, provider_base_url, model_id)
    async with _opened_model(model_id, provider_id=provider_id, provider_base_url=provider_base_url,
                             provider_api_key=provider_api_key, provider_headers=provider_headers,
                             cache_key=cache_key) as model:
        wire = routing.resolve_wire(provider_id, base_url=provider_base_url, model_id=model_id)
        if wire.anthropic:
            messages = tool_result_messages.without_empty_text_parts(messages)
            systems = [message for message in messages if message.role == "system"]
            if len(systems) > 1:
                system = "\n\n".join("".join(part.text for part in message.parts
                                           if isinstance(part, ai.types.messages.TextPart))
                                       for message in systems)
                messages = [ai.system_message(system),
                            *(message for message in messages if message.role != "system")]

        params = request_params.build_request_params(
            model_id=model_id,
            provider_id=provider_id,
            provider_base_url=provider_base_url,
            max_output_tokens=max_output_tokens,
            reasoning_effort=reasoning_effort,
            thinking_budget=thinking_budget,
            provider_extra=provider_extra,
            sampling=sampling,
            cache_key=cache_key,
            settings=settings,
            wire=wire,
        )

        # The OpenAI chat-completions wire re-serializes replayed reasoning as a
        # non-standard ``message.reasoning`` field that some backends (glm) reject,
        # which otherwise breaks resume and mid-conversation model switches. Strip it
        # only for those models, so a stored session stays portable without rewriting
        # history for backends (mimo, kimi) that accept the field.
        if wire.chat_completions and reasoning.rejects_reasoning_replay(model_id.lower()):
            messages = tool_result_messages.strip_reasoning_parts(messages)

        if run_cap.leg is not None:
            from . import prompt_limit

            route = provider_id, provider_base_url
            prompt_limit.hold(run_cap.leg, route, model_id, messages, tools)

        if trace_request and trace_sink is not None:
            debug_trace.emit_request_trace(
                sink=trace_sink,
                model_id=model_id,
                provider_id=provider_id,
                provider_base_url=provider_base_url,
                params=params,
                messages=messages,
                tools=tools,
                dump_schemas=trace_request_schemas,
                dump_from=trace_request_from,
            )

        # The request goes out here: open its network-channel record.
        net_call = stream_transport.begin_call(
            str(getattr(model.provider, "base_url", None) or provider_base_url or provider_id or "ai-gateway"),
            "/".join(filter(None, (provider_id, model_id))),
        )
        collected = chat_completions.ReasoningBlocks()
        blocks_token = chat_completions.reasoning_blocks_sink.set(collected)
        pieces, result = _Pieces(), None
        try:
            result = await _stream_async(
                model=model,
                messages=messages,
                tools=tools,
                params=params,
                on_text=on_text,
                on_reasoning=on_reasoning,
                limits=stream_limits or retry.StreamLimits(),
                call=net_call,
                pieces=pieces,
            )
            if run_cap.leg is not None:
                prompt_limit.counted(route, model_id, messages, tools,
                                     context_budget.usage_from_provider(result.usage).prompt_tokens)
            blocks = collected.blocks()
            if blocks is None:
                return result
            words = ["", ""]
            for n, block in enumerate(blocks):
                text, spoken = block.get("thinking") or "", is_narration(block.get("signature"))
                words[spoken] += text
                if spoken:
                    if (waits := on_text(text)) is not None:
                        await waits
                elif n and text and collected.later and on_reasoning is not None:
                    on_reasoning(text)
            if words[True]:
                result = replace(result, text=words[True] + result.text, reasoning=words[False])
            return replace(result, reasoning_blocks=blocks)
        except routing.ProviderNotLoggedInError:
            raise
        except Exception as exc:
            provider_errors.judge(exc, provider_id=provider_id, base_url=provider_base_url, model_id=model_id)
            friendly = provider_errors.friendly_provider_error(exc, provider_id=provider_id)
            if friendly is not None:
                raise friendly from exc
            raise
        finally:
            chat_completions.reasoning_blocks_sink.reset(blocks_token)
            if result is None and pieces.charged(sys.exception()):
                usage_mod.record(pieces.prompt(), model=model_id, provider_id=provider_id, cut=True,
                                 session_file=session_file, seconds=time.perf_counter() - pieces.start)


def stream_model(*, retry_budget: retry.Budget | None = None, **kwargs: Any) -> ModelStreamResult:
    """Sync wrapper over :func:`stream_model_async` — spins a throwaway loop per
    call. This is the OLD blocking path; the non-blocking runtime calls
    ``stream_model_async`` directly on its shared loop. Kept for callers
    off the loop.

    With ``retry_budget`` a failure that `provider_errors.judge` calls
    retryable sends the request again under it;
    without one the first failure raises.
    """
    if retry_budget is None:
        return owning_loop.run_owning_loop(stream_model_async(**kwargs))
    return owning_loop.run_owning_loop(retry.call(lambda: stream_model_async(**kwargs), retry_budget))
