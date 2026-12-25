"""js's console: the sink that draws a turn's output events on stdout, or in
the window the telemetry has a pane of (`Telemetry.pane`, `screen.Pane`)."""

from __future__ import annotations

import _thread
import contextlib
import contextvars
import errno
import functools
import os
import signal
import sys
import termios
import threading
import time
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    control_sequences,
    display,
    events,
    fset,
    memory,
    messages as msgs,
    network_display,
    output,
    resume_view,
    screen_scrollback,
    stats,
    text_layout,
    tool_display,
    toolkit as T,
)
from .capped_process import descendants
from .reasoning_display import ReasoningDisplay, StderrReasoning, whole_thought
from .screen import Windows, writing_to
from .toolkit import results, shell, task_jobs
from .toolkit.core import Output, ToolContext, ToolResult
from .toolkit.reads import CALL_ID
from .toolkit.tool_screen import ScreenResult, declared, tool_output

if TYPE_CHECKING:
    from .runtime import Telemetry


def _tool_settings(tool_context: ToolContext | None) -> Any:
    """The settings of the agent drawing: what `display.setting` reads a
    setting from when the operator's store does not hold it."""
    context = tool_context or T.STOCK_CONTEXT
    return getattr(getattr(context, "config", None), "settings", None)


def closed_terminals() -> list[int]:
    """Which of stdin, stdout and stderr are on a terminal that has closed."""
    def closed(fd: int) -> bool:
        try:
            termios.tcgetattr(fd)
        except termios.error as error:
            return error.args[0] == errno.EIO
        return False

    return [fd for fd in range(3) if closed(fd)]


def leave_closed_terminals() -> None:
    """Put /dev/null in the place of a terminal that has closed, which fails
    every write: a run that ends still has things to say on its way out."""
    with open(os.devnull, "r+b", buffering=0) as nothing:
        for fd in closed_terminals():
            os.dup2(nothing.fileno(), fd)


# How long a js told to end, or whose terminal has closed, has to end by itself.
STOP_LIMIT_S = 10


def end_within_limit(last: Callable[[], object] = lambda: None) -> None:
    """Kill this process and all it started STOP_LIMIT_S from now, after
    ``last``, if it is still there: one that is stuck sees no signal. Called in
    a signal handler, which may have interrupted `threading` with its lock held."""
    def end() -> None:
        time.sleep(STOP_LIMIT_S)
        with contextlib.suppress(Exception):
            last()
        signal_children(signal.SIGKILL)
        os._exit(1)

    _thread.start_new_thread(end, ())


def signal_children(number: int, group: int | None = None) -> None:
    """Send signal ``number`` to all this process started, or to those of it in
    process ``group``."""
    for pid, its_group in descendants(os.getpid()):
        if group in (None, its_group):
            with contextlib.suppress(OSError):
                os.kill(pid, number)


@contextlib.contextmanager
def stopped_like_ctrl_c() -> Iterator[None]:
    """While it lasts SIGTERM (a runner, `timeout`) and SIGHUP (the terminal
    closes) end the body like ^C. The first counts: a shell passes on the
    SIGHUP js gets from the terminal too, and a logout sends both."""
    previous: dict[int, Any] = {}

    def stop(*_: object) -> None:
        for number in previous:
            signal.signal(number, lambda *_: None)
        end_within_limit()
        leave_closed_terminals()
        raise KeyboardInterrupt

    with contextlib.suppress(ValueError):  # not the main thread: no signal hook
        previous[signal.SIGTERM] = signal.signal(signal.SIGTERM, stop)
        if signal.getsignal(signal.SIGHUP) is signal.SIG_DFL:  # `nohup` has it ignored
            previous[signal.SIGHUP] = signal.signal(signal.SIGHUP, stop)
    try:
        yield
    finally:
        for number, handler in previous.items():
            if handler is not None:
                signal.signal(number, handler)


# Seconds between redraws of a running command's output, and how long a
# command runs before its output is shown at all.
_LIVE_TICK_S = 0.5
_LIVE_AFTER_S = 1.0


