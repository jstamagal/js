"""Importing the large modules without garbage collection."""

from __future__ import annotations

import gc
import importlib
import sys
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
