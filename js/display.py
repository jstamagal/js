"""Model text on its way to a screen: the marks the conversation's two voices
hang off, and the stream an answer is drawn through.

`Display` owns one stream of answer text. On a terminal it renders Markdown:
finished top-level blocks commit once and are never redrawn; only the last,
still-open block is live. Anywhere else it writes the cleaned text as it
arrives.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import time
from collections.abc import Callable
from typing import Any, Protocol

from markdown_it.token import Token

from . import fset, messages as msgs, output, settings as _settings
from .control_sequences import CODE_ROW, SGR, StreamCleaner, clean
from .copy_rows import DRAWN, LINE, SPLIT, WRAP, marked
from .rich_text import Reading, render_code_fence, render_markdown
from .text_layout import (
    TAB,
    block_width,
    cells,
    char_width,
    cut_points,
    joined_cells,
    wrap_words,
)


# The two voices of a conversation hang off their marks: column 0 holds only
# the speaker's mark (MARK_USER, MARK_AGENT), then MARK_GAP spaces, and every
# row of the text starts at that one column.
def _speaker(mark_entry: str, colour: str) -> tuple[str, int]:
    mark = fset.lookup(mark_entry) or ""
    spaces = fset.mark_gap()
    return f"{fset.strong(colour, mark)}{' ' * spaces}", cells(mark) + spaces


def user_speaker() -> tuple[str, int]:
    """The operator's mark with its gap, painted, and the text column."""
    return _speaker("MARK_USER", "COLOR_USER_MARK")


def agent_speaker() -> tuple[str, int]:
    """The agent's mark with its gap, painted, and the text column."""
    return _speaker("MARK_AGENT", "COLOR_AGENT_MARK")


def prompt() -> str:
    """The input prompt: the operator's mark."""
    return user_speaker()[0]


def turn_rule() -> str:
    """The line the REPL draws after a turn (TURN_RULE), in COLOR_TURN_RULE,
    as wide as a block fits in the terminal now, with its blank rows above it
    and a newline after; "" for no line."""
    rule = fset.turn_rule()
    if rule is None:
        return ""
    glyph, blank_rows = rule
    return "\n" * blank_rows + marked(DRAWN) + fset.paint("COLOR_TURN_RULE", glyph * block_width()) + "\n"


def hang(text: str, mark: str, indent: int, *, first: bool = True) -> str:
    """``text`` with ``mark`` before its first row that shows a character
    (when ``first``) and ``indent`` spaces before every other row that draws
    anything, painted spaces included; empty rows stay empty. A code row
    (`CODE_ROW`) stays at column 0, so it copies as written; a mark due on
    one goes on a row of its own above it."""
    rows = text.split("\n")
    line = marked(LINE)
    for index, row in enumerate(rows):
        if row.startswith(CODE_ROW):
            code = row[len(CODE_ROW):]
            if first:
                code, first = marked(DRAWN) + mark.rstrip() + "\n" + code, False
            rows[index] = code
            continue
        plain = SGR.sub("", row)
        if not plain:
            continue
        if first and plain.strip():
            rows[index], first = mark + line + row, False
        else:
            rows[index] = " " * indent + line + row
    return "\n".join(rows)


def unmark_code(text: str) -> str:
    """``text`` with the `CODE_ROW` marks taken out, where no speaker hangs it."""
    return text.replace(CODE_ROW, "")


def user_line(text: str) -> str:
    """One user message as the conversation shows it, word-wrapped to the
    text column."""
    mark, indent = user_speaker()
    text = wrap_words(clean(text), block_width() - indent, wrap=WRAP, split=SPLIT)
    body = "\n".join(fset.strong("COLOR_USER", line) if line else "" for line in text.split("\n"))
    return hang(marked(body), mark, indent) + "\n"


def echo_user(text: str) -> None:
    """Emit the user text to be echoed where the answer will follow."""
    output.emit(output.event("user_echo", text=text))


def setting(settings: Any, key: str) -> Any:
    """Setting ``key`` as it is drawn now (`settings.display_value`): a display
    setting from the operator's store, anything else from ``settings``, the
    drawing agent's store; its stock value when neither holds it."""
    return _settings.display_value(settings if isinstance(settings, dict) else None, key)


def debugging(settings: Any = None) -> bool:
    """DEBUG: js shows every tool call whole, the thinking and every request;
    else its calm look."""
    return setting(settings, "DEBUG") is True


def markdown_enabled(settings: Any) -> bool:
    return setting(settings, "MARKDOWN") is not False


# --------------------------------------------------------------------------
# Answer text
# --------------------------------------------------------------------------


