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


def _script(args: Any) -> str:
    """The command a call with arguments ``args`` ran, or ""."""
    command = args.get("command") if isinstance(args, dict) else None
    return command if isinstance(command, str) else ""


def outcome_of(name: str, result: Any, args: Any = None) -> _outcome.Outcome:
    """How a call of the tool `name` with arguments `args` came out, read
    from its result as the model gets it."""
    command = declared(name).result == "command"
    text, is_error = result_text(for_model(result), command=command)
    return _outcome.of_text(text, is_error, command=command, script=_script(args))


# The note a paged `read` ends with, written for the model.
_READ_PAGING = re.compile(r"^\[(\d+) total lines; continue with .*\]$")


_PATCHED = re.compile(r"^patched .*?\((.*), hash \w+\)$")


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def call_kind(name: str, args: dict | None, settings: Any = None) -> str:
    """What TOOL_DISPLAY 1 shows of a call drawn on its own, as `js -p`
    draws each (on the screen most join a run: `stands_alone`).

    quiet        one row
    bookkeeping  one row of its own (`Presentation.row`), its result folded
    command      its output while it runs, one row once it ends
    diff         the change it made
    agent        a subagent run: a row when it starts, its result when it
                 ends; one row when what it returns is the handles it started
    loud         its result
    """
    args = args if isinstance(args, dict) else {}
    if name in listed_names(settings, "TOOL_QUIET"):
        return "quiet"
    if isinstance(args.get("tasks"), list):
        return "agent"
    shown = declared(name)
    if shown.quiet_when is not None and shown.quiet_when(args, settings):
        return "quiet"
    if shown.row is not None and shown.row(args, None) is not None:
        return "bookkeeping"
    return shown.kind


def stands_alone(name: str, args: dict | None, settings: Any = None) -> bool:
    """Whether a call keeps a row of its own on the screen at TOOL_DISPLAY 1
    instead of joining the run of calls around it: one that says something or
    draws a picture."""
    shown = declared(name)
    return bool(shown.said or shown.pictures) and call_kind(name, args, settings) != "quiet"


def bookkeeping_row(name: str, args: dict | None, output: ScreenResult | None = None) -> Row | None:
    """What the one row of a bookkeeping call says after the tool's name
    (`Presentation.row`), running (``output`` None) or finished; a failed
    call's outcome is its error. None when the call is not bookkeeping."""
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
    # An `on ^tool_result` handler has the result: only the call is drawn.
    kept_back: bool = False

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


# The count js appended to a failed result for the model while a repeated
# error could end the turn; chats saved then still carry it.
_RETRY_NOTE = re.compile(r"<retry>attempts_left=(\d+), allowed_max_attempts=(\d+)</retry>\s*$")


def tool_output(name: str, result: Any, args: Any = None) -> ScreenResult:
    """Parse a result of a call of `name` with arguments `args` for display.
    A command's result loses its `[exit N, X.Xs]` line; exit is kept apart.
    A failed call's retry note leaves the text and becomes `tries`."""
    if isinstance(result, ScreenResult):
        return result
    reads = declared(name).result
    text, is_error = result_text(result, screen=True, command=reads == "command")
    text = clean(text)
    outcome = _outcome.of_text(text, is_error, command=reads == "command", script=_script(args))
    tries: tuple[int, int] | None = None
    noted = text.rfind("<retry>")
    if noted >= 0 and (note := _RETRY_NOTE.match(text, noted)) is not None:
        tries = (int(note.group(1)), int(note.group(2)))
        text = text[:noted].rstrip()
    if reads == "command":
        finished = _outcome.shell_exit(text)
        if finished is not None:
            exit_code, body = finished
            body = body.rstrip("\n")
            lines = [(line, False) for line in body.split("\n")] if body else []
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
    total: int | None = None
    kept: list[tuple[str, str]] = []
    notes: list[str] = []
    for line, _ in output.lines:
        # `N|` before the file's own text.
        number, bar, content = line.partition("|")
        if bar and number.isdecimal():
            kept.append((number, content))
        elif (paging := _READ_PAGING.match(line)) is not None:
            total = int(paging.group(1))
        elif line.strip():
            notes.append(line)
    return (kept + [("", note) for note in notes], total) if kept else None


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
