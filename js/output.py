"""Structured output: the one shape every js output event takes on its way to
a view.

A turn emits `OutputEvent`s instead of writing to stdout; a `Sink` renders
them. `Telemetry.sink` is the sink a turn emits to; without one, `sink_of`
gives js's own, the console
(`js/console.py`). Library callers can scope a sink with ``using_sink``;
``emit`` sends it an event, or uses the console by default.
See docs/nonblocking-windows.md.

The loop's events, and their fields:

    tool_call      call, name, args, malformed, context, traced, deferred
    tool_result    call, name, args, result, malformed, context, view, screen, traced
    tools_settle   (none): the run of quiet tool calls ends
    run_line       fields: the run line's "key=value" strings
    call_stats     label, elapsed_s, finish, tool_calls, tokens,
                   first_token_s, prompt_tokens, cached_tokens, trace, suppressed
    stream_open    stream: a turn's streamed reply begins
    answer_started stream, suppressed
    answer         stream, text, markdown, suppressed
    answer_end     stream, suppressed
    reasoning      stream, text, level, suppressed
    reasoning_end  stream, tokens
    notice         message, fields, stderr, flush
    network        level, line (text, Said, Failure or LabelledLine), fallback
    retry_wait     n, attempts, delay, error, label
    retry_tick     left: seconds of the retry's wait still to go
    retry_done     (none): the retry's wait ended, waited out or cancelled
    first_byte_tick waited: seconds the main turn's request has waited for
                   its first response byte, once a second
    first_byte_done (none): that wait ended
    retry_gave_up  n, error, label: retries made before the caller stopped,
                   and the failure that ended them
    user_echo      text
    subagent_start agent, kind (task/agent/background), label (what it is
                   for), handle (its node in the task tree, `t1.2`; ""
                   outside one), path (its run's path from the chat, as
                   `defaultagent-02/coder-01`), index, total, model,
                   provider, route, effort, tools, session, session_file,
                   window (None with no windows, 0 when none was free),
                   no_window_reason (this line says why it has none: the
                   first of its fan-out to find none free)
    subagent_end   the subagent_start fields, outcome (ok/error/cancelled),
                   elapsed_s, prompt_tokens, output_tokens, calls
    kernel_execution context, level, code, stdout, stderr, display, error,
                   elapsed, cell, added, removed, namespace, images
    kernel_note    context, kind (event/entry/note), level, content, style, verbose_only

``call`` ties a tool_result to its tool_call; ``stream`` ties the chunks of
one turn's streamed reply together; ``context`` is the call's ToolContext.
``traced`` is the trace setting for an exchange; ``deferred`` asks the console
to draw the exchange whole when it finishes. Every call still reaches the sink.

``view`` is what the tool handed the screen beside the text the model got
(`toolkit.core.view`), or None:

    read           path, start_line, end_line, total_lines, lines
                   or path, start_byte, end_byte, total_bytes, text for a byte range
    patch          path, before, after, edits, replacements
    write          path, before (None for a new file), after, bytes
    remove         path
    shell          command, handle, running, exit_code, stdout, stderr
"""

from __future__ import annotations

import sys
import threading
from contextlib import contextmanager, redirect_stderr, redirect_stdout, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import messages as msgs

# Serializes what the threads of one process write to its terminal. A
# telemetry that draws somewhere of its own has a lock of its own (`lock_of`).
LOCK = threading.RLock()


def lock_of(telemetry: Any) -> Any:
    """What serializes ``telemetry``'s output: its own lock when it draws in
    a window of its own, so one agent's rendering never holds up another's,
    else `LOCK`."""
    return getattr(telemetry, "lock", None) or LOCK


