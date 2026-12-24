"""When the garbage collector stays out of the way: while js starts, and
while it imports a large module."""

from __future__ import annotations

import atexit
import gc
import importlib
import sys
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
