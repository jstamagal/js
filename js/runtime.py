"""Tool-use loop. Streaming output, typed error handling, telemetry.
Uses ``js.model_client`` for model I/O via the Vercel AI Python SDK (``ai``)."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
import os
import socket
import sys  # noqa: F401 - tests patch sys.stdout through runtime.sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import ai

from . import (
    board,
    config,
    console,
    context_budget,
    context_window,
    display,
    events as event_mod,
    history_record,
    login_defaults,
    memory,
    message_times,
    messages as msgs,
    model_client,
    model_roles,
    output,
    provider_errors,
    providers,
    request_params,
    result_caps,
    retry,
    routing,
    run_cap,
    session_store,
    settings as _settings,
    skills,
    snippets,
    stream_transport,
    tool_calls,
    tool_errors,
    tool_result_messages,
    toolkit as T,
    turn_dispatch,
    turn_settings as _turn_settings,
    usage as usage_mod,
)
from .config import Config, vision_enabled_for_model
from .sampling import Sampling
from .text_bytes import byte_size
from .toolkit import policy as tool_policy
from .toolkit.core import ToolContext
from .toolkit.registry import ToolRegistry, registry_for_roots, stock_registry
from .turn_budget import TurnBudget, TurnConvo, last_user_message_index as _last_user_message_index
from .turn_call import (
    CallLimits,
    ModelCaller,
    ModelMovedError,
    ModelReply,
    ModelRequest,
    cut_off_by_cap,
    dangling_arguments,
)
from .turn_stream import StreamSink, TurnEvents
from .turn_surface import SurfaceJournal

_UNSET = object()


# --------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------

# The events a chat's session.jsonl keeps: calls that failed or had to be
# changed to go through. What a turn did is in its messages.
_RECORDED_EVENTS = frozenset({
    "context_clear_failed", "context_compaction_failed", "context_overflow_silent", "event_handler_error",
    "event_sink_error", "fatal_error", "images_refused", "max_output_escalation_rejected", "prompt_cache_break",
    "provider_retry", "provider_retry_stopped", "retriable_error", "retry_after_too_long",
    "signed_reasoning_dropped", "thinking_turn_restarted", "tool_exception",
})


@dataclass
class Telemetry:
    # The chat whose record keeps its failures; None keeps none.
    session_file: Path | None = None
    trace_sink: object = None  # a .write()-able sink for the full request trace, or None
    # Where the turn's output events go (`output.Sink`); None means js's own:
    # the console, which draws in ``pane``.
    sink: Any = None
    # The window of the REPL's screen it draws in (`screen.Pane`); None writes
    # to sys.stdout and sys.stderr as things happen.
    pane: Any = None
    # The stream an answer is written to with no pane; None is sys.stdout.
    answer_stream: Any = None
    # js's own sink for this telemetry, made on its first event (`output.sink_of`).
    own_sink: Any = field(default=None, init=False, repr=False)
    event_observer: Callable[[str, dict], None] | None = None
    # The `on` table whose `^` handlers keep back what js prints for their
    # events (`events.DEFAULT_OUTPUT`): each turn sets its own.
    hooks: event_mod.EventHooks | event_mod.RefusableOnly | None = field(default=None, repr=False)
    # What serializes its output when it draws in a window of its own; None
    # shares the terminal's (`output.lock_of`).
    lock: Any = field(default=None, repr=False)

    @property
    def watched(self) -> bool:
        """Whether an event the chat does not record (`_RECORDED_EVENTS`) reaches anybody."""
        return self.event_observer is not None or self.trace_sink is not None

    def event(self, kind: str, **fields: Any) -> None:
        if self.event_observer is not None:
            self.event_observer(kind, fields)
        if self.trace_sink is not None:
            with output.LOCK:
                self.trace_sink.write("FLIGHT " + json.dumps({"ts": time.time(), "kind": kind, **fields}, default=str) + "\n")
        if self.session_file is not None and kind in _RECORDED_EVENTS:
            memory.append_event(Path(self.session_file), kind, **fields)


# --------------------------------------------------------------------------
# Tool trace
# --------------------------------------------------------------------------

def _notice(telemetry: Telemetry, message: msgs.Message, *, stderr: bool = False, flush: bool = False,
            **fields: Any) -> None:
    """``message`` as a notice event: a line for stdout, or for stderr."""
    console.emit_event(telemetry, "notice", message=message, fields=fields, stderr=stderr, flush=flush)


# --------------------------------------------------------------------------
# Turn loop
# --------------------------------------------------------------------------

def _turn_request(cfg: Config, *, reasoning_effort_override: Any, max_output_override: Any,
                  sampling: Sampling | None) -> ModelRequest:
    """What this turn's model calls send: ``cfg`` with the overrides that are set."""
    return ModelRequest(
        model=cfg.model,
        provider_id=cfg.provider_id,
        base_url=cfg.provider_base_url,
        api_key=cfg.provider_api_key,
        effort=cfg.reasoning_effort if reasoning_effort_override is _UNSET else reasoning_effort_override,
        max_out=cfg.max_output_tokens if max_output_override is _UNSET else max_output_override,
        thinking_budget=getattr(cfg, "thinking_budget", None),
        headers=model_client.turn_headers(getattr(cfg, "provider_headers", None), cfg),
        extra=routing.provider_extra_params(cfg),
        sampling=sampling,
        cache_key=_cache_key(cfg),
        settings=getattr(cfg, "settings", None),
    )


