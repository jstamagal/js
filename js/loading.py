"""How js starts: the garbage collector out of the way, and what the first
prompt needs loaded while the operator types it."""

from __future__ import annotations

import contextlib
import gc
import importlib
import threading
from collections.abc import Iterator

# About what js and an SDK make before the first request.
_START_OBJECTS = 200_000
_MANY = 10_000


def start() -> None:
    """Hold collections back while js makes what stays for the life of the
    process: its modules and their classes. Looking through them as they pile
    up finds next to nothing to free. What is there at `_START_OBJECTS` is left
    out of every later collection."""
    thresholds = gc.get_threshold()

    def over(_phase: str, _info: dict) -> None:
        gc.callbacks.remove(over)
        gc.freeze()
        gc.set_threshold(*thresholds)

    gc.callbacks.append(over)
    gc.set_threshold(_START_OBJECTS, *thresholds[1:])


@contextlib.contextmanager
def growing() -> Iterator[None]:
    """No collection while the block makes objects that stay, a chat's
    messages: collections start by the number of new objects, and each would
    look through all of these again. A block that makes more than `_MANY`
    leaves them, and what else there is then, out of the later ones: garbage
    in a cycle at that moment stays, so a turn's own work has to be below it."""
    enabled, before = gc.isenabled(), gc.get_count()[0]
    gc.disable()
    try:
        yield
    finally:
        if gc.get_count()[0] - before > _MANY:
            gc.freeze()
        if enabled:
            gc.enable()


# What the first prompt, its answer and its first tool call import, the first
# needed first: a third of a second of work or, on a small machine, ten.
_FIRST_TURN = (
    "js.attach", "js.skills", "js.conversation", "js.runtime", "js.history_record", "js.model_client", "js.request_params",
    "js.turn_call", "js.turn_stream", "js.turn_surface", "js.turn_budget", "js.tool_calls", "js.tool_errors",
    "js.stream_transport", "js.provider_errors", "ai.models.core", "httpcore2",
    "anyio._backends._asyncio",
)
_FIRST_TOOL_CALL = (
    "js.tool_args", "jsonschema.validators", "js.turn_dispatch", "js.rich_text", "rich.style", "js.tool_result_messages", "js.result_caps",
)
_SDK = {
    # The Responses API: js speaks chat completions itself.
    "openai": ("js.stream_protocols", "openai.resources.responses.responses", "openai._response"),
    "anthropic": ("js.stream_protocols", "anthropic.resources.messages.messages"),
}


def first_turn(provider_id: str | None, provider_base_url: str | None) -> None:
    """Load what the first prompt needs, on a thread, while the operator reads
    and types: Enter would otherwise hold the screen for all of it."""

    def run() -> None:
        from . import allocator, routing, tool_display

        allocator.set_up()

        # A route that does not resolve and a module that does not load are
        # reported by the call that needs them.
        with contextlib.suppress(Exception):
            wire = routing.resolve_wire(provider_id, base_url=provider_base_url)
            for name in (*_FIRST_TURN, *(() if wire.chat_completions else _SDK.get(wire.sdk, ())), *_FIRST_TOOL_CALL):
                importlib.import_module(name)
            tool_display.warm_highlighter()

    threading.Thread(target=run, daemon=True, name="js-first-turn").start()
