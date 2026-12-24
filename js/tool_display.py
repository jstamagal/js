"""Tool exchanges as the screen draws them.

`render_run` is the calm look: one row that counts a run of calls, with what
failed under it. `render_exchange` is a call whole, which DEBUG shows and
Ctrl-O unfolds a run to: a header (mark, tool name, key argument, the other
arguments dim), the program or output in a panel, a file or a diff as a
numbered view, and a dim footer with the metrics. The colours are /fset's
`COLOR_*` entries (`js.fset`).
"""

from __future__ import annotations

import fnmatch
import functools
import importlib
import json
import os
import re
import threading
from dataclasses import dataclass, field
from typing import Any

from rich.syntax import Syntax
from rich.text import Text

from . import fset, media_preview, messages as msgs, settings as _settings
from .control_sequences import clean
from .copy_rows import DRAWN, LINE, SPLIT, WRAP, marked
from .display import setting
from .rich_text import Theme, render_console, theme
from .text_bytes import elide
from .text_layout import TAB, block_width, cells, cut_points
from .toolkit import STOCK_CONTEXT, outcome as _outcome
from .toolkit.presentation import PATH_ARGS
from .toolkit.tool_screen import ScreenResult, declared, tool_output
from .toolkit.tool_suites import display_name

# Screen marks of an exchange. `MARK` opens a call that has not finished;
# a finished one is `OK`, `NO` (it worked and answered no) or `FAIL`.
MARK = "…"
OK = "✓"
NO = "−"
FAIL = "✗"
# The mark of each outcome (`toolkit.outcome`), and the setting that draws each mark.
_MARK_OF = {_outcome.OK: OK, _outcome.NO: NO, _outcome.ERROR: FAIL}
_MARK_SETTING = {MARK: "EXCHANGE_MARK_RUNNING", OK: "EXCHANGE_MARK_OK", NO: "EXCHANGE_MARK_NO",
                 FAIL: "EXCHANGE_MARK_FAILED"}
# Columns the bar down the left edge of an exchange (EXCHANGE_RAIL) takes.
_RAIL = 2
# Columns a body sits in from the rail, and a panel's inner padding.
_INDENT = 1
_PAD = 1
# Columns a wrapped header row sits in from the rail: past the mark.
_HANG = 2


def _byte_len(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))


def _size(count: int) -> str:
    if count < 1024:
        return msgs.TOOL_SIZE_BYTES.words(count=count)
    if count < 1024 * 1024:
        return msgs.TOOL_SIZE_KILOBYTES.words(value=count / 1024)
    return msgs.TOOL_SIZE_MEGABYTES.words(value=count / (1024 * 1024))


def _count(number: int, noun: str) -> str:
    return msgs.COUNT_ONE.words(number=number, noun=noun) if number == 1 else msgs.COUNT_MANY.words(number=number, noun=noun)


def metrics(output: ScreenResult, *, lines: int | None = None, of: int | None = None) -> str:
    """`[failed · L of N tries left · ][exit N · |answer · ]{lines} lines[ of {of}] · {size}`,
    plain text: an answer of no says what it means in place of its exit.
    `lines` overrides the result's own line count and `of` is the file's,
    for a `read` of one page."""
    parts: list[str] = []
    if output.tries is not None:
        parts.append(msgs.TOOL_FAILURE_TRIES_LEFT.words(left=output.tries[0], allowed=output.tries[1]))
    if output.answer:
        parts.append(output.answer)
    elif output.exit_code:
        parts.append(msgs.TOOL_EXIT_CODE.words(exit_code=output.exit_code))
    total = len(output.lines) if lines is None else lines
    if of is not None and of > total:
        parts.append(msgs.TOOL_LINES_OF_TOTAL.words(total=total, value=_count(of, msgs.TOOL_LINE_NOUN.words())))
    else:
        parts.append(_count(total, msgs.TOOL_LINE_NOUN.words()))
    parts.append(_size(_byte_len(output.text)))
    return " · ".join(parts)


