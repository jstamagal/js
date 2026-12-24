"""js's console: the sink that draws a turn's output events on stdout, or in
the window the telemetry has a pane of (`Telemetry.pane`, `screen.Pane`)."""

from __future__ import annotations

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
    events,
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
from .toolkit.reads import CALL_ID
from .toolkit.tool_screen import ScreenResult, call_kind, declared, tool_output

if TYPE_CHECKING:
    from .runtime import Telemetry


def _tool_settings(tool_context: ToolContext | None) -> Any:
    """The settings of the agent drawing: what `display.setting` reads a
    setting from when the operator's store does not hold it."""
    context = tool_context or T.STOCK_CONTEXT
    return getattr(getattr(context, "config", None), "settings", None)


def _print_trace(telemetry: Any, text: str) -> None:
    """Write `text` to stdout. Caller holds its `output.lock_of`."""
    if not text:
        return
    sys.stdout.write(msgs.for_stream(text))
    sys.stdout.flush()


# Seconds between redraws of a running command's output, and how long a
# command runs before its output is shown at all.
_LIVE_TICK_S = 0.5
_LIVE_AFTER_S = 1.0
# A call with more lines than this in its program and result is long: its
# preview at TOOLS_DISPLAY 2 shows less than all of it.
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
    wholes: dict[int, screen_scrollback.Whole] = field(default_factory=dict)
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
    a run: each tool's calls in it share one row, drawn when the first of them
    starts and redrawn as calls join it. Only a window (`Telemetry.pane`) has
    runs; on plain stdout every call has a row of its own."""

    def __init__(self, telemetry: Any) -> None:
        self._telemetry = telemetry
        self._folds: dict[str, _Fold] = {}

    @property
    def _pane(self) -> Any:
        return getattr(self._telemetry, "pane", None)

    def _fold_text(self, fold: _Fold) -> str:
        if not fold.calls:
            return ""
        return tool_display.render_fold(fold.name, [args for _key, args in fold.calls], running=fold.running,
                                        answered=[id(key) in fold.answered for key, _args in fold.calls])

    def _draw(self, fold: _Fold) -> None:
        text, whole = self._fold_text(fold), self._fold_whole(fold)
        opening = fold.exchange is None
        if opening:
            fold.exchange = self._pane.exchange()
            fold.exchange.open(text)
        if whole is not None or not opening:
            # The calls that have returned unfold at once, before the run ends.
            fold.exchange.update(text, whole)

    def _fold_whole(self, fold: _Fold) -> screen_scrollback.Whole | None:
        """Every call of a fold row whole, as TOOLS_DISPLAY 3 draws it; None
        for a row left with no call that returned."""
        wholes = [fold.wholes[id(key)] for key, _args in fold.calls if id(key) in fold.wholes]
        return screen_scrollback.Whole(lambda: "".join(map(str, wholes))) if wholes else None

    def _close(self, fold: _Fold) -> None:
        fold.exchange.close(self._fold_text(fold), self._fold_whole(fold))

    def settle(self) -> None:
        """End the run: the next quiet call starts a new row. Caller holds its `output.lock_of`."""
        folds, self._folds = self._folds, {}
        for fold in folds.values():
            if not fold.running:
                self._close(fold)

    def _join(self, name: str, args: dict | None, call: object) -> _Fold:
        """``call``, which is running, in its tool's row of the current run.
        Caller holds its `output.lock_of`."""
        fold = self._folds.setdefault(name, _Fold(name))
        fold.calls.append((call, args))
        fold.running += 1
        return fold

    def _returned(self, fold: _Fold, call: object, whole: screen_scrollback.Whole | None, answered: bool) -> None:
        """``call``, one of the calls ``fold`` counts as running, returned;
        without ``whole`` it failed and leaves the row. Caller holds its
        `output.lock_of`."""
        fold.running -= 1
        if whole is None:
            fold.drop(call)
        else:
            fold.wholes[id(call)] = whole
            if answered:
                fold.answered.add(id(call))
        self._draw(fold)
        if self._folds.get(fold.name) is not fold and not fold.running:
            # Its run ended while this call ran: the row closes now.
            self._close(fold)

    def call(self, tool_context: ToolContext | None, name: str, args: dict | None,
             malformed: bool) -> _OpenCall | None:
        settings = _tool_settings(tool_context)
        level = tool_display.tools_level(settings)
        if level <= 0:
            return None
        opened = _OpenCall(name, args, malformed)
        with output.lock_of(self._telemetry):
            # Quiet calls fold only on the screen, where the fold keys unfold them.
            if (level == 1 and not malformed and self._pane is not None
                    and call_kind(name, args, settings) == "quiet"):
                opened.fold = self._join(name, args, opened)
                self._draw(opened.fold)
                return opened
            self.settle()
            if self._pane is not None:
                opened.exchange = self._pane.exchange()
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

    def returned(self, tool_context: ToolContext | None, opened: _OpenCall | None, kept: ScreenResult) -> None:
        """A call with a row of its own has returned: the row says so while its
        result is held. `result` closes it."""
        if opened is None or opened.exchange is None:
            return
        settings = _tool_settings(tool_context)
        with output.lock_of(self._telemetry):
            opened.done.set()
            opened.exchange.update(tool_display.render_exchange(
                opened.name, opened.args, kept, level=max(1, tool_display.tools_level(settings)),
                preview=tool_display.preview_lines(settings), malformed=opened.malformed, settings=settings))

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
        can_unfold = self._pane is not None
        if screen is None:
            screen = tool_output(name, result, args)
        draw_whole = functools.partial(tool_display.render_exchange, name, args, result, level=3, malformed=malformed,
                                       settings=settings, pictures=True)
        fold = opened.fold if opened is not None else None
        # A call shown as it started stays where it was shown: in its
        # fold row, or in a row of its own.
        quiet = fold is not None or (opened is None and level == 1 and not malformed and can_unfold
                                     and call_kind(name, args, settings) == "quiet")
        if quiet and not screen.failed:
            with output.lock_of(self._telemetry):
                call = opened if opened is not None else object()
                self._returned(fold or self._join(name, args, call), call,
                               screen_scrollback.Whole(draw_whole), bool(screen.answer))
            return
        # Pictures of the media a call wrote are drawn only on the screen:
        # plain stdout is `js -p`'s output.
        finished = tool_display.render_exchange(
            name, args, screen, level=level, preview=tool_display.preview_lines(settings),
            malformed=malformed, settings=settings, can_unfold=can_unfold, pictures=can_unfold)
        # A row's or a preview's whole form, for the fold keys to unfold; plain
        # stdout has no such key. It is drawn once it is unfolded.
        whole = screen_scrollback.Whole(draw_whole) if level < 3 and can_unfold else None
        if whole is not None and level == 2:
            # A preview may show all there is: a short one is compared now.
            short = tool_display.whole_rows(name, args, screen) <= max(_LONG_ROWS, 2 * finished.count("\n"))
            if short and str(whole) == finished:
                whole = None
        with output.lock_of(self._telemetry):
            if opened is not None:
                opened.done.set()
            if fold is not None:
                self._returned(fold, opened, None, False)
            if quiet:
                # A failed quiet call stands on its own row, inside the run.
                row = self._pane.exchange()
                row.open(finished)
                row.close(finished, whole)
            elif opened is not None and opened.exchange is not None:
                opened.exchange.close(finished, whole)
            else:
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
    """The Displays one turn's streamed reply is drawn in."""

    answer: display.Display | None = None
    thinking: ReasoningDisplay | None = None


