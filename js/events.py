"""Typed event names and hook registration for the ircII-style command layer."""

from __future__ import annotations

import asyncio
import inspect
import threading
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

from . import messages as msgs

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

_EVENT_SET = frozenset(CANONICAL_EVENT_NAMES)


@dataclass(frozen=True)
class EventHook:
    event: str
    handler: str
    # Registered with `^`: what js prints for the event is kept back.
    suppress: bool = False
    # Registered by a jsrc in DIR under `js -C DIR`: its command runs in the jail.
    confined: bool = False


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


def normalize_event_name(raw: str) -> str | None:
    name = raw.strip().lower().replace("-", "_")
    return name if name in _EVENT_SET else None


def parse_event_token(raw: str) -> tuple[str | None, bool]:
    token = raw.strip()
    suppress = token.startswith("^")
    if suppress:
        token = token[1:]
    return normalize_event_name(token), suppress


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

    Handlers are raw command text. A caller can install a dispatcher to interpret
    that text; emit catches dispatcher failures and records them on the returned
    emission so handler errors never abort the runtime event source. ``admit``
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
        # The `^` handlers that failed, each with the tool call it failed for, or "".
        self._failed: set[tuple[EventHook, str]] = set()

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

    def add(self, event_token: str, handler: str, *, confined: bool = False) -> EventHook:
        event, suppress = parse_event_token(event_token)
        if event is None:
            clean = event_token.strip().lstrip("^").lower().replace("-", "_")
            raise ValueError(msgs.EVENT_HOOK_UNKNOWN_EVENT.format(event=clean, known=", ".join(CANONICAL_EVENT_NAMES)))
        text = handler.strip()
        if not text:
            raise ValueError(msgs.EVENT_HOOK_ON_NEEDS_A_HANDLER.format())
        hook = EventHook(event=event, handler=text, suppress=suppress, confined=confined)
        if self._admit is not None and (refusal := self._admit(hook)) is not None:
            raise ValueError(refusal)
        if hook not in self._hooks[event]:  # the same handler twice would run twice
            self._hooks[event].append(hook)
        return hook

    def handlers_for(self, event: str) -> list[EventHook]:
        return list(self._hooks[event])

    def keeps_back(self, name: str, among: Iterable[str] = DEFAULT_OUTPUT, *, key: str = "") -> bool:
        """Whether a `^` handler has one of the events ``among`` that js
        prints ``name`` for (`DEFAULT_OUTPUT`), and did not fail when it last
        ran, or ran for the tool call ``key``. Not while a handler runs: the
        events of what it does reach no handler."""
        return current_call() is None and any(
            hook.suppress and (hook, key) not in self._failed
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

    def _note(self, result: EventHandlerResult, payload: dict) -> None:
        """Note whether a `^` handler failed, and say so on stderr: for the
        chunks of a stream once, until it works again."""
        failure = (result.hook, payload["id"] if result.hook.event in ("tool_call", "tool_result") else "")
        if result.error is None:
            self._failed.discard(failure)
            return
        if result.hook.event != "stream" or failure not in self._failed:
            msgs.warn(msgs.ON_HANDLER_FAILED, event=result.hook.event, command=result.hook.handler, error=msgs.words_of(result.error))
        self._failed.add(failure)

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
        emission = EventEmission(event=event, payload=dict(payload), hooks=self.handlers_for(event))
        if self._dispatcher is None or current_call() is not None:
            return emission
        for hook in emission.hooks:
            call = HandlerCall(hook=hook, emission=emission, awaited=awaited)
            token = _CURRENT_CALL.set(call)
            try:
                result = self._dispatcher(hook, emission)
                if call.slow is not None:
                    result = replace(result, error=await call.slow)
            except Exception as e:  # noqa: BLE001 - hook failures are data
                result = EventHandlerResult(hook=hook, error=f"{type(e).__name__}: {e}")
            finally:
                _CURRENT_CALL.reset(token)
            if not isinstance(result, EventHandlerResult):
                result = EventHandlerResult(hook=hook, error=f"invalid event handler result: {type(result).__name__}")
            if event in REFUSABLE_EVENTS:
                result = replace(result, refusal=result.refusal or call.refusal,
                                 arguments=call.arguments if result.arguments is None else result.arguments)
            if result.arguments is not None:
                # The next handler reads the call as this one left it.
                emission.payload["arguments"] = result.arguments
            emission.results.append(result)
            if hook.suppress:
                self._note(result, emission.payload)
        self._settle(event, emission.payload)
        return emission

    def all(self) -> dict[str, list[EventHook]]:
        return {event: list(hooks) for event, hooks in self._hooks.items() if hooks}


def emit_recorded(hooks: EventHooks, telemetry: Any, event: str, payload: dict) -> EventEmission:
    """Raise ``event`` to ``hooks``; each handler that failed is noted in ``telemetry``."""
    return recorded(hooks.emit(event, **payload), telemetry)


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
        return EventEmission(event=event, payload=dict(payload), hooks=[])

    async def emit_waiting(self, event: str, **payload) -> EventEmission:
        if event in REFUSABLE_EVENTS:
            return await self._hooks.emit_waiting(event, **payload)
        return self.emit(event, **payload)

    def keeps_back(self, name: str, among: Iterable[str] = REFUSABLE_EVENTS, *, key: str = "") -> bool:
        return self._hooks.keeps_back(name, among, key=key)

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
