"""How the screen shows a stock tool's call and result: the presentation each tool declared, looked up by name, and a result parsed into what the screen draws."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from typing import Any

from ..control_sequences import clean
from . import outcome as _outcome
from .core import for_model
from .discovery import discovery_tool
from .presentation import GENERIC, BookkeepingText, Presentation, Row, listed_names, outcome
from .registry import build_default_registry
from .results import result_text


@cache
def stock_tools() -> tuple[Any, ...]:
    """Every stock tool, as the stock registry builds it, and the discovery
    tool. The discovery tool is bound to one turn's surface; this one is
    built only for its declaration."""
    return (*build_default_registry(()).tools, discovery_tool(None))


@cache
def _declarations() -> dict[str, Presentation]:
    return {tool.name: tool.presentation for tool in stock_tools()}


def declared(name: str) -> Presentation:
    """How the screen shows calls of the stock tool called `name`; for any
    other name, the generic way."""
    return _declarations().get(name, GENERIC)


def outcome_of(name: str, result: Any) -> _outcome.Outcome:
    """How a call of the tool `name` came out, read from its result as the
    model gets it."""
    text, is_error = result_text(for_model(result))
    return _outcome.of_text(text, is_error, command=declared(name).result == "command")


_SHELL_SECTION = re.compile(r"^--- (stdout|stderr) ---$")


# A `read` result line: `N|` before the file's own text.
_READ_GUTTER = re.compile(r"^(\d+)\|")


# The note a paged `read` ends with, written for the model.
_READ_PAGING = re.compile(r"^\[(\d+) total lines; continue with .*\]$")


_PATCHED = re.compile(r"^patched .*?\((.*), hash \w+\)$")


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def call_kind(name: str, args: dict | None, settings: Any = None) -> str:
    """What TOOLS_DISPLAY 1 shows of a call.

    quiet        one row, and a run of them folds into one row per tool
    bookkeeping  one row of its own (`Presentation.row`), its result folded
    command      its output while it runs, one row once it ends
    diff         the change it made
    agent        a subagent run: a row when it starts, its result when it
                 ends; one row when what it returns is the handles it started
    loud         its result
    """
    args = args if isinstance(args, dict) else {}
    if name in listed_names(settings, "TOOLS_QUIET"):
        return "quiet"
    if isinstance(args.get("tasks"), list):
        return "agent"
    shown = declared(name)
    if shown.quiet_when is not None and shown.quiet_when(args, settings):
        return "quiet"
    if shown.row is not None and shown.row(args, None) is not None:
        return "bookkeeping"
    return shown.kind


def bookkeeping_row(name: str, args: dict | None, output: ScreenResult | None = None) -> Row | None:
    """What the one row of a bookkeeping call says after the tool's name
    (`Presentation.row`), running (``output`` None) or finished; a failed
    call's outcome is its error. None when the call is not bookkeeping. A
    named agent's tool starts subagents as the `task` tool does, and has its
    row."""
    args = args if isinstance(args, dict) else {}
    if output is not None and output.bookkeeping is not None and output.bookkeeping.row is not None:
        return output.bookkeeping.row
    row = declared(name).row
    if row is None:
        return None
    if output is None:
        return row(args, None)
    if output.failed:
        running = row(args, None)
        # Its mark and colour say it failed; the words say why.
        return None if running is None else (running[0], outcome(output.text, drop="ERROR"))
    return row(args, output.text)


@dataclass
class ScreenResult:
    """A tool result as the screen shows it: cleaned lines with their stream."""

    lines: list[tuple[str, bool]]  # (text, is_stderr)
    exit_code: int | None = None
    is_error: bool = False
    tries: tuple[int, int] | None = None  # (left, allowed) of a failed call
    # How the call came out; without one, an error when it says so or exits non-zero.
    outcome: _outcome.Outcome | None = None

    bookkeeping: BookkeepingText | None = None

    read: tuple[list[tuple[str, str]], int | None] | None = None
    diff: tuple[list[tuple[str, str, str]], str] | None = None

    def __post_init__(self) -> None:
        if self.outcome is None:
            self.outcome = _outcome.Outcome(_outcome.ERROR if self.is_error or self.exit_code else _outcome.OK)

    @property
    def text(self) -> str:
        return "\n".join(line for line, _ in self.lines)

    @property
    def state(self) -> str:
        """`outcome.OK`, `outcome.NO` or `outcome.ERROR`."""
        return self.outcome.state  # type: ignore[union-attr]

    @property
    def failed(self) -> bool:
        return self.state == _outcome.ERROR

    @property
    def answer(self) -> str:
        """What an answer of no means ("no match"); "" for any other outcome."""
        return self.outcome.words if self.state == _outcome.NO else ""  # type: ignore[union-attr]


# The count `tool_errors.ToolErrorTracker` appends to a failed result for the model.
_RETRY_NOTE = re.compile(r"\s*<retry>attempts_left=(\d+), allowed_max_attempts=(\d+)</retry>\s*$")


def tool_output(name: str, result: Any) -> ScreenResult:
    """Parse a result for display. A command's result loses its
    `shell=… exit=… --- stdout ---` envelope; exit is kept apart. A failed
    call's retry note leaves the text and becomes `tries`."""
    if isinstance(result, ScreenResult):
        return result
    text, is_error = result_text(result, screen=True)
    text = clean(text)
    reads = declared(name).result
    outcome = _outcome.of_text(text, is_error, command=reads == "command")
    tries: tuple[int, int] | None = None
    note = _RETRY_NOTE.search(text)
    if note is not None:
        tries = (int(note.group(1)), int(note.group(2)))
        text = text[:note.start()]
    if reads == "command":
        header = _outcome.SHELL_HEADER.match(text)
        if header is not None:
            exit_code = int(header.group(1))
            lines: list[tuple[str, bool]] = []
            stream: str | None = None
            for line in text.split("\n"):
                section = _SHELL_SECTION.match(line)
                if section is not None:
                    stream = section.group(1)
                    continue
                if stream is not None:
                    lines.append((line, stream == "stderr"))
            while lines and not lines[-1][0]:
                lines.pop()
            return ScreenResult(lines, exit_code=exit_code or None, is_error=is_error, outcome=outcome)
    body = text.rstrip("\n")
    output = ScreenResult([(line, False) for line in body.split("\n")] if body else [],
                        is_error=is_error, tries=tries, outcome=outcome,
                        bookkeeping=result if isinstance(result, BookkeepingText) else None)
    if reads == "file":
        output.read = read_data(output)
    elif reads == "diff":
        output.diff = diff_data(output)
    return output