def _printed_as(event: output.OutputEvent) -> str:
    """The name `events.DEFAULT_OUTPUT` has ``event`` under."""
    if event.name == "notice":
        fields = event.fields["fields"]
        return f"{fields['operation']} {fields['stage']}" if "stage" in fields else event.fields["message"].name
    line = event.fields.get("line")
    return line.message.name if isinstance(line, msgs.Said) else event.name


class ConsoleSink:
    """Draws the loop's output events as js shows them (see `js/output.py`
    for the events and their fields), less those an `on ^EVENT` handler keeps
    back (`Telemetry.hooks`)."""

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
        if handler is None:
            return
        name = _printed_as(event)
        # A call's events ask for themselves: by its id, and a failure shows.
        kept = event.name not in ("tool_call", "tool_result", "kernel_execution") and self._keeps_back(name)
        if kept and name in events.PRINTED_FIRST:
            self._hold(name, functools.partial(handler, **event.fields))
        if not kept or name == "answer_end":
            handler(**event.fields)

    def _keeps_back(self, name: str, key: str = "") -> bool:
        # A program's own table may only emit.
        keeps_back = getattr(getattr(self._telemetry, "hooks", None), "keeps_back", None)
        return keeps_back is not None and keeps_back(name, key=key)

    def _hold(self, name: str, show: Callable[[], None], key: str = "", drop: Callable[[], None] | None = None) -> None:
        self._telemetry.hooks.hold(events.PRINTED_FIRST[name], name, show, key=key, drop=drop)

    # Tool exchanges

    def _on_tool_call(self, *, call: Any, name: str, args: dict | None, malformed: bool,
                      context: ToolContext | None, traced: bool = True, deferred: bool = False,
                      call_id: str = "") -> None:
        if not traced or deferred or self._keeps_back("tool_call", call_id):
            return
        opened = self._trace.call(context, name, args, malformed)
        if opened is not None:
            self._open[call] = opened

    def _on_tool_result(self, *, call: Any, name: str, args: dict | None, result: Any, malformed: bool,
                        context: ToolContext | None, view: dict | None, traced: bool = True,
                        screen: Any = None, call_id: str = "") -> None:
        if not traced:
            return
        opened = self._open.pop(call, None) if call is not None else None
        draw = functools.partial(self._trace.result, context, name, args=args, malformed=malformed, opened=opened)
        if not tool_output(name, screen or result, args).failed:
            if opened is None and self._keeps_back("tool_call", call_id):
                return
            if self._keeps_back("tool_result", call_id):
                kept = ScreenResult([], kept_back=True)
                self._trace.returned(context, opened, kept)
                self._hold("tool_result", functools.partial(draw, result, screen=screen), call_id,
                           functools.partial(draw, kept, screen=kept))
                return
        draw(result, screen=screen)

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
        for row in run_line_rows(fields):
            print(msgs.for_stream(row), flush=True)

    def _on_call_stats(self, **fields: Any) -> None:
        label = fields["label"]
        repeated = self._retry_repeat.get()
        if repeated is not None and repeated[0][0] == label:
            self._retry_repeat.set(None)
            if repeated[1] > 1:
                line = msgs.NET_RETRY_RECOVERED.said(count=repeated[1])
                network_display.always(network_display.LabelledLine(label, line) if label else line)
        said = call_stats_fields(**fields)
        if said is not None:
            msgs.say(msgs.CALL_STATS, flush=True, **said)

    def _on_notice(self, *, message: msgs.Message, fields: dict, stderr: bool, flush: bool) -> None:
        msgs.say(message, file=sys.stderr if stderr else None, flush=flush, **fields)

    def _on_network(self, *, level: int, line: Any, fallback: bool) -> None:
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
        network_display.always(network_display.LabelledLine(label, line) if label else line)

    def _on_subagent_start(self, **fields: Any) -> None:
        msgs.say(msgs.SUBAGENT_STARTED, file=sys.stderr, flush=True, **subagent_started_fields(fields))

    def _on_subagent_end(self, **fields: Any) -> None:
        msgs.say(msgs.SUBAGENT_FINISHED, file=sys.stderr, flush=True, **subagent_finished_fields(fields))

    def _on_kernel_execution(self, *, context: Any, level: str, **fields: Any) -> None:
        key = CALL_ID.get() or ""
        draw = functools.partial(kernel_display.render_execution, context, **fields)
        kept = self._keeps_back("kernel_execution", key)
        draw(level="quiet" if kept else level)
        if kept and not fields["error"]:
            self._hold("kernel_execution", functools.partial(draw, level=level), key)

    def _on_kernel_note(self, *, context: Any, kind: str, level: str, content: Any,
                        style: str, verbose_only: bool) -> None:
        kernel_display.render_note(context, kind, level, content, style=style, verbose_only=verbose_only)

    def _on_user_echo(self, *, text: str) -> None:
        sys.stdout.write(msgs.for_stream(display.user_line(text)))
        sys.stdout.flush()

    def _on_turn_rule(self) -> None:
        if rule := display.turn_rule():
            sys.stdout.write(rule)

    # The streamed reply

    def _on_stream_open(self, *, stream: output.Key) -> None:
        self._streams[stream] = _Stream()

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
        if shown.answer is None:
            self._on_tools_settle()
            pane = self._telemetry.pane
            shown.answer = (
                pane.reply(markdown) if pane is not None
                else display.Display.for_stream(self._telemetry.answer_stream or sys.stdout, markdown=markdown)
            )
            shown.answer.speaker(*display.agent_speaker())
        shown.answer.chunk(text)

    def _on_answer_end(self, *, stream: output.Key, suppressed: bool) -> None:
        shown = self._streams.get(stream)
        if shown is None:
            return
        if not suppressed and shown.answer is not None:
            shown.answer.end()
        shown.answer = None

    def _on_reasoning(self, *, stream: output.Key, text: str, level: int, suppressed: bool) -> None:
        if suppressed or level == 0:
            return
        shown = self._shown(stream)
        if shown.thinking is None:
            self._on_tools_settle()
            pane = self._telemetry.pane
            shown.thinking = (
                pane.reasoning(level) if pane is not None
                else StderrReasoning(level, sys.stderr)
            )
        shown.thinking.append(text)

    def _on_reasoning_end(self, *, stream: output.Key, tokens: int | None) -> None:
        shown = self._streams.get(stream)
        if shown is not None and shown.thinking is not None:
            shown.thinking.finish(tokens)
            shown.thinking = None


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
            (warn or output.notice)(msgs.COMPACTION_NOTICE, **payload)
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
                deferred: bool = False, call_id: str = "") -> output.Key:
    """Show a call that is starting; returns what `trace_result` finishes."""
    call = output.Key()
    with output.lock_of(telemetry):
        emit_event(telemetry, "tool_call", call=call, name=name, args=args, malformed=malformed,
                context=tool_context, traced=traced, deferred=deferred, call_id=call_id or CALL_ID.get() or "")
    return call


def trace_result(telemetry: Telemetry, tool_context: ToolContext | None, name: str, result: Any,
                  *, args: dict | None = None, malformed: bool = False,
                  exchange: output.Key | None = None, view: dict | None = None,
                  traced: bool = True, call_id: str = "") -> None:
    """Show a finished call. `exchange` is what `trace_call` returned for it;
    without one the call is shown whole now. `view` is what the tool handed
    the screen beside its result (`toolkit.core.view`)."""
    screen = tool_output(name, result, args) if traced else None
    with output.lock_of(telemetry):
        if exchange is None:
            exchange = trace_call(telemetry, tool_context, name, args, malformed=malformed,
                                   traced=traced, deferred=True, call_id=call_id)
        emit_event(telemetry, "tool_result", call=exchange, name=name, args=args, result=result,
                malformed=malformed, context=tool_context, view=view, screen=screen,
                traced=traced, call_id=call_id or CALL_ID.get() or "")
