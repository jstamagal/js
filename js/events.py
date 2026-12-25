"""Typed event names and hook registration for the ircII-style command layer."""

from __future__ import annotations

import asyncio
import fnmatch
import inspect
import json
import threading
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from . import jsrc_line, messages as msgs

CANONICAL_EVENT_NAMES: tuple[str, ...] = (
    "input",
    "prompt",
    "stream",
    "tool_call",
    "tool_result",
    "response",
    "turn_start",
    "turn_end",
    "mcp_log",
    "mcp_progress",
    "mcp_resource_updated",
    "mcp_catalog_collision",
    "mcp_server_error",
    "error",
    "cancel",
    "session_start",
    "session_end",
    "pre_compact",
    "post_compact",
)

# The one event whose handlers can refuse what it announces: a refused tool
# call never runs, and the model reads the refusal as its result. Its handlers
# can also rewrite the call's arguments before it runs.
REFUSABLE_EVENTS = frozenset({"tool_call"})

# What js prints of its own for each event, which a `^` handler of the event
# keeps back (`EventHooks.keeps_back`): the names of output events
# (`js/output.py`) and of messages, and a compaction notice's operation and
# stage. For any other event it prints nothing.
DEFAULT_OUTPUT: dict[str, frozenset[str]] = {
    "input": frozenset({"user_echo", "STEERED"}),
    "prompt": frozenset({"run_line", "NET_CONNECTING", "NET_CONNECTED", "first_byte_tick"}),
    "stream": frozenset({"answer"}),
    "tool_call": frozenset({"tool_call"}),
    "tool_result": frozenset({"tool_result"}),
    "response": frozenset({"answer", "answer_end"}),
    "turn_end": frozenset({"turn_rule"}),
    "error": frozenset({"FAILED", "refusal", "retry_gave_up"}),
    "cancel": frozenset({"TURN_ABORTED", "TURN_INTERRUPTED", "TURN_INTERRUPTED_KEPT"}),
    "session_start": frozenset({"banner"}),
    "session_end": frozenset({"exit_summary", "CONTINUE_HINT"}),
    "pre_compact": frozenset({"summary start", "NET_COMPACTING"}),
    "post_compact": frozenset({"summary success", "COMPACTION_DONE"}),
}

# The output js prints before the event it is printed for: held until the
# event's handlers have run, as one that fails gives it back (`EventHooks.hold`).
PRINTED_FIRST: dict[str, str] = {
    "run_line": "prompt",
    "answer": "response",
    "answer_end": "response",
    "tool_result": "tool_result",
    "summary start": "pre_compact",
    "summary success": "post_compact",
}

# The parts of an event a handler's pattern is held against, one space between
# them. An event of an MCP server has its server, then the rest it carries.
PATTERN_TEXT: dict[str, tuple[str, ...]] = {
    "input": ("text",),
    "prompt": ("model",),
    "stream": ("text",),
    "tool_call": ("name", "arguments"),
    "tool_result": ("name", "result"),
    "response": ("text",),
    "turn_start": ("model",),
    "turn_end": ("reason", "error", "incomplete_reason"),
    "error": ("error", "body"),  # `error_payload`
    "cancel": ("reason",),
    "session_start": ("agent", "model", "cwd"),
    "session_end": ("agent", "model", "cwd"),
    "pre_compact": ("phase", "model"),
    "post_compact": ("phase", "model"),
}

@dataclass(frozen=True)
class EventHook:
    event: str
    handler: str
    # Registered with `^`: what js prints for the event is kept back.
    suppress: bool = False
    # The wildcard the event's text has to fit; None for a handler of every one.
    pattern: str | None = None

    def fits(self, text: str) -> bool:
        """Whether ``text`` fits the pattern: `*` is any text, `?` one character, in any case."""
        return fnmatch.fnmatchcase(text.casefold(), self.pattern.casefold().replace("[", "[[]"))

    @property
    def quoted(self) -> str:
        """The pattern as an `on` line has it, with the space after it."""
        return "" if self.pattern is None else '"{}" '.format(self.pattern.replace('"', '\\"'))

    @property
    def shown(self) -> str:
        """What a message names it by: the pattern, and a command that is no block."""
        return self.quoted + ("{ ... }" if self.handler.startswith("{") else self.handler)

    @property
    def rank(self) -> tuple[int, str]:
        """Its place among the patterns that fit, the best first: the most
        characters that are no wildcard, then the alphabet."""
        return -sum(char not in "*?" for char in self.pattern), self.pattern.casefold()


