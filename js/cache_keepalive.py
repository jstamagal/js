"""Keep the main conversation's prompt cache warm while the REPL sits idle.

Anthropic drops a prompt cache entry once it goes unread for its lifetime
(`COMPACTION_CACHE_TTL`: 300 seconds by default, 3600 on the 1h tier), and
the next request then writes the whole prefix again. While the REPL waits for
input, `CacheKeepalive` resends the last main-conversation request exactly as
it went out, with a one-token output cap, just before that lifetime runs out:
the replay reads the whole prefix from the cache, which renews the entry, and
bills a cache read plus one output token.

A refresh goes out at 90% of the lifetime, at least ten seconds before it
ends. Refreshing stops when:

- the session has been idle `CACHE_KEEPALIVE_IDLE_MAX` seconds. With
  `CACHE_KEEPALIVE_COMPACTION` on, and the context at least
  `CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN` tokens, the history is compacted
  first, so the request that ends the idle stretch writes a small prefix;
- a refresh reads less than half its prompt from the cache: the replay does
  not match what the provider cached, and every further one would be a write;
- a refresh fails (the chat is told when the login or the account is why), or the cache already ran out before one was sent (the
  machine slept). An expired cache still gets its idle compaction at the
  idle deadline;
- the model or provider changed, or the history was rewritten.

Only Claude routes are refreshed: the Anthropic wire, and a Claude model
behind an OpenAI-shaped endpoint such as CLIProxyAPI, which places the cache
breakpoints itself. OpenAI's cache is automatic, with a retention the
provider decides, and its Responses API takes no output cap under 16, so no
GPT route is refreshed. A request with a fixed thinking budget
(`THINKING_BUDGET` or raw enabled thinking) is not replayed: a one-token cap
changes the thinking the request asks for, and with it what the cache holds.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from . import (
    messages as msgs,
    model_client,
    network_display,
    output,
    provider_errors,
    request_params,
    retry,
    routing,
    settings as _settings,
    stream_transport,
    usage as usage_mod,
)

if TYPE_CHECKING:
    from .turn_call import ModelRequest

# How often the idle loop looks at the clock, in seconds.
POLL_S = 5.0
# The statuses of a failure that lasts until the user logs in, pays or gets
# access. Any other passes, or the next turn meets it itself.
_USERS = frozenset({401, 402, 403})
# A refresh goes out at this fraction of the cache lifetime...
REFRESH_FRACTION = 0.9
# ...and at least this many seconds before the lifetime ends.
REFRESH_MARGIN_S = 10
# A refresh that reads less than this share of its prompt from the cache missed.
HIT_SHARE = 0.5
# Raw output caps take precedence over the SDK's structured output parameter.
_OUTPUT_CAPS = {"max_tokens", "max_completion_tokens", "max_output_tokens"}


@dataclass(frozen=True)
class CachedRequest:
    """One main-conversation model request as it went out. ``sent_at`` is when
    it was sent; ``meter`` the usage meter it was charged under. ``history``
    holds the history records ``messages`` were built from, and ``render``
    builds the SDK messages of records added after them, so a compaction
    summary can extend this request (`compaction_summary.replay_messages`).
    ``sent`` is the list they came from, with what is written of it."""

    request: ModelRequest
    stream_limits: retry.StreamLimits | None
    messages: tuple
    tools: tuple | None
    sent_at: float
    meter: usage_mod.Meter | None
    history: tuple
    render: Callable[[list[dict]], list]
    sent: list | None = None


def remember(context: Any, request: ModelRequest, *, messages: list, tools: list | None,
             stream_limits: retry.StreamLimits, history: list[dict],
             render: Callable[[list[dict]], list]) -> None:
    """Record on ``context`` the request a turn is about to send."""
    context.cached_request = CachedRequest(
        request=request, stream_limits=stream_limits, messages=tuple(messages),
        tools=tuple(tools) if tools else None, sent_at=time.time(), meter=usage_mod.current_meter(),
        history=tuple(history), render=render, sent=messages,
    )


def forget(context: Any) -> None:
    """The history was rewritten: the last request no longer leads the next."""
    context.cached_request = None


def not_replayable(request: ModelRequest) -> str | None:
    """Why ``request`` is not refreshed, or None when it is."""
    if "claude" not in request.model.lower():
        return msgs.KEEPALIVE_WHY_NOT_CLAUDE.words(model=request.model)
    wire = routing.resolve_wire(request.provider_id, base_url=request.base_url, model_id=request.model)
    if wire.anthropic and not _settings.knob(request.settings, "ANTHROPIC_PROMPT_CACHE"):
        return msgs.KEEPALIVE_WHY_CACHE_OFF.words()
    thinking = request_params.effective_extra_body(request.extra).get("thinking")
    if request.thinking_budget is not None or (isinstance(thinking, dict) and thinking.get("type") == "enabled"):
        return msgs.KEEPALIVE_WHY_BUDGET.words()
    return None


def refresh_delay(ttl: int) -> float | None:
    """Seconds after a cache read to refresh an entry that lives ``ttl``
    seconds; None when it lives too briefly to refresh."""
    if ttl <= REFRESH_MARGIN_S:
        return None
    return min(ttl * REFRESH_FRACTION, ttl - REFRESH_MARGIN_S)


async def replay(cached: CachedRequest) -> model_client.ModelStreamResult:
    """Send ``cached`` again with a one-token output cap."""
    call = cached.request.call_arguments()
    extra = call["provider_extra"]
    if extra is not None:
        extra = {key: value for key, value in extra.items() if key not in _OUTPUT_CAPS}
        nested = extra.get("extra_body")
        if isinstance(nested, dict):
            extra["extra_body"] = {key: value for key, value in nested.items() if key not in _OUTPUT_CAPS}
    return await model_client.stream_model_async(**{
        **call, "provider_extra": extra, "messages": list(cached.messages),
        "tools": list(cached.tools) if cached.tools else None, "max_output_tokens": 1,
        "on_text": lambda _chunk: None, "stream_limits": cached.stream_limits,
    })


class CacheKeepalive:
    """The idle refresher of one REPL session.

    ``context`` is the main conversation's ToolContext, whose
    ``cached_request`` the turns record. ``live`` returns the live settings;
    ``busy`` is true while a turn runs or waits in the queue; ``route``
    returns what names the live model and provider, so a switch stops the
    refreshing; ``compact`` queues the idle compaction and is called at most
    once per idle stretch. Only a failure the user has to put right shows in
    the chat: the status
    bar has the next refresh, the trace why the refreshing stopped.
    """

    def __init__(self, *, context: Any, live: Callable[[], dict], busy: Callable[[], bool],
                 route: Callable[[], Any], compact: Callable[[], None],
                 clock: Callable[[], float] = time.time,
                 send: Callable[[CachedRequest], Any] = replay,
                 telemetry: Any = None) -> None:
        self._context = context
        self._live = live
        self._busy = busy
        self._route = route
        self._compact = compact
        self._clock = clock
        self._send = send
        self._telemetry = telemetry
        self._cached: CachedRequest | None = None
        self._read_at = 0.0
        self._stopped = True
        self._expired = False
        self.next_at: float | None = None
        self.refreshes = 0

    async def run(self) -> None:
        """Look at the clock every POLL_S seconds until cancelled."""
        while True:
            await asyncio.sleep(POLL_S)
            await self.step()

    def _stop(self, reason: str | None = None) -> None:
        self._stopped = True
        self.next_at = None
        if reason is not None:
            self._event("cache_keepalive_stop", reason=reason)

    def _event(self, name: str, **fields: Any) -> None:
        if self._telemetry is not None:
            self._telemetry.event(name, **fields)

    async def step(self) -> None:
        """One look at the clock: start tracking a new request, refresh the
        cache when it is due, or end the idle stretch."""
        live = self._live()
        cached = self._context.cached_request
        if not _settings.knob(live, "CACHE_KEEPALIVE") or cached is None or self._busy():
            self.next_at = None
            return
        if cached is not self._cached:
            self._cached = cached
            self._read_at = cached.sent_at
            self._expired = False
            self.refreshes = 0
            reason = not_replayable(cached.request)
            self._stopped = reason is not None
            if reason is not None:
                self._event("cache_keepalive_skip", reason=reason)
        if self._stopped:
            self.next_at = None
            return
        ttl = int(_settings.knob(live, "COMPACTION_CACHE_TTL") or 0)
        delay = None if self._expired else refresh_delay(ttl)
        self.next_at = self._read_at + delay if delay is not None else None
        now = self._clock()
        idle_max = int(_settings.knob(live, "CACHE_KEEPALIVE_IDLE_MAX") or 0)
        if idle_max <= 0:
            self._stop()
            return
        idle_deadline = cached.sent_at + idle_max
        if now < idle_deadline and (self.next_at is None or now < self.next_at):
            return
        request = cached.request
        if self._route() != (request.model, request.provider_id, request.base_url, request.api_key, request.headers or {}):
            self._stop()
            return
        if now >= idle_deadline:
            self._end_idle(live, cached, now)
            return
        if now >= self._read_at + ttl:
            self._expired = True
            self.next_at = None
            self._event("cache_keepalive_stop",
                        reason=msgs.KEEPALIVE_WHY_EXPIRED.words(seconds=int(now - self._read_at)))
            return
        await self._refresh(cached, now)

    def _end_idle(self, live: dict, cached: CachedRequest, now: float) -> None:
        idle = msgs.duration(now - cached.sent_at)
        tokens = self._context.last_prompt_tokens + self._context.last_output_tokens
        compacting = (bool(_settings.knob(live, "CACHE_KEEPALIVE_COMPACTION"))
                      and tokens >= int(_settings.knob(live, "CACHE_KEEPALIVE_COMPACTION_TOKENS_MIN") or 0))
        self._stop(msgs.KEEPALIVE_WHY_IDLE.words(idle=idle, refreshes=self.refreshes))
        if compacting:
            self._event("cache_keepalive_compact", context_tokens=tokens)
            self._compact()

    async def _refresh(self, cached: CachedRequest, now: float) -> None:
        # Charged to the sessions the request itself was charged to.
        meter_token = usage_mod.start(usage_mod.Meter(cached.meter.sessions)) if cached.meter else None
        try:
            try:
                with stream_transport.net_role(msgs.KEEPALIVE_ROLE.words()), output.using_sink(output.Unattended()):
                    result = await self._send(cached)
            except Exception as exc:  # noqa: BLE001 - a failed refresh ends the refreshing, never the REPL
                self._stop(msgs.KEEPALIVE_WHY_FAILED.words(error=msgs.of_error(exc)))
                if isinstance(exc, routing.ProviderNotLoggedInError) or provider_errors.error_status(exc) in _USERS:
                    msgs.say(msgs.KEEPALIVE_FAILED, error=network_display.error_text(exc))
                return
            request, usage = cached.request, result.usage
            call = (usage_mod.record(usage, model=request.model, provider_id=request.provider_id,
                                     seconds=result.elapsed_s)
                    or usage_mod.call_usage(usage, model=request.model, provider_id=request.provider_id))
        finally:
            if meter_token is not None:
                usage_mod.stop(meter_token)
        prompt, read = call.input_tokens or 0, call.cache_read_tokens or 0
        self._event("cache_keepalive", model=request.model, prompt_tokens=prompt, cached_tokens=read,
                    output_tokens=call.output_tokens, cost=call.cost)
        if self._context.cached_request is not cached:
            # A turn started while the refresh was out; it owns the cache now.
            return
        if prompt <= 0 or read < prompt * HIT_SHARE:
            self._stop(msgs.KEEPALIVE_WHY_MISSED.words(read=read, prompt=prompt))
            return
        self.refreshes += 1
        self._read_at = now
        self._context.last_request_at = now
        delay = refresh_delay(int(_settings.knob(self._live(), "COMPACTION_CACHE_TTL") or 0))
        self.next_at = now + delay if delay is not None else None


def clock_text(at: float | None) -> str:
    """``at`` as the status bar's clock shows it, HH:MM local time."""
    return time.strftime("%H:%M", time.localtime(at)) if at is not None else "-"
