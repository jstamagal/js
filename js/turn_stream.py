"""What a turn shows and tells while it runs: its events, and the streamed reply.

`TurnEvents` raises a turn's events to its ON hooks and its event sink, and
tallies the usage the turn is charged.

`StreamSink` takes the chunks of a streamed reply. It sends them on as output
events, and keeps what streamed until the assistant record is appended, so a
turn cancelled mid-stream can still record it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from typing import Any

from . import (
    display,
    events,
    message_times,
    network_display,
    output,
    owning_loop,
    settings as _settings,
    usage as usage_mod,
)


class TurnEvents:
    def __init__(self, hooks: Any, sink: Any, telemetry: Any, *, model: str, provider_id: str | None):
        self._hooks = hooks
        self._sink = sink
        self._telemetry = telemetry
        self._model = model
        self._provider_id = provider_id
        self.usage = usage_mod.Tally()
        self.ended = False
        # The events of `emit_beside` whose handlers have not ended, in order.
        self._beside: list[asyncio.Task] = []

    def _emit_sink(self, event: str, payload: dict[str, Any]) -> None:
        if self._sink is not None:
            try:
                self._sink(event, payload)
            except Exception as exc:  # noqa: BLE001 - an observer never breaks the turn
                self._telemetry.event("event_sink_error", event=event, error=f"{type(exc).__name__}: {exc}")
                output.failed_once("turn event sink", exc)

    async def emit_waiting(self, event: str, *, sink_extra: dict | None = None, **payload: Any) -> Any:
        """Raise ``event`` to the ON hooks and the event sink; the emission, or
        None when this turn has no hooks. ``sink_extra`` fields reach the sink
        only. The event loop is free while a handler's command runs."""
        self._emit_sink(event, {**payload, **(sink_extra or {})})
        if self._hooks is None:
            return None
        return events.recorded(await self._hooks.emit_waiting(event, **payload), self._telemetry)

    def emit_started(self, event: str, **payload: Any) -> asyncio.Task | None:
        """`emit_waiting` for code that is no coroutine: None when the handlers
        have ended, else the task that waits for a command of theirs."""
        # A task for each streamed chunk would cost more than all else here does.
        handlers_for = getattr(self._hooks, "handlers_for", None)  # a program's own table may lack it
        if self._hooks is None or (handlers_for is not None and not handlers_for(event)):
            self._emit_sink(event, payload)
            if self._hooks is not None:
                self._hooks.emit(event, **payload)
            return None
        return owning_loop.at_once(self.emit_waiting(event, **payload))

    def emit_beside(self, event: str, **payload: Any) -> None:
        """Raise ``event`` for what nothing waits on, an MCP server's message:
        its handlers run beside the turn, after those of the one before it.
        turn_end waits for them."""
        self._beside = [task for task in self._beside if not task.done()]

        async def after(earlier: list[asyncio.Task]) -> None:
            if earlier:
                await asyncio.wait(earlier)
            await self.emit_waiting(event, **payload)

        if (task := owning_loop.at_once(after(self._beside[-1:]))) is not None:
            self._beside.append(task)

    async def failed(self, error: BaseException, *, to_sink: bool) -> None:
        """Raise `error` for what ends the turn, once."""
        if events.was_raised(error):
            return
        payload = network_display.error_payload(error)
        if to_sink:
            self._emit_sink("error", payload)
        if self._hooks is not None:
            events.recorded(await self._hooks.emit_waiting("error", **payload), self._telemetry)
            error.js_event_raised = True

    async def refused(self, why: str) -> bool:
        """Raise `error` for a reply its provider stopped, and return whether
        a handler keeps back js's line about it. The sink reads that in
        turn_end's reason."""
        if self._hooks is None:
            return False
        events.recorded(await self._hooks.emit_waiting("error", error=why, retryable=False), self._telemetry)
        # A program's own table may only emit.
        keeps_back = getattr(self._hooks, "keeps_back", None)
        return keeps_back is not None and keeps_back("refusal")

    async def start(self, message_count: int) -> None:
        await self.emit_waiting("turn_start", model=self._model, provider_id=self._provider_id, message_count=message_count)

    def moved(self, model: str, provider_id: str | None) -> None:
        """The turn goes on with another model."""
        self._model, self._provider_id = model, provider_id

    async def end_waiting(self, reason: str, **extra: Any) -> None:
        """Raise turn_end; the event sink also gets the turn's usage totals."""
        if self._beside:
            if reason == "cancelled":
                for task in self._beside:
                    task.cancel()
            await asyncio.wait(self._beside)
        self.ended = True
        await self.emit_waiting("turn_end", reason=reason, model=self._model, provider_id=self._provider_id,
                                sink_extra={"usage": self.usage.as_dict()}, **extra)

    def on_usage(self, call: usage_mod.CallUsage, session: usage_mod.UsageTotals) -> None:
        """The usage meter's callback: tally ``call`` and tell the event sink."""
        self.usage.add(call)
        self._emit_sink("usage", {**call.as_dict(), "session": session.as_dict()})