class LiveSurface(Protocol):
    """Where a pretty Display draws. `update` replaces the live region; `commit`
    replaces it with final text and closes it, so the next `update` starts a new
    region below. `shown` is whether the region is on screen now."""

    def width(self) -> int: ...
    def update(self, rendered: str) -> None: ...
    def commit(self, rendered: str) -> None: ...
    def shown(self) -> bool: ...


class TtyLive:
    """Live region on a plain terminal: the tail of the open block, redrawn in
    place with cursor-up and erase-below. Committed text is written once."""

    def __init__(self, write: Callable[[str], None], flush: Callable[[], None] | None = None) -> None:
        self._write = write
        self._flush = flush or (lambda: None)
        self._rows = 0

    def width(self) -> int:
        # A line that fills the last column leaves the cursor in the
        # pending-wrap state and the row count would be off by one.
        return block_width()

    def shown(self) -> bool:
        return True

    def _erase(self) -> None:
        if self._rows:
            self._write(f"\033[{self._rows}F\033[J")
            self._rows = 0

    def update(self, rendered: str) -> None:
        self._erase()
        height = shutil.get_terminal_size((80, 24)).lines
        tail = rendered.rstrip("\n").split("\n")[-max(1, height - 2):]
        self._write("\n".join(tail) + "\n")
        self._rows = len(tail)
        self._flush()

    def commit(self, rendered: str) -> None:
        self._erase()
        self._write(rendered)
        self._flush()


class _PlainFlow:
    """Text flowed under a speaker's ``mark`` as it arrives, word-wrapped to
    the text column ``indent``: a word is held until the space or newline
    after it shows whether it fits on the row, and a word as wide as a whole
    row goes out a row at a time as it grows. A tab is spaces to the next stop.
    ``marks``: its rows carry the marks a copy reads (`js.copy_rows`)."""

    def __init__(self, mark: str, indent: int, *, marks: bool = False) -> None:
        self._mark, self._indent = mark, indent
        self._line, self._wrap, self._split = map(marked, (LINE, WRAP, SPLIT)) if marks else ("", "", "")
        self._room = 0  # columns of a row
        self._used = 0  # columns the row holds
        self._spaces = 0  # spaces held after them
        self._word, self._word_cells = "", 0
        self._row_start = True

    def feed(self, text: str) -> str:
        """What ``text`` adds to the screen."""
        self._room = block_width() - self._indent
        out: list[str] = []
        for char in text:
            if char == "\n":
                out.append(self._place_word() + self._place_spaces() + "\n")
                self._used, self._row_start = 0, True
            elif char in " \t":
                out.append(self._place_word())
                self._spaces += 1 if char == " " else TAB - (self._used + self._spaces) % TAB
            else:
                cell = char_width(char)
                if self._word_cells + cell > self._room:
                    # The held word fills a row by itself: it goes out now.
                    out.append(self._place_word() + self._new_row(self._split))
                self._word += char
                self._word_cells += cell
        return "".join(out)

    def end(self) -> str:
        """The word and the spaces still held."""
        self._room = block_width() - self._indent
        return self._place_word() + self._place_spaces()

    def _new_row(self, mark: str) -> str:
        self._used = self._spaces = 0
        return "\n" + " " * self._indent + mark

    def _place_spaces(self) -> str:
        """The spaces held after the row's last word, as many as the row has
        room for, and none held any longer."""
        spaces = 0 if self._row_start else min(self._spaces, max(self._room - self._used, 0))
        self._spaces = 0
        return " " * spaces

    def _place_word(self) -> str:
        """The held word placed on the current row, or on a new one under
        the text column when it does not fit."""
        word, size = self._word, self._word_cells
        if not word:
            return ""
        self._word, self._word_cells = "", 0
        out = ""
        if self._row_start:
            out = (self._mark or " " * self._indent) + self._line
            self._mark, self._row_start = "", False
        if self._used + self._spaces + size > self._room and (not out or self._spaces):
            # It does not fit after what the row holds, its leading spaces
            # included: those stay on this row, the word starts the next.
            out += self._place_spaces() + self._new_row(self._wrap)
        if self._used + self._spaces + size > self._room:
            # The terminal is narrower than when the word came in, or than one
            # wide character: the word breaks at the column.
            start = 0
            for end in cut_points(word, self._room - self._used - self._spaces, self._room, words=False)[:-1]:
                out += " " * self._spaces + word[start:end] + self._new_row(self._split)
                start = end
            word = word[start:]
            size = cells(word)
        out += " " * self._spaces + word
        self._used += self._spaces + size
        self._spaces = 0
        return out


# The text of an answer nobody sees that is held before its finished blocks are
# rendered: what a window shown again has to draw at once.
HIDDEN_TEXT_MAX = 16_000