def short_path(path: str) -> str:
    """`path` under js's working directory as a relative path, under the home
    directory as `~/…`, anything else unchanged. Run from the home directory
    itself, a path there is `~/…`. The directory may be gone from the disk."""
    home, cwd = os.path.expanduser("~"), str(STOCK_CONTEXT.cwd)
    bases = ((home, "~/"),) if cwd.rstrip("/") == home.rstrip("/") else ((cwd, ""), (home, "~/"))
    for base, prefix in bases:
        if base not in ("", "/") and path.startswith(base.rstrip("/") + "/"):
            return prefix + path[len(base.rstrip("/")) + 1:]
    return path


def _key_name(name: str, args: dict | None) -> str | None:
    if not isinstance(args, dict):
        return None
    keys = declared(name).key
    return next((key for key in keys if isinstance(args.get(key), str) and args[key].strip()), None)


def key_argument(name: str, args: dict | None, room: int, whole: bool = False) -> str:
    """The call's key argument on one line of at most `room` cells: a path
    is shortened and keeps its tail, anything else its head; "" when the call
    has none. With ``whole`` every line of it, a newline shown as ⏎."""
    key = _key_name(name, args)
    if key is None:
        return ""
    lines = clean(args[key]).strip().split("\n")  # type: ignore[index]
    if whole:
        return fset.setting_value("ARGUMENT_NEWLINE_MARK").join(short_path(line.strip()) if key in PATH_ARGS else line.strip() for line in lines)
    text = lines[0].strip()
    more = fset.setting_value("DISPLAY_ELLIPSIS") if len(lines) > 1 else ""
    if key in PATH_ARGS:
        text = short_path(text)
    if len(text) + len(more) <= room:
        return text + more
    if key in PATH_ARGS:
        return fset.setting_value("DISPLAY_ELLIPSIS") + text[-(room - 1):]
    return text[:room - 1] + fset.setting_value("DISPLAY_ELLIPSIS")