@dataclass(frozen=True)
class EventHandlerResult:
    hook: EventHook
    error: str | None = None
    # Set when the handler refused the event: the one line the model reads.
    refusal: str | None = None
    # Set when the handler rewrote a tool call's arguments: the new JSON text.
    arguments: str | None = None


@dataclass(frozen=True)
class EventEmission:
    event: str
    payload: dict
    hooks: list[EventHook]
    results: list[EventHandlerResult] = field(default_factory=list)


EventHandlerDispatcher = Callable[[EventHook, EventEmission], EventHandlerResult]


@dataclass
class HandlerCall:
    """The handler running now: its hook, the emission it answers, and the
    refusal or argument rewrite it records, if any."""

    hook: EventHook
    emission: EventEmission
    refusal: str | None = None
    arguments: str | None = None
    # Whether what raised the event awaits it (`EventHooks.emit_waiting`): the
    # handler may then leave its slow part here, which gives its error.
    awaited: bool = False
    slow: Coroutine[Any, Any, str | None] | None = None
    # Set to end the command that runs, and with it the handler.
    stop: threading.Event = field(default_factory=threading.Event)


_CURRENT_CALL: ContextVar[HandlerCall | None] = ContextVar("js_event_handler_call", default=None)


def current_call() -> HandlerCall | None:
    """The handler call in progress on this thread of control; None outside one."""
    return _CURRENT_CALL.get()


def refusal_of(emission: object) -> str | None:
    """The first refusal a handler of ``emission`` recorded; None when none did."""
    for result in getattr(emission, "results", ()) or ():
        if result.refusal:
            return result.refusal
    return None


def arguments_of(emission: object) -> str | None:
    """The arguments a handler of ``emission`` rewrote the call to, as JSON
    text; None when no handler rewrote them. Handlers run in order and each
    reads the arguments the one before it left, so the last rewrite wins."""
    for result in reversed(getattr(emission, "results", ()) or ()):
        if result.arguments is not None:
            return result.arguments
    return None


def pattern_text(event: str, payload: dict) -> str:
    """What the pattern of a handler of ``event`` is held against."""
    parts = PATTERN_TEXT.get(event) or ("server", *(name for name in payload if name != "server"))
    return " ".join(str(value) for part in parts if (value := payload.get(part)) not in (None, ""))


@dataclass(frozen=True)
class _Held:
    """Output kept back before its event: ``show`` draws it, ``drop`` what is
    left of it when it stays kept back. ``key`` is the tool call's id, or ""."""

    event: str
    name: str
    key: str
    show: Callable[[], None]
    drop: Callable[[], None] | None


