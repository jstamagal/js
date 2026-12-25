"""One model call of a turn, carried through what providers do to it.

`ModelCaller.call` sends the turn's convo and returns the reply. On the way
it retries retryable errors under the retry budget (honouring Retry-After),
sheds history when the provider refuses the request as too long or shows it
cut the input to fit (a silent overflow), resends once with a larger output
cap a reply cut off by its cap, resends once without signed reasoning a
request whose replayed signatures the provider refused, and resends without
its images a request the provider refused for carrying them. A fatal error, or
one that outlasts the retry budget, ends the turn and propagates.

The call reaches the model only through `model_client.stream_model_async`,
looked up on the module at each call.
"""

from __future__ import annotations

import asyncio
import inspect
import itertools
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import ai

from . import (
    cache_keepalive,
    compaction,
    context_budget,
    display,
    history_record,
    message_times,
    messages as msgs,
    model_client,
    model_metadata,
    network_display,
    output,
    owning_loop,
    provider_errors,
    retry,
    settings as _settings,
    stats,
    stream_transport,
    tool_args,
    usage as usage_mod,
)
from .config import mark_text_only
from .sampling import Sampling
from .turn_budget import TurnBudget, TurnConvo
from .turn_stream import StreamSink, TurnEvents


class ModelMovedError(Exception):
    """The turn's model failed for good and its role has another: the turn
    goes on with ``cfg``. ``events`` are the turn's."""

    def __init__(self, cfg: Any, events: TurnEvents) -> None:
        super().__init__(cfg.model)
        self.cfg = cfg
        self.events = events


def dangling_arguments(arguments: Iterable[str]) -> bool:
    """Some tool call's arguments are not a whole JSON object."""
    return any(not tool_args.is_json_object(raw) for raw in arguments)


def cut_off_by_cap(incomplete_reason: str | None, arguments: list[str]) -> bool:
    """A reply stopped by its output-token cap with nothing runnable: no tool
    call, or one whose arguments the cut left unfinished. ``arguments`` are
    the raw arguments of the reply's tool calls."""
    return (
        bool(incomplete_reason)
        and provider_errors.is_max_output_incomplete(incomplete_reason)
        and (not arguments or dangling_arguments(arguments))
    )


def escalated_max_output(cut_at: int | None, ceiling: int | None, escalation: int,
                         room: int | None) -> int | None:
    """The larger output cap for resending a cut-off reply, or None when there
    is none. `escalation` is held to the model's known output ceiling and to
    `room`, what the window has left after the prompt; it must exceed
    `cut_at`, the cap the reply was cut at."""
    if escalation <= 0:
        return None
    target = min(cap for cap in (escalation, ceiling, room) if cap is not None)
    return target if target > (cut_at or 0) else None


def silent_overflow(usage: Any, context_window: int | None, *, cut_by_cap: bool) -> int | None:
    """The prompt tokens of a reply whose input the provider cut to fit its
    window without an error, else None. Two signs: prompt tokens over the
    window, or a reply cut by its cap with no output and a prompt filling 99%
    of the window. The SDK's input_tokens already counts cache reads."""
    if not context_window or context_window <= 0 or usage is None:
        return None
    reported = context_budget.usage_from_provider(usage)
    prompt = reported.prompt_tokens
    if prompt > context_window:
        return prompt
    if cut_by_cap and not reported.output_tokens and prompt >= context_window * 0.99:
        return prompt
    return None


@dataclass(frozen=True)
class CallLimits:
    """The resilience settings a turn's model calls run under: the retry
    budget, each request's clocks, the escalated output cap for one resend
    of a cut-off reply (0: none), and how many resume nudges a turn may send
    after replies cut off by their cap."""

    retry: retry.Budget
    stream: retry.StreamLimits
    max_output_escalation: int
    max_output_resumes: int
    overflow_rounds_max: int = field(default_factory=lambda: _settings.default_value("COMPACTION_OVERFLOW_ROUNDS_MAX"))
    silent_overflow_recovery: bool = field(default_factory=lambda: _settings.default_value("SILENT_OVERFLOW_RECOVERY"))
    signed_reasoning_recovery: bool = field(default_factory=lambda: _settings.default_value("SIGNED_REASONING_RECOVERY"))

    @classmethod
    def from_settings(cls, settings: dict | None) -> CallLimits:
        return cls(
            silent_overflow_recovery=bool(_settings.knob(settings, "SILENT_OVERFLOW_RECOVERY")),
            signed_reasoning_recovery=bool(_settings.knob(settings, "SIGNED_REASONING_RECOVERY")),
            overflow_rounds_max=int(_settings.knob(settings, "COMPACTION_OVERFLOW_ROUNDS_MAX")),
            retry=retry.Budget.from_settings(settings),
            stream=retry.StreamLimits.from_settings(settings),
            max_output_escalation=int(_settings.knob(settings, "OUTPUT_TOKENS_RETRY_MAX") or 0),
            max_output_resumes=int(_settings.knob(settings, "OUTPUT_RESUMES_MAX") or 0),
        )


