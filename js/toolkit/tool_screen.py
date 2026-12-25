"""How the screen shows a stock tool's call and result: the presentation each tool declared, looked up by name, and a result parsed into what the screen draws."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from functools import cache
from typing import Any

from ..control_sequences import clean
from . import outcome as _outcome
from .core import for_model
from .discovery import discovery_tool
from .presentation import GENERIC, Presentation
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
    declared = {tool.name: tool.presentation for tool in stock_tools()}
    # Saved chats have calls of it.
    return {**declared, "patch": declared["edit"]}


def declared(name: str) -> Presentation:
    """How the screen shows calls of the stock tool called `name`; for any
    other name, the generic way."""
    return _declarations().get(name, GENERIC)


def _script(args: Any) -> str:
    """The command a call with arguments ``args`` ran, or ""."""
    command = args.get("command") if isinstance(args, dict) else None
    return command if isinstance(command, str) else ""


def arguments_of(raw: Any) -> Any:
    """A call's arguments, parsed when they are JSON text."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def outcome_of(name: str, result: Any, args: Any = None) -> _outcome.Outcome:
    """How a call of the tool `name` with arguments `args` came out, read
    from its result as the model gets it."""
    command = declared(name).result == "command"
    text, is_error = result_text(for_model(result), command=command)
    return _outcome.of_text(text, is_error, command=command, script=_script(args))


# What js says before the text of a read or an edit (`fs_tools`), and that text.
_LEAD = re.compile(r"(?:(<js-reminder>.*?</js-reminder>)\n)?(.*)", re.DOTALL)
# How a page that is not the end of its file ends (rust/files/src/read.rs).
_REST = re.compile(r"(?:^|\n\n)\[(?:Showing lines \d+-\d+ of (?P<total>\d+)(?: \(\S+ limit\))?\."
                   r"|(?P<more>\d+) more lines in file\.) Use offset=(?P<next>\d+) to continue\.\]\Z")
# A read that shows no lines: of an image, or of a line longer than a page.
_NO_LINES = re.compile(r"Read image file .* \[image/\w+\]|\[Line \d+ is \S+, exceeds \S+ limit\. ")
_READ_PAGING = re.compile(r"^\[(\d+) total lines; continue with .*\]$")


_EDITED = re.compile(r"Successfully replaced (\d+) block\(s\) in .*\.$")
# As `patch`, which chats saved before `edit` called, says it.
_PATCHED = re.compile(r"patched .*?\((.*), hash \w+\)$")


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass
class ScreenResult:
    """A tool result as the screen shows it: cleaned lines with their stream."""

    lines: list[tuple[str, bool]]  # (text, is_stderr)
    exit_code: int | None = None
    is_error: bool = False
    tries: tuple[int, int] | None = None  # (left, allowed) of a failed call
    # How the call came out; without one, an error when it says so or exits non-zero.
    outcome: _outcome.Outcome | None = None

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
                        is_error=is_error, tries=tries, outcome=outcome)
    if reads == "file":
        output.read = read_data(output, args)
    elif reads == "diff":
        output.diff = diff_data(output, args)
    return output


def _offset(args: Any) -> int:
    """The line a read with ``args`` starts at."""
    offset = args.get("offset") if isinstance(args, dict) else None
    return max(1, int(offset)) if isinstance(offset, (int, float)) and math.isfinite(offset) else 1


def read_data(output: ScreenResult, args: Any) -> tuple[list[tuple[str, str]], int | None] | None:
    """A `read` result as numbered file rows, what js says beside them
    unnumbered at the end, and the file's line count when the page says it;
    None when the result is no lines of a file."""
    if isinstance(args, dict) and "file_path" in args:
        return _numbered_data(output)
    lead, text = _LEAD.match(output.text).groups()  # type: ignore[union-attr]
    path = str(args.get("path", "")) if isinstance(args, dict) else ""
    if output.is_error or not text or _NO_LINES.match(text) or (
            path.lower().endswith(".ipynb") and args.get("offset") is None and args.get("limit") is None):
        return None
    total: int | None = None
    if (rest := _REST.search(text)) is not None:
        text = text[:rest.start()]
        total = int(rest["total"] or int(rest["next"]) - 1 + int(rest["more"]))
    rows = [(str(number), line) for number, line in enumerate(text.split("\n"), _offset(args))]
    return rows + [("", line) for line in (lead or "").splitlines()], total


def _numbered_data(output: ScreenResult) -> tuple[list[tuple[str, str]], int | None] | None:
    """`read_data` of a chat saved while `read` numbered its lines `N|`."""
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


def diff_data(output: ScreenResult, args: Any) -> tuple[list[tuple[str, str, str]], str] | None:
    """An `edit` result as numbered diff rows and its summary; None when it
    does not say that it changed the file. A saved chat holds only what the
    model got, which has no diff: its rows are the texts of the call."""
    lead, text = _LEAD.match(output.text).groups()  # type: ignore[union-attr]
    first, *lines = text.split("\n")
    if (edited := _EDITED.match(first)) is not None:
        count = int(edited[1])
        summary = f"{count} replacement{'' if count == 1 else 's'}"
        if not lines:
            return _asked_changes(args), summary
    elif (patched := _PATCHED.match(first)) is not None:
        summary = patched[1]
    else:
        return None
    rows: list[tuple[str, str, str]] = []
    old = new = 0
    for line in lines:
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
    return rows + [("", line, "panel_text") for line in (lead or "").splitlines()], summary


def _asked_changes(args: Any) -> list[tuple[str, str, str]]:
    """The changes an `edit` with ``args`` asked for, as diff rows."""
    edits = args.get("edits") if isinstance(args, dict) else None
    rows: list[tuple[str, str, str]] = []
    for edit in edits if isinstance(edits, list) else []:
        if not isinstance(edit, dict):
            continue
        rows += [("", "", "gap")] if rows else []
        for key, sign, role in (("oldText", "- ", "removed"), ("newText", "+ ", "added")):
            text = clean(str(edit.get(key) or "")).removesuffix("\n")
            rows += [("", sign + line, role) for line in text.split("\n")] if text else []
    return rows