def _elapsed_text(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole}s" if whole < 60 else f"{whole // 60}m {whole % 60:02d}s"


class _Kept:
    """A piece of a message that the screen shows when it is unfolded: a
    call's ``result`` or arguments (``call``), or a stretch of thinking
    (``thought``). It is held until the chat's file ``file`` holds it, and
    read from there from then on."""

    def __init__(self, file: Path | None, kind: str, name: str, value: Any) -> None:
        self._file, self._kind, self._value = file, kind, value
        self._call_id = "" if kind == "thought" else name
        self._place: tuple[int, str] | Path | None = None
        if name and file is not None and str(file) != os.devnull:
            memory.await_saved(file, (kind, name), self)

    def _of(self, message: dict) -> Any:
        if self._kind == "result":
            return resume_view.content_text(message.get("content"))
        if self._kind == "thought":
            return message.get("reasoning_content")
        return next((resume_view.call_args(call)[1] for call in message.get("tool_calls") or ()
                     if call.get("id") == self._call_id), None)

    def saved(self, message: dict, place: tuple[int, str]) -> None:
        if self._of(message) == self._value:
            self._value, self._place = None, place
        elif self._kind == "result" and (path := results.spilled_to(message.get("content"), self._value)) is not None:
            self._value, self._place = None, path

    def value(self) -> Any:
        """The piece; OSError or LookupError when its file no longer has it."""
        if self._place is None:
            return self._value
        if isinstance(self._place, Path):
            return self._place.read_bytes().decode()
        return self._of(memory.saved_message(self._file, self._place))


def _drawn_from(draw: Callable[..., str], *kept: _Kept) -> screen_scrollback.Whole:
    """What ``draw`` makes of the values of ``kept``, drawn when it is shown."""
    def drawn() -> str:
        try:
            return draw(*[each.value() for each in kept])
        except (OSError, LookupError) as error:
            return msgs.FAILED.text(error=error) + "\n"

    return screen_scrollback.Whole(drawn)


class _Run:
    """The calls between two things the agent says, with the thinking before
    and between them: one block on the screen, one row on plain stdout."""

    def __init__(self, exchange: Any) -> None:
        self.exchange = exchange
        # Each call, and each stretch of thinking (as text while it may
        # grow), in the order they came.
        self.parts: list[tool_display.RunCall | _Kept | str] = []

    @property
    def calls(self) -> list[tool_display.RunCall]:
        return [part for part in self.parts if isinstance(part, tool_display.RunCall)]

    @property
    def running(self) -> bool:
        return any(call.running for call in self.calls)

    def draw(self, *, close: bool = False) -> None:
        """Show it as it is now; the calls that have returned unfold at once."""
        wholes = [part.whole if isinstance(part, tool_display.RunCall) else _drawn_from(whole_thought, part)
                  if isinstance(part, _Kept) else screen_scrollback.Whole(functools.partial(whole_thought, part))
                  for part in self.parts if not isinstance(part, tool_display.RunCall) or part.whole is not None]
        whole = screen_scrollback.Whole(lambda: "".join(map(str, wholes)), wholes) if wholes else None
        (self.exchange.close if close else self.exchange.update)(tool_display.render_run(self.calls), whole)


@dataclass
class _OpenCall:
    """A call `ToolTrace.call` has shown and `ToolTrace.result` will finish:
    in a run (``joined``, ``run``), or while DEBUG is on in an ``exchange``
    of its own."""

    name: str
    args: dict | None
    joined: tool_display.RunCall | None = None
    run: _Run | None = None
    exchange: Any = None
    done: threading.Event = field(default_factory=threading.Event)


class ToolTrace:
    """What one turn shows of its tool calls and its thinking.

    The calls between two things the agent says are a run: one row that counts
    them, drawn in a window (`Telemetry.pane`) when the first starts and
    redrawn as calls join it and return; plain stdout gets one row for the
    calls of each reply. The thinking is in the run's whole form. While DEBUG
    is on every call is drawn whole, on its own."""

    def __init__(self, telemetry: Any) -> None:
        self._telemetry = telemetry
        self._run: _Run | None = None
        # Thinking that no call has followed yet.
        self._thought = ""

    @property
    def _pane(self) -> Any:
        return getattr(self._telemetry, "pane", None)

    def think(self, text: str) -> None:
        """Keep the thinking the calm look hides: with the run it came in, else for what comes next.
        Plain stdout can unfold nothing: there the calls before it are a run."""
        if self._pane is None:
            self.settle()
            return
        parts = self._run.parts if self._run is not None else None
        if parts is None:
            self._thought += text
        elif parts and isinstance(parts[-1], str):
            parts[-1] += text
        else:
            parts.append(text)

    def take_thought(self) -> screen_scrollback.Whole | None:
        """The thinking before an answer that no call came between, drawn when it is shown."""
        thought, self._thought = self._thought, ""
        return _drawn_from(whole_thought, self._keep("thought", thought, thought)) if control_sequences.clean(thought).strip() else None

    def _keep(self, kind: str, name: str, value: Any) -> _Kept:
        return _Kept(getattr(self._telemetry, "session_file", None), kind, name, value)

    def settle(self) -> None:
        """End the run: the next call starts a new one. Caller holds its `output.lock_of`."""
        run, self._run = self._run, None
        if run is not None and not run.running:
            self._close(run)

    def _close(self, run: _Run) -> None:
        if run.exchange is not None:
            run.draw(close=True)
        else:
            print(msgs.for_stream(tool_display.render_run(run.calls)), end="", flush=True)

    def _join(self, name: str, args: dict | None) -> _OpenCall:
        """A call that is starting, in the current run. Caller holds its `output.lock_of`."""
        if self._run is None:
            self._run = _Run(self._pane.exchange() if self._pane is not None else None)
            if self._thought:
                self._run.parts.append(self._thought)
                self._thought = ""
        opened = _OpenCall(name, args, tool_display.RunCall(name, args), self._run)
        parts = self._run.parts
        if parts and isinstance(parts[-1], str):
            parts[-1] = self._keep("thought", parts[-1], parts[-1])
        parts.append(opened.joined)
        return opened

    def call(self, tool_context: ToolContext | None, name: str, args: dict | None, malformed: bool) -> _OpenCall:
        settings = _tool_settings(tool_context)
        with output.lock_of(self._telemetry):
            if not display.debugging(settings):
                opened = self._join(name, args)
                if opened.run.exchange is not None:
                    opened.run.draw()
            else:
                opened = _OpenCall(name, args)
                self.settle()
                if self._pane is not None:
                    opened.exchange = self._pane.exchange()
                    opened.exchange.update(tool_display.render_exchange(name, args, malformed=malformed, settings=settings))
        if self._pane is not None and declared(name).live:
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
            tail = shell.live_tail(tool_context, command, int(display.setting(settings, "SHELL_LIVE_LINES_MAX")))
            if tail is None:
                continue
            lines, seconds = tail
            with output.lock_of(self._telemetry):
                if opened.done.is_set():
                    return
                if opened.joined is not None:
                    opened.joined.tail, opened.joined.elapsed = lines, _elapsed_text(seconds)
                    opened.run.draw()
                else:
                    opened.exchange.update(tool_display.render_exchange(
                        opened.name, opened.args, settings=settings, live=lines, elapsed=_elapsed_text(seconds)))

    def returned(self, tool_context: ToolContext | None, opened: _OpenCall | None, kept: ScreenResult) -> None:
        """A call with a row of its own has returned: the row says so while its
        result is held. `result` closes it."""
        if opened is None or opened.exchange is None:
            return
        settings = _tool_settings(tool_context)
        with output.lock_of(self._telemetry):
            opened.done.set()
            opened.exchange.update(tool_display.render_exchange(
                opened.name, opened.args, kept, settings=settings))

    def result(self, tool_context: ToolContext | None, name: str, result: Any, *,
               args: dict | None, malformed: bool, opened: _OpenCall | None,
               screen: ScreenResult | None = None, view: dict | None = None, call_id: str = "") -> None:
        """Show a finished call: ``screen`` is ``result`` parsed for display
        (`tool_output`), ``view`` what its tool told the screen of it. What
        stays on the screen to be unfolded holds neither the parsed lines
        nor, once the chat's file has them, the call's result and arguments."""
        settings = _tool_settings(tool_context)
        text = results.result_text(result, screen=True)[0] if not isinstance(result, ScreenResult) else result
        read_again = (functools.partial(ToolResult.text, is_error=result.is_error) if isinstance(result, ToolResult)
                      else Output if isinstance(result, Output) else lambda text: text)

        def draw_whole(args: Any, text: Any) -> str:
            return tool_display.render_exchange(name, args, read_again(text), malformed=malformed,
                                                settings=settings, pictures=self._pane is not None)

        with output.lock_of(self._telemetry):
            if opened is None:
                # A call shown only once it returned.
                opened = _OpenCall(name, args) if display.debugging(settings) else self._join(name, args)
            opened.done.set()
            if opened.joined is not None:
                run, call = opened.run, opened.joined
                call.error = (view or {}).get("error", "")
                call.finish(screen if screen is not None else tool_output(name, result, args),
                            _drawn_from(draw_whole, self._keep("call", call_id, args),
                                        self._keep("result", "" if isinstance(result, ScreenResult) else call_id, text)),
                            pictures=self._pane is not None, settings=settings)
                if run is not self._run and not run.running:
                    self._close(run)  # it ended while this call ran
                elif run.exchange is not None:
                    run.draw()
            elif opened.exchange is not None:
                opened.exchange.close(draw_whole(args, text))
            else:
                self.settle()
                print(msgs.for_stream(draw_whole(args, text)), end="", flush=True)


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
                      first_token_s: float | None, generation_s: float, prompt_tokens: int, cached_tokens: int,
                      debug: bool = True, suppressed: bool = False) -> dict | None:
    """CALL_STATS's holes from a call_stats event's fields; None unless
    ``debug``, and for a turn nothing shows."""
    if not debug or suppressed and not label:
        return None
    return {
        "label": f"{label}: " if label else "", "ms": int(elapsed_s * 1000), "finish": finish,
        "tool_calls": tool_calls, "tokens": tokens,
        "speed": f"  {tps:.0f} tok/s" if (tps := stats.rate(tokens, generation_s)) else "",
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
        # The row of each subagent that runs, by its handle.
        self._subagents: dict[str, Any] = {}
        # The run line drawn last: it is drawn again only when it changes.
        self._run_fields: list[str] | None = None

    def emit(self, event: output.OutputEvent) -> None:
        handler = getattr(self, f"_on_{event.name}", None)
        if handler is None:
            return
        name = _printed_as(event)
        # A call's events ask for themselves: by its id, and a failure shows.
        kept = event.name not in ("tool_call", "tool_result") and self._keeps_back(name)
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
        self._open[call] = self._trace.call(context, name, args, malformed)

    def _on_tool_result(self, *, call: Any, name: str, args: dict | None, result: Any, malformed: bool,
                        context: ToolContext | None, view: dict | None, traced: bool = True,
                        screen: Any = None, call_id: str = "") -> None:
        if not traced:
            return
        opened = self._open.pop(call, None) if call is not None else None
        draw = functools.partial(self._trace.result, context, name, args=args, malformed=malformed, opened=opened,
                                 view=view, call_id=call_id)
        if not (tool_output(name, screen or result, args).failed or (view or {}).get("error")):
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

    def _on_run_line(self, *, fields: list[str], debug: bool) -> None:
        # Shown while DEBUG is on, as the run starts and again when what it
        # runs on changes (model, effort, endpoint, tools), not before every turn.
        if fields == self._run_fields or not debug:
            return
        self._run_fields = list(fields)
        for row in run_line_rows(fields):
            print(msgs.for_stream(row), flush=True)

    def _on_call_stats(self, **fields: Any) -> None:
        if getattr(self._telemetry, "pane", None) is None:
            self._on_tools_settle()  # the calls of the reply before
        label = fields["label"]
        repeated = self._retry_repeat.get()
        if repeated is not None and repeated[0][0] == label:
            self._retry_repeat.set(None)
            if repeated[1] > 1:
                self._say_retry(label, msgs.NET_RETRY_RECOVERED.said(count=repeated[1]))
        said = call_stats_fields(**fields)
        if said is not None:
            msgs.say(msgs.CALL_STATS, flush=True, **said)

    def _on_notice(self, *, message: msgs.Message, fields: dict, stderr: bool, flush: bool) -> None:
        msgs.say(message, file=sys.stderr if stderr else None, flush=flush, **fields)

    def _on_network(self, *, line: Any, debug: bool, fallback: bool) -> None:
        network_display.draw(line, debug=debug, fallback=fallback)

    def _say_retry(self, label: str, line: msgs.Said) -> None:
        network_display.draw(network_display.LabelledLine(label, line) if label else line, fallback=True)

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
        if not duplicate:
            self._say_retry(label, template.said(n=n, of=attempts, seconds=delay, failure=failure))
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

    _on_first_byte_done = _on_retry_done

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
        self._say_retry(label, template.said(n=n, failure=failure))

    def _on_subagent_start(self, **fields: Any) -> None:
        self._subagent(msgs.SUBAGENT_STARTED, subagent_started_fields(fields), fields.get("handle", ""))

    def _on_subagent_end(self, **fields: Any) -> None:
        # The board panel says a worker of the main agent finished: only its row here changes, a line would push the chat.
        if (fields["outcome"] == "ok" and fields.get("handle", "") not in self._subagents
                and getattr(self._telemetry, "pane", None) and writing_to.get() is None):
            return
        self._subagent(msgs.SUBAGENT_FINISHED, subagent_finished_fields(fields), fields.get("handle", ""), fields["outcome"])

    def _subagent(self, message: msgs.Message, said: dict, handle: str, outcome: str = "") -> None:
        """How a subagent stands: a line, or in a window one row it keeps
        until it ends as ``outcome``."""
        pane = getattr(self._telemetry, "pane", None)
        if pane is None:
            msgs.say(message, file=sys.stderr, flush=True, **said)
            return
        over = text_layout.cells(message.words(**said)) + 4 - text_layout.block_width()
        if over > 0:
            said["label"] = text_layout.elide(said["label"], max(text_layout.cells(said["label"]) - over, 1))
        runs = screen_scrollback.coloured(message.body_runs(**said), "COLOR_ERROR" if outcome == "error" else "COLOR_DIM")
        with output.lock_of(self._telemetry):
            row = self._subagents.pop(handle, None)
            if row is None:
                self._trace.settle()
                row = pane.exchange()
            if not outcome:
                self._subagents[handle] = row
            (row.close if outcome else row.update)(f"    {fset.to_ansi(runs)}\n")

    def _on_user_echo(self, *, text: str) -> None:
        print(msgs.for_stream(display.user_line(text)), end="", flush=True)

    def _on_turn_rule(self) -> None:
        if rule := display.turn_rule():
            sys.stdout.write(rule)

    # The streamed reply

    def _on_stream_open(self, *, stream: output.Key) -> None:
        self._streams[stream] = _Stream()
        self._trace.take_thought()  # of a turn stopped before anything showed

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
            thought = self._trace.take_thought()
            shown.answer = (
                pane.reply(markdown, thought) if pane is not None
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

    def _on_reasoning(self, *, stream: output.Key, text: str, debug: bool, suppressed: bool) -> None:
        if suppressed:
            return
        if not debug:
            with output.lock_of(self._telemetry):
                self._trace.think(text)
            return
        shown = self._shown(stream)
        if shown.thinking is None:
            self._on_tools_settle()
            pane = self._telemetry.pane
            shown.thinking = (
                pane.reasoning() if pane is not None
                else StderrReasoning(sys.stderr)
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
    """End the run of tool calls: called before anything else is shown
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
