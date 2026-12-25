from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import itertools
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import (
    console,
    jail as _jail,
    output,
    result_caps,
    snippets,
    tool_errors,
)
from .tool_calls import PendingToolCall
from .toolkit import subagents
from .toolkit.core import (
    CancelledWithResult,
    ToolContext,
    ToolOutput,
    as_output,
    call_is_read_only,
    call_tool,
    call_tool_async,
    call_view,
    enter_call,
    leave_call,
)
from .toolkit.registry import ToolRegistry
from .toolkit.tool_screen import outcome_of

if TYPE_CHECKING:
    from .runtime import Telemetry


def cell_call_observer(telemetry: Telemetry, trace: bool,
                        context: ToolContext | None) -> Callable[..., None]:
    def observe(name: str, args: dict, result: Any, seconds: float, failure: str | None,
                refused: bool = False) -> None:
        latency_ms = int(seconds * 1000)
        if refused:
            telemetry.event("tool_call_refused", tool=name, via="kernel", refusal=result)
        elif failure is None:
            if telemetry.watched:
                telemetry.event("tool_ok", tool=name, via="kernel", latency_ms=latency_ms,
                                outcome=outcome_of(name, result, args).state)
        else:
            telemetry.event("tool_exception", tool=name, via="kernel", error=failure,
                            latency_ms=latency_ms)
        console.trace_result(telemetry, context, name, result, args=args, traced=trace, view=call_view())

    return observe


@dataclass(frozen=True)
class _CallWay:
    invoke: Callable[[Any, dict, ToolContext], Awaitable[Any]]
    # The handler runs under the turn's output sink, `call_scope` and `registry_scope`.
    scoped: bool = True


async def _call_on_this_thread(tool: Any, args: dict, context: ToolContext) -> Any:
    return call_tool(tool, args, context)


async def _call_fan_out(tool: Any, args: dict, context: ToolContext) -> Any:
    return await subagents.dispatch_fan_out_async(tool, args, context)


_ON_THREAD = _CallWay(_call_on_this_thread)


_ON_LOOP = _CallWay(call_tool_async)


_FAN_OUT = _CallWay(_call_fan_out, scoped=False)


@contextlib.contextmanager
def _call_scopes(telemetry: Telemetry, trace: bool, call_id: str, registry: ToolRegistry,
                 context: ToolContext) -> Iterator[None]:
    sink = output.set_sink(output.sink_of(telemetry))
    call = enter_call(call_id, registry, cell_call_observer(telemetry, trace, context))
    try:
        yield
    finally:
        leave_call(call)
        output.reset_sink(sink)