# OpenAI refuses a `prompt_cache_key` longer than this.
_CACHE_KEY_MAX = 64


def _cache_key(cfg: Config) -> str | None:
    """One conversation, one cache key: OpenAI-compatible endpoints use it to
    route a request to the machine already holding that conversation's prefix.
    Keyed on the agent and the session file's full path, so two concurrent
    sessions do not contend for one prefix even when their files share a name
    in different projects. Hashed, because a derived session's name alone is
    64 hex digits and the key has `_CACHE_KEY_MAX` characters. A session-less
    run sends no key and falls back to the provider's own longest-prefix
    matching."""
    session_file = getattr(cfg, "session_file", None)
    if session_file is None or Path(session_file).name in ("", os.devnull, "null"):
        return None
    identity = f"{cfg.agent_id}\0{session_store.file_key(os.path.expanduser(session_file))}"
    return "js-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:_CACHE_KEY_MAX - 3]


def _prepare_turn_context(context: ToolContext, cfg: Config, request: ModelRequest,
                          vision: bool, registry: ToolRegistry, event_hooks: Any,
                          approve: event_mod.Approve | event_mod.Approval | None = None,
                          ) -> context_budget.TokenState:
    """Set ``context`` up for this turn and return its token state, which
    persists across the turns of one context."""
    # Delegation inherits this turn's effective settings, not a fresh env load
    # or a stale config left on a reused context. Do not mutate the caller's cfg.
    context.config = (
        cfg if (cfg.reasoning_effort, cfg.max_output_tokens, cfg.vision_enabled) == (request.effort, request.max_out, vision)
        else replace(cfg, reasoning_effort=request.effort, max_output_tokens=request.max_out, vision_enabled=vision))
    context.tool_registry = registry
    context.agent_id = cfg.agent_id
    context.attach_chat(cfg.session_file)
    context_window.install_context_window_overrides(cfg)
    context.model = request.model
    context.last_incomplete_reason = None
    context.last_output_tokens = 0
    context.compacted_during_turn = False
    context.context_tokens = 0
    context.tokens_until_compaction = None
    context.turn_status.reset()
    token_state = context_window.token_state(cfg, context)
    context.vision_enabled = context.config.vision_enabled
    # Subagents started through this context answer to this turn's tool_call guards.
    context.tool_call_hooks = event_hooks
    # Each turn owns its cancellation scope. A subagent asks what its parent
    # asks, on the parent's loop, and goes on asking when the parent's turn is
    # cut: it runs on.
    if isinstance(approve, event_mod.Approval):
        context.tool_approval = event_mod.Approval(approve.approve, approve.loop)
    else:
        context.tool_approval = (None if approve is None
                                 else event_mod.Approval(approve, asyncio.get_running_loop()))
    return token_state


def _seconds(limit: float | None) -> str:
    """A clock on the run line: `15s`, or `off` for no limit."""
    return "off" if limit is None else f"{limit:g}s"


def _trace_banner(telemetry: Telemetry, request: ModelRequest, context: ToolContext,
                  resolve_window: Callable[[], int | None], specs: list[dict]) -> None:
    """Show the run line: host, model, provider, window, output cap, effort,
    vision, memory, and the number of tool specs the turn's first request sends."""
    model, provider_id = request.model, request.provider_id
    if provider_id:
        provider_label = provider_id
        base = request.base_url or "provider-default"
    else:
        # model_client.resolve_model sends a model with no provider to its
        # base URL as an OpenAI-compatible endpoint.
        provider_label = "openai-compatible"
        base = request.base_url or "none"
    # ctx is the number that decides when compaction fires and how much room
    # is left to work in; max_out only bounds one reply. Showing the second
    # without the first invites reading 128000 as the window.
    ctx = context_window.configured_context_window(context.config, resolve_window)
    # key=none: no key, or the ENDPOINT_DEFAULT_KEY stand-in. The key itself
    # is never shown.
    dummy_key = _settings.knob(request.settings, "ENDPOINT_DEFAULT_KEY")
    key_state = "set" if request.api_key and request.api_key != dummy_key else "none"
    # The output cap and effort fields show what the built request carries.
    sent = request_params.wire_fields(request_params.build_request_params(
        model_id=model, provider_id=provider_id, provider_base_url=request.base_url,
        max_output_tokens=request.max_out, reasoning_effort=request.effort,
        thinking_budget=request.thinking_budget, provider_extra=request.extra,
        sampling=request.sampling, cache_key=request.cache_key, settings=request.settings))
    bits = [f"host={socket.gethostname()}",
            f"model={routing.shown_model(context.config, model, provider_id)}",
            f"key={key_state}",
            f"wire={routing.resolve_wire(provider_id).name}",
            f"provider={provider_label}",
            f"base={base}",
            f"ctx={ctx if ctx else 'unknown'}",
            f"max_out={sent.get('max_out', 'provider-default')}"]
    bits.extend(f"{name}={sent[name]}" for name in ("effort", "thinking", "DEEPSEEK_REASONING_TOKENS_MAX")
                if name in sent)
    clocks = retry.StreamLimits.from_settings(request.settings)
    bits.append(f"connect_timeout={_seconds(clocks.connect)}")
    bits.append(f"first_byte_timeout={_seconds(clocks.first_byte)}")
    bits.append(f"vision={'on' if context.vision_enabled else 'off'}")
    bits.append(f"tools={len(specs)}")
    console.emit_event(telemetry, "run_line", fields=bits,
                       debug=display.debugging(getattr(context.config, "settings", None)))


