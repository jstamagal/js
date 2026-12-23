"""One model call of a turn, carried through what providers do to it.

`ModelCaller.call` sends the turn's convo and returns the reply. On the way
it retries retryable errors under the retry budget (honouring Retry-After),
sheds history when the provider refuses the request as too long or shows it
cut the input to fit (a silent overflow), resends once with a larger output
cap a reply cut off by its cap, resends once without signed reasoning a
request whose replayed signatures the provider refused, and resends without
its images a request the provider refused for carrying them. A fatal error ends
the turn and propagates. None means the attempts ran out.

The call reaches the model only through `model_client.stream_model_async`,
looked up on the module at each call.
"""

from __future__ import annotations

import inspect
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import ai

from . import (
    cache_keepalive,
    compaction,
    context_budget,
    history_record,
    message_times,
    messages as msgs,
    model_client,
    model_metadata,
    output,
    provider_errors,
    retry,
    settings as _settings,
    stream_transport,
    tool_args,
    usage as usage_mod,
)
from .config import mark_text_only
from .retry import backoff as _backoff, retry_after_seconds
from .sampling import Sampling
from .turn_budget import TurnBudget, TurnConvo
from .turn_stream import StreamSink, TurnEvents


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
    target = escalation if ceiling is None else min(escalation, ceiling)
    if room is not None:
        target = min(target, room)
    if target <= 0 or (cut_at is not None and target <= cut_at):
        return None
    return target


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
    finish: str | None
    provider_metadata: Any
    incomplete_reason: str | None
    # The SDK tools the reply's request carried.
    ai_tools: Any
    # The reply's usage counts history that silent-overflow recovery has
    # since shed.
    usage_stale: bool