class EventHooks:
    """In-memory ON hook table.

    Handlers are raw command text, one command or a `{ }` block of them. A caller
    can install a dispatcher to interpret each command; emit catches dispatcher
    failures and records them on the returned emission so handler errors never
    abort the runtime event source. Of the handlers with a pattern only the one
    that fits best runs. ``admit``
    returns why a hook may not join the table, or None when it may. Observers
    (`observe`) are js's own listeners: each sees every event emitted, with or
    without hooks, before the hooks run.
    """

    def __init__(self, dispatcher: EventHandlerDispatcher | None = None,
                 admit: Callable[[EventHook], str | None] | None = None) -> None:
        self._hooks: dict[str, list[EventHook]] = {event: [] for event in CANONICAL_EVENT_NAMES}
        self._dispatcher = dispatcher
        self._admit = admit
        self._observers: list[Callable[[str, dict], None]] = []
        self._held: list[_Held] = []
        # By the tool call an event was for, or "": whether a `^` handler did its
        # work when it last came, only where that is not what `_did` takes it for.
        self._done: dict[str, dict[EventHook, bool]] = {}
        # The handlers that said something as the user (`spend`).
        self._spent: set[EventHook] = set()
        # Whether something a handler said still waits for its turn.
        self.says_wait: Callable[[], bool] = lambda: False
        self._calls: list[HandlerCall] = []
        # Set once js is told to quit without waiting: no handler starts until session_end.
        self._hurried = False

    def observe(self, observer: Callable[[str, dict], None]) -> Callable[[], None]:
        """Call ``observer(event, payload)`` on every emit until the returned
        callable is called. An observer that raises is ignored."""
        self._observers.append(observer)

        def stop() -> None:
            if observer in self._observers:
                self._observers.remove(observer)

        return stop

    def set_dispatcher(self, dispatcher: EventHandlerDispatcher | None) -> None:
        self._dispatcher = dispatcher

    def add(self, event_token: str, handler: str, pattern: str | None = None) -> EventHook:
        """Register a handler. One with a ``pattern`` takes the place of the
        event's handler that has the same one."""
        token = event_token.strip()
        suppress = token.startswith("^")
        event = token.removeprefix("^").strip().lower().replace("-", "_")
        if event not in self._hooks:
            raise ValueError(msgs.EVENT_HOOK_UNKNOWN_EVENT.format(event=event, known=", ".join(CANONICAL_EVENT_NAMES)))
        text = handler.strip()
        if not text:
            raise ValueError(msgs.EVENT_HOOK_ON_NEEDS_A_HANDLER.format())
        if text.startswith("{"):
            _commands, after = jsrc_line.read_block(text) or ([], None)
            if after is None:
                raise ValueError(msgs.EVENT_HOOK_OPEN_BLOCK)
            if after.strip() and not after.lstrip().startswith("#"):
                raise ValueError(msgs.EVENT_HOOK_AFTER_BLOCK.format(text=after.strip()))
            text = text[:len(text) - len(after)]
        hook = EventHook(event=event, handler=text, suppress=suppress, pattern=pattern)
        if self._admit is not None and (refusal := self._admit(hook)) is not None:
            raise ValueError(refusal)
        hooks = self._hooks[event]
        same = next((at for at, other in enumerate(hooks) if pattern is not None and other.pattern == pattern), None)
        if same is not None:
            hooks[same] = hook
        elif hook not in hooks:  # the same handler twice would run twice
            hooks.append(hook)
        return hook

    def handlers_for(self, event: str) -> list[EventHook]:
        return list(self._hooks[event])

    def _chosen(self, event: str, payload: dict) -> list[EventHook]:
        """The handlers to run for ``event``: every one without a pattern, and
        of those with one that fits the best (`EventHook.rank`). None runs
        again for what it said itself (`spend`)."""
        hooks = self._hooks[event]
        best = None
        if patterned := [hook for hook in hooks if hook.pattern is not None]:
            text = pattern_text(event, payload)
            best = min((hook for hook in patterned if hook.fits(text)), key=lambda hook: hook.rank, default=None)
        return [hook for hook in hooks if (hook.pattern is None or hook is best) and hook not in self._spent]

    def spend(self, hook: EventHook) -> None:
        """``hook`` has sent a message as the user: it runs no more until a turn
        has ended cleanly with nothing that any handler said still waiting. Two
        handlers would otherwise set each other off for ever."""
        self._spent.add(hook)

    def stop(self, *among: str, quitting: bool = False) -> bool:
        """End the commands of the handlers that run now, those of the events
        ``among`` when given; whether one ran. A tool call's guard goes on: the
        call may be a subagent's. When js is ``quitting``, no other handler
        starts before those of session_end."""
        self._hurried = self._hurried or quitting
        running = [call for call in self._calls if not call.stop.is_set()
                   and (call.emission.event in among if among else call.emission.event not in REFUSABLE_EVENTS)]
        for call in running:
            call.stop.set()
        return bool(running)

    def _did(self, hook: EventHook, key: str) -> bool:
        """Whether ``hook`` did its work when its event last came. One with no
        pattern is taken to before that, one with a pattern is not: it may not fit."""
        return self._done.get(key, {}).get(hook, hook.pattern is None)

    def forget(self, call_id: str) -> None:
        """Nothing more is printed for the tool call ``call_id``."""
        self._done.pop(call_id, None)

    def keeps_back(self, name: str, among: Iterable[str] = DEFAULT_OUTPUT, *, key: str = "", before: str = "") -> bool:
        """Whether a `^` handler has one of the events ``among`` that js
        prints ``name`` for (`DEFAULT_OUTPUT`), and did its work when that
        last came, or came for the tool call ``key``. What js prints ``before``
        an event a pattern may still fit is to be held (`hold`). Not while a
        handler runs: the events of what it does reach no handler."""
        return current_call() is None and any(
            hook.suppress and (self._did(hook, key) or event == before and hook.pattern is not None)
            for event in among if name in DEFAULT_OUTPUT[event] for hook in self._hooks[event])

    def hold(self, event: str, name: str, show: Callable[[], None], *, key: str = "",
             drop: Callable[[], None] | None = None) -> None:
        """Keep output ``name`` until the handlers of ``event`` have run."""
        if any(hook.suppress for hook in self._hooks[event]):
            self._held.append(_Held(event, name, key, show, drop))
        elif drop is not None:
            drop()

    def _settle(self, event: str, payload: dict) -> None:
        """Show or drop what was held for ``event``. A new turn drops what a
        cancelled one left."""
        if event == "turn_start":
            due = [held for held in self._held if held.event in ("response", "tool_result")]
        else:
            due = [held for held in self._held if held.event == event and held.key in ("", payload.get("id"))]
        self._held = [held for held in self._held if held not in due]
        for held in due:
            if event != "turn_start" and not self.keeps_back(held.name, key=held.key):
                held.show()
            elif held.drop is not None:
                held.drop()

    def _note(self, emission: EventEmission, stopped: list[EventHook]) -> None:
        """Note which `^` handlers of the event did their work, and say on
        stderr that one failed: for the chunks of a stream once, until it
        works again. One that was ``stopped`` did not fail."""
        event, results = emission.event, {result.hook: result for result in emission.results}
        key = emission.payload["id"] if event in ("tool_call", "tool_result") else ""
        for hook in self._hooks[event]:
            if not hook.suppress:
                continue
            result = results.get(hook)
            failed = result is not None and result.error is not None
            did = result is not None and not failed
            if failed and hook not in stopped and (event != "stream" or self._done.get(key, {}).get(hook) is not False):
                msgs.warn(msgs.ON_HANDLER_FAILED, event=event, command=hook.shown, error=msgs.words_of(result.error))
            if failed or did is not (hook.pattern is None):
                self._done.setdefault(key, {})[hook] = did
            elif key in self._done:
                self._done[key].pop(hook, None)

    def emit(self, event: str, **payload) -> EventEmission:
        """Announce ``event`` and run its handlers; one emitted while a
        handler runs reaches the observers alone."""
        try:
            self._emit(event, payload, awaited=False).send(None)
        except StopIteration as done:  # with nothing to await it ends at once
            return done.value
        raise RuntimeError(f"the handlers of {event} did not end")

    async def emit_waiting(self, event: str, **payload) -> EventEmission:
        """`emit`, the event loop free while a handler's command runs."""
        return await self._emit(event, payload, awaited=True)

    async def _emit(self, event: str, payload: dict, *, awaited: bool) -> EventEmission:
        if event not in self._hooks:
            raise ValueError(msgs.EVENT_HOOK_UNKNOWN_EVENT.format(event=event, known=", ".join(CANONICAL_EVENT_NAMES)))
        for observer in tuple(self._observers):
            try:
                observer(event, payload)
            except Exception:  # noqa: BLE001 - an observer never stops the event source
                pass
        if self._dispatcher is None or current_call() is not None:
            return EventEmission(event=event, payload=dict(payload), hooks=self.handlers_for(event))
        if event == "session_end":
            self._hurried = False
        clean = event == "turn_end" and payload.get("reason") == "stop" and not self.says_wait()
        rested = self._spent.copy() if clean else ()
        emission = EventEmission(event=event, payload=dict(payload), hooks=self._chosen(event, payload))
        stopped = []
        for hook in emission.hooks:
            call = HandlerCall(hook=hook, emission=emission, awaited=awaited)
            if self._hurried and event not in REFUSABLE_EVENTS:
                call.stop.set()
            self._calls.append(call)
            try:
                emission.results.append(await self._answer(call))
            finally:
                self._calls.remove(call)
            if call.stop.is_set():
                stopped.append(hook)
        self._spent.difference_update(rested)
        if self._hooks[event]:
            self._note(emission, stopped)
        if self._held:
            self._settle(event, emission.payload)
        if event == "tool_result":
            self.forget(payload["id"])
        return emission

    async def _answer(self, call: HandlerCall) -> EventHandlerResult:
        """Run the commands of one handler, in order. One that fails does not
        keep the next from running, and the first failure is the handler's."""
        hook, emission = call.hook, call.emission
        result = EventHandlerResult(hook=hook)
        for command in jsrc_line.handler_commands(hook.handler):
            if call.stop.is_set():
                break
            token = _CURRENT_CALL.set(call)
            try:
                ran = self._dispatcher(replace(hook, handler=command), emission)
                if call.slow is not None:
                    slow, call.slow = call.slow, None
                    ran = replace(ran, error=await slow)
            except Exception as e:  # noqa: BLE001 - hook failures are data
                ran = EventHandlerResult(hook=hook, error=f"{type(e).__name__}: {e}")
            finally:
                _CURRENT_CALL.reset(token)
            if not isinstance(ran, EventHandlerResult):
                ran = EventHandlerResult(hook=hook, error=f"invalid event handler result: {type(ran).__name__}")
            result = replace(result, error=result.error or ran.error)
            if emission.event in REFUSABLE_EVENTS:
                result = replace(result, refusal=result.refusal or ran.refusal or call.refusal,
                                 arguments=call.arguments if ran.arguments is None else ran.arguments)
            if result.arguments is not None:
                # What runs next reads the call as this one left it.
                emission.payload["arguments"] = result.arguments
        return result

    def all(self) -> dict[str, list[EventHook]]:
        return {event: list(hooks) for event, hooks in self._hooks.items() if hooks}