def _note_user_skill(messages: list[dict], registry: ToolRegistry) -> None:
    """Mark a skill the user invoked in the turn's opening message as loaded."""
    opening = _last_user_message_index(messages)
    user_skill = skills.user_invoked_skill(messages[opening].get("content")) if opening is not None else None
    note_skill_loaded = getattr(registry, "note_skill_loaded", None)
    if user_skill and callable(note_skill_loaded):
        note_skill_loaded(user_skill)


async def _record_assistant(reply: ModelReply, *, cfg: Config, request: ModelRequest, system: str,
                            messages: list[dict], convo: TurnConvo, registry: ToolRegistry,
                            context: ToolContext, token_state: context_budget.TokenState,
                            telemetry: Telemetry, events: TurnEvents, sink: StreamSink,
                            suppress_output: bool) -> tuple[list[tool_calls.PendingToolCall], str | None, ToolRegistry]:
    """Append the reply to the history and the convo. Returns the tool calls
    to run, the reply's incomplete reason, and the registry that authorizes
    the calls: the surface this model call saw."""
    result = reply.result
    text = result.text
    pending_calls = [
        tool_calls.PendingToolCall(id=call.id, name=call.name, arg_chunks=[call.arguments])
        for call in result.tool_calls
    ]
    incomplete_reason = result.incomplete_reason
    message, reasoning_blocks = result.assistant_message, result.reasoning_blocks
    if incomplete_reason and pending_calls and dangling_arguments(pc.arguments() for pc in pending_calls):
        notice = tool_calls.truncated_tool_call_notice(incomplete_reason, pending_calls)
        telemetry.event(
            "tool_call_dropped",
            reason="incomplete_truncated_args",
            incomplete_reason=incomplete_reason,
            n_tool_calls=len(pending_calls),
            tools=[pc.name for pc in pending_calls],
        )
        if not suppress_output:
            sink.text(("\n\n" if text else "") + notice)
            sink.close()
        text = f"{text}\n\n{notice}" if text else notice
        pending_calls = []
        # A rewritten reply keeps no signed reasoning, so no thinking blocks.
        message, reasoning_blocks = ai.assistant_message(text), None

    # Freeze dispatch authorization to the schemas this model call saw.
    # Discovery may mutate the turn surface while this batch runs, but a
    # newly loaded tool is callable only after its schema is emitted on
    # the next model iteration.
    dispatch_registry = registry.dispatch_registry()
    if pending_calls:
        pending_calls, batch_stats = tool_calls.normalize_tool_call_batch(
            pending_calls, dispatch_registry, context,
            [message.get("tool_call_id") for message in messages if message.get("role") == "tool"])
        for received, tool in batch_stats.repaired:
            telemetry.event("tool_name_repaired", received=received, tool=tool)
        telemetry.event(
            "tool_call_batch_normalized",
            received=batch_stats.received,
            retained=batch_stats.retained,
            duplicate=batch_stats.duplicate,
            invalid=batch_stats.invalid,
        )

    record = history_record.assistant_record(
        message, pending_calls, reasoning_content=result.reasoning, reasoning_blocks=reasoning_blocks,
        provider_metadata=result.provider_metadata, incomplete_reason=incomplete_reason,
        provider_id=request.provider_id, model_id=request.model,
    )
    text = history_record.said(record)
    convo.append(message_times.note_time(record))
    # Recorded in full now; a later ^C in this turn must not re-append it.
    sink.clear()
    context.context_tokens = token_state.record_provider_usage(
        None if reply.usage_stale else result.usage,
        messages=messages,
        system=system,
        tools=reply.specs,
    )
    if text:
        payload = {"text": text, "finish_reason": result.finish_reason}
        if incomplete_reason:
            payload["incomplete_reason"] = incomplete_reason
        await events.emit_waiting("response", **payload)
    return pending_calls, incomplete_reason, dispatch_registry