def _single_line(value: Any) -> str:
    """An argument's value on one line, a newline shown as ⏎."""
    if not isinstance(value, str):
        try:
            value = json.dumps(value, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            value = str(value)
    return clean(value).replace("\n", fset.setting_value("ARGUMENT_NEWLINE_MARK"))


def _other_arguments(name: str, args: dict) -> str:
    """What the header shows after the key argument, dim: the declared note
    (a range read, a body's length, an edit count), then every remaining
    argument as `(key=value, …)`."""
    shown = declared(name)
    body = shown.body
    notes: list[str] = []
    if shown.note == "range":
        span = args.get("range")
        if not isinstance(span, dict):
            span = {key: args[key] for key in ("start_line", "end_line", "start_byte", "end_byte") if key in args}
        span = {key: clean(value) if isinstance(value, str) else value for key, value in span.items()}
        if "range" in args:
            args = {**args, "range": span}
        if "start_line" in span or "end_line" in span:
            notes.append(msgs.TOOL_LINE_RANGE.words(value=span.get('start_line', 1), value2=span.get('end_line', '')))
        elif "start_byte" in span or "end_byte" in span:
            notes.append(msgs.TOOL_BYTE_RANGE.words(value=span.get('start_byte', 0), value2=span.get('end_byte', '')))
    if shown.note == "lines" and body is not None and isinstance(args.get(body), str):
        notes.append(_count(len(args[body].rstrip("\n").split("\n")), msgs.TOOL_LINE_NOUN.words()))
    if shown.note == "edits" and isinstance(args.get("edits"), list):
        notes.append(_count(len(args["edits"]), msgs.TOOL_EDIT_NOUN.words()))
    # Left out is what it shows elsewhere: the key argument, the body, a message's text.
    left_out = {_key_name(name, args), body, shown.said}
    rest = [f"{clean(str(key))}={_single_line(value)}" for key, value in args.items()
            if key not in left_out and value is not None and value != ""]
    if rest:
        notes.append("(" + ", ".join(rest) + ")")
    return clean(" ".join(notes))


def _lexer(name: str, args: dict, body: str) -> str:
    language = declared(name).language(body)
    return _path_lexer(args, body) if language is None else language


# The pygments modules whose lexers also claim names they share
# (`alias_filenames`, which pygments' own table leaves out).
SHARING_LEXER_MODULES = {"pygments.lexers.javascript", "pygments.lexers.templates"}


def _takes(pattern: str, filename: str) -> bool:
    """`fnmatchcase`, without a compiled pattern for a plain name or `*.ext`."""
    tail = pattern.removeprefix("*")
    if any(char in tail for char in "*?["):
        return fnmatch.fnmatchcase(filename, pattern)
    return filename == pattern if tail == pattern else filename.endswith(tail)


@functools.lru_cache(maxsize=256)
def _claiming_lexers(filename: str) -> tuple[tuple[Any, bool], ...]:
    """Every pygments lexer that takes a file named ``filename``, each with
    whether the name is one of its own (not one it shares). Only the modules
    of lexers that may take it are imported, not all of pygments."""
    from pygments.lexers import LEXERS

    claiming: list[tuple[Any, bool]] = []
    for name in sorted(LEXERS):
        module, _title, _aliases, patterns, _mimetypes = LEXERS[name]
        own = any(_takes(pattern, filename) for pattern in patterns)
        if own or module in SHARING_LEXER_MODULES:
            lexer = getattr(importlib.import_module(module), name)
            if own or any(_takes(pattern, filename) for pattern in lexer.alias_filenames):
                claiming.append((lexer, own))
    return tuple(claiming)


def _filename_lexer(path: str, body: str) -> str | None:
    """The lexer pygments' `guess_lexer_for_filename` picks for ``body`` in a
    file at ``path``, without its walk over every lexer on each call; None
    when no lexer takes the name. Of several lexers certain of the text, the
    first registered."""
    claiming = _claiming_lexers(os.path.basename(path))
    if not claiming:
        return None
    chosen, best = claiming[0][0], None
    for lexer, own in claiming if len(claiming) > 1 else ():
        rank = (lexer.analyse_text(body), own, lexer.priority, lexer.__name__)
        if best is None or rank > best or rank[0] == 1.0:
            chosen, best = lexer, rank
        if rank[0] == 1.0:
            break
    return chosen.aliases[0] if chosen.aliases else chosen.name


def _path_lexer(args: dict, body: str) -> str:
    """The lexer for `body`, guessed from the call's path: by its name, else
    by its extension alone."""
    path = args.get("file_path") or args.get("path")
    if isinstance(path, str) and path:
        try:
            return (body and _filename_lexer(path, body)) or Syntax.guess_lexer(path)
        except Exception:  # noqa: BLE001 - pygments lookup on an odd path
            return "text"
    return "text"


# rich.syntax.Syntax's default tab_size.
_SYNTAX_TAB = 4


# Highlighting is pure computation on the thread of the tool call it draws:
# one at a time, so that a dozen agents' results leave the REPL's loop its
# turn at the interpreter, and a lexer is compiled once, not once a thread.
_highlighting = threading.Lock()


def warm_highlighter() -> None:
    """Load the highlighter and the lexers most results need, before the
    first result needs them."""
    for path, line in (("a.py", "x = 1"), ("a.json", "{}"), ("a.sh", "ls"), ("a.md", "# a")):
        _highlight([line], _path_lexer({"path": path}, line))


def _highlight(lines: list[str], lexer: str) -> list[Text]:
    """Each line as `lexer` source, one Text per input line."""
    if lexer in ("text", "default"):
        return [Text(line) for line in lines]
    with _highlighting:
        return _highlight_source(lines, lexer)


def _highlight_source(lines: list[str], lexer: str) -> list[Text]:
    code = "\n".join(lines)
    parts = list(Syntax(code, lexer, theme=fset.code_style(), background_color="default", tab_size=_SYNTAX_TAB)
                 .highlight(code).split("\n", allow_blank=True))[:len(lines)]
    return parts if len(parts) == len(lines) else [Text(line) for line in lines]


def _fit(text: Text, room: int) -> list[Text]:
    """`text` as rows of at most `room` cells: a long line breaks at the
    column, as a terminal wraps it, and keeps all of itself."""
    plain = text.plain
    if len(plain) <= room and plain.isascii() and plain.isprintable():
        return [text]
    text = text.copy()
    text.expand_tabs(TAB)
    cuts = cut_points(text.plain, room, words=False)[:-1]
    return list(text.divide(cuts)) if cuts else [text]




class _Block:
    """The rows of one exchange, drawn at `width` behind a rail in the colour
    of `state`: running, finished, answered no or failed."""

    def __init__(self, width: int, colours: Theme, state: str = MARK) -> None:
        self.width = max(width, 10)
        self.inner = self.width - _RAIL
        self.theme = colours
        self.state = state
        self.rows: list[Text] = []

    def colour(self) -> str:
        return {MARK: self.theme.warn, OK: self.theme.ok, NO: self.theme.warn, FAIL: self.theme.error}[self.state]

    def header(self, name: str, args: dict | None, *, malformed: bool = False,
               tail: str | list[fset.Run] = "") -> None:
        """`mark [name] key-argument  other-arguments`, the name in COLOR_TOOL
        on the panel gray; a row too long wraps under the name, nothing is
        cut. `tail` sits on its own row below, behind TOOL_RESULT_LEAD."""
        th = self.theme
        args = args if isinstance(args, dict) else {}
        mark = fset.setting_value(_MARK_SETTING[self.state])
        style = fset.setting_value("EXCHANGE_HEADER_STYLE")
        row = Text.assemble((f"{mark} ", f"{style} {self.colour()}"),
                            (f" {clean(display_name(name))} ", f"{style} {th.accent} on {th.panel}"))
        if malformed:
            row.append_text(Text(" ") + fset.to_rich(msgs.TOOL_ARGS_UNPARSED.body_runs(), th.error))
        # A program shown whole in its own panel keeps only its first line here.
        if about := key_argument(name, args, 10 ** 6, declared(name).body != _key_name(name, args)):
            row.append(" " + about, fset.setting_value("EXCHANGE_ARGUMENT_STYLE"))
        if rest := _other_arguments(name, args):
            row.append("  " + rest, th.dim)
        self._hanging(row)
        if tail:
            self._hanging(fset.to_rich(msgs.TOOL_RESULT_LEAD.body_runs(), th.dim) + Text(" ")
                          + _piece(tail, th.dim),
                          lead=_HANG)

    def _hanging(self, text: Text, lead: int = 0) -> None:
        """``text`` as rows: the first ``lead`` columns in, the rest under the
        text that follows the mark."""
        text = text.copy()
        text.expand_tabs(TAB)
        cuts = cut_points(text.plain, self.inner - lead, self.inner - _HANG - lead)
        pieces = text.divide(cuts[:-1]) if text.plain else []
        mark = LINE
        for index, piece in enumerate(pieces):
            if index:
                # The spaces at a break are the break: they start no row.
                piece = piece[len(piece.plain) - len(piece.plain.lstrip(" ")):]
                if not piece.plain:
                    continue
            row = Text(" " * (lead if index == 0 else _HANG + lead) + mark)
            mark = WRAP if piece.plain.endswith(" ") else SPLIT
            if index < len(pieces) - 1:
                piece.rstrip()
            self.rows.append(row + piece)

    def _panel_row(self, piece: Text) -> None:
        row = Text(" " * _PAD, style=f"{self.theme.panel_text} on {self.theme.panel}")
        row.append_text(piece)
        row.append(DRAWN)
        row.pad_right(self.inner - _INDENT - cells(row.plain))
        self.rows.append(Text(" " * _INDENT) + row)

    def panel(self, lines: list[Text]) -> None:
        """`lines` on the panel background, padded to one width."""
        room = self.inner - _INDENT - 2 * _PAD
        for line in lines:
            for index, piece in enumerate(_fit(line, room)):
                self._panel_row(Text(SPLIT if index else LINE) + piece)

    def numbered(self, lines: list[tuple[str, Text]], *, sign: int = 0) -> None:
        """`(number, text)` rows as a file view on the panel: dim
        right-aligned numbers, the text beside them, a folded row continuing
        under its text. The first `sign` columns of a text, a diff's `+ ` or
        `- `, stand alone in their column: a folded row continues after them."""
        gutter = max((len(number) for number, _ in lines), default=1)
        room = self.inner - _INDENT - 2 * _PAD - gutter - 2 - sign
        for number, text in lines:
            head, body = (text[:sign], text[sign:]) if sign else ("", text)
            for index, piece in enumerate(_fit(body, room)):
                label = number.rjust(gutter) if index == 0 else " " * gutter
                lead = (LINE, head) if index == 0 else (" " * sign, SPLIT)
                self._panel_row(Text.assemble((label, self.theme.dim), "  ", *lead, piece))

    def note(self, text: str | list[fset.Run], style: str = "") -> None:
        """A dim row of `text`, plain text or a message's colour runs,
        wrapped under itself when it is long."""
        self._hanging(_piece(text, style or self.theme.dim), lead=_INDENT + _PAD)

    def render(self) -> str:
        if not self.rows:
            return ""
        console = render_console(self.width)
        rail = Text.assemble((fset.setting_value("EXCHANGE_RAIL") + " ", self.colour()))
        # One print for the block: a print a row costs more than the row.
        console.print(Text("\n").join(rail + row for row in self.rows), soft_wrap=True)
        return marked(console.file.getvalue())  # type: ignore[attr-defined]


def _piece(text: str | list[fset.Run], style: str) -> Text:
    """Plain text, or a message's colour runs, as rich text on ``style``."""
    return fset.to_rich(text, style) if isinstance(text, list) else Text(text, style)


# What the row of a run of calls says of the calls that count as one thing
# (`Presentation.counts`): while one runs, once all are done, then the thing, one and several.
COUNTED = {
    "search": ("searching for", "searched for", "pattern", "patterns"),
    "web": ("searching the web for", "searched the web for", "question", "questions"),
    "page": ("fetching", "fetched", "page", "pages"),
    "list": ("listing", "listed", "directory", "directories"),
    "read": ("reading", "read", "file", "files"),
    "edit": ("editing", "edited", "file", "files"),
    "cell": ("running", "ran", "cell", "cells"),
    "run": ("running", "ran", "command", "commands"),
    "skill": ("loading", "loaded", "skill", "skills"),
    "agent": ("starting", "started", "subagent", "subagents"),
    "message": ("sending", "sent", "message", "messages"),
    "media": ("generating", "generated", "file", "files"),
}
# Lines of a failed call's output shown under the row of its run.
_FAILURE_LINES = 6


def _counted_as(name: str, args: dict | None) -> str:
    counts = declared(name).counts
    return counts(args or {}) if callable(counts) else counts


@dataclass
class RunCall:
    """One call of a run, as the run's rows need it: what it did, and of its
    output only the tail of a command still running or of a call that failed."""

    name: str
    args: dict | None
    running: bool = True
    elapsed: str = ""
    failed: bool = False
    error: str = ""                    # what a kernel cell raised, which its result does not mark
    exit_code: int | None = None
    tail: list[str] = field(default_factory=list)
    changed: tuple[int, int] = (0, 0)  # lines added and removed
    whole: Any = None                  # the call whole
    pictures: list[Text] = field(default_factory=list)

    def finish(self, output: ScreenResult, whole: Any, *, pictures: bool = False, settings: Any = None) -> None:
        """It returned ``output``; with ``pictures``, the screen's, what it drew shows under the row."""
        self.failed = output.failed or bool(self.error)
        self.running, self.exit_code, self.whole = False, output.exit_code, whole
        lines = clean(self.error).split("\n") if self.error else [line for line, _ in output.lines]
        self.tail = [line for line in lines if line.strip()][-_FAILURE_LINES:] if self.failed else []
        if output.diff is not None:
            roles = [role for _, _, role in output.diff[0]]
            self.changed = roles.count("added"), roles.count("removed")
        if pictures:
            self.pictures = _pictures(self.name, output, block_width() - 4, settings)


def _run_words(calls: list[RunCall], colours: Theme) -> Text:
    """`read 3 files, edited 2 files +12 −3, ran 4 commands · 1 failed`."""
    running = any(call.running for call in calls)
    named = [_counted_as(call.name, call.args) or call.name for call in calls]
    row = Text(style=colours.dim)
    for kind in sorted(set(named), key=(*COUNTED, *named).index):
        # One task call starts several subagents.
        count = sum(len(call.args["tasks"]) if kind == "agent" else 1  # type: ignore[index]
                    for call, name in zip(calls, named, strict=True) if name == kind)
        if kind in COUNTED:
            doing, did, one, many = COUNTED[kind]
            words = f"{doing if running else did} {count} {one if count == 1 else many}"
        else:
            words = f"{'calling' if running else 'called'} {clean(display_name(kind))}" + (f" {count} times" if count > 1 else "")
        row.append((", " if row.plain else "") + words)
        if kind == "edit":
            for sign, role, lines in zip("+−", ("added", "removed"), map(sum, zip(*(call.changed for call in calls))), strict=True):
                if lines:
                    row.append(f" {sign}{lines}", getattr(colours, role))
    if running:
        row.append(fset.setting_value("DISPLAY_ELLIPSIS"))
    if failed := sum(call.failed for call in calls):
        row.append(f" · {failed} failed", colours.error)
    return row


def render_run(calls: list[RunCall]) -> str:
    """The calls between two things that are not calls: one row counting what
    they did; under it each call that failed with the end of its output, each
    command that has run for a while with the tail of its own, and each picture."""
    if not calls:
        return ""
    colours = theme()
    console = render_console(block_width())
    room = block_width() - 6
    rows = [Text(f"  {WRAP if number else LINE}") + row
            for number, row in enumerate(_run_words(calls, colours).wrap(console, block_width() - 2))]
    for call in calls:
        rows += [Text("    ") + picture for picture in call.pictures]
        if not call.failed and not (call.running and call.elapsed):
            continue
        state = call.elapsed if call.running else msgs.TOOL_EXIT_CODE.words(exit_code=call.exit_code) if call.exit_code else "failed"
        # A program is known by itself, any other call by its tool.
        name = "" if declared(call.name).body in declared(call.name).key else clean(display_name(call.name))
        about = f"{name} {key_argument(call.name, _undirected(call.args), room - len(state) - len(name))}".strip() or call.name
        rows.append(Text.assemble(f"    {LINE}", (about, colours.panel_text), "  ", (state, colours.error if call.failed else colours.dim)))
        rows += [Text(f"      {LINE}" + elide(clean(line).expandtabs(TAB), room), colours.dim) for line in call.tail]
    console.print(Text("\n").join(rows), soft_wrap=True)
    return marked(console.file.getvalue())  # type: ignore[attr-defined]


def _undirected(args: dict | None) -> dict | None:
    """``args`` without the `cd DIR &&` a shell command starts with."""
    command = (args or {}).get("command")
    return {**args, "command": _CD.sub("", command, count=1)} if isinstance(command, str) else args  # type: ignore[dict-item]


_CD = re.compile(r"\A\s*cd\s+[^&|;\n]+&&\s*")


def _read_view(output: ScreenResult, args: dict | None) -> tuple[list[tuple[str, Text]], int | None] | None:
    """The read result as numbered rows."""
    if output.read is None:
        return None
    rows, total = output.read
    kept = [(number, text) for number, text in rows if number]
    notes = [(number, Text(text)) for number, text in rows if not number]
    lines = [text for _, text in kept]
    code = _highlight(lines, _path_lexer(args or {}, "\n".join(lines)))
    return [(number, text) for (number, _), text in zip(kept, code, strict=True)] + notes, total


def _diff_view(output: ScreenResult, colours: Theme) -> tuple[list[tuple[str, Text]], str] | None:
    if output.diff is None:
        return None
    rows, summary = output.diff
    return [(number, Text(fset.setting_value("DIFF_HUNK_GAP"), colours.dim) if role == "gap"
             else Text(text, getattr(colours, role))) for number, text, role in rows], summary


def _program(block: _Block, name: str, args: dict) -> None:
    """The call's program under its header: a `write`'s file as a numbered
    view, any other body of more than one line as a panel."""
    shown = declared(name)
    body = args.get(shown.body or "")
    if not isinstance(body, str) or not body.strip():
        return
    lines = clean(body).rstrip("\n").split("\n")
    if not shown.body_is_file and len(lines) == 1 and _key_name(name, args) == shown.body:
        # A one-line program is the header's key argument already.
        return
    code = _highlight(lines, _lexer(name, args, "\n".join(lines)))
    if shown.body_is_file:
        block.numbered([(str(n), text) for n, text in enumerate(code, 1)])
    else:
        block.panel(code)


def _said_rows(name: str, args: dict, colours: Theme) -> list[Text]:
    """What the call itself said (`Presentation.said`), a row a line."""
    said = args.get(declared(name).said or "")
    if not isinstance(said, str) or not said.strip():
        return []
    return [Text(line, colours.panel_text) for line in clean(said).strip("\n").split("\n")]


def _result_rows(output: ScreenResult, colours: Theme) -> list[Text]:
    return [Text(line, colours.error if output.is_error else colours.warn if err else colours.panel_text)
            for line, err in output.lines]


def _finished(block: _Block, name: str, args: dict, output: ScreenResult, malformed: bool) -> None:
    """A finished exchange: the program, the result as a file view, a diff or
    a panel, and its metrics."""
    colours = block.theme
    block.header(name, args, malformed=malformed)
    _program(block, name, args)
    if output.kept_back:
        return
    block.panel(_said_rows(name, args, colours))
    note_style = colours.error if output.failed else colours.warn if output.answer else ""
    if not output.lines:
        block.note(metrics(output) if output.failed or output.answer else msgs.TOOL_NO_OUTPUT.body_runs(),
                   note_style)
        return
    read = _read_view(output, args)
    diff = _diff_view(output, colours)
    if read is not None:
        rows, of = read
        block.numbered(rows)
        block.note(metrics(output, lines=len(rows), of=of), note_style)
    elif diff is not None:
        rows, lead = diff
        block.numbered(rows, sign=2)
        block.note(lead, note_style)
    else:
        block.panel(_result_rows(output, colours))
        block.note(metrics(output), note_style)


def _pictures(name: str, output: ScreenResult, width: int, settings: Any) -> list[Text]:
    """Each image or video that ``output`` names by its absolute path, of a
    tool that declares them (`Presentation.pictures`), at most ``width`` wide
    and GENERATE_PREVIEW_ROWS_MAX rows tall; none while GENERATE_PREVIEW is off."""
    if output.failed or not declared(name).pictures or not fset.colour_on():
        return []
    drawn = media_preview.way(setting(settings, "GENERATE_PREVIEW"))
    if drawn is None:
        return []
    rows = setting(settings, "GENERATE_PREVIEW_ROWS_MAX")
    rows = rows if isinstance(rows, int) and rows > 0 else _settings.default_value("GENERATE_PREVIEW_ROWS_MAX")
    return [Text.from_ansi(row) for line, _ in output.lines if os.path.isabs(line.strip())
            for row in media_preview.screen_rows(line.strip(), width, rows, drawn)]


def render_exchange(name: str, args: dict | None, result: Any = None, *, width: int | None = None,
                    malformed: bool = False, settings: Any = None, live: list[str] | None = None,
                    elapsed: str = "", pictures: bool = False) -> str:
    """One tool exchange, whole, behind its rail: a long line wraps, none is
    cut. `result` None is a call still running: `live` is the tail of its
    output so far, `elapsed` how long it has run. `pictures`, for the screen,
    draws the images a finished call wrote under it (`_pictures`)."""
    colours = theme()
    args = args if isinstance(args, dict) else {}
    if result is None:
        block = _Block(width or block_width(), colours, MARK)
        block.header(name, args, malformed=malformed,
                     tail=msgs.TOOL_RUNNING.body_runs(elapsed=elapsed) if elapsed else "")
        _program(block, name, args)
        if live:
            tail = [clean(line) for line in live][-int(setting(settings, "SHELL_LIVE_LINES_MAX")):]
            block.panel([Text(line, colours.panel_text) for line in tail])
        return block.render()
    output = tool_output(name, result, args)
    block = _Block(width or block_width(), colours, _MARK_OF[output.state])
    _finished(block, name, args, output, malformed)
    if pictures:
        block.rows += [Text(" " * _INDENT) + row for row in _pictures(name, output, block.inner - _INDENT, settings)]
    return block.render()
