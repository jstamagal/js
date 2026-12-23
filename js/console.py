"""js's console: the sink that draws a turn's output events on stdout, or on
the screen when the telemetry's factories are set (`Telemetry.display_factory`,
`reasoning_factory`, `exchange_factory`). The transcript log records the tool
calls and the answer from the same events (`transcript.TranscriptSink`), so
the console mutes the transcript's stdout tee while it draws them."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import sys
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import (
    control_sequences,
    display,
    fset,
    kernel_display,
    messages as msgs,
    network_display,
    output,
    screen_scrollback,
    text_layout,
    tool_display,
    toolkit as T,
)
from .reasoning_display import ReasoningDisplay, StderrReasoning
from .screen import Windows
from .toolkit import shell, task_jobs
from .toolkit.core import ToolContext
from .toolkit.tool_screen import ScreenResult, call_kind, declared, tool_output

if TYPE_CHECKING:
    from .runtime import Telemetry


def _tool_settings(tool_context: ToolContext | None) -> Any:
    """The settings of the agent drawing: what `display.setting` reads a
    setting from when the operator's store does not hold it."""
    context = tool_context or T.STOCK_CONTEXT
    return getattr(getattr(context, "config", None), "settings", None)


def _print_trace(telemetry: Any, text: str) -> None:
    """Write `text` to stdout with the transcript tee muted. Caller holds its `output.lock_of`."""
    if not text:
        return
    with _muted_tee(getattr(telemetry, "transcript_log", None)):
        sys.stdout.write(msgs.for_stream(text))
        sys.stdout.flush()


# Seconds between redraws of a running command's output, and how long a
# command runs before its output is shown at all.
_LIVE_TICK_S = 0.5
_LIVE_AFTER_S = 1.0
# A call with more lines than this in its program and result is long: its
# whole form is drawn when it is unfolded, not when the call returns.
_LONG_ROWS = 40


