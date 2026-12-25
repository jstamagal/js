"""An event loop of a sync caller's own, for one coroutine or several, with the SDK's asyncgen-teardown noise filtered from that loop's exception handler."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import weakref
from collections.abc import Callable, Coroutine, Iterator
from typing import Any

# The loop's own teardown protocol, not anybody's failure. `shutdown_asyncgens`
# throws GeneratorExit into every async generator still suspended at a yield; a
# generator whose teardown awaits (or whose teardown is itself another generator
# being closed in the same pass) cannot stop on that throw, and the close fails
# with one of these. Every one of them is raised BY the close protocol, after the
# work already succeeded.
_ASYNCGEN_SHUTDOWN_MESSAGE = "an error occurred during closing of asynchronous generator"


_ASYNCGEN_PROTOCOL_ERRORS = (
    "didn't stop after athrow()",
    "asynchronous generator is already running",
    "async generator is already running",
    "ignored GeneratorExit",
)


def install_asyncgen_shutdown_filter(loop: asyncio.AbstractEventLoop) -> None:
    """Arm the filter below on a loop js owns, immediately before shutting it down.

    Every sync entry point that runs a turn ends by closing its own loop, and
    every one of them hits the same upstream teardown, so each of them installs
    this. Arming it late keeps a running loop's own error reporting untouched.
    """
    loop.set_exception_handler(_asyncgen_shutdown_filter(loop.get_exception_handler()))


def _asyncgen_shutdown_filter(previous: Callable[..., None] | None) -> Callable[..., None]:
    """An asyncio exception handler that drops exactly the close-protocol noise.

    Nothing else: a teardown that fails for a real reason (an OSError closing a
    file, a ValueError out of a `finally`) still reaches the previous handler,
    and so does any other loop error.
    """

    def handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        exc = context.get("exception")
        # asyncio appends the generator's repr to the message, so match the stem.
        if (
            str(context.get("message", "")).startswith(_ASYNCGEN_SHUTDOWN_MESSAGE)
            and isinstance(exc, RuntimeError)
            and any(needle in str(exc) for needle in _ASYNCGEN_PROTOCOL_ERRORS)
        ):
            return
        if previous is not None:
            previous(loop, context)
        else:
            loop.default_exception_handler(context)

    return handler


_in_line: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


async def one_per_pass() -> None:
    """Return to one waiting coroutine per pass of the loop, in the order they
    came. For a step that takes milliseconds and that many subagents reach at
    once: between two passes the loop reads the keys and draws the screen."""
    async with _in_line.setdefault(asyncio.get_running_loop(), asyncio.Lock()):
        await asyncio.sleep(0)


def at_once(coro: Coroutine) -> asyncio.Task | None:
    """Run ``coro`` up to its first wait before this returns. None when it
    waited for nothing, else the task on the running loop that goes on with it."""
    task = asyncio.Task(coro, loop=asyncio.get_running_loop(), eager_start=True)
    if not task.done():
        return task
    task.result()
    return None


async def _cancel_the_rest() -> None:
    """Cancel the loop's other tasks and wait until they have ended."""
    rest = asyncio.all_tasks() - {asyncio.current_task()}
    for task in rest:
        task.cancel()
    if rest:
        await asyncio.wait(rest)


@contextlib.contextmanager
def owned_loop() -> Iterator[asyncio.Runner]:
    """An event loop of the caller's own, for all the coroutines it runs on
    it; what still runs when the block ends is cancelled. `asyncio.Runner`,
    minus one upstream traceback on the way out.

    A completed turn used to print a `RuntimeError` traceback after its own
    telemetry line, because `asyncio.run`'s last act is `shutdown_asyncgens()`
    and the transport leaves a response-body iterator suspended at a yield whose
    teardown awaits. We cannot close that iterator ourselves: it is not the
    object the SDK closes (`PoolByteStream.aclose()` closes `self._stream`, a
    different object), and it belongs to the transport, not to js. The defect is
    upstream, so this narrows what the loop reports rather than pretending to
    fix it — only during OUR shutdown of OUR loop, and only for errors the close
    protocol itself raised.
    """
    runner = asyncio.Runner()
    try:
        yield runner
    finally:
        # The model calls' shared HTTP clients die with this loop; close their
        # connections on it. Only a process that made a model call has them.
        model_client = sys.modules.get(f"{__package__}.model_client")
        if model_client is not None:
            # First what still waits on them: a call whose connection closes
            # under it takes that for a failure, and announces a retry.
            runner.run(_cancel_the_rest())
            with contextlib.suppress(Exception):
                runner.run(model_client.close_shared_http_clients())
        install_asyncgen_shutdown_filter(runner.get_loop())
        runner.close()


def run_owning_loop(coro: Any) -> Any:
    """``asyncio.run(coro)`` on an `owned_loop`."""
    with owned_loop() as runner:
        return runner.run(coro)
