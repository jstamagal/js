"""When the garbage collector stays out of the way: while js starts, and
while it imports a large module."""

from __future__ import annotations

import atexit
import contextlib
import gc
import importlib
import sys
import threading
from types import ModuleType

# More than js makes before its first prompt or its first request.
_START_OBJECTS = 300_000


def start() -> None:
    """Hold collections back while js makes what stays for the life of the
    process: its modules and their classes. Looking through them as they pile
    up finds next to nothing to free. The start is over when the SDK of a
    model is loaded (`load`), or at `_START_OBJECTS`: what is there by then is
    left out of every collection. So is, for the one Python makes as it exits,
    all there is: the memory goes anyway."""
    thresholds = gc.get_threshold()

    def over(_phase: str, _info: dict) -> None:
        gc.callbacks.remove(over)
        gc.freeze()
        gc.set_threshold(*thresholds)

    gc.callbacks.append(over)
    gc.set_threshold(_START_OBJECTS, *thresholds[1:])
    atexit.register(gc.freeze)


def load(name: str) -> ModuleType:
    """Module ``name``, imported with garbage collection off, and all there is
    by then left out of every later collection."""
    if name in sys.modules or not gc.isenabled():
        return importlib.import_module(name)
    gc.disable()
    try:
        return importlib.import_module(name)
    finally:
        gc.freeze()
        gc.enable()
        gc.collect(0)  # finds nothing, and ends `start`


# What the first prompt, its answer and its first tool call import, the first
# needed first: a third of a second of work or, on a small machine, ten.
_FIRST_TURN = (
    "js.attach", "js.skills", "js.conversation", "js.runtime", "js.history_record", "js.model_client", "js.request_params",
    "js.turn_call", "js.turn_stream", "js.turn_surface", "js.turn_budget", "js.tool_calls", "js.tool_errors",
    "js.stream_transport", "js.stream_protocols", "js.provider_errors", "ai.models.core", "httpcore2",
    "anyio._backends._asyncio",
)
_FIRST_TOOL_CALL = (
    "js.tool_args", "jsonschema.validators", "js.turn_dispatch", "js.rich_text", "js.tool_result_messages", "js.result_caps",
)
_SDK = {
    # The Responses API: js speaks chat completions itself.
    "openai": ("openai.resources.responses.responses", "openai._response"),
    "anthropic": ("anthropic.resources.messages.messages",),
}


def first_turn(provider_id: str | None, provider_base_url: str | None) -> None:
    """Load what the first prompt needs, on a thread, while the operator reads
    and types: Enter would otherwise hold the screen for all of it."""

    def run() -> None:
        from . import routing, tool_display

        # A route that does not resolve and a module that does not load are
        # reported by the call that needs them.
        with contextlib.suppress(Exception):
            wire = routing.resolve_wire(provider_id, base_url=provider_base_url)
            for name in (*_FIRST_TURN, *(() if wire.chat_completions else _SDK.get(wire.sdk, ())), *_FIRST_TOOL_CALL):
                load(name)
            tool_display.warm_highlighter()

    threading.Thread(target=run, daemon=True, name="js-first-turn").start()