async def _run_call(way: _CallWay, pc: PendingToolCall, *, call_id: str, telemetry: Telemetry, cap_bytes: int, trace: bool, trace_together: bool,
                    error_tracker: tool_errors.ToolErrorTracker | None, registry: ToolRegistry,
                    context: ToolContext) -> tuple[dict, Any]:
    """One tool call from the model's raw arguments to the result the model
    gets: parse, resolve, trace, log, run the handler ``way`` says, cap,
    count errors. Returns (parsed_args, result)."""
    name = pc.name
    logged_name = pc.called_name or name
    try:
        args = pc.parsed_arguments()
    except ValueError as exc:
        opened = console.trace_call(telemetry, context, name, None, malformed=True,
                             traced=trace, deferred=trace_together)
        telemetry.event("tool_error", tool=logged_name, call_id=call_id, error=f"argparse: {exc}")
        result = f'ERROR: could not parse arguments for {name}: {exc}'
        if error_tracker is not None:
            result = error_tracker.record(name, result)
        console.trace_result(telemetry, context, name, result, malformed=True, exchange=opened, traced=trace)
        return {}, result

    tool = registry.resolve(name)
    opened = console.trace_call(telemetry, context, tool.name if tool is not None else name, args,
                         traced=trace, deferred=trace_together, call_id=call_id)
    if tool is None:
        telemetry.event("tool_unknown", tool=logged_name, call_id=call_id, args=args)
        result = registry.unavailable_error(name)
        result = result_caps.cap_result(result, cap_bytes, context=context)
        console.trace_result(telemetry, context, name, result, args=args, exchange=opened, traced=trace)
        return args, result

    started = time.time()
    view = None
    try:
        with (_call_scopes(telemetry, trace, call_id, registry, context) if way.scoped
              else contextlib.nullcontext()):
            result = await way.invoke(tool, args, context)
            if isinstance(result, ToolOutput) and result.told:
                pc.told = result.whole
            if way.scoped:
                view = call_view()
        if telemetry.watched:
            telemetry.event("tool_ok", tool=logged_name, call_id=call_id,
                            latency_ms=int((time.time() - started) * 1000), outcome=outcome_of(tool.name, result, args).state)
    except CancelledWithResult as stopped:
        # Cancelled once its work was done: its result is finished as any
        # other, and the cancellation goes on carrying it.
        telemetry.event("tool_ok", tool=logged_name, call_id=call_id, cancelled=True,
                        latency_ms=int((time.time() - started) * 1000),
                        outcome=outcome_of(tool.name, stopped.result, args).state)
        stopped.record = _finish_call(tool, args, stopped.result, view=None, opened=opened, telemetry=telemetry,
                                      cap_bytes=cap_bytes, trace=trace, error_tracker=error_tracker,
                                      context=context, call_id=call_id)
        raise
    except asyncio.CancelledError:
        console.trace_result(telemetry, context, tool.name, "ERROR: stopped", args=args, exchange=opened, traced=trace)
        raise
    except snippets.SnippetError:
        raise
    except Exception as exc:  # noqa: BLE001
        telemetry.event("tool_exception", tool=logged_name, call_id=call_id,
                        error=f"{type(exc).__name__}: {exc}",
                        latency_ms=int((time.time() - started) * 1000))
        result = _jail.shown(f'ERROR running {tool.name}: {type(exc).__name__}: {exc}')
    return _finish_call(tool, args, result, view=view, opened=opened, telemetry=telemetry, cap_bytes=cap_bytes,
                        trace=trace, error_tracker=error_tracker, context=context, call_id=call_id)


def _finish_call(tool: Any, args: dict, result: Any, *, view: dict | None, opened: Any, telemetry: Telemetry,
                 cap_bytes: int, trace: bool, error_tracker: tool_errors.ToolErrorTracker | None,
                 context: ToolContext, call_id: str) -> tuple[dict, Any]:
    """A handler's ``result`` made what the model gets, and shown: errors
    counted, capped, the exchange finished. Returns (args, the capped result)."""
    produced = as_output(result)
    result = produced.model
    # The tracker counts the whole error, and the cap is the last cut: an
    # error over the cap loses its retry note with the rest of its tail.
    if error_tracker is not None:
        result = error_tracker.record(tool.name, result)
    capped = result_caps.cap_result(result, cap_bytes, context=context)
    # The operator sees everything the call produced; when the tool cut nothing
    # itself, that is the result before the cap and the spill cut it.
    shown = result if produced.whole is None else produced.whole
    console.trace_result(telemetry, context, tool.name, shown, args=args,
                         exchange=opened, view=view, traced=trace, call_id=call_id)
    return args, capped


def _run_to_end(call: Coroutine[Any, Any, Any]) -> Any:
    """The value of ``call``, run on this thread; a call made `_ON_THREAD`
    never suspends."""
    try:
        call.send(None)
    except StopIteration as done:
        return done.value
    call.close()
    raise RuntimeError("a tool call on a dispatch thread suspended")


def _is_read_only_call(pc: PendingToolCall, registry: ToolRegistry) -> bool:
    tool = registry.resolve(pc.name)
    if tool is None or pc.validation_error is not None:
        return False
    try:
        args = pc.parsed_arguments()
    except ValueError:
        return False
    return call_is_read_only(tool, args)


def _read_write_groups(indices: list[int], read_only: Callable[[int], bool]) -> list[list[int]]:
    """Split calls, in model order, into the groups a readers-writer lock admits.

    Consecutive read-only calls share a group and run together. Every other
    call is a group of its own: it starts after every call before it has
    finished, and the calls after it wait for it. read, read, edit, read
    gives [read, read], [edit], [read]."""
    groups: list[list[int]] = []
    for reads, run in itertools.groupby(indices, read_only):
        groups += [list(run)] if reads else [[idx] for idx in run]
    return groups


_ANONYMOUS_CALLS = itertools.count()


