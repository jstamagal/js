"""The row that says what a key press did, and the keys that act on their second press."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from . import fset


class SecondPress:
    """``text`` is what the row says: it goes by itself EXIT_ARM_TIMEOUT
    seconds after `say`, and ``changed`` is called for each change. An act
    that waits for a second press (`due`) waits as long, whatever is typed
    between the two."""

    def __init__(self, changed: Callable[[], None]) -> None:
        self.text = ""
        self._changed = changed
        self._until = 0.0
        self._armed: dict[str, float] = {}

    def say(self, text: str) -> None:
        loop = asyncio.get_running_loop()
        self.text, self._until = text, loop.time() + float(fset.setting_value("EXIT_ARM_TIMEOUT"))
        loop.call_at(self._until, self._expire, self._until)
        self._changed()

    def _expire(self, until: float) -> None:
        if until == self._until:
            self.clear()
            self._changed()

    def clear(self) -> None:
        self.text = ""

    def waiting(self, act: str) -> bool:
        return asyncio.get_running_loop().time() < self._armed.get(act, 0.0)

    def due(self, act: str) -> bool:
        """Whether this press is the second for ``act``; else it is the first."""
        if self.waiting(act):
            del self._armed[act]
            self.clear()
            return True
        self._armed[act] = asyncio.get_running_loop().time() + float(fset.setting_value("EXIT_ARM_TIMEOUT"))
        return False
