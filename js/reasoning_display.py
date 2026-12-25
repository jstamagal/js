from __future__ import annotations

from typing import Protocol

from . import fset, messages as msgs
from .control_sequences import StreamCleaner, clean
from .copy_rows import SPLIT, WRAP, marked
from .text_layout import TAB, block_width, cut_points, terminal_width, wrap_words


class ReasoningDisplay(Protocol):
    def append(self, text: str) -> None: ...
    def answer_started(self) -> None: ...
    def finish(self, tokens: int | None = None) -> None: ...


def grey(text: str) -> str:
    code = fset.fg("COLOR_REASONING")
    rendered = "\n".join(f"{code}{line}{fset.RESET}" if line else line for line in text.split("\n"))
    return marked(rendered)


def broken_off(line: str, start: int) -> str:
    """The mark of a row of ``line`` that starts at ``start``: a break beside a space is between two words."""
    return "" if not start else WRAP if " " in line[start - 1:start + 1] else SPLIT


def whole_thought(text: str) -> str:
    """A stretch of thinking as Ctrl-O shows it: its heading, then its text wrapped to the window; "" for none."""
    text = clean(text).strip()
    if not text:
        return ""
    rows = wrap_words(text, block_width(), wrap=WRAP, split=SPLIT)
    return fset.tint("COLOR_REASONING", msgs.REASONING_HEADING.body()) + "\n" + grey(rows) + "\n"


def settled_rows(line: str, held: int, width: int, *, whole: bool) -> tuple[list[str], int]:
    """held: where the last shown row ended; without whole, the last row is left out."""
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
    """Stderr reasoning for js -p --debug; word-wraps only when stderr is a terminal."""

    def __init__(self, stream) -> None:
        self.stream = stream
        self.broken = False
        self.tty = msgs.is_terminal(stream)
        self.started = False
        self.closed = False
        self.last_newline = True
        self._cleaner = StreamCleaner()
        self._line = ""  # the text of the line not yet ended, held to wrap it whole
        self._shown = 0  # how much of it, tabs expanded, is on the stream

    def _write_heading(self, heading: str) -> None:
        self._emit(fset.tint("COLOR_REASONING", heading) + "\n" if self.tty else fset.plain(heading) + "\n")

    def _write(self, text: str) -> None:
        """On a terminal a row waits for overflow, a newline or the end of reasoning."""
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
        """Shown rows keep their breaks after a resize; without whole, the last row waits."""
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
