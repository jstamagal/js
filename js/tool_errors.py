from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any

from . import jail as _jail, settings as _settings
from .toolkit.core import Output, ToolResult

_ERROR_QUOTED = re.compile(r"""'[^'\n]*'|"[^"\n]*"|`[^`\n]*`""")


def _ran_command(tool_name: str, text: str) -> bool:
    from .toolkit import outcome, tool_screen

    return tool_screen.declared(tool_name).result == "command" and outcome.shell_exit(text) is not None


def _error_signature(result: str) -> str:
    """``result`` without what varies between two failures that are the same
    mistake: quoted text, paths, numbers. A guess: `KeyError 'a'` and
    `KeyError 'b'` share one."""
    words = _ERROR_QUOTED.sub("''", result).split()
    return re.sub(r"\d+", "0", " ".join("/" if "/" in word else word for word in words))


@dataclass
class _ErrorStreak:
    error: str
    count: int = 1
    steered: bool = False  # the model was told to change approach


@dataclass
class ToolErrorTracker:
    """Counts, per tool, the ERROR results in a row that carry the same
    error. At `limit` the model is told once to change approach; the turn
    goes on whatever it does next. A different error or a result that is not
    an error starts the count over."""
    limit: int = field(default_factory=lambda: _settings.default_value("TOOL_ERRORS_MAX"))
    errors: dict[str, _ErrorStreak] = field(default_factory=dict)
    # Under the REPL's supervisor a turn's leaf tools dispatch in an
    # executor thread while its fan-out calls run as coroutines on the loop; both
    # record into this tracker, so guard the counter against that cross-thread
    # interleave.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    @classmethod
    def from_settings(cls, settings: dict | None) -> ToolErrorTracker:
        return cls(limit=int(_settings.knob(settings, "TOOL_ERRORS_MAX")))

    def record(self, tool_name: str, result: Any) -> Any:
        """Count ``result`` against ``tool_name``'s streak when it is an
        error: an ``ERROR`` string, or a ToolResult marked ``is_error`` (an
        MCP tool's failure). Returns ``result`` as it was."""
        if isinstance(result, _jail.Refusal):
            return result
        error = None
        if isinstance(result, ToolResult):
            if result.is_error:
                error = "\n".join(str(block.get("text", "")) for block in result.blocks if block.get("type") == "text")
        elif (isinstance(result, str) and not isinstance(result, Output) and result.startswith("ERROR")
                and not _ran_command(tool_name, result)):
            error = result
        with self._lock:
            streak = self.errors.get(tool_name)
            if error is None:
                self.errors.pop(tool_name, None)
            elif streak and (streak.error == error or _error_signature(streak.error) == _error_signature(error)):
                streak.count += 1
            else:
                self.errors[tool_name] = _ErrorStreak(error)
        return result

    def steer_due(self) -> list[tuple[str, int]]:
        with self._lock:
            due = [(name, streak) for name, streak in self.errors.items()
                   if not streak.steered and streak.count >= self.limit]
            for _name, streak in due:
                streak.steered = True
            return [(name, streak.count) for name, streak in due]