def error_payload(error: BaseException) -> dict[str, Any]:
    """The `error` event's payload: ``body`` is all a provider sent with its refusal."""
    payload = {"error": f"{type(error).__name__}: {error}", "retryable": getattr(error, "is_retryable", False)}
    if body := getattr(error, "body", None):
        payload["body"] = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, default=str)
    return payload


def was_raised(error: BaseException) -> bool:
    """Whether a turn raised `error` for ``error`` (`TurnEvents.failed`)."""
    return getattr(error, "js_event_raised", False)


def recorded(emission: EventEmission, telemetry: Any) -> EventEmission:
    """``emission``, each handler of it that failed noted in ``telemetry``."""
    for result in emission.results:
        if result.error:
            telemetry.event("event_handler_error", event=emission.event, handler=result.hook.handler,
                            error=result.error)
    return emission


class RefusableOnly:
    """The part of an `on` table a subagent's turn answers to: the handlers of
    the refusable events, so a tool_call guard vets a subagent's calls as it
    vets the parent's. Every other event emits to no handler."""

    def __init__(self, hooks: EventHooks | RefusableOnly) -> None:
        self._hooks = hooks

    def emit(self, event: str, **payload) -> EventEmission:
        if event in REFUSABLE_EVENTS:
            return self._hooks.emit(event, **payload)
        if event == "tool_result":
            self._hooks.forget(payload["id"])
        return EventEmission(event=event, payload=dict(payload), hooks=[])

    async def emit_waiting(self, event: str, **payload) -> EventEmission:
        if event in REFUSABLE_EVENTS:
            return await self._hooks.emit_waiting(event, **payload)
        return self.emit(event, **payload)

    def handlers_for(self, event: str) -> list[EventHook]:
        return self._hooks.handlers_for(event) if event in REFUSABLE_EVENTS else []

    def forget(self, call_id: str) -> None:
        self._hooks.forget(call_id)

    def keeps_back(self, name: str, among: Iterable[str] = REFUSABLE_EVENTS, *, key: str = "", before: str = "") -> bool:
        return self._hooks.keeps_back(name, among, key=key, before=before)

    def hold(self, event: str, name: str, show: Callable[[], None], *, key: str = "",
             drop: Callable[[], None] | None = None) -> None:
        """Nothing js prints before a refusable event waits for it."""