@dataclass(frozen=True)
class ModelRequest:
    """What every model call of a turn sends besides the convo and the tools."""

    model: str
    provider_id: str | None
    base_url: str | None
    api_key: str | None
    effort: Any
    max_out: int | None
    thinking_budget: int | None = None
    headers: Any = None
    extra: Any = None
    sampling: Sampling | None = None
    cache_key: str | None = None
    settings: dict | None = None

    def call_arguments(self) -> dict[str, Any]:
        """The `model_client.stream_model_async` arguments these fields are;
        the output cap is the caller's."""
        return {
            "model_id": self.model, "provider_id": self.provider_id, "provider_base_url": self.base_url,
            "provider_api_key": self.api_key, "reasoning_effort": self.effort,
            "thinking_budget": self.thinking_budget, "provider_headers": self.headers,
            "provider_extra": self.extra, "sampling": self.sampling, "cache_key": self.cache_key,
            "settings": self.settings,
        }


@dataclass
class ModelReply:
    result: model_client.ModelStreamResult
    # The tool specs the reply's request carried.
    specs: list[dict]
    # The reply's usage counts history that silent-overflow recovery has
    # since shed.
    usage_stale: bool


class ModelCaller:
    """Makes the model calls of one turn. ``registry`` lists the tool specs
    and ``alias`` renames them as the request sends them; ``on_first_specs``
    gets the specs the turn's first request sends. ``after_failure`` gets an
    error that ends the call and gives the Config the turn can go on with, or
    None: the call then raises `ModelMovedError`. Overflow rounds and
    the one escalated resend are counted across the turn's calls."""

    def __init__(self, request: ModelRequest, limits: CallLimits, *, convo: TurnConvo, budget: TurnBudget,
                 sink: StreamSink, events: TurnEvents, telemetry: Any, context: Any, turn_status: Any,
                 registry: Any, alias: Callable[[list[dict]], list[dict]], mcp_host: Any = None,
                 call_stats: list[dict] | None = None, trace: bool = False, suppress_output: bool = False,
                 on_first_specs: Callable[[list[dict]], None] | None = None,
                 after_failure: Callable[[Exception], Any] | None = None):
        self._request = request
        self._limits = limits
        self._convo = convo
        self._budget = budget
        self._sink = sink
        self._events = events
        self._telemetry = telemetry
        self._context = context
        self._status = turn_status
        self._registry = registry
        self._alias = alias
        self._mcp_host = mcp_host
        self._call_stats = call_stats
        self._trace = trace
        self._suppress = suppress_output
        self._trace_sink = getattr(telemetry, "trace_sink", None)
        self._overflow_rounds = 0
        self._escalated = False
        self._on_first_specs = on_first_specs
        self._after_failure = after_failure
        # What a refused request can be changed into, tried in this order.
        # Each takes the error and returns whether the next request differs.
        self._recoveries = (self._shed_history, self._drop_signed_reasoning, self._drop_images)

    async def call(self, *, phase: str) -> ModelReply:
        """One model call. ``phase`` names the budget check before it:
        "preflight" before the turn's first durable side effect, else "midturn"."""
        limits, telemetry, model = self._limits, self._telemetry, self._request.model
        max_out = self._request.max_out
        # The reply that hit max_out, while the request goes out once more
        # with a larger cap.
        cut: ModelReply | None = None
        transport_retries = 0
        usage_stale = False
        self._signed_reasoning_dropped = False
        # Ends because each reason to send again is counted: retries, overflow
        # rounds, one larger cap, one resend without signed reasoning, one
        # without images.
        for attempt in itertools.count():
            t0 = time.time()
            self._sink.clear()
            try:
                specs = await self._prepare(phase if attempt == 0 else None)
                ai_tools = model_client.tool_specs_to_ai_tools(specs) if specs else None
                result = await self._stream(specs, ai_tools, max_out)
                reply = self._reply(result, specs, t0, usage_stale)
                cut_by_cap = cut_off_by_cap(result.incomplete_reason,
                                            [call.arguments for call in result.tool_calls])
                # Reply text already on the screen or stdout. Sending the
                # request again would print a second reply after it.
                shown = self._sink.shown
                window = self._budget.provider_window()
                silent = silent_overflow(result.usage, window, cut_by_cap=cut_by_cap)
                if limits.silent_overflow_recovery and silent is not None:
                    # The provider took more input than the window holds, so
                    # it cut the input: shed history and ask again. A reply
                    # already shown is kept, and the shed history serves the
                    # next request.
                    self._sink.close()
                    if await self._shed_history(provider_errors.SilentOverflowError(silent, window)):
                        if not shown:
                            continue
                        usage_stale = reply.usage_stale = True
                if not self._escalated and cut_by_cap and not shown and (
                        escalated := self._escalation(result.usage, max_out, window)) is not None:
                    # Cut off by its cap: send the same request once more
                    # with room to finish, before any resume nudge.
                    self._sink.close()
                    self._escalated = True
                    telemetry.event("max_output_escalated", model=model,
                                    max_output_tokens=max_out, escalated_to=escalated)
                    notice = (msgs.MAX_OUTPUT_DEFAULT_ESCALATED.said(after=escalated)
                              if max_out is None else
                              msgs.MAX_OUTPUT_ESCALATED.said(before=max_out, after=escalated))
                    stream_transport.say_or_print_for_caller(notice)
                    cut, max_out = reply, escalated
                    continue
                return reply
            except ai.ProviderAPIError as e:
                # Reply text the failed attempt already put on the screen.
                partial_shown = self._sink.shown
                # Finish any partially streamed text before we retry or abort,
                # so the next attempt's output starts on its own line.
                self._sink.close()
                if cut is None and await self._recovered(e):
                    continue
                delay = retry.next_delay(e, transport_retries, limits.retry)
                if delay is None and cut is not None:
                    return self._cut_stands(cut, e, max_out)
                telemetry.event("retriable_error" if e.is_retryable else "fatal_error", model=model,
                                error=f"{type(e).__name__}: {e}", attempt=attempt)
                if delay is None:
                    asked = retry.retry_after_seconds(e)
                    if e.is_retryable and limits.retry.too_long(asked):
                        telemetry.event("retry_after_too_long", model=model,
                                        retry_after=asked, limit=limits.retry.max_wait)
                    await self._fail(e, partial_shown)
                    raise
                if partial_shown:
                    # Printed text cannot be taken back: say that the cut
                    # reply above is dropped, so the retry's full reply
                    # under it does not read as a second answer.
                    stream_transport.say_or_print_for_caller(msgs.RETRY_DROPS_PARTIAL_REPLY.said())
                transport_retries += 1
                await retry.wait(transport_retries, limits.retry, delay, e)
            except (ai.ConfigurationError, ai.InstallationError, ai.UnsupportedProviderError, ValueError) as e:
                partial_shown = self._sink.shown
                self._sink.close()
                if cut is not None:
                    return self._cut_stands(cut, e, max_out)
                telemetry.event("fatal_error", model=model, error=f"{type(e).__name__}: {e}")
                await self._fail(e, partial_shown)
                raise

    def _cut_stands(self, cut: ModelReply, error: Exception, max_out: int | None) -> ModelReply:
        """``cut``, the reply the output cap cut off, once the request with the
        larger cap ``max_out`` failed: refused, often because prompt plus cap
        passes the window, or never answered. Resume nudges go on from it."""
        self._telemetry.event("max_output_escalation_rejected", model=self._request.model,
                              error=f"{type(error).__name__}: {error}", escalated_to=max_out)
        return cut

    async def _prepare(self, phase: str | None) -> list[dict]:
        """The tool specs the next request sends, with the convo made ready
        for them. ``phase`` names the budget check a call's first request
        gets; None for a request sent again."""
        await owning_loop.one_per_pass()
        if self._mcp_host is not None:
            await self._mcp_host.refresh()
        self._tell_definitions()
        specs = self._alias(self._request_specs())
        if self._on_first_specs is not None:
            on_first_specs, self._on_first_specs = self._on_first_specs, None
            on_first_specs(specs)
        if phase is not None and await self._budget.fit(phase=phase, specs=specs):
            # A compaction in the fit can summarize a definition away.
            self._tell_definitions()
        return specs

    async def _recovered(self, error: ai.ProviderAPIError) -> bool:
        """Whether one of the recoveries changed the request ``error`` refused."""
        for recovery in self._recoveries:
            if await recovery(error):
                return True
        return False

    async def _shed_history(self, error: ai.ProviderAPIError) -> bool:
        """An overflow, refused or silent: less history, for as many rounds
        as the turn has."""
        if not provider_errors.is_context_overflow_error(error) or self._overflow_rounds >= self._limits.overflow_rounds_max:
            return False
        self._overflow_rounds += 1
        silent = isinstance(error, provider_errors.SilentOverflowError)
        self._telemetry.event(
            "context_overflow_silent" if silent else "context_overflow_error", model=self._request.model,
            error=f"{type(error).__name__}: {error}", round=self._overflow_rounds,
            **({"prompt_tokens": error.prompt_tokens, "kept_reply": self._sink.shown} if silent else {}))
        return await self._budget.recover_overflow(
            error, overflow_round=self._overflow_rounds, specs=self._alias(self._registry.openai_specs()))

    async def _drop_signed_reasoning(self, error: ai.ProviderAPIError) -> bool:
        """Refused reasoning signatures: the history without them, once a call."""
        if (not self._limits.signed_reasoning_recovery or self._signed_reasoning_dropped
                or not provider_errors.is_signed_reasoning_rejection(error)):
            return False
        self._signed_reasoning_dropped = True
        messages = self._convo.messages
        restarted = (history_record.restart_thinking_turn(
            messages, require_tool_calls=not provider_errors.is_modified_thinking_rejection(error))
                     if provider_errors.is_anthropic_thinking_rejection(error) else 0)
        # A tool continuation requires the original thinking blocks.
        # An unrestorable turn becomes fresh user context; completed
        # turns and other providers can discard refused signatures.
        # A refused signature can be in any earlier turn.
        dropped = (history_record.drop_signed_reasoning(messages)
                   if not restarted or provider_errors.is_signature_rejection(error) else 0)
        self._telemetry.event("thinking_turn_restarted" if restarted else "signed_reasoning_dropped",
                              model=self._request.model, messages=restarted or dropped,
                              error=f"{type(error).__name__}: {error}")
        stream_transport.say_or_print_for_caller(
            msgs.THINKING_TURN_RESTARTED.said(messages=restarted) if restarted
            else msgs.SIGNED_REASONING_DROPPED.said(messages=dropped))
        self._convo.rebuild()
        compaction.history_rewritten(self._context)
        return True

    async def _drop_images(self, error: ai.ProviderAPIError) -> bool:
        """The route takes text only: go on without the images rather than
        end the turn on them."""
        if not self._convo.vision or not provider_errors.is_image_rejection(error):
            return False
        model = self._request.model
        mark_text_only(model)
        self._context.vision_enabled = False
        self._convo.drop_vision()
        compaction.history_rewritten(self._context)
        self._telemetry.event("images_refused", model=model, error=f"{type(error).__name__}: {error}")
        stream_transport.say_or_print_for_caller(msgs.IMAGES_REFUSED.said(model=model))
        return True

    async def _stream(self, specs: list[dict], ai_tools: Any, max_out: int | None) -> Any:
        request, convo = self._request, self._convo
        await convo.build()
        await self._events.emit_waiting(
            "prompt",
            model=request.model,
            provider_id=request.provider_id,
            message_count=len(convo.ai),
            tool_count=len(specs),
            tool_names=[spec["function"]["name"] for spec in specs],
        )
        answered = self._context.cached_request
        cache_keepalive.remember(self._context, request, messages=convo.ai, tools=ai_tools,
                                 stream_limits=self._limits.stream, history=convo.messages,
                                 render=convo.render)
        pending = model_client.stream_model_async(
            **request.call_arguments(),
            messages=convo.ai,
            tools=ai_tools,
            max_output_tokens=max_out,
            on_text=self._sink.text,
            on_reasoning=self._sink.reasoning,
            trace_request=self._trace_sink is not None,
            trace_sink=self._trace_sink,
            trace_request_schemas=convo.schemas,
            trace_request_from=convo.sent,
            stream_limits=self._limits.stream,
        )
        if self._trace_sink is not None:
            convo.traced()
        # Await the native async primitive; tolerate a sync override (a test
        # stub patched onto stream_model_async that returns a result directly)
        # so the seam accepts either shape.
        try:
            result = await pending if inspect.isawaitable(pending) else pending
        except Exception:
            # What the provider holds in its cache is the request it answered.
            self._context.cached_request = answered
            raise
        try:
            await owning_loop.one_per_pass()
        except asyncio.CancelledError:
            # The reply came whole, so it is charged and kept; the cancel
            # comes again at the turn's next wait.
            task = asyncio.current_task()
            task.uncancel()
            task.cancel()
        self._sink.close(getattr(result.usage, "reasoning_tokens", None))
        return result

    def _reply(self, result: Any, specs: list[dict], t0: float, usage_stale: bool) -> ModelReply:
        """Read the reply, and charge and report the call."""
        model, provider_id, context = self._request.model, self._request.provider_id, self._context
        usage = result.usage
        seconds = time.time() - t0
        context.last_prompt_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        context.last_cached_tokens = int(getattr(usage, "cache_read_tokens", 0) or 0)
        context.last_incomplete_reason = result.incomplete_reason
        cache_break = compaction.note_response(
            context, model_key=f"{provider_id}/{model}",
            cache_read=context.last_cached_tokens if usage else None, now=time.time(),
        )
        if cache_break is not None:
            self._telemetry.event("prompt_cache_break", model=model, line=cache_break)
            stream_transport.say_for_caller(cache_break)
        n_calls = len(result.tool_calls)
        self._telemetry.event("turn_complete", model=model,
                              latency_ms=int((time.time() - t0) * 1000),
                              finish_reason=result.finish_reason, n_tool_calls=n_calls,
                              incomplete_reason=result.incomplete_reason,
                              prompt_tokens=context.last_prompt_tokens,
                              cached_tokens=context.last_cached_tokens)
        out_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        context.last_output_tokens = out_tokens
        self._status.settle(out_tokens)
        generation_s = result.elapsed_s - (result.first_token_s or result.elapsed_s)
        if self._call_stats is not None:
            # Stream-isolated numbers (model_client clocks `ai.stream` itself,
            # free of run_turn's setup/bookkeeping) for honest tok/s and TTFT.
            self._call_stats.append({
                "ttft_s": result.first_token_s,
                "stream_s": result.elapsed_s,
                "generation_s": generation_s,
                "output_tokens": out_tokens,
                "prompt_tokens": context.last_prompt_tokens,
                "cached_tokens": context.last_cached_tokens,
                "tok_per_s": stats.rate(out_tokens, generation_s),
                "finish_reason": result.finish_reason,
                "n_tool_calls": n_calls,
            })
        output.sink_of(self._telemetry).emit(output.event(
            "call_stats", label=context.net_label, elapsed_s=time.time() - t0, finish=result.finish_reason, tool_calls=n_calls,
            tokens=out_tokens, first_token_s=result.first_token_s, generation_s=generation_s,
            prompt_tokens=context.last_prompt_tokens, cached_tokens=context.last_cached_tokens,
            debug=display.debugging(getattr(context.config, "settings", None)),
            suppressed=self._suppress or not self._trace))
        # Charged after its stats line, so a -p run's --cap meter follows it.
        usage_mod.record(usage, model=model, provider_id=provider_id, seconds=seconds)
        return ModelReply(result=result, specs=specs, usage_stale=usage_stale)

    def _escalation(self, usage: Any, max_out: int | None, window: int | None) -> int | None:
        """The cap to resend a reply cut off at ``max_out`` with, or None."""
        request = self._request
        prompt_tokens = context_budget.usage_from_provider(usage).prompt_tokens
        out_tokens = self._context.last_output_tokens
        return escalated_max_output(
            max_out if max_out is not None else out_tokens or None,
            model_metadata.resolve_max_output(request.model, request.provider_id),
            self._limits.max_output_escalation,
            window - prompt_tokens if window else None,
        )

    def _request_specs(self) -> list[dict]:
        """The specs this call sends: a turn surface's published list
        (`TurnToolSurface.request_specs`), the same on every call of the chat."""
        request_specs = getattr(self._registry, "request_specs", None)
        return request_specs() if callable(request_specs) else self._registry.openai_specs()

    def _tell_definitions(self) -> None:
        """Append, as a message that joins the turn, the definitions of the
        tools the model can call that the history does not carry as they
        are now (`TurnToolSurface.definitions_note`). The tool list and
        every earlier message stay as they were sent, so the cached prefix
        holds."""
        note_of = getattr(self._registry, "definitions_note", None)
        note = note_of(self._convo.messages) if callable(note_of) else ""
        if note:
            self._convo.append(message_times.note_time(history_record.js_message(note, steered=True)))
            self._telemetry.event("tool_definitions_sent", chars=len(note))

    async def _fail(self, error: Exception, partial_shown: bool) -> None:
        """End the turn on ``error``, or move it to its role's next model."""
        cfg = None if self._after_failure is None else await asyncio.to_thread(self._after_failure, error)
        if cfg is not None:
            if partial_shown:
                stream_transport.say_or_print_for_caller(msgs.RETRY_DROPS_PARTIAL_REPLY.said())
            raise ModelMovedError(cfg, self._events) from error
        self._events.emit("error", error=msgs.words_of(network_display.error_text(error)),
                          retryable=getattr(error, "is_retryable", False))
        self._events.end("error")
