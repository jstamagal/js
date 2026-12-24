"""Presentation-only reasoning output, separate from answers and session storage."""

from __future__ import annotations

from typing import Protocol

from . import fset, messages as msgs
from .control_sequences import StreamCleaner, clean
from .copy_rows import SPLIT, WRAP, marked
from .text_layout import TAB, block_width, cut_points, terminal_width


class ReasoningDisplay(Protocol):
    def append(self, text: str) -> None: ...
    def answer_started(self) -> None: ...
    def finish(self, tokens: int | None = None) -> None: ...


def grey(text: str) -> str:
    """Reasoning text in COLOR_REASONING, control sequences removed, its
    marks (`js.copy_rows`) as they go to the screen."""
    text = clean(text)
    code = fset.fg("COLOR_REASONING")
    rendered = "\n".join(f"{code}{line}{fset.RESET}" if line else line for line in text.split("\n"))
    return marked(rendered)


def broken_off(line: str, start: int) -> str:
    """The mark of a row of ``line`` that starts at ``start``."""
    return "" if not start else WRAP if line[start - 1] == " " else SPLIT


def whole_thought(text: str) -> str:
    """A stretch of thinking as Ctrl-O shows it: its heading, then its text wrapped to the window; "" for none."""
    text = clean(text).strip()
    if not text:
        return ""
    rows = [row for line in text.expandtabs(TAB).split("\n")
            for row in settled_rows(line, 0, block_width(), whole=True)[0] or [""]]
    return fset.tint("COLOR_REASONING", msgs.REASONING_HEADING.body()) + "\n" + grey("\n".join(rows)) + "\n"


def settled_rows(line: str, held: int, width: int, *, whole: bool) -> tuple[list[str], int]:
    """The rows of ``line`` (one line, tabs expanded) from ``held``, 0 or the
    end of a row already shown, wrapped to ``width``, that more text on the
    line cannot change, and where the text still to wrap starts; every row
    when the line has ended (``whole``). The spaces at a break are the
    break: they end no row and start none. A row after the line's first
    starts with the mark of its break (`js.copy_rows`)."""
    cuts = cut_points(line[held:], width)
    rows: list[str] = []
    start = held
    for end in cuts if whole else cuts[:-1]:
        row = line[start:held + end]
        if start:
            row = row.lstrip(" ")
        if row or not start:
            rows.append(broken_off(line, start) + row.rstrip(" "))
        start = held + end
    return rows, start


class StderrReasoning:
    """Reasoning on stderr, for a run without the screen (`js -p --debug`):
    the heading, the text, and at the end `N tok reasoning` when the provider
    gave a count. On a terminal
    the text is word-wrapped to its width in COLOR_REASONING, each row shown
    once it is full; a stream that is not one gets the plain text as it
    arrives."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.broken = False
        try:
            self.tty = bool(stream.isatty())
        except (AttributeError, ValueError, OSError):
            self.tty = False
        self.started = False
        self.closed = False
        self.last_newline = True
        self._cleaner = StreamCleaner()
        self._line = ""  # the text of the line not yet ended, held to wrap it whole
        self._shown = 0  # how much of it, tabs expanded, is on the stream

    def _write_heading(self, heading: str) -> None:
        """A heading from its format, in COLOR_REASONING around the format's own
        colours; plain on a stream that is not a terminal."""
        self._emit(fset.tint("COLOR_REASONING", heading) + "\n" if self.tty else fset.plain(heading) + "\n")

    def _write(self, text: str) -> None:
        """Cleaned reasoning text: as it arrives off a terminal; on one,
        word-wrapped to the window, a row shown once the text after it starts
        the next row, so nothing more can join it."""
        if not self.tty:
            self._emit(text)
            return
        *done, last = (self._line + text).split("\n")
        for line in done:
            self._line = line
            self._show_rows(whole=True)
        self._line = last
        self._show_rows(whole=False)

    def _show_rows(self, *, whole: bool) -> None:
        """The held line's rows not shown yet, wrapped to the window as it is
        now; all of them when the line has ended (``whole``), else all but
        the last, which may grow. What is shown is never wrapped again, so a
        resize changes only the rows still to come."""
        rows, self._shown = settled_rows(self._line.expandtabs(TAB), self._shown, terminal_width() - 1, whole=whole)
        if rows:
            self._emit(grey("\n".join(rows) + "\n"))
        if whole:
            self._line, self._shown = "", 0

    def _end_line(self) -> None:
        if self._line:
            self._show_rows(whole=True)
        elif not self.tty and not self.last_newline:
            self._emit("\n")

    def _emit(self, text: str) -> None:
        if self.broken:
            return
        try:
            self.stream.write(text)
            self.stream.flush()
        except (OSError, ValueError):
            # A closed or broken stderr (`js -p ... 2>&1 | head`): reasoning is
            # presentation only, so it stops showing and the model call goes on.
            self.broken = True

    def append(self, text: str) -> None:
        if not text or self.broken:
            return
        text = self._cleaner.feed(text)
        if not self.started or self.closed:
            self._write_heading(msgs.REASONING_HEADING.body())
            self.started = True
            self.closed = False
        if text:
            self._write(text)
            self.last_newline = text.endswith("\n")

    def answer_started(self) -> None:
        if self.started and not self.closed:
            held = self._cleaner.flush()  # the text of a string sequence never ended
            if held:
                self._write(held)
                self.last_newline = held.endswith("\n")
            self._end_line()
            self.closed = True

    def finish(self, tokens: int | None = None) -> None:
        self.answer_started()
        if not self.started:
            return
        if tokens is not None:
            count = msgs.REASONING_COUNT.body(tokens=f"{tokens:,}")
            self._write_heading(f"{count} {msgs.REASONING_HEADING.body()}")
            self.started = False