def read_data(output: ScreenResult) -> tuple[list[tuple[str, str]], int | None] | None:
    """A `read` result as numbered file rows and the file's total line count
    from the paging note; None when the result has no `N|` lines."""
    matches = [_READ_GUTTER.match(line) for line, _ in output.lines]
    if not any(matches):
        return None
    total: int | None = None
    kept: list[tuple[str, str]] = []
    notes: list[str] = []
    for (line, _), match in zip(output.lines, matches, strict=True):
        paging = _READ_PAGING.match(line)
        if match is not None:
            kept.append((match.group(1), line[match.end():]))
        elif paging is not None:
            total = int(paging.group(1))
        elif line.strip():
            notes.append(line)
    return kept + [("", note) for note in notes], total


def diff_data(output: ScreenResult) -> tuple[list[tuple[str, str, str]], str] | None:
    """A `patch` result as numbered diff rows and its summary; None when the
    result is not `patched … (summary, hash …)` followed by a unified diff."""
    if not output.lines:
        return None
    summary = _PATCHED.match(output.lines[0][0])
    if summary is None:
        return None
    rows: list[tuple[str, str, str]] = []
    old = new = 0
    for line, _ in output.lines[1:]:
        hunk = _HUNK.match(line)
        if hunk is not None:
            if rows:
                rows.append(("", "", "gap"))
            old, new = int(hunk.group(1)), int(hunk.group(2))
        elif line.startswith(("--- ", "+++ ")) and not old and not new:
            continue
        elif line.startswith("+"):
            rows.append((str(new), "+ " + line[1:], "added"))
            new += 1
        elif line.startswith("-"):
            rows.append((str(old), "- " + line[1:], "removed"))
            old += 1
        elif line.startswith(" "):
            rows.append((str(new), "  " + line[1:], "panel_text"))
            old, new = old + 1, new + 1
    return rows, summary.group(1)