@dataclass
class DispatchProgress:
    """Known outcomes survive cancellation; the stop flag gates queued leaves."""

    stopped: bool = False
    records: dict[str, tuple[PendingToolCall, dict, Any]] = field(default_factory=dict)
    finished: dict[str, float] = field(default_factory=dict)
    # Calls recorded after the batch was stopped, queued ones that did not run included.
    cut: set[str] = field(default_factory=set)

    def record(self, pc: PendingToolCall, args: dict, result: Any) -> None:
        self.records[pc.id] = (pc, args, result)
        if self.stopped:
            self.cut.add(pc.id)
        self.finished[pc.id] = time.time()


def _dispatch_tool_calls(
    tool_calls: list[PendingToolCall],
    telemetry: Telemetry,
    cap_bytes: int,
    trace: bool,
    error_tracker: tool_errors.ToolErrorTracker,
    registry: ToolRegistry,
    tool_context: ToolContext,
    progress: DispatchProgress,
    trace_together: bool,
) -> list[tuple[PendingToolCall, dict, str]]:
    """Concurrent calls print their exchanges whole, after their result, so they do not
    interleave."""
    records: list[tuple[dict, str] | None] = [None] * len(tool_calls)
    for idx, pc in enumerate(tool_calls):
        if pc.validation_error is None:
            continue
        args = pc.parsed_arguments()
        telemetry.event("tool_unknown" if pc.unavailable else "tool_invalid",
                        tool=pc.called_name or pc.name, call_id=pc.id, error=pc.validation_error)
        result = pc.validation_error if pc.unavailable or pc.refused else f'ERROR: invalid arguments for {pc.name}: {pc.validation_error}'
        recorded = result_caps.cap_result(result, cap_bytes, context=tool_context)
        if not pc.unavailable:
            recorded = error_tracker.record(pc.name, recorded)
        console.trace_result(telemetry, tool_context, pc.name, recorded, args=args, traced=trace, call_id=pc.id)
        records[idx] = (args, recorded)
        progress.record(pc, args, recorded)

    def run_leaf(idx: int, together: bool) -> None:
        # Queued calls check the stop flag as they start; Ctrl-C lets running calls finish.
        if progress.stopped:
            return
        pc = tool_calls[idx]
        records[idx] = _run_to_end(_run_call(
            _ON_THREAD, pc, call_id=pc.id or f"dispatch-{next(_ANONYMOUS_CALLS)}", telemetry=telemetry, cap_bytes=cap_bytes, trace=trace,
            trace_together=together, error_tracker=error_tracker, registry=registry, context=tool_context))
        progress.record(pc, *records[idx])

    leaves = [idx for idx in range(len(tool_calls)) if records[idx] is None]
    limit = max(1, int(getattr(tool_context, "max_parallel_tools", 1) or 1)) if len(leaves) > 1 else 1
    groups = _read_write_groups(
        leaves, lambda idx: limit > 1 and _is_read_only_call(tool_calls[idx], registry),
    )
    for group in groups:
        if progress.stopped:
            break
        if len(group) == 1:
            run_leaf(group[0], trace_together)
            continue
        waiting = iter(group)
        failures: dict[int, BaseException] = {}

        def run_next(waiting: Iterator[int] = waiting, failures: dict[int, BaseException] = failures) -> None:
            for idx in waiting:
                try:
                    contextvars.copy_context().run(run_leaf, idx, True)
                except BaseException as exc:  # noqa: BLE001 - raised below, once every call of the group is over
                    failures[idx] = exc

        beside = [_call_threads().submit(contextvars.copy_context().run, run_next)
                  for _ in range(min(limit, len(group)) - 1)]
        run_next()
        for future in beside:
            future.result()
        if failures:
            raise failures[min(failures)]

    return [
        (pc, *record)
        for pc, record in zip(tool_calls, records, strict=True)
        if record is not None
    ]


@functools.cache
def _call_threads() -> ThreadPoolExecutor:
    """The threads sync tool calls run on, kept from one batch to the next.
    There is no most: a call that never returns keeps its thread, and the
    next batch gets another."""
    return ThreadPoolExecutor(max_workers=sys.maxsize, thread_name_prefix="js-tool-call")


# Set when quitting finds a cancelled turn unfinished; its sync calls run until process exit.
_ABANDON: Future = Future()
_STRANDED: list[Future] = []


def abandon_stuck_calls() -> bool:
    if _ABANDON.done():
        return False
    _ABANDON.set_result(None)
    return True