class ModelCaller:
    """Makes the model calls of one turn. ``registry`` lists the tool specs
    and ``alias`` renames them as the request sends them; ``on_first_specs``
    gets the specs the turn's first request sends. Overflow rounds and
    the one escalated resend are counted across the turn's calls."""

    def __init__(self, request: ModelRequest, limits: CallLimits, *, convo: TurnConvo, budget: TurnBudget,
                 sink: StreamSink, events: TurnEvents, telemetry: Any, context: Any, turn_status: Any,
                 registry: Any, alias: Callable[[list[dict]], list[dict]], mcp_host: Any = None,
                 call_stats: list[dict] | None = None, trace: bool = False, suppress_output: bool = False,
                 on_first_specs: Callable[[list[dict]], None] | None = None):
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

    async def call(self, *, phase: str) -> ModelReply | None:
        """One model call. ``phase`` names the budget check before it:
        "preflight" before the turn's first durable side effect, else "midturn"."""
        request, limits, telemetry, context = self._request, self._limits, self._telemetry, self._context
        model, max_out = request.model, request.max_out
        reply: ModelReply | None = None
        budget_checked = False
        transport_retries = 0
        # The cap this call runs under: max_out, or the escalated cap for the
        # one resend of a reply cut off by max_out.
        call_max_out = max_out
        usage_stale = False
        signed_reasoning_dropped = False
        # Retries, overflow rounds (a provider rejection or a silent
        # overflow), one escalated resend and its fallback, and one resend
        # without signed reasoning.
        for attempt in range(limits.retry.attempts + 1 + limits.overflow_rounds_max + 3):
            t0 = time.time()
            self._sink.clear()
            try:
                if self._mcp_host is not None:
                    await self._mcp_host.before_model_call()
                self._tell_definitions()
                specs = self._alias(self._request_specs())
                if self._on_first_specs is not None:
                    on_first_specs, self._on_first_specs = self._on_first_specs, None
                    on_first_specs(specs)
                if not budget_checked:
                    await self._budget.fit(phase=phase, specs=specs)
                    budget_checked = True
                    # A compaction in the fit can summarize a definition away.
                    self._tell_definitions()
                ai_tools = model_client.tool_specs_to_ai_tools(specs) if specs else None
                result = await self._stream(specs, ai_tools, call_max_out)
                reply = self._reply(result, ai_tools, call_max_out, t0, usage_stale)
                cut_by_cap = cut_off_by_cap(reply.incomplete_reason,
                                            [call.arguments for call in result.tool_calls])
                # Reply text already on the screen or stdout. Sending the
                # request again would print a second reply after it.
                shown = self._sink.shown
                window = self._budget.provider_window()
                silent = silent_overflow(result.usage, window, cut_by_cap=cut_by_cap)
                if limits.silent_overflow_recovery and silent is not None and self._overflow_rounds < limits.overflow_rounds_max:
                    # The provider took more input than the window holds, so
                    # it cut the input: shed history and ask again. A reply
                    # already shown is kept, and the shed history serves the
                    # next request.
                    self._sink.close()
                    self._overflow_rounds += 1
                    telemetry.event("context_overflow_silent", model=model, prompt_tokens=silent,
                                    attempt=attempt, round=self._overflow_rounds, kept_reply=shown)
                    if await self._recover(provider_errors.SilentOverflowError(silent, window)):
                        if not shown:
                            continue
                        usage_stale = reply.usage_stale = True
                if not self._escalated and cut_by_cap and not shown and (
                        escalated := self._escalation(result.usage, call_max_out, window)) is not None:
                    # Cut off by its cap: send the same request once more
                    # with room to finish, before any resume nudge.
                    self._sink.close()
                    self._escalated = True
                    telemetry.event("max_output_escalated", model=model,
                                    max_output_tokens=call_max_out, escalated_to=escalated)
                    notice = (msgs.MAX_OUTPUT_DEFAULT_ESCALATED.said(after=escalated)
                              if call_max_out is None else
                              msgs.MAX_OUTPUT_ESCALATED.said(before=call_max_out, after=escalated))
                    stream_transport.say_or_print_for_caller(1, notice)
                    call_max_out = escalated
                    continue
                return reply
            except ai.ProviderAPIError as e:
                # Reply text the failed attempt already put on the screen.
                partial_shown = self._sink.shown
                # Finish any partially streamed text before we retry or abort,
                # so the next attempt's output starts on its own line.
                self._sink.close()
                if call_max_out != max_out and not e.is_retryable:
                    # The provider refused the escalated cap, often as a
                    # context-length error because prompt plus cap passes
                    # the window. The configured cap fit before: carry on
                    # at it, where resume nudges take over.
                    telemetry.event("max_output_escalation_rejected", model=model,
                                    error=f"{type(e).__name__}: {e}", escalated_to=call_max_out)
                    call_max_out = max_out
                    continue
                if (
                    provider_errors.is_context_overflow_error(e)
                    and self._overflow_rounds < limits.overflow_rounds_max
                ):
                    self._overflow_rounds += 1
                    telemetry.event(
                        "context_overflow_error",
                        model=model,
                        error=f"{type(e).__name__}: {e}",
                        attempt=attempt,
                        round=self._overflow_rounds,
                    )
                    if await self._recover(e):
                        continue
                if limits.signed_reasoning_recovery and not signed_reasoning_dropped and provider_errors.is_signed_reasoning_rejection(e):
                    signed_reasoning_dropped = True
                    restarted = (history_record.restart_thinking_turn(
                        self._convo.messages, require_tool_calls=not provider_errors.is_modified_thinking_rejection(e))
                                 if provider_errors.is_anthropic_thinking_rejection(e) else 0)
                    # A tool continuation requires the original thinking blocks.
                    # An unrestorable turn becomes fresh user context; completed
                    # turns and other providers can discard refused signatures.
                    # A refused signature can be in any earlier turn.
                    dropped = (history_record.drop_signed_reasoning(self._convo.messages)
                               if not restarted or provider_errors.is_signature_rejection(e) else 0)
                    telemetry.event("thinking_turn_restarted" if restarted else "signed_reasoning_dropped",
                                    model=model, messages=restarted or dropped,
                                    error=f"{type(e).__name__}: {e}")
                    stream_transport.say_or_print_for_caller(1, (
                        msgs.THINKING_TURN_RESTARTED.said(messages=restarted) if restarted
                        else msgs.SIGNED_REASONING_DROPPED.said(messages=dropped)))
                    self._convo.rebuild()
                    compaction.history_rewritten(context)
                    continue
                if self._convo.vision and provider_errors.is_image_rejection(e):
                    # The route takes text only: drop the images and go on
                    # rather than end the turn on them.
                    mark_text_only(model)
                    context.vision_enabled = False
                    self._convo.drop_vision()
                    compaction.history_rewritten(context)
                    telemetry.event("images_refused", model=model, error=f"{type(e).__name__}: {e}")
                    stream_transport.say_or_print_for_caller(1, msgs.IMAGES_REFUSED.said(model=model))
                    continue
                if e.is_retryable:
                    telemetry.event("retriable_error", model=model,
                                    error=f"{type(e).__name__}: {e}", attempt=attempt)
                    wait = retry_after_seconds(e)
                    too_long = limits.retry.too_long(wait)
                    if transport_retries >= limits.retry.attempts or too_long:
                        if too_long:
                            telemetry.event("retry_after_too_long", model=model,
                                            retry_after=wait, limit=limits.retry.max_wait)
                        retry.gave_up(transport_retries, e)
                        self._fail(e, retryable=True)
                        raise
                    delay = wait if wait is not None else _backoff(transport_retries, limits.retry)
                    if partial_shown:
                        # Printed text cannot be taken back: say that the cut
                        # reply above is dropped, so the retry's full reply
                        # under it does not read as a second answer.
                        stream_transport.say_or_print_for_caller(1, msgs.RETRY_DROPS_PARTIAL_REPLY.said())
                    transport_retries += 1
                    await retry.wait(transport_retries, limits.retry, delay, e)
                else:
                    telemetry.event("fatal_error", model=model, error=f"{type(e).__name__}: {e}")
                    self._fail(e, retryable=False)
                    raise
            except (ai.ConfigurationError, ai.InstallationError, ai.UnsupportedProviderError, ValueError) as e:
                self._sink.close()
                telemetry.event("fatal_error", model=model, error=f"{type(e).__name__}: {e}")
                self._fail(e, retryable=False)
                raise
        return None

    async def _stream(self, specs: list[dict], ai_tools: Any, max_out: int | None) -> Any:
        request, convo = self._request, self._convo
        self._events.emit(
            "prompt",
            model=request.model,
            provider_id=request.provider_id,
            message_count=len(convo.ai),
            tool_count=len(specs),
            tool_names=[spec["function"]["name"] for spec in specs],
        )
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
        result = await pending if inspect.isawaitable(pending) else pending
        self._sink.close(getattr(result.usage, "reasoning_tokens", None))
        return result

    def _reply(self, result: Any, ai_tools: Any, max_out: int | None, t0: float,
               usage_stale: bool) -> ModelReply:
        """Read the reply, and charge and report the call."""
        model, provider_id, context = self._request.model, self._request.provider_id, self._context
        finish = result.finish_reason
        provider_metadata = (
            getattr(result, "provider_metadata", None)
            or getattr(result.assistant_message, "provider_metadata", None)
        )
        incomplete_reason = (
            getattr(result, "incomplete_reason", None)
            or provider_errors.incomplete_reason_from_metadata(provider_metadata)
        )
        if incomplete_reason:
            finish = provider_errors.incomplete_finish_reason(incomplete_reason)
        usage = result.usage
        seconds = time.time() - t0
        context.last_prompt_tokens = int(getattr(usage, "input_tokens", 0) or 0) if usage else 0
        context.last_cached_tokens = int(getattr(usage, "cache_read_tokens", 0) or 0) if usage else 0
        context.last_incomplete_reason = incomplete_reason
        context.last_max_output_tokens = max_out
        cache_break = compaction.note_response(
            context, model_key=f"{provider_id}/{model}",
            cache_read=context.last_cached_tokens if usage else None, now=time.time(),
        )
        if cache_break is not None:
            self._telemetry.event("prompt_cache_break", model=model, line=cache_break)
            stream_transport.say_for_caller(2, cache_break)
        n_calls = len(result.tool_calls)
        self._telemetry.event("turn_complete", model=model,
                              latency_ms=int((time.time() - t0) * 1000),
                              finish_reason=finish, n_tool_calls=n_calls,
                              incomplete_reason=incomplete_reason,
                              prompt_tokens=context.last_prompt_tokens,
                              cached_tokens=context.last_cached_tokens)
        out_tokens = 0
        if usage:
            out_tokens = int(getattr(usage, "output_tokens", 0) or getattr(usage, "completion_tokens", 0) or 0)
        context.last_output_tokens = out_tokens
        self._status.settle(out_tokens)
        if self._call_stats is not None:
            # Stream-isolated numbers (model_client clocks `ai.stream` itself,
            # free of run_turn's setup/bookkeeping) for honest tok/s and TTFT.
            stream_s = result.elapsed_s or (time.time() - t0)
            self._call_stats.append({
                "ttft_s": result.first_token_s,
                "stream_s": result.elapsed_s,
                "output_tokens": out_tokens,
                "prompt_tokens": context.last_prompt_tokens,
                "cached_tokens": context.last_cached_tokens,
                "tok_per_s": (out_tokens / stream_s) if stream_s > 0 else 0.0,
                "finish_reason": finish,
                "n_tool_calls": n_calls,
            })
        output.sink_of(self._telemetry).emit(output.event(
            "call_stats", label=context.net_label, elapsed_s=time.time() - t0, finish=finish, tool_calls=n_calls,
            tokens=out_tokens, first_token_s=getattr(result, "first_token_s", None),
            prompt_tokens=context.last_prompt_tokens, cached_tokens=context.last_cached_tokens,
            trace=self._trace, suppressed=self._suppress))
        # Charged after its stats line, so a -p run's --cap meter follows it.
        usage_mod.record(usage, model=model, provider_id=provider_id, seconds=seconds)
        return ModelReply(result=result, finish=finish, provider_metadata=provider_metadata,
                          incomplete_reason=incomplete_reason, ai_tools=ai_tools, usage_stale=usage_stale)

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
            self._convo.append(message_times.note_time({"role": "user", "content": note, "steered": True}))
            self._telemetry.event("tool_definitions_sent", chars=len(note))

    async def _recover(self, error: BaseException) -> bool:
        tools = self._registry.openai_specs()
        return await self._budget.recover_overflow(
            error, overflow_round=self._overflow_rounds, tools=tools, specs=self._alias(tools),
        )

    def _fail(self, error: BaseException, *, retryable: bool) -> None:
        self._events.emit("error", error=f"{type(error).__name__}: {error}", retryable=retryable)
        self._events.end("error")
