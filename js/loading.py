"""Importing the large modules without garbage collection."""

from __future__ import annotations

import contextlib
import gc
import importlib
import sys
import threading
from types import ModuleType


def load(name: str) -> ModuleType:
    """Module ``name``, imported with garbage collection off. An import makes
    some hundred thousand objects that stay for the life of the process:
    looking through them as they pile up is a sixth of the time js takes to
    start and finds next to nothing to free. What has been loaded is then left
    out of every later collection."""
    if name in sys.modules or not gc.isenabled():
        return importlib.import_module(name)
    gc.disable()
    try:
        return importlib.import_module(name)
    finally:
        gc.freeze()
        gc.enable()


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
    "openai": ("openai.resources.chat.completions.completions", "openai.types.chat.completion_create_params",
               "openai.types.chat.chat_completion", "openai.types.chat.chat_completion_chunk", "openai._response"),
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
            sdk = routing.resolve_wire(provider_id, base_url=provider_base_url).sdk
            for name in (*_FIRST_TURN, *_SDK.get(sdk, ()), *_FIRST_TOOL_CALL):
                load(name)
            tool_display.warm_highlighter()

    threading.Thread(target=run, daemon=True, name="js-first-turn").start()