def stranded_calls() -> int:
    return sum(not future.done() for future in _STRANDED)


async def dispatch_batch(
    tool_calls: list[PendingToolCall],
    telemetry: Telemetry,
    cap_bytes: int,
    trace: bool,
    error_tracker: tool_errors.ToolErrorTracker,
    registry: ToolRegistry,
    tool_context: ToolContext,
    loop: asyncio.AbstractEventLoop,
    progress: DispatchProgress | None = None,
) -> list[tuple[PendingToolCall, dict, Any]]:
    """Fan-out stays on the loop: a worker thread would block its descendants' dispatch."""

    progress = progress if progress is not None else DispatchProgress()
    fan_out = set()
    async_leaves = set()
    for i, pc in enumerate(tool_calls):
        tool = registry.resolve(pc.name)
        if tool is None or pc.validation_error is not None:
            continue
        if subagents.is_fan_out_handler(tool.handler):
            fan_out.add(i)
        elif inspect.iscoroutinefunction(tool.handler):
            async_leaves.add(i)

    async def sync_calls(calls: list[PendingToolCall]) -> None:
        if not calls or progress.stopped:
            return
        batch = (calls, telemetry, cap_bytes, trace, error_tracker, registry, tool_context, progress, concurrent)
        if all(pc.validation_error is not None for pc in calls):
            _dispatch_tool_calls(*batch)
            return
        # A running Python worker cannot be cancelled: its result is collected before the interrupt
        # goes on, unless the operator quits. Calls run in a copy of the turn's context, so their
        # output reaches its window.
        running = _call_threads().submit(
            contextvars.copy_context().run, _dispatch_tool_calls, *batch)
        returned = loop.create_future()

        def tell(_running: Future) -> None:
            if not loop.is_closed():     # as it can be once the operator quit
                loop.call_soon_threadsafe(lambda: returned.done() or returned.set_result(None))

        running.add_done_callback(tell)
        try:
            await returned
        except asyncio.CancelledError:
            progress.stopped = True
            if tool_context.tool_approval is not None:
                tool_context.tool_approval.cancel()
            # End what the running calls are blocked on, now or later.
            tool_context.stops.stop()
            future = asyncio.wrap_future(running, loop=loop)
            quitting = asyncio.wrap_future(_ABANDON, loop=loop)
            while not future.done():
                if quitting.done():
                    _STRANDED.append(running)
                    raise
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.wait((future, quitting), return_when=asyncio.FIRST_COMPLETED)
            tool_context.stops.rearm()
            future.result()
            raise
        running.result()

    async def async_call(i: int) -> None:
        if progress.stopped:
            return
        pc = tool_calls[i]
        try:
            args, result = await _run_call(
                _FAN_OUT if i in fan_out else _ON_LOOP, pc, call_id=pc.id, telemetry=telemetry, cap_bytes=cap_bytes, trace=trace,
                trace_together=concurrent, error_tracker=error_tracker, registry=registry, context=tool_context)
        except CancelledWithResult as stopped:
            if stopped.record is not None:
                progress.record(pc, *stopped.record)
            raise
        progress.record(pc, args, result)

    # Pure fan-out batches run every call at once; their exchanges print whole.
    concurrent = bool(fan_out) and not async_leaves and len(tool_calls) > 1

    jobs: list[asyncio.Task] = []
    try:
        if async_leaves:
            pending = []
            for i, pc in enumerate(tool_calls):
                if i in fan_out or i in async_leaves:
                    await sync_calls(pending)
                    pending = []
                    await async_call(i)
                else:
                    pending.append(pc)
            await sync_calls(pending)
        elif fan_out:
            jobs = [asyncio.create_task(async_call(i)) for i in sorted(fan_out)]
            jobs.append(asyncio.create_task(sync_calls(
                [pc for i, pc in enumerate(tool_calls) if i not in fan_out]
            )))
            await asyncio.gather(*jobs)
        else:
            await sync_calls(tool_calls)
    except BaseException:
        progress.stopped = True
        for job in jobs:
            job.cancel()
        if jobs:
            drain = asyncio.gather(*jobs, return_exceptions=True)
            while not drain.done():
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.shield(drain)
        raise
    return [progress.records[pc.id] for pc in tool_calls if pc.id in progress.records]
