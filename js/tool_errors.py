"""A turn's tool errors: the same error from the same tool, counted across a turn's calls."""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from typing import Any

from . import (
    jail as _jail,
    settings as _settings,
)
from .toolkit.core import Output, ToolResult

# Quoted text, paths and numbers vary between two failures that are the same
# mistake; `_error_signature` blanks them.
_ERROR_QUOTED = re.compile(r"""'[^'\n]*'|"[^"\n]*"|`[^`\n]*`""")


_ERROR_PATH = re.compile(r"\S*/\S*")


_ERROR_NUMBER = re.compile(r"\d+")


def _ran_command(tool_name: str, text: str) -> bool:
    """Whether ``text`` is what a command printed: the result of a tool whose
    result is a command's, ending in the command's exit line."""
    from .toolkit import outcome, tool_screen

    return tool_screen.declared(tool_name).result == "command" and outcome.shell_exit(text) is not None


def _error_signature(result: str) -> str:
    """``result`` with quoted text, paths and numbers blanked and whitespace
    collapsed: two errors with one signature are the same error."""
    text = _ERROR_QUOTED.sub("''", result)
    text = _ERROR_PATH.sub("/", text)
    text = _ERROR_NUMBER.sub("0", text)
    return " ".join(text.split())


@dataclass
class _ErrorStreak:
    signature: str
    count: int = 1
    # The count when the model was told to change approach; None until then.
    steered_at: int | None = None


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
        if isinstance(result, ToolResult):
            if result.is_error:
                self._count(tool_name, "\n".join(str(block.get("text", "")) for block in result.blocks
                                                 if block.get("type") == "text"))
            else:
                with self._lock:
                    self.errors.pop(tool_name, None)
            return result
        if (not isinstance(result, str) or isinstance(result, Output) or not result.startswith("ERROR")
                or _ran_command(tool_name, result)):
            with self._lock:
                self.errors.pop(tool_name, None)
            return result
        self._count(tool_name, result)
        return result

    def _count(self, tool_name: str, error: str) -> None:
        """Count ``error`` against ``tool_name``'s streak."""
        with self._lock:
            signature = _error_signature(error)
            streak = self.errors.get(tool_name)
            if streak is not None and streak.signature == signature:
                streak.count += 1
            else:
                self.errors[tool_name] = _ErrorStreak(signature)

    def steer_due(self) -> list[tuple[str, int]]:
        """(tool, repeats) for each tool whose same error reached the limit
        and that has not been told to change approach yet; marks them told."""
        due: list[tuple[str, int]] = []
        with self._lock:
            for name, streak in self.errors.items():
                if streak.steered_at is None and streak.count >= self.limit:
                    streak.steered_at = streak.count
                    due.append((name, streak.count))
        return due