# A program that assembles js from its parts can hold each tool call until a
# decision arrives (from its screen, say). The callable gets the call as the
# tool_call event carries it ({"id", "name", "arguments"}, the arguments as
# JSON text). It returns None to let the call run, or the line the model reads
# as the refused call's result, directly or as an awaitable. js's own command
# line supplies none.
Approve = Callable[[dict], "str | None | Awaitable[str | None]"]


@dataclass(frozen=True)
class Approval:
    """An approval callable and the event loop of the turn that took it. The
    callable runs on that loop, so it can wait on the screen that loop serves;
    when that loop no longer runs, it runs on the caller's."""

    approve: Approve
    loop: asyncio.AbstractEventLoop
    _pending: set[asyncio.Task] = field(default_factory=set, init=False, repr=False, compare=False)
    _cancelled: threading.Event = field(default_factory=threading.Event, init=False, repr=False, compare=False)
    _lock: Any = field(default_factory=threading.Lock, init=False, repr=False, compare=False)

    def cancel(self) -> None:
        """Revoke this turn's pending decisions, including kernel bridge calls."""
        with self._lock:
            self._cancelled.set()
            pending = tuple(self._pending)
        for task in pending:
            task.get_loop().call_soon_threadsafe(task.cancel)

    async def _decide(self, call: dict) -> str | None:
        task = asyncio.current_task()
        assert task is not None
        with self._lock:
            if self._cancelled.is_set():
                return _failed(call, asyncio.CancelledError())
            self._pending.add(task)
        try:
            decision: Any = self.approve(call)
            if inspect.isawaitable(decision):
                decision = await decision
            if self._cancelled.is_set():
                return _failed(call, asyncio.CancelledError())
            if decision is not None and not isinstance(decision, str):
                raise TypeError("approval must return None or a refusal string")
            return decision
        except Exception as exc:  # noqa: BLE001 - a failed decision refuses the call
            return _failed(call, exc)
        finally:
            with self._lock:
                self._pending.discard(task)

    def _on_own_loop(self) -> bool:
        return self.loop.is_closed() or not self.loop.is_running()

    async def refusal(self, call: dict) -> str | None:
        """The refusal for ``call``; None when the call may run. A callable
        that raises refuses the call."""
        if self._on_own_loop() or asyncio.get_running_loop() is self.loop:
            return await self._decide(call)
        future = asyncio.run_coroutine_threadsafe(self._decide(call), self.loop)
        try:
            return await asyncio.wrap_future(future)
        except asyncio.CancelledError as exc:
            caller = asyncio.current_task()
            if caller is not None and caller.cancelling():
                raise
            return _failed(call, exc)
        except Exception as exc:  # noqa: BLE001
            return _failed(call, exc)

    def refusal_from_thread(self, call: dict) -> str | None:
        """``refusal`` from a thread that runs no event loop, such as the
        kernel's tool bridge: this thread waits for the decision."""
        if self._on_own_loop():
            return asyncio.run(self._decide(call))
        future = asyncio.run_coroutine_threadsafe(self._decide(call), self.loop)
        try:
            return future.result()
        except Exception as exc:  # noqa: BLE001 - includes a cancelled turn
            return _failed(call, exc)


def _failed(call: dict, exc: BaseException) -> str:
    return f"ERROR: {call.get('name')} was not run: the approval failed: {type(exc).__name__}: {msgs.of_error(exc)}"