@dataclass(frozen=True)
class OutputEvent:
    """One unit of output. `args` map to irciipy positionals ($0 $1 ...);
    `fields` carry named values for richer hooks and structured logs, as a tuple
    of (key, value) pairs; build a lookup with `dict(event.fields)` when needed.
    Fields participate in equality and are excluded from the hash, since their
    structured payloads can contain dictionaries and lists.
    `text` is the fallback rendering used only when no hook formats the event."""

    name: str
    source: str = ""  # model!provider@baseurl; "" = the harness itself
    args: tuple[str, ...] = ()
    fields: tuple[tuple[str, object], ...] = field(default=(), hash=False)
    text: str | None = None


class Sink(Protocol):
    """A view subscribes by being a Sink. The runtime only ever calls emit()."""

    def emit(self, event: OutputEvent) -> None: ...


def event(name: str, /, **fields: Any) -> OutputEvent:
    """An `OutputEvent` named ``name`` carrying ``fields``."""
    return OutputEvent(name, fields=tuple(fields.items()))


_sink: ContextVar[Sink | None] = ContextVar("js_output_sink", default=None)


def set_sink(sink: Sink):
    """Bind library output to ``sink``; return the token for ``reset_sink``."""
    return _sink.set(sink)


def reset_sink(token) -> None:
    _sink.reset(token)


@contextmanager
def using_sink(sink: Sink):
    """Send this task's library output to ``sink`` for the scope."""
    token = set_sink(sink)
    try:
        yield
    finally:
        reset_sink(token)


def emit(event: OutputEvent) -> None:
    """Hand library output to the current sink, or js's console by default."""
    sink = _sink.get()
    if sink is None:
        from .console import ConsoleSink

        sink = ConsoleSink(None)
    sink.emit(event)


def notice(message: Any, /, *, stderr: bool = True, flush: bool = True, **fields: Any) -> None:
    """Emit a catalogue message with its fields and destination intact."""
    emit(event("notice", message=message, fields=fields, stderr=stderr, flush=flush))


_failed_places: set[str] = set()
_failed_places_lock = threading.Lock()


def failed_once(where: str, exc: BaseException) -> None:
    """Report ``exc`` the first time ``where`` fails in this process; later
    failures there stay quiet."""
    with _failed_places_lock:
        if where in _failed_places:
            return
        _failed_places.add(where)
    notice(msgs.FAILED_WARN, error=f"{where}: {type(exc).__name__}: {exc}")


class _Unbroken:
    """A stream that lets go of what its reader no longer takes."""

    def __init__(self, stream: Any) -> None:
        self._stream = stream

    def write(self, text: str) -> None:
        with suppress(BrokenPipeError, ValueError):
            self._stream.write(text)

    def flush(self) -> None:
        with suppress(BrokenPipeError, ValueError):
            self._stream.flush()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._stream, name)


@contextmanager
def unbroken_stdio():
    """A run whose reader has gone (`js -p | head`) goes on, and its chat is
    saved: what it still prints is dropped."""
    with redirect_stdout(_Unbroken(sys.stdout)), redirect_stderr(_Unbroken(sys.stderr)):
        yield


class Key:
    """What events that belong together share: a tool_call and its
    tool_result, the events of one turn's streamed reply."""

    __slots__ = ("__weakref__",)


class Fanout:
    """A sink that hands each event to its sinks, in order, under ``lock``."""

    def __init__(self, *sinks: Sink, lock: Any = LOCK) -> None:
        self.sinks = sinks
        self._lock = lock

    def emit(self, event: OutputEvent) -> None:
        with self._lock:
            for sink in self.sinks:
                sink.emit(event)


def sink_of(telemetry: Any) -> Sink:
    """The sink ``telemetry`` emits to: its ``sink``, else js's own, made once
    per telemetry: the console (`console.ConsoleSink`)."""
    sink = getattr(telemetry, "sink", None)
    if sink is not None:
        return sink
    own = getattr(telemetry, "own_sink", None)
    if own is not None:
        return own
    from .console import ConsoleSink

    lock = lock_of(telemetry)
    with lock:
        own = getattr(telemetry, "own_sink", None)
        if own is None:
            own = Fanout(ConsoleSink(telemetry), lock=lock)
            try:
                telemetry.own_sink = own
            except AttributeError:
                pass
    return own