def _elapsed_text(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole}s" if whole < 60 else f"{whole // 60}m {whole % 60:02d}s"


@dataclass
class _Fold:
    """The quiet calls of one tool in the current run, shown as one row."""

    name: str
    # Each call as (key, args); the key is the call's own object, so two calls
    # with equal arguments stay apart.
    calls: list[tuple[object, dict | None]] = field(default_factory=list)
    # id(key) -> the whole form of a call that returned.
    wholes: dict[int, str | screen_scrollback.Whole] = field(default_factory=dict)
    # id(key) of each call that worked and answered no.
    answered: set[int] = field(default_factory=set)
    running: int = 0
    exchange: Any = None

    def drop(self, key: object) -> None:
        """Forget the call ``key``."""
        self.calls = [call for call in self.calls if call[0] is not key]
        self.wholes.pop(id(key), None)
        self.answered.discard(id(key))


@dataclass
class _OpenCall:
    """A call `_trace_call` has shown and `_trace_result` will finish."""

    name: str
    args: dict | None
    malformed: bool = False
    fold: _Fold | None = None
    exchange: Any = None
    done: threading.Event = field(default_factory=threading.Event)


class ToolTrace:
    """What one turn shows of its tool calls.

    At TOOLS_DISPLAY 1 the quiet calls between two things that are not quiet are
    a run: each tool's calls in it share one row. On a screen that can redraw
    (`Telemetry.exchange_factory`) a row is drawn when its first call starts
    and redrawn as calls join it; on plain stdout the run is written when it
    ends."""

    def __init__(self, telemetry: Any) -> None:
        self._telemetry = telemetry
        self._folds: dict[str, _Fold] = {}
        self._held: list[str] = []  # failed quiet calls of a run not yet written

    def _factory(self) -> Callable[[], Any] | None:
        return getattr(self._telemetry, "exchange_factory", None)

    def _fold_text(self, fold: _Fold) -> str:
        if not fold.calls:
            return ""
        return tool_display.render_fold(fold.name, [args for _key, args in fold.calls], running=fold.running,
                                        answered=[id(key) in fold.answered for key, _args in fold.calls])

    def _draw(self, fold: _Fold) -> None:
        factory = self._factory()
        if factory is None:
            return
        text = self._fold_text(fold)
        if fold.exchange is None:
            fold.exchange = factory()
            fold.exchange.open(text)
            if (whole := self._fold_whole(fold)) is not None:
                # A call that reaches the trace with its result unfolds at once too.
                fold.exchange.update(text, whole)
        else:
            # The calls that have returned unfold at once, before the run ends.
            fold.exchange.update(text, self._fold_whole(fold))

    def _fold_whole(self, fold: _Fold) -> str | screen_scrollback.Whole | None:
        """Every call of a fold row whole, as TOOLS_DISPLAY 3 draws it; None
        for a row left with no call that returned."""
        if not any(id(key) in fold.wholes for key, _args in fold.calls):
            return None
        wholes = [fold.wholes[id(key)] for key, _args in fold.calls if id(key) in fold.wholes]
        if all(isinstance(whole, str) for whole in wholes):
            return "".join(wholes)
        return screen_scrollback.Whole(lambda: "".join(map(str, wholes)))

    def settle(self) -> None:
        """End the run: the next quiet call starts a new row. Caller holds its `output.lock_of`."""
        folds, held = self._folds, self._held
        self._folds, self._held = {}, []
        if self._factory() is not None:
            for fold in folds.values():
                if fold.exchange is not None and not fold.running:
                    fold.exchange.close(self._fold_text(fold), self._fold_whole(fold))
            return
        _print_trace(self._telemetry, "".join(
            [self._fold_text(fold) for fold in folds.values()] + held))

    def call(self, tool_context: ToolContext | None, name: str, args: dict | None,
             malformed: bool) -> _OpenCall | None:
        settings = _tool_settings(tool_context)
        level = tool_display.tools_level(settings)
        if level <= 0:
            return None
        opened = _OpenCall(name, args, malformed)
        with output.lock_of(self._telemetry):
            # Quiet calls fold only on the screen, where the fold keys unfold them.
            if (level == 1 and not malformed and self._factory() is not None
                    and call_kind(name, args, settings) == "quiet"):
                fold = self._folds.get(name)
                if fold is None:
                    fold = self._folds[name] = _Fold(name)
                fold.calls.append((opened, args))
                fold.running += 1
                opened.fold = fold
                self._draw(fold)
                return opened
            self.settle()
            factory = self._factory()
            if factory is not None:
                opened.exchange = factory()
                opened.exchange.open(tool_display.render_exchange(
                    name, args, None, level=level, preview=tool_display.preview_lines(settings),
                    malformed=malformed, settings=settings))
            elif call_kind(name, args, settings) == "agent":
                # Plain stdout draws a call once it ends; a subagent run can take
                # minutes, so it gets a row now too.
                _print_trace(self._telemetry, tool_display.render_exchange(
                    name, args, None, level=level, preview=tool_display.preview_lines(settings),
                    malformed=malformed, settings=settings))
        if opened.exchange is not None and declared(name).live:
            threading.Thread(target=self._follow, args=(opened, tool_context),
                             name="js-live-output", daemon=True).start()
        return opened

    def _follow(self, opened: _OpenCall, tool_context: ToolContext | None) -> None:
        """Redraw a running command with the tail of its output until it ends."""

        command = (opened.args or {}).get("command")
        if opened.done.wait(_LIVE_AFTER_S):
            return
        while not opened.done.wait(_LIVE_TICK_S):
            settings = _tool_settings(tool_context)
            # Its row is on the screen at any level: a /set redraws it as it now draws.
            level = max(1, tool_display.tools_level(settings))
            rows = int(display.setting(settings, "SHELL_LIVE_LINES_MAX"))
            tail = shell.live_tail(tool_context, command, rows)
            if tail is None:
                continue
            lines, seconds = tail
            with output.lock_of(self._telemetry):
                if opened.done.is_set():
                    return
                opened.exchange.update(tool_display.render_exchange(
                    opened.name, opened.args, None, level=level,
                    preview=tool_display.preview_lines(settings), settings=settings,
                    live=lines, elapsed=_elapsed_text(seconds)))

    def result(self, tool_context: ToolContext | None, name: str, result: Any, *,
               args: dict | None, malformed: bool, opened: _OpenCall | None,
               screen: ScreenResult | None = None) -> None:
        """Show a finished call: ``screen`` is ``result`` parsed for display
        (`tool_output`). What stays on the screen to be unfolded keeps
        ``result``, whose text the history holds too, never the parsed lines."""
        # The display settings are read now: a /set since the call started
        # draws its result. What the call put on the screen is finished.
        settings = _tool_settings(tool_context)
        level = tool_display.tools_level(settings)
        drawn = opened is not None and (opened.exchange is not None or opened.fold is not None)
        if level <= 0:
            if not drawn:
                if opened is not None:
                    opened.done.set()
                return
            # Its row is on the screen: it closes as TOOLS_DISPLAY 1 draws it.
            level = 1
        can_unfold = self._factory() is not None
        if screen is None:
            screen = tool_output(name, result, args)
        # Pictures of the media a call wrote are drawn only on the screen:
        # plain stdout is `js -p`'s output.
        finished = tool_display.render_exchange(
            name, args, screen, level=level, preview=tool_display.preview_lines(settings),
            malformed=malformed, settings=settings, can_unfold=can_unfold, pictures=can_unfold)
        # A folded row's or a preview's whole form, for the fold keys to unfold.
        # Plain stdout has no such key, so it is drawn only for a screen; a
        # long one only once it is unfolded.
        whole = None
        if level < 3 and can_unfold:
            draw = functools.partial(tool_display.render_exchange, name, args, level=3, malformed=malformed,
                                     settings=settings, pictures=True)
            if tool_display.whole_rows(name, args, screen) > max(_LONG_ROWS, 2 * finished.count("\n")):
                whole = screen_scrollback.Whole(functools.partial(draw, result))
            elif (drawn_whole := draw(screen)) != finished:
                whole = drawn_whole
        with output.lock_of(self._telemetry):
            if opened is not None:
                opened.done.set()
            fold = opened.fold if opened is not None else None
            # A call shown as it started stays where it was shown: in its
            # fold row, or in a row of its own.
            quiet = (fold is not None if opened is not None
                     else level == 1 and not malformed and self._factory() is not None
                     and call_kind(name, args, settings) == "quiet")
            failed = screen.failed
            if fold is None and quiet and not failed:
                fold = self._folds.get(name)
                if fold is None:
                    fold = self._folds[name] = _Fold(name)
                key = opened if opened is not None else object()
                fold.calls.append((key, args))
                fold.wholes[id(key)] = whole if whole is not None else finished
                if screen.answer:
                    fold.answered.add(id(key))
                self._draw(fold)
                return
            if fold is not None:
                fold.running -= 1
                if failed:
                    fold.drop(opened)
                else:
                    fold.wholes[id(opened)] = whole if whole is not None else finished
                    if screen.answer:
                        fold.answered.add(id(opened))
                self._draw(fold)
                if self._folds.get(fold.name) is not fold and not fold.running and fold.exchange is not None:
                    # Its run ended while this call ran: the row closes now.
                    fold.exchange.close(self._fold_text(fold), self._fold_whole(fold))
                if not failed:
                    return
            if fold is not None or (quiet and failed):
                # A failed quiet call stands on its own row, inside the run.
                tight = tool_display.render_exchange(
                    name, args, screen, level=level, preview=tool_display.preview_lines(settings),
                    malformed=malformed, settings=settings)
                factory = self._factory()
                if factory is None:
                    self._held.append(tight)
                else:
                    row = factory()
                    row.open(tight)
                    row.close(tight, whole)
                return
            if opened is not None and opened.exchange is not None:
                opened.exchange.close(finished, whole)
                return
            self.settle()
            _print_trace(self._telemetry, finished)


_SUBAGENT_OUTCOMES = {"ok": msgs.SUBAGENT_OUTCOME_OK, "error": msgs.SUBAGENT_OUTCOME_ERROR,
                      "cancelled": msgs.SUBAGENT_OUTCOME_CANCELLED}


def _subagent_names(event: dict) -> dict:
    """The holes both subagent lines share: who it is and what it is for."""
    total = event["total"]
    return {
        "name": task_jobs.agent_name(event.get("handle", ""), event.get("path") or event["agent"]),
        "position": msgs.SUBAGENT_POSITION.words(index=event["index"], total=total) if total > 1 else "",
        "label": event.get("label", ""),
    }


def subagent_started_fields(event: dict) -> dict:
    """SUBAGENT_STARTED's holes from a subagent_start event's fields."""
    return {
        **_subagent_names(event),
        "model": event["model"],
        "effort": msgs.SUBAGENT_EFFORT.words(effort=event["effort"]) if event["effort"] else "",
        "window": _window_words(event.get("window"), event.get("no_window_reason", True)),
    }


def _window_words(window: int | None, reason: bool) -> str:
    """Where the subagent shows: "" with no windows, else its window, or,
    when ``reason`` asks for it, that none was free."""
    if window is None:
        return ""
    if window == 0:
        return msgs.SUBAGENT_NO_WINDOW.words(max=Windows.limit()) if reason else ""
    return msgs.SUBAGENT_WINDOW.words(number=window)


def subagent_finished_fields(event: dict) -> dict:
    """SUBAGENT_FINISHED's holes from a subagent_end event's fields."""
    tokens = ""
    if event.get("calls"):
        tokens = msgs.SUBAGENT_TOKENS.words(prompt_tokens=event["prompt_tokens"],
                                            output_tokens=event["output_tokens"])
    return {
        **_subagent_names(event),
        "outcome": _SUBAGENT_OUTCOMES[event["outcome"]].words(),
        "elapsed": _elapsed_text(event["elapsed_s"]),
        "tokens": tokens,
    }


def run_line_rows(fields: list[str]) -> list[str]:
    """The run line through its format, wrapped between two fields."""
    parts = msgs.RUN_LINE.runs(fields="".join(text_layout.FIELD_BREAK + control_sequences.clean(field) for field in fields))
    return [fset.to_ansi(row) for row in text_layout.field_rows(parts, text_layout.block_width())]


def call_stats_fields(*, label: str, elapsed_s: float, finish: Any, tool_calls: int, tokens: int,
                      first_token_s: float | None, prompt_tokens: int, cached_tokens: int,
                      trace: bool | None = None, suppressed: bool = False) -> dict | None:
    """CALL_STATS's holes from a call_stats event's fields; None when js's
    views do not show this call's statistics."""
    if trace is not None:
        net = network_display.net_level()
        if not (trace if net is None else net >= 3 and (label or not suppressed)):
            return None
    return {
        "label": f"{label}: " if label else "", "ms": int(elapsed_s * 1000), "finish": finish,
        "tool_calls": tool_calls, "tokens": tokens, "tps": (tokens / elapsed_s) if elapsed_s > 0 else 0.0,
        "ttft": f"  ttft {int(first_token_s * 1000)}ms" if first_token_s is not None else "",
        "cache": (f"  cache {100.0 * cached_tokens / prompt_tokens:.0f}%"
                  if prompt_tokens > 0 and cached_tokens > 0 else ""),
    }


@dataclass
class _Stream:
    """The Displays one turn's streamed reply is drawn in, and the transcript
    log whose tee is muted while they draw: the one the telemetry had when
    the turn began."""

    transcript: Any = None
    answer: display.Display | None = None
    thinking: ReasoningDisplay | None = None


class ConsoleSink:
    """Draws the loop's output events as js shows them (see `js/output.py`
    for the events and their fields)."""

    def __init__(self, telemetry: Any) -> None:
        self._telemetry = telemetry
        self._trace = ToolTrace(telemetry)
        self._open: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._streams: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self._retry_repeat = contextvars.ContextVar("console_retry_repeat", default=None)
        # The run line drawn last: it is drawn again only when it changes.
        self._run_fields: list[str] | None = None

    def emit(self, event: output.OutputEvent) -> None:
        handler = getattr(self, f"_on_{event.name}", None)
        if handler is not None:
            handler(**dict(event.fields))

    # Tool exchanges

    def _on_tool_call(self, *, call: Any, name: str, args: dict | None, malformed: bool,
                      context: ToolContext | None, traced: bool = True, deferred: bool = False) -> None:
        if not traced or deferred:
            return
        opened = self._trace.call(context, name, args, malformed)
        if opened is not None:
            self._open[call] = opened

    def _on_tool_result(self, *, call: Any, name: str, args: dict | None, result: Any, malformed: bool,
                        context: ToolContext | None, view: dict | None, traced: bool = True,
                        screen: Any = None) -> None:
        if not traced:
            return
        opened = self._open.pop(call, None) if call is not None else None
        self._trace.result(context, name, result, args=args, malformed=malformed, opened=opened, screen=screen)

    def _on_tools_settle(self) -> None:
        with output.lock_of(self._telemetry):
            self._trace.settle()

    # Lines

    def _on_run_line(self, *, fields: list[str]) -> None:
        # Shown as the run starts and again when what it runs on changes
        # (model, effort, endpoint, tools), not before every turn.
        if fields == self._run_fields:
            return
        self._run_fields = list(fields)
        with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
            for row in run_line_rows(fields):
                print(msgs.for_stream(row), flush=True)

    def _on_call_stats(self, **fields: Any) -> None:
        label = fields["label"]
        repeated = self._retry_repeat.get()
        if repeated is not None and repeated[0][0] == label:
            self._retry_repeat.set(None)
            if repeated[1] > 1:
                line = msgs.NET_RETRY_RECOVERED.said(count=repeated[1])
                with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
                    network_display.always(network_display.LabelledLine(label, line) if label else line)
        said = call_stats_fields(**fields)
        if said is not None:
            with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
                msgs.say(msgs.CALL_STATS, flush=True, **said)

    def _on_notice(self, *, message: msgs.Message, fields: dict, stderr: bool, flush: bool) -> None:
        with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
            msgs.say(message, file=sys.stderr if stderr else None, flush=flush, **fields)

    def _on_network(self, *, level: int, line: Any, fallback: bool) -> None:
        if fallback and network_display.installed_sink is None:
            with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
                network_display.draw(level, line, fallback=fallback)
        else:
            network_display.draw(level, line, fallback=fallback)

    def _on_retry_wait(self, *, n: int, attempts: int, delay: float,
                       error: BaseException, label: str) -> None:
        record = getattr(self._telemetry, "event", None)
        if callable(record):
            record("provider_retry", n=n, label=label, error=str(error))
        failure = network_display.describe_failure(error)
        key = (label, str(failure))
        previous = self._retry_repeat.get() if n > 1 else None
        duplicate = network_display.is_outage(failure) and previous is not None and previous[0] == key
        count = previous[1] + 1 if duplicate else 1
        self._retry_repeat.set((key, count))
        template = msgs.NET_OUTAGE_RETRY if network_display.is_outage(failure) else msgs.RETRY_WAIT
        line = template.said(n=n, of=attempts, seconds=delay, failure=failure)
        if label:
            line = network_display.LabelledLine(label, line)
        if not duplicate:
            with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
                network_display.always(line)
        if not label and delay >= 1:
            network_display.countdown_start(
                lambda left: msgs.RETRY_COUNTDOWN.said(n=n, of=attempts, seconds=left), delay)

    def _on_retry_tick(self, *, left: float) -> None:
        network_display.countdown_tick(left)

    def _on_retry_done(self) -> None:
        network_display.countdown_end()

    def _on_first_byte_tick(self, *, waited: float) -> None:
        if network_display.counting():
            network_display.countdown_tick(waited)
        else:
            network_display.countdown_start(
                lambda seconds: msgs.FIRST_BYTE_COUNTER.said(waited=msgs.duration(seconds)), waited)

    def _on_first_byte_done(self) -> None:
        network_display.countdown_end()

    def _on_retry_gave_up(self, *, n: int, error: BaseException, label: str) -> None:
        record = getattr(self._telemetry, "event", None)
        if callable(record):
            record("provider_retry_stopped", n=n, label=label, error=str(error))
        failure = network_display.describe_failure(error)
        outage = network_display.is_outage(failure)
        repeated = self._retry_repeat.get()
        self._retry_repeat.set(None)
        if outage and repeated is not None and repeated[0] == (label, str(failure)):
            failure = msgs.NET_FAILURE_REPEATED.said(failure=failure, count=repeated[1] + 1)
        template = msgs.NET_OUTAGE_STOP if outage else msgs.RETRY_GAVE_UP
        line = template.said(n=n, failure=failure)
        with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
            network_display.always(network_display.LabelledLine(label, line) if label else line)

    def _on_subagent_start(self, **fields: Any) -> None:
        self._agent_notice(msgs.SUBAGENT_STARTED, subagent_started_fields(fields))

    def _on_subagent_end(self, **fields: Any) -> None:
        self._agent_notice(msgs.SUBAGENT_FINISHED, subagent_finished_fields(fields))

    def _agent_notice(self, message: msgs.Message, fields: dict) -> None:
        """A subagent's line on stderr: on the screen a notice, which waits
        for a reply streaming in its window to end (`Scrollback.notice`)."""
        with _muted_tee(getattr(self._telemetry, "transcript_log", None)):
            notice = getattr(sys.stderr, "write_notice", None)
            if callable(notice):
                notice(msgs.line_for(message, file=sys.stderr, **fields) + "\n")
            else:
                msgs.say(message, file=sys.stderr, flush=True, **fields)

    def _on_kernel_execution(self, *, context: Any, **fields: Any) -> None:
        kernel_display.render_execution(context, **fields)

    def _on_kernel_note(self, *, context: Any, kind: str, level: str, content: Any,
                        style: str, verbose_only: bool) -> None:
        getattr(kernel_display, f"render_{kind}")(context, level, content,
                                                  style=style, verbose_only=verbose_only)

    def _on_user_echo(self, *, text: str) -> None:
        sys.stdout.write(msgs.for_stream(display.user_line(text)))
        sys.stdout.flush()

    # The streamed reply

    def _on_stream_open(self, *, stream: output.Key) -> None:
        self._streams[stream] = _Stream(getattr(self._telemetry, "transcript_log", None))

    def _shown(self, stream: output.Key) -> _Stream:
        shown = self._streams.get(stream)
        if shown is None:
            self._on_stream_open(stream=stream)
            shown = self._streams[stream]
        return shown

    def _on_answer_started(self, *, stream: output.Key, suppressed: bool) -> None:
        shown = self._streams.get(stream)
        if shown is not None and shown.thinking is not None:
            shown.thinking.answer_started()

    def _on_answer(self, *, stream: output.Key, text: str, markdown: bool, suppressed: bool) -> None:
        if suppressed:
            return
        shown = self._shown(stream)
        with _muted_tee(shown.transcript):
            if shown.answer is None:
                self._on_tools_settle()
                factory = self._telemetry.display_factory
                shown.answer = (
                    factory(markdown) if factory is not None
                    else display.Display.for_stream(sys.stdout, markdown=markdown)
                )
                shown.answer.speaker(*display.agent_speaker())
            shown.answer.chunk("text", text)

    def _on_answer_end(self, *, stream: output.Key, suppressed: bool) -> None:
        shown = self._streams.get(stream)
        if shown is None:
            return
        if not suppressed and shown.answer is not None:
            with _muted_tee(shown.transcript):
                getattr(shown.answer, "end", shown.answer.finish)()
        shown.answer = None

    def _on_reasoning(self, *, stream: output.Key, text: str, level: int, suppressed: bool) -> None:
        if suppressed or level == 0:
            return
        shown = self._shown(stream)
        if shown.thinking is None:
            self._on_tools_settle()
            factory = self._telemetry.reasoning_factory
            shown.thinking = (
                factory(level) if factory is not None
                else StderrReasoning(level, sys.stderr)
            )
        shown.thinking.append(text)

    def _on_reasoning_end(self, *, stream: output.Key, tokens: int | None) -> None:
        shown = self._streams.get(stream)
        if shown is not None and shown.thinking is not None:
            shown.thinking.finish(tokens)
            shown.thinking = None


def _muted_tee(transcript: Any):
    mute = getattr(transcript, "mute_tee", None)
    if callable(mute):
        return mute()
    return contextlib.nullcontext()


def compaction_events(emit: Callable[..., Any] | None = None, *,
                      warn: Callable[..., Any] | None = None) -> Callable[..., Any]:
    """The ``emit`` js's own callers hand compaction: a compaction notice
    goes to ``warn`` (the current output sink by default) as a ``*** Compaction ...``
    line on stderr, every other event goes on to ``emit``."""
    def handler(event: str, **payload: Any) -> Any:
        if event == "compaction_output":
            notice = payload["output"]
            fields = dict(notice.fields)
            if warn is not None and fields["stderr"]:
                warn(fields["message"], **fields["fields"])
            else:
                output.emit(notice)
            return None
        if event == "compaction_notice":
            (warn or output.notice)(msgs.FLIGHT_NOTICE, **payload)
            return None
        return None if emit is None else emit(event, **payload)
    return handler


def emit_event(telemetry: Telemetry, name: str, /, **fields: Any) -> None:
    """Emit output event ``name`` to the telemetry's sink."""
    output.sink_of(telemetry).emit(output.event(name, **fields))


def settle_tool_trace(telemetry: Telemetry) -> None:
    """End the run of quiet tool calls: called before anything else is shown
    and when the turn ends."""
    with output.lock_of(telemetry):
        emit_event(telemetry, "tools_settle")


def trace_call(telemetry: Telemetry, tool_context: ToolContext | None, name: str,
                args: dict | None, *, malformed: bool = False, traced: bool = True,
                deferred: bool = False) -> output.Key:
    """Show a call that is starting; returns what `trace_result` finishes."""
    call = output.Key()
    with output.lock_of(telemetry):
        emit_event(telemetry, "tool_call", call=call, name=name, args=args, malformed=malformed,
                context=tool_context, traced=traced, deferred=deferred)
    return call


def trace_result(telemetry: Telemetry, tool_context: ToolContext | None, name: str, result: Any,
                  *, args: dict | None = None, malformed: bool = False,
                  exchange: output.Key | None = None, view: dict | None = None,
                  traced: bool = True) -> None:
    """Show a finished call. `exchange` is what `trace_call` returned for it;
    without one the call is shown whole now. `view` is what the tool handed
    the screen beside its result (`toolkit.core.view`)."""
    screen = tool_output(name, result, args) if traced else None
    with output.lock_of(telemetry):
        if exchange is None:
            exchange = trace_call(telemetry, tool_context, name, args, malformed=malformed,
                                   traced=traced, deferred=True)
        emit_event(telemetry, "tool_result", call=exchange, name=name, args=args, result=result,
                malformed=malformed, context=tool_context, view=view, screen=screen,
                traced=traced)