def _send_resume_nudge(convo: TurnConvo, *, n: int, limit: int,
                       incomplete_reason: str | None, model: str, telemetry: Telemetry,
                       suppress_output: bool) -> None:
    """Keep the partial reply and ask the model to carry on from where the
    cap cut it."""
    nudge = history_record.js_message(snippets.render("output-limit-resume"), resume_nudge=True)
    convo.append(nudge)
    telemetry.event("max_output_resume", model=model, n=n, incomplete_reason=incomplete_reason)
    if not suppress_output:
        _notice(telemetry, msgs.MAX_OUTPUT_RESUMING, stderr=True, flush=True, n=n, limit=limit)


async def _record_tool_results(pending_calls: list[tool_calls.PendingToolCall], *, cfg: Config, trace: bool,
                               messages: list[dict], convo: TurnConvo, registry: ToolRegistry,
                               dispatch_registry: ToolRegistry, context: ToolContext,
                               error_tracker: tool_errors.ToolErrorTracker,
                               repeats: tool_calls.RepeatedCalls, telemetry: Telemetry,
                               events: TurnEvents) -> list[tuple[tool_calls.PendingToolCall, dict, Any]]:
    """Run the batch and append its results to the history and the convo.
    Returns the (call, arguments, result) records of the calls that ran.

    Each result becomes one history record (`tool_result_messages.tool_result_record`)
    and the convo is built from those records, so later turns and a resumed
    session send the same messages this turn does."""
    # A tool_discovery `call` runs as the loaded tool's own call: hooks,
    # approval, dispatch and the screen see that tool. Its result is
    # recorded under the name the model called, beside the model's call.
    called_as: dict[str, str] = {}
    for index, pc in enumerate(pending_calls):
        if (inner := tool_calls.through_discovery(pc, dispatch_registry, context)) is not None:
            called_as[pc.id] = pc.name
            pending_calls[index] = inner
    for pc in pending_calls:
        telemetry.event("tool_scheduled", tool=pc.called_name or pc.name, call_id=pc.id)
    for index, pc in enumerate(pending_calls):
        call = {"id": pc.id, "name": tool_calls.canonical_tool_call_name(pc.name, registry),
                "arguments": pc.canonical_arguments()}
        emission = await events.emit_waiting("tool_call", **call)
        refusal = event_mod.refusal_of(emission)
        rewrite = event_mod.arguments_of(emission)
        if not refusal and rewrite is not None and pc.validation_error is None:
            # An `on tool_call` handler rewrote the arguments: the call runs
            # with them, and the model's history keeps its own.
            pc = pending_calls[index] = tool_calls.rewritten_call(pc, rewrite, dispatch_registry)
            call["arguments"] = pc.arguments()
            telemetry.event("tool_call_rewritten", tool=pc.called_name or pc.name, call_id=pc.id)
            if pc.validation_error is not None:
                telemetry.event("tool_call_refused", tool=pc.called_name or pc.name, call_id=pc.id, refusal=pc.validation_error)
                continue
        if refusal and pc.validation_error is None:
            # An `on tool_call` handler refused it: the call never runs
            # and the model reads the refusal as its result.
            pending_calls[index] = replace(pc, validation_error=refusal, refused=True)
            telemetry.event("tool_call_refused", tool=pc.called_name or pc.name, call_id=pc.id, refusal=refusal)
        elif pc.validation_error is None and context.tool_approval is not None:
            refusal = await context.tool_approval.refusal(context.asked(call))
            if refusal is not None:
                pending_calls[index] = replace(pc, validation_error=refusal, refused=True)
                telemetry.event("tool_call_refused", tool=pc.called_name or pc.name, call_id=pc.id, via="approval", refusal=refusal)
    # Tools are sync (subprocess, file I/O); leaf calls fan out to a worker
    # thread so the shared loop stays free while they execute. Fan-out (task)
    # calls are awaited ON the loop instead, so a parent turn
    # never parks a dispatch thread its descendants need (see turn_dispatch.dispatch_batch).
    progress = turn_dispatch.DispatchProgress()
    context.turn_status.tool_begin([tool_calls.canonical_tool_call_name(pc.name, registry) for pc in pending_calls])
    try:
        await turn_dispatch.dispatch_batch(
            pending_calls,
            telemetry,
            cfg.max_tool_result_bytes,
            trace,
            error_tracker,
            dispatch_registry,
            context,
            asyncio.get_running_loop(),
            progress,
        )
    finally:
        # The task holds every result whole, and an idle window may stay for days.
        context.stops.batch = None
        context.turn_status.tool_end()
        # Also runs on cancellation, before the REPL persists the turn
        # and balances genuinely unanswered calls with orphan markers.
        dispatch_records = [progress.records[pc.id] for pc in pending_calls
                            if pc.id in progress.records]
        capped = result_caps.cap_batch_results(
            [r for _, _, r in dispatch_records],
            getattr(cfg, "max_tool_results_per_turn_bytes", 0),
            context=context,
        )
        if run_cap.leg is not None:
            from . import prompt_limit

            room = prompt_limit.results_bytes(run_cap.leg, map(tool_result_messages.provider_text, capped))
            capped = result_caps.cap_batch_results(capped, room, context=context, limit_name="--leg")
        reconciled: list[tuple[tool_calls.PendingToolCall, dict, Any]] = []
        for (pc, args, _whole), new_result in zip(dispatch_records, capped, strict=True):
            name = tool_calls.canonical_tool_call_name(pc.name, registry)
            # Told after the caps, so no cut takes it away.
            if (reminder := repeats.reminder(name, pc.arguments())) is not None:
                new_result = tool_calls.with_reminder(new_result, reminder)
                telemetry.event("tool_call_repeated", tool=name, call_id=pc.id, repeats=repeats.count)
            if context.stops.interrupted is not None and pc.id in progress.cut:
                new_result = tool_calls.with_reminder(new_result, snippets.render("tool-stopped"))
            reconciled.append((pc, args, new_result))
        dispatch_records = reconciled
        records: list[dict] = []
        for pc, _args, result_value in dispatch_records:
            name = tool_calls.canonical_tool_call_name(pc.name, registry)
            record = tool_result_messages.tool_result_record(pc.id, called_as.get(pc.id, name),
                                                             result_value)
            records.append(message_times.note_time(record, progress.finished.get(pc.id)))
        cap = run_cap.active()
        if records and cap is not None and cap.ran_out is None:
            from .toolkit import subagents

            # Its last call, and the results at a token for two bytes; the others running take as much each.
            step = (context.last_prompt_tokens - context.last_cached_tokens + context.last_output_tokens
                    + sum(byte_size(record["content"]) for record in records) // 2)
            told = cap.told(context.task_owner, step * max(1, subagents.running_count()))
            records[-1]["content"] = f"{records[-1]['content']}\n\n{told}"
        # One append for the batch: its media follow all of its tool messages.
        convo.append(*records)
        for pc, _args, result_value in dispatch_records:
            name = tool_calls.canonical_tool_call_name(pc.name, registry)
            await events.emit_waiting("tool_result", id=pc.id, name=name,
                                      result=result_value if pc.told is None else pc.told)
    return dispatch_records


def _steer_off_repeated_errors(due: list[tuple[str, int]], *, convo: TurnConvo,
                               telemetry: Telemetry) -> None:
    """Tell the model, in one message that joins the running turn, to stop
    retrying each tool in ``due`` (tool, repeats)."""
    text = "\n".join(snippets.render('repeated-tool-error', TOOL=name, COUNT=count)
                     for name, count in due)
    message = history_record.js_message(text, steered=True)
    convo.append(message_times.note_time(message))
    for name, count in due:
        telemetry.event("tool_error_steered", tool=name, repeats=count)


async def _take_steer(steer: Callable[[], dict | None | Awaitable[dict | None]], convo: TurnConvo,
                      telemetry: Telemetry, suppress_output: bool) -> None:
    """Append the message ``steer`` returns, if any, at this tool boundary."""
    steered = steer()
    if inspect.isawaitable(steered):
        steered = await steered
    if steered is not None:
        # What js hands over unasked (task results, the board) is not news
        # to the owner: only a line someone typed is announced.
        handed_over = steered.pop(board.HANDOVER, False)
        convo.append(message_times.note_time(steered))
        telemetry.event("steered", message_index=len(convo.messages) - 1)
        if not suppress_output and not handed_over:
            _notice(telemetry, msgs.STEERED, flush=True)


async def run_turn_async(cfg: Config, system: str, messages: list[dict],
             telemetry: Telemetry,
             trace: bool = True,
             reasoning_effort_override: str | None | object = _UNSET,
             max_output_override: int | None | object = _UNSET,
             tool_registry: ToolRegistry | None = None,
             tool_context: ToolContext | None = None,
             suppress_output: bool = False,
             sampling: Sampling | None = None,
             call_stats: list[dict] | None = None,
             event_hooks: event_mod.EventHooks | event_mod.RefusableOnly | None = None,
             mcp_host: Any = None,
             steer: Callable[[], dict | None | Awaitable[dict | None]] | None = None,
             event_sink: Callable[[str, dict], None] | None = None,
             approve: event_mod.Approve | event_mod.Approval | None = None,
             *, skill_catalog: skills.SkillCatalog | None = None,
             checkpoint: Callable[[], None] | None = None) -> None:
    """One user turn → tool-use loop until the model stops. The real primitive:
    it awaits the model stream and runs tool dispatch in a thread executor, so it
    NEVER blocks the loop — many turns/subagents run concurrently. Mutates
    `messages` in place so the caller can persist new entries.

    ``steer`` is called at each tool boundary: after a batch's results are
    recorded, when another model call follows. It returns a user message or
    None, directly or as an awaitable. A returned message is appended there, so
    the model reads it before choosing its next tool call.

    ``event_sink`` sees every event this turn emits, as ``(event, payload)``:
    the `events.CANONICAL_EVENT_NAMES` the turn raises, with the turn's usage
    totals added to ``turn_end``, and ``usage`` after each model call charged
    to the session (`js.usage`). Subagent turns do not reach it.

    ``approve`` (`events.Approve`) is awaited for each tool call the
    `tool_call` handlers let through, one call at a time, before the batch
    runs. It returns None to let the call run, or the line the model reads as
    the refused call's result. Subagents started in this turn and tool calls
    from kernel cells answer to it too. None runs every call.

    ``skill_catalog`` supplies this turn's skill discovery policy and the
    built-in skill tool's catalog. None discovers skills from the usual roots.

    ``checkpoint`` is called, off the loop, after each batch of tool results is
    recorded: `messages` then holds every assistant message with all its
    results, so the caller can save it and a killed process keeps the turn. A
    turn that fails or is cancelled calls it once more, before `turn_end`.

    ``reasoning_effort_override`` and ``max_output_override`` win over what
    ``cfg`` and the model's saved login defaults give; the model and its route
    are ``cfg``'s. When they are a role's (`Config.pick`) and the model fails
    for good, the turn says so and goes on with the role's next entry from
    where it stands; ``tool_context.moved_to`` is then the Config to go on with.
    """
    context = tool_context or T.STOCK_CONTEXT
    events, tried = None, set()
    now = config.on_live_entry(cfg)
    while True:
        if now is not cfg:
            # Its role is on another entry than the caller's: the caller goes on with it.
            sampling, context.moved_to = None, now
            if (worker := context.task_worker) is not None:
                worker.model = providers.qualified_model_id(now.provider_id, now.model)
        try:
            return await _run_turn(
                now, system, messages, telemetry, trace=trace, reasoning_effort_override=reasoning_effort_override,
                max_output_override=max_output_override, tool_registry=tool_registry, tool_context=context,
                suppress_output=suppress_output, sampling=sampling, call_stats=call_stats, event_hooks=event_hooks,
                mcp_host=mcp_host, steer=steer, event_sink=event_sink, approve=approve, skill_catalog=skill_catalog,
                checkpoint=checkpoint, begun=events, tried=tried)
        except ModelMovedError as moved:
            now, events = moved.cfg, moved.events


def _tell_passed(cfg: Config, context: ToolContext) -> None:
    """Say which entries of its role ``cfg`` was moved past, and why, once a
    chat, its subagents included."""
    pick = getattr(cfg, "pick", None)
    if passed := model_roles.news(pick, context.passed_told):
        stream_transport.say_or_print_for_caller(msgs.ROLE_MOVED.said(
            passed=model_roles.reasons(passed), model=providers.qualified_model_id(cfg.provider_id, cfg.model)))


async def _run_turn(cfg: Config, system: str, messages: list[dict], telemetry: Telemetry, *, trace: bool,
                    reasoning_effort_override: Any, max_output_override: Any, tool_registry: ToolRegistry | None,
                    tool_context: ToolContext, suppress_output: bool, sampling: Sampling | None,
                    call_stats: list[dict] | None, event_hooks: Any, mcp_host: Any, steer: Any, event_sink: Any,
                    approve: Any, skill_catalog: skills.SkillCatalog | None, checkpoint: Callable[[], None] | None,
                    begun: TurnEvents | None, tried: set[str]) -> None:
    """`run_turn_async` on one model. ``begun`` are the events of a turn that
    another entry of the role began, and ``tried`` the entries it was on.
    Raises `ModelMovedError` when the model fails for good and its role has
    another."""
    if sampling is None:
        # The sampling of the model this turn runs, resolved like every other.
        sampling = login_defaults.sampling(cfg)
    cfg = login_defaults.for_turn(cfg)
    _settings.bind_live_settings(getattr(cfg, "settings", None))
    request = _turn_request(
        cfg, reasoning_effort_override=reasoning_effort_override, max_output_override=max_output_override,
        sampling=sampling,
    )
    model, provider_id = request.model, request.provider_id
    base_registry = tool_registry or stock_registry()
    ceiling = getattr(tool_context, "tool_ceiling", None)
    if ceiling is not None:
        base_registry = base_registry.within(ceiling)
        mcp_host = None
    profile = tool_calls.resolve_alias_profile(getattr(cfg, "settings", {}) or {}, model, provider_id, base_registry)
    base_registry = base_registry.with_public_aliases(profile)
    alias_map = base_registry.public_aliases
    vision = vision_enabled_for_model(model, getattr(cfg, "settings", None),
                                      provider_id=provider_id, base_url=request.base_url)
    convo = TurnConvo(system, messages, provider_id=provider_id, model=model, vision=vision, tool_aliases=alias_map,
                      before=tool_context.cached_request)
    active_context = tool_context
    owns_mcp_host = mcp_host is None
    if owns_mcp_host and ceiling is None and getattr(cfg, "mcp", None) is not None and getattr(cfg.mcp, "servers", ()):
        from .mcp.host import MCPHost  # only a run with servers pays for the client

        mcp_host = MCPHost(cfg.mcp, telemetry=telemetry)
    try:
        # A fresh registry rechecks current policy and aliases while restoring the
        # session's visibility. Marks survive compaction and process restarts.
        # A tool that cannot run here is left off the surface the model sees,
        # judged by this turn's settings (a keyed search tool by its API key).
        _turn_settings.install(active_context, cfg)
        active_context.config = cfg  # GROK_SEARCH_MODEL can name one of its roles
        lookup = base_registry.grok_lookup(active_context, model)
        if lookup is not None and lookup.offered is None:
            await asyncio.to_thread(lookup.settle)
        runnable_registry, left_out = base_registry.runnable(active_context, model)
        for name, reason in left_out.items():
            telemetry.event("tool_unpublished", tool=name, reason=reason)
        def pool(name: str) -> Any:
            # Any tool js has, for the operator's `/tools session NAME`.
            everything = registry_for_roots(getattr(cfg, "prompt_roots", ()) or (), flags=tool_policy.schema_flags(cfg))
            return everything.runnable_tool(name, active_context, model)

        active_registry = runnable_registry.lazy_surface(
            active_context.cwd, mcp_host=mcp_host, disabled_skills=cfg.skills_disabled,
            skill_catalog=skill_catalog, pool=pool if ceiling is None else None)
        active_context.skill_catalog = skill_catalog
        surface = SurfaceJournal(getattr(cfg, "session_file", None), active_context.unsaved_surfaces,
                                 agent_id=cfg.agent_id, registry=active_registry)
        token_state = _prepare_turn_context(active_context, cfg, request, vision, active_registry, event_hooks, approve)
        turn_approval = active_context.tool_approval
        turn_status = active_context.turn_status

        events = begun or TurnEvents(event_hooks, event_sink, telemetry, model=model, provider_id=provider_id)
        telemetry.hooks = event_hooks
        if mcp_host is not None:
            mcp_host.telemetry = telemetry
            mcp_host.event_sink = events.emit_beside
            # Its servers start under this turn's jail settings.
            mcp_host.tool_context = active_context
        if begun is not None:
            events.moved(model, provider_id)

        def after_failure(error: Exception) -> Config | None:
            if isinstance(error, snippets.SnippetError) or getattr(cfg, "pick", None) is None:
                return None
            tried.add(cfg.pick.entry)
            following = config.after_failure(cfg, error)
            return None if following is None or following.pick.entry in tried else following

        resolve_window = functools.partial(context_window.resolve_context_window, model, provider_id, request.base_url)

        sink = StreamSink(telemetry, turn_status, events, settings=getattr(cfg, "settings", None),
                          suppress_output=suppress_output)
        budget = TurnBudget(
            cfg, convo, token_state, active_context, telemetry=telemetry, turn_status=turn_status,
            emit=events.emit_waiting, resolve_window=resolve_window,
        )
        limits = CallLimits.from_settings(getattr(cfg, "settings", None))
        caller = ModelCaller(
            request, limits, convo=convo, budget=budget, sink=sink, events=events, telemetry=telemetry,
            context=active_context, turn_status=turn_status, registry=active_registry,
            alias=functools.partial(tool_calls.aliased_tool_specs, alias_map=alias_map), mcp_host=mcp_host,
            call_stats=call_stats, trace=trace, suppress_output=suppress_output,
            # The run line counts the specs the first request sends: the
            # surface after the session's loads and `/tools` change.
            on_first_specs=(functools.partial(_trace_banner, telemetry, request, active_context, resolve_window)
                            if trace else None),
            after_failure=after_failure,
        )
        error_tracker = tool_errors.ToolErrorTracker.from_settings(getattr(cfg, "settings", None))
        repeats = tool_calls.RepeatedCalls()

        output_token = output.set_sink(output.sink_of(telemetry))
        net_role_token = stream_transport.set_role(
            active_context.net_label, agent=cfg.agent_id, status=turn_status,
        )

        def say_network(line: Any, debug: bool, fallback: bool) -> None:
            if not debug or display.debugging(getattr(cfg, "settings", None)):
                console.emit_event(telemetry, "network", line=line, debug=debug, fallback=fallback or debug)

        net_output_token = stream_transport.set_output(say_network)
        usage_token = usage_mod.start(usage_mod.Meter(
            (usage_mod.session_key(getattr(cfg, "session_file", None), active_context),
             *getattr(active_context, "usage_chain", ())),
            on_call=events.on_usage,
        ))
    except BaseException:
        # Setup failed before the turn's own try: the host it owns (and
        # every MCP server process it started) is closed here instead.
        if owns_mcp_host and mcp_host is not None:
            await mcp_host.close()
        raise
    try:
        if begun is None:
            await events.start(len(messages))
        _tell_passed(cfg, active_context)
        # The eager MCP servers' tools are on the surface from the first call.
        for server, error in await active_registry.connect_eager():
            _notice(telemetry, msgs.MCP_EAGER_SERVER_DOWN, server=server, error=" ".join(error.split())[:240])
        await surface.restore()
        _note_user_skill(messages, active_registry)
        durable_side_effects_started = False
        resumes_sent = 0
        while True:
            reply = await caller.call(phase="midturn" if durable_side_effects_started else "preflight")
            pending_calls, incomplete_reason, dispatch_registry = await _record_assistant(
                reply, cfg=cfg, request=request, system=system, messages=messages, convo=convo,
                registry=active_registry, context=active_context, token_state=token_state,
                telemetry=telemetry, events=events, sink=sink, suppress_output=suppress_output,
            )
            durable_side_effects_started = True
            resuming = (
                not pending_calls
                and resumes_sent < limits.max_output_resumes
                and cut_off_by_cap(incomplete_reason, [])
            )
            kept_back = provider_errors.is_refusal(incomplete_reason) and await events.refused(
                msgs.RESPONSE_INCOMPLETE.words(reason=incomplete_reason))
            if incomplete_reason and not kept_back and not suppress_output and not resuming:
                _notice(telemetry, msgs.RESPONSE_INCOMPLETE, stderr=True, flush=True, reason=incomplete_reason)
            if resuming:
                resumes_sent += 1
                _send_resume_nudge(convo, n=resumes_sent, limit=limits.max_output_resumes,
                                   incomplete_reason=incomplete_reason, model=model,
                                   telemetry=telemetry, suppress_output=suppress_output)
                continue
            if not pending_calls:
                if incomplete_reason:
                    await events.end_waiting("incomplete", finish_reason=reply.result.finish_reason, incomplete_reason=incomplete_reason)
                else:
                    await events.end_waiting("stop")
                return
            await _record_tool_results(
                pending_calls, cfg=cfg, trace=trace, messages=messages, convo=convo,
                registry=active_registry, dispatch_registry=dispatch_registry, context=active_context,
                error_tracker=error_tracker, repeats=repeats, telemetry=telemetry, events=events,
            )
            if checkpoint is not None:
                await asyncio.to_thread(checkpoint)
            due = error_tracker.steer_due()
            if due:
                _steer_off_repeated_errors(due, convo=convo, telemetry=telemetry)
            if steer is not None:
                await _take_steer(steer, convo, telemetry, suppress_output)
    except ModelMovedError:
        raise
    except BaseException as _turn_exc:  # noqa: BLE001
        if turn_approval is not None:
            turn_approval.cancel()
        # turn_start is emitted unconditionally, so every exit pairs it with
        # exactly one turn_end: cancellation (CancelledError /
        # KeyboardInterrupt) ends "cancelled", an unexpected Exception ends
        # "error", and an exit that already ended the turn adds nothing.
        # Either way the answer streamed so far is finished where it stands:
        # left open, the next reply would take over its place on the screen.
        sink.close()
        reason, detail = "error", {"error": f"{type(_turn_exc).__name__}: {_turn_exc}"}
        if not isinstance(_turn_exc, Exception):
            reason, detail = "cancelled", {}
            sink.commit_partial(messages)
            if active_context.stops.interrupted is not None:
                # Before a save gives the calls without a result one that says it was lost.
                messages[:] = memory.balance_orphaned_tool_calls(messages, lost=snippets.render("tool-stopped"))
            for stop in active_context.stops.cut:
                stop()
        try:
            # First: a js told to end is killed while a turn_end handler that takes too long runs.
            if checkpoint is not None:
                checkpoint()
        finally:
            if not events.ended:
                if reason == "error":
                    await events.failed(_turn_exc, to_sink=False)
                await events.end_waiting(reason, **detail)
        raise
    finally:
        sink.close_reasoning()
        console.settle_tool_trace(telemetry)
        usage_mod.stop(usage_token)
        stream_transport.reset_role(net_role_token)
        stream_transport.reset_output(net_output_token)
        output.reset_sink(output_token)
        turn_status.reset()
        active_context.stops.cut.clear()
        if owns_mcp_host and mcp_host is not None:
            await mcp_host.close()
