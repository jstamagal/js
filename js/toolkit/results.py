"""Tool results: the adapters output sinks share, and the spill and cut
that bound the text a model gets."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import atomic, paths, settings as _settings
from ..capped_process import truncation_marker
from ..text_bytes import byte_prefix, byte_size, cap_text, fits
from . import file_bytes
from .core import Output, ToolResult
from .outcome import shell_exit


def result_text(result: Any, *, screen: bool = False, command: bool = False) -> tuple[str, bool]:
    """A tool result's text and whether it reports an error.

    A `ToolResult` is its dehydrated text, an error when it says so. Any
    other result is an error when its text starts with ERROR, unless it is
    an `Output`. ``screen`` reads a result as the screen does; without it, as
    the JSON summary does. The two differ three ways: without ``screen`` a
    `ToolResult` whose text starts with ERROR is an error too; with it ERROR
    may follow leading whitespace; and a result that is not a string is its
    `str()` with it, its JSON without.

    ``command`` reads the result of a tool whose result is a command's (the
    shell tool's): its text is what the command printed, so ERROR at its
    start says nothing. Such a result is an error when a `ToolResult` says
    so, or when its text starts with ERROR and does not end in the
    ``[exit N, X.Xs]`` line of a command that ran (the tool's own refusal)."""
    if isinstance(result, ToolResult):
        text = result.dehydrated()
        return text, result.is_error or (not screen and not command and text.startswith("ERROR"))
    if isinstance(result, str):
        text = result
    else:
        text = str(result) if screen else json.dumps(result, ensure_ascii=False, default=str)
    lead = text.lstrip() if screen else text
    if command and shell_exit(text) is not None:
        return text, False
    return text, not isinstance(result, Output) and lead.startswith("ERROR")


def truncate(text: str, context: Any, *, cut: bool = False) -> str:
    """``text`` within the TOOL_RESULT_MAX bytes of ``context``. Text cut
    here, or that ``cut`` says was cut before it got here, ends in the line
    that says so. A cap of 0 or less is no cap."""
    budget = int(_settings.knob_attr(context, "max_tool_result_bytes", "TOOL_RESULT_MAX") or 0)
    if budget <= 0:
        return text
    marker = f"\n{truncation_marker(budget, 'TOOL_RESULT_MAX')}"
    return cap_text(f"{text}{marker}" if cut else text, budget, marker)


class _SpilledResult(str):
    """A preview of the text in ``path``, with a recovery notice retained
    through downstream caps."""

    def __new__(cls, text: str, restart_notice: str, path: Path):
        value = super().__new__(cls, text)
        value.restart_notice, value.path = restart_notice, path
        return value

    def __getnewargs__(self) -> tuple[str, str, Path]:
        return str(self), self.restart_notice, self.path


class _SpilledOutput(_SpilledResult, Output):
    pass


def is_spilled(result: Any) -> bool:
    """Whether ``result`` is the preview of a text spilled to a file."""
    return isinstance(result, _SpilledResult)


def _spill_name(data: bytes) -> str:
    return f"result-{hashlib.sha256(data).hexdigest()[:16]}.txt"


def spilled_to(result: Any, text: str) -> Path | None:
    """The file that holds ``text``, when ``result`` is the preview of it."""
    if not is_spilled(result) or result.path.name != _spill_name(text.encode("utf-8", "replace")):
        return None
    return result.path


def cap_result_text(result: str, budget: int, marker: str) -> str:
    """``result`` cut to ``budget`` bytes, ending in ``marker`` when cut. A
    spilled preview keeps its recovery notice in place of the marker."""
    if not isinstance(result, _SpilledResult) or fits(result, budget):
        return cap_text(result, budget, marker)
    # A shortened preview restarts at byte zero so no unseen bytes are skipped.
    notice = result.restart_notice
    # Recovery pointers take precedence over a text allowance too small to name them.
    if byte_size(notice) > budget:
        return type(result)(notice, notice, result.path)
    head = byte_prefix(result, max(0, budget - byte_size(notice) - 2))
    text = f"{head}\n\n{notice}" if head else notice
    return type(result)(text, notice, result.path)


def spill_oversized_result(
    result: str,
    inline_cap: int,
    *,
    spill_dir: Path | None = None,
    limit_name: str = "TOOL_RESULT_INLINE_MAX",
    force: bool = False,
    registry: Any = None,
    preview: Callable[[int], str] | None = None,
) -> str:
    """Write an oversized result to disk and return a preview plus the path.

    Clipping throws the tail away — the model cannot get it back and often
    does not know it existed. Spilling keeps every byte addressable: the notice
    names the `read` call that continues at the byte where the preview stops,
    and, when the text has more than one line, the line-range call too. A
    single-line payload (JSON, say) is reachable only by byte range. 0 or
    less disables. A custom preview gets the remaining inline byte budget
    and uses a recovery notice that points to the start of the full text.
    """
    if inline_cap <= 0:
        return result
    # "replace" as byte_size counts, so the notice's offsets match the file.
    data = result.encode("utf-8", "replace")
    total_bytes = len(data)
    if not force and total_bytes <= inline_cap:
        return result
    target_dir = spill_dir or paths.tool_results_dir()
    try:
        path = target_dir / _spill_name(data)
        if not path.exists():
            # Two parallel calls can spill the same text; neither may see the
            # other's half-written file.
            atomic.write(path, data)
    except OSError:
        return result  # cannot spill -> the byte cap downstream still applies
    line_count = file_bytes.count_lines(data)
    multiline = line_count > 1

    available = registry.by_name if registry is not None else {}
    pi_reader = "pi_read" in available and "read" not in available

    def spill_notice(next_byte: int, next_line: int) -> str:
        by_byte = json.dumps({"start_byte": next_byte})
        if pi_reader:
            how = f"continue with offset={next_line}" if multiline else f"one line; continue at byte {next_byte}"
        elif multiline:
            by_line = json.dumps({"start_line": next_line})
            how = f'read it on with range {by_byte}, or by line with range {by_line}'
        else:
            how = f'read it on with range {by_byte}; it is one line, so only a byte range splits it'
        return (
            f'[result was {total_bytes} bytes, over {limit_name} ({inline_cap}); the full text is at {path} — {how}]'
        )

    cls = _SpilledOutput if isinstance(result, Output) else _SpilledResult
    if preview is not None:
        notice = spill_notice(0, 1)
        text = preview(max(0, inline_cap - byte_size(notice) - 2))
        return cls(f"{notice}\n\n{text}" if text else notice, notice, path)

    # Keep a usable pointer even when the notice alone exceeds the text budget.
    # The budget is sized with the widest offsets the notice can name.
    widest = spill_notice(total_bytes, line_count + 1)
    room = min(inline_cap // 2, max(0, inline_cap - byte_size(widest) - 2))
    head = data[:room].decode("utf-8", "ignore")
    shown = byte_size(head)
    # The line the preview stops inside, or the next one when it ends on a break.
    notice = spill_notice(shown, file_bytes.line_ends(data[:shown]) + 1)
    text = f"{head}\n\n{notice}" if head else notice
    return cls(text, spill_notice(0, 1), path)