# The lines of an open code block that are drawn anew at every redraw; from
# there on the first of them are committed, all but the last half as many.
CODE_LINES_MAX = 400


# The answers streaming to a terminal or a pipe now, and the lines that wait
# for them to end.
_streaming: set[Display] = set()
_waiting: list[Callable[[], None]] = []


def between_answers(show: Callable[[], None]) -> None:
    """Call ``show``, which prints lines of its own, now, or once no answer is
    streaming outside a window: a subagent's line would break one in two."""
    if _streaming:
        _waiting.append(show)
    else:
        show()


class Display:
    """One stream of answer text.

    `chunk(text)` feeds it and `finish()` ends it. With a live surface it
    renders Markdown: each finished top-level block is rendered and committed
    once; the last block stays live until the next block starts or `finish()`.
    Redraws are at most one per `refresh_s`; text that arrives between two is
    drawn when the interval ends, whether or not more text follows. While the
    surface is not shown one redraw tells it there is something to see, and the
    text after that is only collected, up to `HIDDEN_TEXT_MAX`; it is drawn at
    the first interval's end that finds the surface shown.
    Without one it writes the text as it arrives, no cursor movement. Either
    way the text comes in through one `StreamCleaner`. `end()` finishes it
    when its stream is over and tells ``on_end``.
    """

    def __init__(
        self,
        write: Callable[[str], None],
        *,
        live: LiveSurface | None = None,
        flush: Callable[[], None] | None = None,
        refresh_s: float = 0.1,
        colour: bool = True,
        on_end: Callable[[], None] | None = None,
    ) -> None:
        self._write = write
        self._shared = False  # with every other line js prints (`between_answers`)
        self._on_end = on_end
        self._colour = colour  # the stream takes colour escapes
        self._flush = flush or (lambda: None)
        self.live = live
        if live is not None:
            self._reading = Reading()
        self.refresh_s = refresh_s
        self._source = ""
        self._last_char = "\n"
        self._wrote = False
        self._refreshed = 0.0
        self._trailing: asyncio.TimerHandle | None = None
        self._told = False  # drawn once since the surface was hidden
        self._gap = ""  # what parts the next block from the committed text
        self._code_max = CODE_LINES_MAX  # the lines of an open code block before `_commit_code` tries to part it
        self._speaker: tuple[str, int] | None = None
        self._flow: _PlainFlow | None = None
        self._spoke = False
        self._cleaner = StreamCleaner()

    @classmethod
    def for_stream(cls, stream: Any, *, markdown: bool = True) -> Display:
        flush = getattr(stream, "flush", None)
        tty = msgs.is_terminal(stream)
        live = TtyLive(stream.write, flush) if (markdown and tty) else None
        shown = cls(stream.write, live=live, flush=flush, colour=tty and fset.colour_on())
        shown._shared = True
        return shown

    def speaker(self, mark: str, indent: int) -> None:
        """Hang the stream off `mark`: its first row starts with it and every
        other row starts `indent` columns in."""
        self._speaker, self._spoke = (mark if self._colour else fset.plain(mark), indent), False
        self._flow = _PlainFlow(*self._speaker, marks=self._colour)

    def _width(self) -> int:
        assert self.live is not None
        return self.live.width() - (self._speaker[1] if self._speaker else 0)

    def _hung(self, rendered: str, *, keep: bool) -> str:
        """``rendered`` hung off the speaker's mark; ``keep`` records that the
        mark has been drawn for good."""
        if self._speaker is None:
            return unmark_code(rendered)
        hung = hang(rendered, *self._speaker, first=not self._spoke)
        if keep and SGR.sub("", rendered).strip():
            self._spoke = True
        return hung

    def chunk(self, text: str) -> None:
        if not text:
            return
        if self._shared:
            _streaming.add(self)
        cleaned = self._cleaner.feed(text)
        if self.live is None:
            if cleaned:
                self._write_plain(cleaned)
                self._flush()
            return
        self._source += cleaned
        if self._told and len(self._source) < HIDDEN_TEXT_MAX and not self.live.shown():
            self._hold(self.refresh_s)
            return
        wait = self._refreshed + self.refresh_s - time.monotonic()
        if wait <= 0:
            self._cancel_trailing()
            self._refresh()
            self._refreshed = time.monotonic()
        else:
            self._hold(wait)

    def _write_plain(self, text: str) -> None:
        self._write(self._flow.feed(text) if self._flow is not None else text)
        self._last_char, self._wrote = text[-1], True

    def _hold(self, wait: float) -> None:
        """Draw the open block in ``wait`` seconds (`_draw_held_back`), unless
        it is already waiting to be drawn."""
        if self._trailing is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._trailing = loop.call_later(wait, self._draw_held_back)

    def _draw_held_back(self) -> None:
        """Draw the text the last redraw did not include. The model may go on
        to stream a tool call for minutes with no further text chunk. While
        the surface is not shown it looks again an interval later, and leaves
        the last redraw's time alone so the next chunk still commits the
        blocks that have finished."""
        self._trailing = None
        if self.live is None:
            return
        if not self.live.shown():
            self._hold(self.refresh_s)
            return
        self._refresh()
        self._refreshed = time.monotonic()

    def _cancel_trailing(self) -> None:
        if self._trailing is not None:
            self._trailing.cancel()
            self._trailing = None

    def _rendered(self, source: str, tokens: list[Token] | None, *, keep: bool) -> str:
        measure = joined_cells if isinstance(self.live, TtyLive) else cells
        rendered = self._hung(render_markdown(source, self._width(), tokens or self._reading.parse(source), measure), keep=keep)
        return self._gap + rendered

    def _commit(self, source: str, tokens: list[Token] | None = None) -> None:
        assert self.live is not None
        self.live.commit(self._rendered(source, tokens, keep=True))
        self._gap, self._code_max = "\n", CODE_LINES_MAX

    def _refresh(self) -> None:
        value = self._source
        tokens = self._reading.parse(value)
        if finished := self._reading.finished(tokens):
            self._commit(value, tokens[:finished])
            tokens = tokens[finished:]
            # markdown-it numbers lines by "\n" only; splitlines() would also
            # split on U+2028/U+2029, which clean() keeps, and cut mid-block.
            self._source = "\n".join(value.split("\n")[tokens[0].map[0]:])  # type: ignore[index]
        if len(tokens) == 1 and tokens[0].type == "fence" and self._commit_code(tokens[0].info.strip()):
            value, tokens = self._source, None
        self._draw_live(value, tokens)

    def _commit_code(self, info: str) -> bool:
        """Commit the first lines of the long code block that is open, where
        the two parts are coloured as the whole is; whether it did."""
        source = self._source.lstrip("\n")
        opening, *code = source.split("\n")
        if len(code) <= self._code_max or not opening.lstrip().startswith(("```", "~~~")):
            return False
        cut = len(code) - CODE_LINES_MAX // 2
        while cut and not code[cut - 1].strip():  # Markdown drops the blank lines a text ends in
            cut -= 1
        first, rest = "\n".join([opening, *code[:cut]]), "\n".join([opening, *code[cut:]])
        if f"{render_code_fence(first, info)}\n{render_code_fence(rest, info)}" != render_code_fence(source, info):
            self._code_max = len(code) * 5 // 4
            return False
        self._commit(first)
        self._source, self._gap = rest, ""
        return True

    def _draw_live(self, value: str, tokens: list[Token] | None = None) -> None:
        assert self.live is not None
        if not value.strip():
            return
        hidden = not self.live.shown()
        if hidden and self._told:
            self._hold(self.refresh_s)
            return
        self._told = hidden
        self.live.update(self._rendered(value, tokens, keep=False))

    def finish(self) -> None:
        """Commit whatever is open and end the stream on a fresh line."""
        self._cancel_trailing()
        held = self._cleaner.flush()  # the text of a string sequence never ended
        if self.live is not None:
            value = self._source + held
            if value.strip():
                self._commit(value)
            self._source = self._gap = ""
        elif held:
            self._write_plain(held)
        if self._wrote:
            if self._flow is not None and (rest := self._flow.end()):
                self._write(rest)
            if self._last_char != "\n":
                self._write("\n")
            self._flush()
        self._wrote = False
        self._last_char = "\n"
        _streaming.discard(self)
        while _waiting and not _streaming:
            _waiting.pop(0)()

    def end(self) -> None:
        """Finish the stream for good: `finish`, then tell ``on_end`` once."""
        try:
            self.finish()
        finally:
            on_end, self._on_end = self._on_end, None
            if on_end is not None:
                on_end()


def blocking_stdio() -> None:
    """Clear O_NONBLOCK on stdin, stdout and stderr. Every program in a
    terminal shares one open file description, and one that set it
    non-blocking (nvim and node do, through libuv) can leave it so; a write
    bigger than the terminal's buffer then stops part way with EAGAIN."""
    for fd in (0, 1, 2):
        with contextlib.suppress(OSError):
            if not os.get_blocking(fd):
                os.set_blocking(fd, True)


def print_answer(text: str, stream: Any, *, markdown: bool = True) -> None:
    """Write one finished answer: rendered Markdown on a terminal, else the
    cleaned text and a newline."""
    display = Display.for_stream(stream, markdown=markdown)
    display.chunk(text)
    display.finish()