class StreamSink:
    """``text`` and ``reasoning`` are the ``on_text`` and ``on_reasoning``
    callbacks of one model call. Each chunk goes to the turn status, and as
    an ``answer`` or ``reasoning`` output event to the telemetry's sink
    (`output.sink_of`), which draws the answer and the reasoning; ``close``
    ends both. The events say ``suppressed`` when ``suppress_output`` is set,
    and js's console then shows nothing. MARKDOWN is read for each chunk, as
    it is drawn now. The text also reaches the ``stream`` event, and is drawn
    once its handlers have ended: ``text`` returns what to await when a command
    of theirs still runs."""

    def __init__(self, telemetry: Any, turn_status: Any, events: TurnEvents, *,
                 settings: dict | None, suppress_output: bool):
        self._telemetry = telemetry
        self._status = turn_status
        self._events = events
        self._suppress = suppress_output
        self._settings = settings if isinstance(settings, dict) else None
        self._key = output.Key()
        # Streamed and not yet recorded.
        self._text = ""
        self._reasoning: list[str] = []
        self._answer_open = False
        self._reasoning_open = False
        # The last chunk was the answer's, and the display was told.
        self._answering = False
        self._output("stream_open")

    def _output(self, name: str, /, **fields: Any) -> None:
        output.sink_of(self._telemetry).emit(output.event(name, stream=self._key, **fields))

    @property
    def shown(self) -> bool:
        """Reply text of this call is already on the screen or stdout."""
        return not self._suppress and bool(self._text)

    def clear(self) -> None:
        """Forget what streamed: at the start of each model call, and once
        the reply is in the history, so a later cancel does not append it again."""
        self._text = ""
        self._reasoning.clear()

    def reasoning(self, chunk: str) -> None:
        if not chunk:
            return
        self._reasoning.append(chunk)
        self._reasoning_open = True
        self._answering = False
        self._status.stream(chunk)
        self._output("reasoning", text=chunk, debug=display.debugging(self._settings), suppressed=self._suppress)

    def text(self, chunk: str) -> Awaitable[None] | None:
        if not chunk:
            return None
        self._answer_open = True
        if not self._answering:
            self._answering = True
            self._output("answer_started", suppressed=self._suppress)
        self._text += chunk
        self._status.stream(chunk)
        handlers = self._events.emit_started("stream", text=chunk)
        if handlers is not None:
            return self._answer_after(handlers, chunk)
        self._answer(chunk)
        return None

    async def _answer_after(self, handlers: asyncio.Task, chunk: str) -> None:
        await handlers
        self._answer(chunk)

    def _answer(self, chunk: str) -> None:
        self._output("answer", text=chunk, markdown=_settings.display_value(self._settings, "MARKDOWN") is not False,
                     suppressed=self._suppress)

    def close(self, reasoning_tokens: int | None = None) -> None:
        """Finish the answer and reasoning of this call."""
        if self._answer_open:
            self._answer_open = self._answering = False
            self._output("answer_end", suppressed=self._suppress)
        self.close_reasoning(reasoning_tokens)

    def close_reasoning(self, tokens: int | None = None) -> None:
        if self._reasoning_open:
            self._reasoning_open = False
            self._output("reasoning_end", tokens=tokens)

    def commit_partial(self, messages: list[dict]) -> None:
        """Append what streamed and was not recorded, as an assistant record
        with incomplete_reason "cancelled". A partial record marks progress
        even when its reasoning was hidden, so the caller keeps the turn."""
        partial = self._text
        partial_reasoning = "".join(self._reasoning)
        self.clear()
        if not partial and not partial_reasoning:
            return
        record = {"role": "assistant", "content": partial, "incomplete_reason": "cancelled"}
        if partial_reasoning:
            record["reasoning_content"] = partial_reasoning
        messages.append(message_times.note_time(record))
