"""The screen's scrollback: the blocks it holds, each drawn once and kept;
the answer as it streams, the reasoning blocks and tool exchanges that are
redrawn in place and fold, and the window that lays out only the rows on screen.

One block that folds is marked (`Scrollback.marked`): the one the fold_toggle
key unfolds or folds. Its first row names that key. The mark sits on the block that
folds whose first row is lowest among those with a row on screen
(`Scrollback.mark_on_screen`); a block the fold keys toggled or moved the
mark to keeps it while a row of it is on screen, until a scroll key moves the
view or a line is sent.

A change costs work in the size of the block that changed, and a frame in
the rows that are new on screen, however long the scrollback is: no whole
text is joined, split, copied or parsed for either. A block is held as the
lines it shows and nothing else, but for one that is still redrawn, which
keeps what it is drawn from, and one that folds, which knows how to draw its
whole form again. `Scrollback` keeps its blocks in order
and, for each, how many newlines came up to its end, so a row number finds
its block by bisection (`Scrollback.line`)."""

from __future__ import annotations

import asyncio
import functools
import itertools
import os
import re
import time
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Iterator

from prompt_toolkit.application import get_app
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.layout import Container
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.screen import _CHAR_CACHE, Char, Transparent

from . import control_sequences, copy_rows, fset, keys, messages as msgs, text_layout
from .reasoning_display import broken_off, grey, settled_rows

# Variation selectors: prompt_toolkit folds one into the cell before it and
# keeps that cell's width, so U+26A0 U+FE0F (a warning sign) is one column in
# its screen model while a terminal that honours U+FE0F draws it two wide. The
# rest of that row then sits one column right of where the renderer believes
# it is, and a later repaint, which writes only the cells it thinks changed,
# leaves that row's characters showing through the next text drawn there.
# Dropped from all scrollback text; the base glyph stays, and prompt_toolkit
# and the terminal give it the same width.
_VARIATION_SELECTORS = re.compile("[\uFE0E\uFE0F]")


# Skin-tone modifiers: the Linux console cannot draw them, and prompt_toolkit's
# width for the sequence disagrees with fbcon's. Dropped on TERM=linux.
_CONSOLE_UNDRAWABLE = re.compile("[\U0001F3FB-\U0001F3FF]")


_ON_CONSOLE = os.environ.get("TERM") == "linux"


def _drawable(text: str) -> str:
    """`text` as the scrollback holds it: no variation selectors, and no
    skin-tone modifiers on the Linux console."""
    if text.isascii():
        return text
    text = _VARIATION_SELECTORS.sub("", text)
    return _CONSOLE_UNDRAWABLE.sub("", text) if _ON_CONSOLE else text


# How long unfolding every block may hold the loop at a time, in seconds.
UNFOLD_S = 0.02


_BLANK = _CHAR_CACHE[" ", Transparent]
# The right half of a wide character.
_HALF = _CHAR_CACHE["", ""]


class Row(dict[int, Char]):
    """One row of the screen: each column's character, blank where it has
    none. A row laid out is never changed, and reading it leaves it as it is,
    so a row that is the same object as last frame's shows the same."""

    def __missing__(self, column: int) -> Char:
        return _BLANK

    def copy(self) -> Row:
        return Row(self)


_ESCAPES = re.compile(f"({control_sequences.SGR.pattern})")
# What `ANSI` reads as more than text, but for colour escapes.
_CONTROL = re.compile(r"[\x01\x1b\x9b]")


@functools.lru_cache(1024)
def _style_after(escapes: str) -> str:
    """The style of text after colour ``escapes``."""
    return to_formatted_text(ANSI(escapes + " "))[0][0]


def _fragments(text: str) -> Iterator[tuple[str, str]]:
    """``text`` in pieces of one style each, as `ANSI` reads it a character
    at a time."""
    pieces = _ESCAPES.split(text)
    if _CONTROL.search("".join(pieces[::2])):
        yield from (fragment[:2] for fragment in to_formatted_text(ANSI(text)))
        return
    since = ""  # the escapes since the last reset
    for index, piece in enumerate(pieces):
        if index % 2:
            since = "" if piece in ("\x1b[0m", "\x1b[m") else since + piece
        elif piece:
            yield since and _style_after(since), piece


def _rows_of(text: str, columns: int, style: str) -> list[Row]:
    """One line of the scrollback as rows of ``columns`` cells, broken at the
    column, its colour escapes read, on the screen's own ``style``."""
    return rows_of(_fragments(text), columns, style)


def rows_of(fragments: Iterable[tuple[str, str]], columns: int, style: str, *, first: bool = False) -> list[Row]:
    """`_rows_of` a line that is (style, text) pieces; with ``first``, its first row alone."""
    cells = _CHAR_CACHE
    row = Row()
    rows = [row]
    x = last = 0
    for fragment, chars in fragments:
        drawn = f"{style} {fragment}" if style else fragment
        room = columns - x
        if (first or len(chars) <= room) and chars.isascii() and chars.isprintable():
            row.update(enumerate(map(cells.__getitem__, zip(chars[:room], itertools.repeat(drawn))), x))
            if len(chars) > room:
                break
            if chars:
                x += len(chars)
                last = x - 1
            continue
        for char in chars:
            if char == "\t":
                # Blank to the next tab stop, or to the end of the row.
                stop = min(x + text_layout.TAB - x % text_layout.TAB, columns)
                for x in range(x, stop):
                    row[x] = cells[" ", drawn]
                    last = x
                x = stop
                continue
            cell = cells[char, drawn]
            width = cell.width
            if not width:
                # A combining character joins the one before it.
                if x:
                    row[last] = cells[row[last].char + char, row[last].style]
                continue
            if x + width > columns:
                if first:
                    break
                row = Row()
                rows.append(row)
                x = 0
            row[x] = cell
            for half in range(x + 1, x + width):
                row[half] = _HALF
            last = x
            x += width
        else:
            continue
        break  # the first row is full
    if style:
        blank = cells[" ", style]
        for row in rows:
            for x in range(max(row, default=-1) + 1, columns):
                row[x] = blank
    return rows


class ScrollbackWindow(Container):
    """Draws a scrollback over the whole width of the screen. The first line
    it shows is held as a block and a line of it, so what lands above the view
    moves nothing on screen; it moves as little as keeps the scrollback's
    cursor on screen and no row empty under the last line. A line's rows are laid out
    when it comes on screen and dropped when it leaves; a frame in between
    gets the same ones. It asks for no redraw of its own when the scrollback
    changes; `Windows` asks for it (`Scrollback.changed`), only while it is
    on screen."""

    def __init__(self, scrollback: Scrollback) -> None:
        self.scrollback = scrollback
        # The rows it asks for on a split screen; None shares the rows left over.
        self.height: int | None = None
        self._top: tuple[_Block, int] | None = None
        # The rows of that line above the window.
        self.skip = 0
        # What draws over its rows as they go to the screen (`js.mouse`).
        self.over: Callable[[list[Row]], list[Row]] | None = None
        # Where the last frame drew it: its first screen row and its size.
        self.y = self.columns = self.rows = 0
        # Each row of the window as laid out last, and the line it is of.
        self.shown: list[Row] = []
        self.lines: list[int] = []
        self._style = ""
        self._laid: dict[str, list[Row]] = {}
        # The lines read since the scrollback last changed: text and rows.
        self._read: dict[int, tuple[str, list[Row]]] = {}
        self._generation = -1
        self._placed: tuple | None = None

    def reset(self) -> None:
        pass

    def get_children(self) -> list[Container]:
        return []

    def preferred_width(self, max_available_width: int) -> Dimension:
        return Dimension()

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        """A sized window asks for its rows first; the others share what is left."""
        if self.height:
            return Dimension(min=1, max=self.height, preferred=self.height)
        return Dimension(min=1, preferred=1)

    def _rows(self, line: int) -> list[Row]:
        if self._generation != self.scrollback.generation:
            self._generation, self._read = self.scrollback.generation, {}
        read = self._read.get(line)
        if read is None:
            text = self.scrollback.line(line)
            read = self._read[line] = text, self._laid.get(text) or _rows_of(text, self.columns, self._style)
        return read[1]

    def _page_to(self, line: int) -> tuple[int, int]:
        """Where the page that ends with ``line`` starts: a line, and how
        many of its rows are above the page."""
        room = self.rows - len(self._rows(line))
        while line and room > 0:
            line -= 1
            room -= len(self._rows(line))
        return line, max(0, -room)

    def _show_page(self, top: int, skip: int = 0) -> None:
        """Lay out the window's rows from line ``top`` on, less its first ``skip`` rows."""
        self.shown, self.lines = [], []
        self.skip = skip = min(skip, len(self._rows(top)) - 1)
        for line in range(top, self.scrollback.line_count):
            if len(self.shown) >= self.rows + skip:
                break
            rows = self._rows(line)
            self.shown += rows
            self.lines += [line] * len(rows)
        self.shown, self.lines = self.shown[skip:skip + self.rows], self.lines[skip:skip + self.rows]

    def place(self) -> None:
        """Lay out the rows it shows for the scrollback as it is now."""
        scrollback = self.scrollback
        cursor = scrollback.cursor_row()
        placed = (scrollback.generation, cursor, self._top, self.skip, self.columns, self.rows, self._style)
        if placed == self._placed:
            return
        taken = len(self._rows(cursor))
        if self._top is None or taken > self.rows and scrollback.following():
            self._show_page(*self._page_to(cursor))
        else:
            top = scrollback.anchored_line(self._top)
            self._show_page(min(top, cursor), self.skip if top <= cursor else 0)
        if self.lines.count(cursor) < taken and self.lines[0] != cursor:
            # The cursor's line is under the page, or cut by its end; one taller than the page shows its start.
            self._show_page(*((cursor, 0) if taken > self.rows else self._page_to(cursor)))
        if len(self.shown) < self.rows:
            self._show_page(*self._page_to(scrollback.line_count - 1))
        self._read = {line: self._read[line] for line in self.lines}
        self._laid = dict(self._read.values())
        self._top = scrollback.line_anchor(self.lines[0])
        self._placed = (*placed[:2], self._top, self.skip, *placed[4:])

    def leave(self) -> None:
        """It is off the screen: the rows laid out for it go. ``lines`` stays,
        for a key that comes when it is back and before it is drawn."""
        self.shown, self._laid, self._read, self._placed = [], {}, {}, None

    def show_from(self, top: int, skip: int = 0, rows: int | None = None) -> None:
        """Show a page from line ``top``, its first ``skip`` rows above it,
        with the cursor on its last full line; at the end it follows the tail.
        ``rows`` is the window's height when the next frame gives it another."""
        room = skip + (self.rows if rows is None else rows)
        self._top, self.skip = self.scrollback.line_anchor(top), skip
        line = top
        last = self.scrollback.line_count - 1
        while line <= last and (room := room - len(self._rows(line))) >= 0:
            line += 1
        self.scrollback.hold(None if line > last else max(top, line - 1))

    def keep(self, line: int, row: int) -> None:
        """Show ``line`` on screen row ``row``, or above it when the lines
        before it do not fill the rows over it."""
        while line and row > 0:
            line -= 1
            row -= len(self._rows(line))
        self.show_from(line, max(0, -row))

    def shift(self, rows: int) -> None:
        """Its first ``rows`` rows are taken from it (given back when
        negative) by the next frame: each line stays on its screen row."""
        self.show_from(*self._down(rows), max(1, self.rows - rows))

    def turn(self, rows: int) -> None:
        """Move the view ``rows`` rows down (up when negative), as the wheel does."""
        self.show_from(*self._down(rows))
        self.scrollback.moved()

    def _down(self, rows: int) -> tuple[int, int]:
        """The line ``rows`` rows under the window's first row (above it when
        negative), and how many of the line's rows come before that one."""
        line, skip = self.lines[0], self.skip + rows
        while skip < 0 and line:
            line -= 1
            skip += len(self._rows(line))
        while line < self.scrollback.line_count - 1 and skip >= len(self._rows(line)):
            skip -= len(self._rows(line))
            line += 1
        return line, max(0, skip)

    def write_to_screen(self, screen, mouse_handlers, write_position, parent_style, erase_bg, z_index) -> None:
        style = parent_style.strip()
        if (write_position.width, style) != (self.columns, self._style):
            self._laid, self._read = {}, {}
        self.y, self._style = write_position.ypos, style
        self.columns, self.rows = write_position.width, write_position.height
        self.place()
        shown = self.shown
        if len(shown) < self.rows and style:
            shown = shown + _rows_of("", self.columns, style) * (self.rows - len(shown))
        if get_app().current_buffer.complete_state:
            # The completions are drawn over these rows.
            shown = [row.copy() for row in shown]
        if self.over is not None:
            shown = self.over(shown)
        screen.data_buffer.update(enumerate(shown, self.y))
        screen.height = max(screen.height, self.y + self.rows)


class _Block:
    """One piece of the scrollback: the ``lines`` it shows, the last one the
    text after its last newline, and the rows it shows beyond its folded
    form (``extra``). ``seq`` numbers it in its scrollback; -1 when it is
    not in one."""

    foldable = False

    def __init__(self, text: str = "") -> None:
        self.seq = -1
        self.lines = text.split("\n")
        self.extra = 0

    @property
    def rows(self) -> int:
        """The newlines in it."""
        return len(self.lines) - 1

    @property
    def full_rows(self) -> int:
        """The rows it takes, counting its last line only when that holds text."""
        return len(self.lines) - (not self.lines[-1])

    def extend(self, text: str) -> None:
        first, *rest = text.split("\n")
        self.lines[-1] += first
        self.lines += rest

    def cut(self, rows: int) -> None:
        """Drop its first ``rows`` lines."""
        del self.lines[:rows]

    def empty(self) -> None:
        self.lines, self.extra = [""], 0


class _Sent(_Block):
    """The echo of ``line``, sent from the input."""

    def __init__(self, line: str, text: str) -> None:
        super().__init__(text)
        self.line = line


class Reply(_Block):
    """An answer as it streams: its finished text, and after that the live
    part, redrawn until it is committed. It stays the last block until `end`:
    what else is printed meanwhile goes above it."""

    def __init__(self, owner: Scrollback, thought: Whole | None = None) -> None:
        super().__init__()
        self._owner = owner
        self.thought = thought
        # The block that took its place when it ended, to unfold to ``thought``.
        self.became: Exchange | None = None
        self.empty()

    def empty(self) -> None:
        self.lines = [""]
        # Where the live part starts: a line, and the finished text before it there.
        self._live, self._before = 0, ""

    def cut(self, rows: int) -> None:
        super().cut(rows)
        self._live -= rows
        if self._live < 0:
            self._live, self._before = 0, ""

    def _show(self, text: str) -> None:
        first, *rest = _drawable(text).split("\n")
        self.lines[self._live:] = [self._before + first, *rest]

    def _commit(self, text: str) -> None:
        self._show(text)
        self._live, self._before = len(self.lines) - 1, self.lines[-1]

    def update(self, text: str) -> None:
        """Show ``text`` as the live part, replacing the previous one."""
        self._owner._change(self, functools.partial(self._show, text))

    def commit(self, text: str) -> None:
        """Replace the live part with ``text``, finished; more goes after it."""
        self._owner._change(self, functools.partial(self._commit, text))

    def end(self) -> None:
        """Nothing more streams into it."""
        self._owner._reply_ended(self)


class Scrollback:
    """A read-only text that follows its own tail. `append` is loop-thread only;
    `screen.Pane` is what gets it there from anywhere.

    The text is a list of blocks (`_Block`): runs of appended text, answers
    (`Reply`), and the spans that are redrawn in place (reasoning blocks, tool
    exchanges). An open reply is the last block, and whatever else comes goes
    above it. ``_ends[k]`` is the newlines that came up to the end
    of block k, those trimmed off the front (``_gone``) with them; it is kept
    for the first blocks, and the rest are added when a row is read. A
    block's index is its ``seq`` less ``_first``."""

    def __init__(self) -> None:
        self._blocks: list[_Block] = []
        self._first = 0
        self._ends: list[int] = []
        self._gone = 0
        # Newlines in all the blocks, and the rows unfolded blocks add.
        self._newlines = 0
        self._extra = 0
        self._pending = ""
        # Replaceable regions (reasoning blocks, exchanges), in order.
        self._spans: dict[_Span, None] = {}
        # The replies still streaming, in order: more than one only when two
        # turns draw here at once.
        self._replies: list[Reply] = []
        # The newest reply, streaming or ended.
        self._last_reply: _Block | None = None
        # The cursor the scroll keys move: a block and a line of it, or None
        # to follow the tail.
        self._anchor: tuple[_Block, int] | None = None
        # Whether a fold set the anchor while it followed the tail (`hold`):
        # the next output lets it go (`_arriving`).
        self._fold_held = False
        # Whether output has landed under a view the scroll keys moved up.
        self.below = False
        # Counts every change to what it shows: its window lays its rows out
        # again when it has moved.
        self.generation = 0
        # The fold_toggle key the marked block names; "" shows no hint.
        self.toggle_key = fold_key_name(keys.default_keymap())
        # The block the fold_toggle key acts on, and whether the fold keys put
        # it there (`mark_on_screen` keeps such a mark while it is on screen).
        self.marked: _Span | None = None
        self._pinned = False
        # The blocks `toggle_all` has still to unfold, the newest last.
        self._unfolding: list[_Span] = []
        # Called after each change to the text (`Windows` asks for a redraw
        # with it, or marks the window active).
        self.changed: Callable[[], None] | None = None
        # Whether its window is on screen now (`Windows` sets it for its own).
        self.on_screen: Callable[[], bool] = lambda: True
        # The lines it keeps; None is SCROLLBACK_LINES_MAX, 0 or less keeps every line.
        self.lines_max: int | None = None

    # --- reading -------------------------------------------------------

    @property
    def text(self) -> str:
        """The text it holds, without what `append` has not committed yet."""
        return "".join("\n".join(block.lines) for block in self._blocks)

    @property
    def line_count(self) -> int:
        return self._newlines + 1

    def _index(self, block: _Block) -> int | None:
        """``block``'s place in the blocks, None when it is not there."""
        index = block.seq - self._first
        if 0 <= index < len(self._blocks) and self._blocks[index] is block:
            return index
        return None

    def _current_ends(self) -> list[int]:
        ends = self._ends
        if len(ends) < len(self._blocks):
            end = ends[-1] if ends else self._gone
            for block in self._blocks[len(ends):]:
                end += block.rows
                ends.append(end)
        return ends

    def line(self, number: int) -> str:
        """Line ``number`` (from 0) of the text: the line of the block it
        starts in, and of the blocks after it until a newline ends it."""
        blocks = self._blocks
        if not blocks or number > self._newlines:
            return ""
        ends = self._current_ends()
        index = bisect_left(ends, number + self._gone)
        block = blocks[index]
        offset = number + self._gone - ends[index] + block.rows
        text = block.lines[offset]
        while offset == block.rows and index + 1 < len(blocks):
            # The line runs on into the next block.
            index += 1
            block, offset = blocks[index], 0
            text += block.lines[0]
        return text

    def cursor_row(self) -> int:
        """The line the cursor is on: the last while it follows the tail."""
        return self._newlines if self._anchor is None else self.anchored_line(self._anchor)

    def following(self) -> bool:
        """Whether it shows its tail as text arrives."""
        return self._anchor is None

    def streaming(self) -> bool:
        """Whether an answer is still coming in."""
        return bool(self._replies)

    def _follow(self) -> None:
        """Follow the tail again: nothing is below the view."""
        self._anchor = None
        self._fold_held = self.below = False

    def _arriving(self, index: int) -> None:
        """Output lands in block ``index`` or right after it: a view a fold
        held follows the tail again, and one the scroll keys moved up stays,
        with output below it."""
        if self._fold_held:
            self._follow()
        if self._anchor is None:
            return
        held = self._index(self._anchor[0])
        if held is not None and index >= held:
            self.below = True

    def scroll(self, rows: int, top: int | None = None, bottom: int | None = None) -> None:
        """Move the cursor ``rows`` lines down (up when negative); at the last
        line it follows the tail again. Given the lines on screen, ``top`` to
        ``bottom``, it moves from the top line going up and from the bottom
        line going down, so the view moves by ``rows`` lines. The mark is the
        screen's again (`mark_on_screen`)."""
        self.moved()
        base = self.cursor_row() if top is None or bottom is None else (top if rows < 0 else bottom)
        if base + rows >= self._newlines or not self._blocks:
            self._follow()
        else:
            self._anchor = self.line_anchor(max(0, base + rows))

    def moved(self) -> None:
        """The owner moved the view: it stays there, and the mark is the screen's again."""
        self._pinned = self._fold_held = False

    def line_anchor(self, row: int) -> tuple[_Block, int] | None:
        """Locate a line in its block so it can be found after earlier rows change."""
        ends = self._current_ends()
        if not ends:
            return None
        row += self._gone
        index = min(bisect_right(ends, row), len(ends) - 1)
        block = self._blocks[index]
        return block, row - (ends[index] - block.rows)

    def anchored_line(self, anchor: tuple[_Block, int]) -> int:
        """The current line for a saved location, or the top if it was trimmed.
        In a block that is shorter for now, as a reply is between two of its
        parts, it is the last line there."""
        block, offset = anchor
        if isinstance(block, Reply) and block.became is not None:
            block = block.became
        start = self.first_line(block)
        return 0 if start is None else start + min(offset, block.rows)

    def hold(self, row: int | None) -> None:
        """Keep the cursor on line ``row``, or follow the tail with None:
        where the screen puts the cursor after a fold, so
        the view stays where it was. A hold that stops it following the tail
        lasts until output arrives (`_arriving`) or a scroll key moves it."""
        if row is None:
            self._follow()
            return
        if self._anchor is None:
            self._fold_held = True
        self._anchor = self.line_anchor(row)

    def line_sent(self) -> None:
        """A line was sent from the input: the mark is the screen's again, and
        the view follows the tail."""
        self._pinned = False
        self._follow()

    # --- folds ---------------------------------------------------------

    def first_line(self, block: _Block) -> int | None:
        """The line ``block`` starts on; None when it is not here."""
        index = self._index(block)
        if index is None:
            return None
        return self._current_ends()[index] - self._gone - block.rows

    def reply_line(self) -> int | None:
        """The line the newest reply starts on, under its thinking when that
        is unfolded; None when none is here."""
        reply = self._last_reply
        start = None if reply is None else self.first_line(reply)
        return None if start is None else start + reply.extra

    def folds_on_screen(self, top: int, bottom: int) -> list[_Span]:
        """The blocks that fold with a row in lines ``top`` to ``bottom``, in
        order. Reads only the blocks in those lines."""
        ends = self._current_ends()
        found = []
        for index in range(bisect_left(ends, top + self._gone), len(ends)):
            block = self._blocks[index]
            start = ends[index] - self._gone - block.rows
            if start > bottom:
                break
            if block.foldable and start + block.full_rows > top:
                found.append(block)
        return found

    def mark_on_screen(self, top: int, bottom: int) -> None:
        """Place the mark for lines ``top`` to ``bottom`` on screen: a mark
        the fold keys placed stays while a row of its block is there; else it
        goes to the block that folds whose first row is lowest among those
        with a row there, or nowhere when none has."""
        folds = self.folds_on_screen(top, bottom)
        if self._pinned and self.marked in folds:
            return
        self._mark(folds[-1] if folds else None, pinned=False)

    def _mark(self, block: _Span | None, *, pinned: bool) -> None:
        """Put the mark on ``block``, redrawing the block it leaves and the
        one it lands on; each keeps its rows."""
        self._pinned = pinned and block is not None
        if block is self.marked:
            return
        old, self.marked = self.marked, block
        width = text_layout.block_width()
        redrawn = False
        for each in (old, block):
            if each is not None and each in self._spans:
                self._redraw(each, width)
                redrawn = True
        if redrawn:
            self._done()

    def step_mark(self, step: int, top: int | None = None, bottom: int | None = None) -> bool:
        """Move the mark ``step`` blocks down (up when negative) among the
        blocks that fold with a row in lines ``top`` to ``bottom`` (every one
        here without them), stopping at the first and the last. False when
        none folds."""
        folds = (self.folds_on_screen(top, bottom) if top is not None and bottom is not None
                 else [block for block in self._spans if block.foldable])
        if not folds:
            return False
        if self.marked in folds:
            index = max(0, min(len(folds) - 1, folds.index(self.marked) + step))
        else:
            index = len(folds) - 1 if step < 0 else 0
        self._mark(folds[index], pinned=True)
        return True

    def fold_target(self, top: int | None = None, bottom: int | None = None) -> _Span | None:
        """The block the fold_toggle key acts on: the marked one; with no
        mark, the one `mark_on_screen` would mark for lines ``top`` to
        ``bottom``, or without them the last block that folds."""
        marked = self.marked
        if marked is not None and marked.foldable and self._index(marked) is not None:
            return marked
        if top is not None and bottom is not None:
            folds = self.folds_on_screen(top, bottom)
            return folds[-1] if folds else None
        return next((block for block in reversed(self._spans) if block.foldable), None)

    def toggle(self, block: _Span) -> None:
        """Unfold ``block``, or fold it when it is open; it keeps the mark
        while a row of it is on screen."""
        self.flush()
        block.collapsed = not block.collapsed
        old, self.marked = self.marked, block
        self._pinned = True
        width = text_layout.block_width()
        if old is not None and old is not block and old in self._spans:
            self._redraw(old, width)
        self._redraw(block, width)
        self._done()

    # --- changing ------------------------------------------------------

    def _end(self) -> int:
        """Where what comes now goes in the blocks: last, or above the first
        reply that is open."""
        return self._replies[0].seq - self._first if self._replies else len(self._blocks)

    def _add(self, block: _Block, index: int) -> None:
        """Put ``block`` in as block ``index``."""
        self._arriving(index - 1)
        block.seq = self._first + index
        self._blocks.insert(index, block)
        for later in self._blocks[index + 1:]:
            later.seq += 1
        del self._ends[index:]
        self._newlines += block.rows
        self._extra += block.extra

    def _change(self, block: _Block, draw: Callable[[], None]) -> None:
        """Run ``draw``, which changes what ``block`` shows, and keep the
        rows, the cursor and the window in step. A span redrawn on the rows
        it has (a running command's clock) is no output."""
        rows = block.rows
        self._draw(block, draw)
        if block.rows > rows or not isinstance(block, _Span):
            self._arriving(block.seq - self._first)
        self._done()

    def _draw(self, block: _Block, draw: Callable[[], None]) -> None:
        """Run ``draw``, which changes what ``block`` shows, and keep the counts of rows in step."""
        rows, extra = block.rows, block.extra
        draw()
        self._newlines += block.rows - rows
        self._extra += block.extra - extra
        if block.rows != rows:
            del self._ends[block.seq - self._first:]

    def append(self, text: str) -> None:
        self._pending += _drawable(text)
        if "\n" in self._pending or len(self._pending) >= 200:
            self.flush()

    def flush(self) -> None:
        """Show what `append` still holds; above an open reply, its whole
        lines only: the reply starts on a line of its own."""
        text, self._pending = self._pending, ""
        if self._replies:
            whole, newline, self._pending = text.rpartition("\n")
            text = whole + newline
        if not text:
            return
        index = self._end()
        last = self._blocks[index - 1] if index else None
        if type(last) is _Block:
            self._change(last, functools.partial(last.extend, text))
        else:
            self._add(_Block(text), index)
            self._done()

    def sent(self, line: str, text: str) -> None:
        """Show ``text``, the echo of a sent ``line``."""
        self.flush()
        self._add(_Sent(line, _drawable(text)), self._end())
        self._done()

    def take_back(self, message: str) -> None:
        """Take the echo of ``message`` off again, a line each when it is made
        of several, and the reasoning shown since."""
        found: list[_Block] = []
        for block in reversed(self._blocks):
            if isinstance(block, _Sent):
                if not message.endswith(block.line):
                    return
                message = message.removesuffix(block.line).removesuffix("\n")
            elif not isinstance(block, ReasoningBlock):
                continue
            found.append(block)
            if not message:
                break
        for block in found if not message else ():
            if self.marked is block:
                self.marked, self._pinned = None, False
            self._spans.pop(block, None)
            self._draw(block, block.empty)
        self._done()

    def _done(self) -> None:
        """After a change: trim, and tell the window."""
        self._trim()
        self.generation += 1
        if self.changed is not None:
            self.changed()

    def _trim(self) -> None:
        """Cut the text to its last `lines_max` (else `SCROLLBACK_LINES_MAX`) lines, plus the
        rows unfolded blocks add (none when the cap is 0): an unfolded block
        never pushes earlier text, or its own top, out of the scrollback, and
        folding it back gives the rows back. A span still replaceable is
        dropped whole or kept whole; other blocks are cut at a line, and an
        open reply is never dropped."""
        cap = int(fset.setting_value("SCROLLBACK_LINES_MAX")) if self.lines_max is None else self.lines_max
        if cap <= 0:
            return
        excess = self.line_count - cap - self._extra
        if excess <= 0:
            return
        blocks = self._blocks
        dropped = 0
        while excess > 0 and dropped < len(blocks):
            block = blocks[dropped]
            if block.full_rows - block.extra > excess or block in self._replies:
                if block not in self._spans:
                    rows = min(excess, block.rows)
                    block.cut(rows)
                    self._newlines -= rows
                    self._gone += rows
                    if self._anchor is not None and self._anchor[0] is block:
                        self._anchor = (block, max(0, self._anchor[1] - rows))
                break
            excess -= block.rows - block.extra
            dropped += 1
        if not dropped:
            return
        for block in blocks[:dropped]:
            self._newlines -= block.rows
            self._gone += block.rows
            self._extra -= block.extra
            block.seq = -1
            self._spans.pop(block, None)
            if block is self.marked:
                self.marked, self._pinned = None, False
        del blocks[:dropped], self._ends[:dropped]
        self._first += dropped
        if self._anchor is not None and self._anchor[0].seq < 0:
            if blocks:
                self._anchor = (blocks[0], 0)
            else:
                self._follow()

    def clear(self) -> None:
        """Drop every line and every block it holds; it follows its tail
        again, and a reply that is open goes on from nothing."""
        for block in self._blocks:
            block.seq = -1
        self._first += len(self._blocks)
        self._blocks.clear()
        self._ends.clear()
        self._gone = 0
        self._newlines = 0
        self._extra = 0
        self._pending = ""
        self._spans.clear()
        self._follow()
        for reply in self._replies:
            reply.empty()
            self._add(reply, len(self._blocks))
        self.marked = None
        self._pinned = False
        self._done()

    def reasoning(self) -> ReasoningBlock:
        self.flush()
        return self._open(ReasoningBlock(self))

    def exchange(self, rendered: str = "") -> Exchange:
        """A tool exchange, shown as ``rendered`` until it is redrawn."""
        self.flush()
        span = Exchange(self)
        span.show(rendered)
        self._open(span)
        if rendered:
            self._render_span(span)
        return span

    def reply(self, thought: Whole | None = None) -> Reply:
        """An answer that starts streaming: the last block until it ends, and
        then one that unfolds to ``thought`` ahead of it."""
        self.flush()
        reply = Reply(self, thought)
        self._add(reply, len(self._blocks))
        self._replies.append(reply)
        self._last_reply = reply
        return reply

    def _reply_ended(self, reply: Reply) -> None:
        if reply in self._replies:
            self._replies.remove(reply)
            index = self._index(reply)
            if reply.thought and index is not None:
                answer = Exchange(self)
                answer.unfolds = msgs.FOLD_HINT_REASONING
                thought, lines = reply.thought, reply.lines
                answer.seq, answer.lines, answer.closed = reply.seq, lines, True
                answer.show_lines(lines)
                answer.expanded = Whole(lambda: str(thought) + "\n".join(lines), [thought])
                self._blocks[index] = answer
                self._spans[answer] = None
                reply.became = answer
                if self._last_reply is reply:
                    self._last_reply = answer
                if self._anchor is not None and self._anchor[0] is reply:
                    self._anchor = (answer, self._anchor[1])
        self.flush()

    def _open(self, block: _Span) -> _Span:
        self._add(block, self._end())
        self._spans[block] = None
        return block

    def _settle(self, span: Exchange) -> None:
        """``span`` is not redrawn again: it keeps only the lines it shows."""
        self._spans.pop(span, None)
        span._forms.clear()

    def _render_span(self, block: _Span, *, new_text: bool = False) -> None:
        self.flush()
        if block not in self._spans:
            if not new_text:
                return
            # Trimmed away while it was still growing: it starts again at the end.
            self._open(block)
        self._change(block, functools.partial(block.draw, text_layout.block_width()))

    def _redraw(self, block: _Span, width: int) -> None:
        """Show ``block``, one of the spans, as it renders now at ``width``."""
        self._draw(block, functools.partial(block.draw, width))

    def fold_hint(self, block: _Span, collapsed: bool) -> list[fset.Run]:
        """The hint ``block`` shows on its first row in its ``collapsed``
        form: only the marked block has one, and only while `toggle_key` is set."""
        if not self.toggle_key or block is not self.marked or not block.foldable:
            return []
        message = block.unfolds if collapsed else msgs.FOLD_HINT_FOLD
        return coloured(message.body_runs(key=self.toggle_key), "COLOR_DIM")

    def toggle_all(self, collapse: bool | None = None) -> bool:
        """Unfold every block that folds (``collapse`` False), fold them all
        (True), or, with None, unfold them all, or fold them all back when
        none is folded. False when none folds. Blocks whose whole form was
        never drawn unfold from the newest back, a slice of `UNFOLD_S` at a
        time where a loop runs, so the keys keep working meanwhile."""
        blocks = [block for block in self._spans if block.foldable]
        if not blocks:
            return False
        if collapse is None:
            collapse = bool(self._unfolding) or not any(block.collapsed for block in blocks)
        self._unfolding = []
        if not collapse:
            self._unfolding = [block for block in blocks if block.collapsed and isinstance(block, Exchange)
                               and isinstance(block.expanded, Whole) and False not in block._forms]
        later = set(self._unfolding)
        self._fold([block for block in blocks if block not in later], collapse)
        self._unfold_some()
        return True

    def _fold(self, blocks: list[_Span], collapse: bool) -> None:
        self.flush()
        width = text_layout.block_width()
        for block in blocks:
            block.collapsed = collapse
            self._redraw(block, width)
        self._done()

    def _unfold_some(self) -> None:
        """Unfold what `toggle_all` left to draw: one block, and more until
        `UNFOLD_S` has passed; the rest a little later, or now when no loop
        runs."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        began = time.monotonic()
        while self._unfolding:
            block = self._unfolding.pop()
            if block in self._spans and block.collapsed:
                self._fold([block], False)
            if self._unfolding and loop is not None and time.monotonic() - began >= UNFOLD_S:
                loop.call_later(UNFOLD_S / 4, self._unfold_some)
                return


class Whole:
    """The whole form of a folded block, drawn when it is read as a string: a
    long tool result takes some 75 ms of computing to draw, is many times its
    text drawn, and most are never unfolded. It keeps what it drew until
    `forget`, which also makes the ``parts`` it is drawn from forget theirs."""

    def __init__(self, draw: Callable[[], str], parts: Iterable[Whole] = ()) -> None:
        self._draw, self._parts = draw, parts
        self._text: str | None = None

    def __str__(self) -> str:
        if self._text is None:
            self._text = self._draw()
        return self._text

    def forget(self) -> None:
        self._text = None
        for part in self._parts:
            part.forget()


class _Span(_Block):
    """A block redrawn in place while its ``owner`` holds it as one. One that
    folds shows a short form while ``collapsed`` and its whole form else,
    either with the fold hint (`Scrollback.fold_hint`). Each form is drawn
    once for what it shows and kept; the whole form of a folded block only
    while it is marked, which is when a key unfolds it again."""

    unfolds = msgs.FOLD_HINT_EXPAND

    def __init__(self, owner: Scrollback) -> None:
        super().__init__()
        self.owner = owner
        self.collapsed = True
        # The form drawn last for each value of `collapsed`: what it was
        # drawn from, and its lines without the hint.
        self._forms: dict[bool, tuple[tuple, list[str]]] = {}

    def draw(self, width: int) -> None:
        """Show it as it is now at ``width``, drawn again only when what it
        is drawn from has changed. Unfolded, its extra rows are those its
        whole form has beyond its folded one."""
        lines = self._form(self.collapsed, width)
        self.extra = len(lines) - self._folded_size(width) if self.foldable and not self.collapsed else 0
        self.lines = _hinted(lines, self.owner.fold_hint(self, self.collapsed), width)
        if self.collapsed and self is not self.owner.marked:
            self._forget_whole()

    def _form(self, collapsed: bool, width: int) -> list[str]:
        source = self._source(), width
        form = self._forms.get(collapsed)
        if form is None or form[0] != source:
            form = self._forms[collapsed] = source, self._drawn(collapsed, width)
        return form[1]

    def _forget_whole(self) -> None:
        self._forms.pop(False, None)

    def _folded_size(self, width: int) -> int:
        """The lines of its folded form."""
        return len(self._form(True, width))

    def _source(self) -> object:
        """What `_drawn` reads that can change."""
        raise NotImplementedError

    def _drawn(self, collapsed: bool, width: int) -> list[str]:
        """The lines of its folded or its whole form."""
        raise NotImplementedError


class Exchange(_Span):
    """A tool exchange: rendered text, replaced where it stands until it is
    closed. A folded exchange draws its whole form from `expanded` and shows
    ``folded``, the lines of its text, while `collapsed`."""

    def __init__(self, owner: Scrollback) -> None:
        super().__init__(owner)
        self.expanded: str | Whole | None = None
        self.closed = False
        self.show("")

    def show(self, rendered: str) -> None:
        """What it shows folded, from the next draw on."""
        self.show_lines(_drawable(rendered).split("\n"))

    def show_lines(self, lines: list[str]) -> None:
        self.folded = lines
        self._blank = not any(map(str.strip, lines))

    def update(self, rendered: str, expanded: str | Whole | None = None) -> None:
        """Redraw it; it stays open. With ``expanded``, the whole form of what
        it holds so far, the fold keys unfold it already."""
        self.show(rendered)
        if expanded is not None:
            self.expanded = expanded
        self.owner._render_span(self)

    def close(self, rendered: str, expanded: str | Whole | None = None) -> None:
        """Show its final text. With ``expanded``, its whole form, it stays
        folded with the fold hint, and the fold keys unfold and fold it."""
        self.show(rendered)
        self.expanded, self.closed = expanded, True
        self.owner._render_span(self)
        if expanded is None:
            self.owner._settle(self)

    @property
    def foldable(self) -> bool:
        return self.expanded is not None and not self._blank

    def _source(self) -> object:
        return self.folded, self.expanded

    def _drawn(self, collapsed: bool, width: int) -> list[str]:
        if collapsed or not self.foldable:
            return self.folded
        lines = _drawable(str(self.expanded)).split("\n")
        if self.closed and isinstance(self.expanded, Whole):
            self.expanded.forget()  # these lines are all that is shown of it
        return lines

    def _forget_whole(self) -> None:
        super()._forget_whole()
        if isinstance(self.expanded, Whole):
            self.expanded.forget()


def _hinted(lines: list[str], hint: list[fset.Run], width: int) -> list[str]:
    """``lines`` with ``hint`` after the first; ``lines`` itself where that has no room for it."""
    if not hint:
        return lines
    first, *rest = lines
    if (text_layout.cells(first) + 2 + text_layout.cells(fset.to_plain(hint)) > width
            or _goes_on(first, rest[0] if rest else "", width)):
        return lines
    return [f"{first}{copy_rows.marked(copy_rows.DRAWN)}  {_drawable(fset.to_ansi(hint))}", *rest]


def coloured(runs: list[fset.Run], colour: str) -> list[fset.Run]:
    """``runs`` with colour entry ``colour`` on each run of no colour of its own."""
    value = fset.hex_for(colour) or ""
    return [(own or value, text) for own, text in runs]


def fold_key_name(keymap: keys.Keymap) -> str:
    """The fold_toggle key as a fold hint names it; "" when it has no key."""
    sequences = keymap.get("fold_toggle", ())
    return msgs.describe_keys(sequences[0]) if sequences else ""


def _goes_on(first: str, second: str, width: int) -> bool:
    """Whether the row after ``first`` may be ``first`` word-wrapped onto it:
    its first word would not have fit on ``first``, so a wrap could have put
    it there."""
    following = fset.plain(second).removeprefix(fset.setting_value("EXCHANGE_RAIL")).split()
    if not following:
        return False
    return text_layout.cells(first.rstrip(" ")) + 1 + text_layout.cells(following[0]) > width


class ReasoningBlock(_Span):
    """The model's thinking as it streams while DEBUG is on: `N tok
    reasoning`, the count the provider gave or none, then the text wrapped at
    word boundaries to the window; the fold keys fold it to that heading."""

    def __init__(self, owner: Scrollback) -> None:
        super().__init__(owner)
        self.text = ""
        self.collapsed = False
        self.tokens: int | None = None
        self._cleaner = control_sequences.StreamCleaner()
        self._ended = False
        self._unwrap()

    def _unwrap(self) -> None:
        # The rows of `text` that more text cannot change, as drawn at
        # `_width`, kept while the text streams: a chunk wraps only the last
        # row of the open line. That line starts at `_open` in `text`, and
        # its first `_held` columns are in those rows.
        self._rows: list[str] = []
        self._width = self._open = self._held = 0

    @property
    def foldable(self) -> bool:
        return bool(self.text)

    def _body(self, width: int) -> list[str]:
        """`text` word-wrapped to ``width``, in COLOR_REASONING."""
        if self._width != width:
            self._unwrap()
            self._width = width
        *ended, line = self.text[self._open:].split("\n")
        settled = []
        for each in ended:
            settled += settled_rows(each.expandtabs(text_layout.TAB), self._held, width, whole=True)[0]
            self._open += len(each) + 1
            self._held = 0
        line = line.expandtabs(text_layout.TAB)
        rows, self._held = settled_rows(line, self._held, width, whole=False)
        settled += rows
        if settled:
            self._rows += grey("\n".join(settled)).split("\n")
        tail = line[self._held:]
        if self._held:
            tail = tail.lstrip(" ")
        return [*self._rows, grey(broken_off(line, self._held) + tail)] if tail or not self._rows else self._rows

    def _source(self) -> object:
        # The text only grows, so its length tells whether it changed.
        return len(self.text), self.tokens

    def _drawn(self, collapsed: bool, width: int) -> list[str]:
        runs = msgs.REASONING_HEADING.body_runs()
        if self.tokens is not None and (count := msgs.REASONING_COUNT.body_runs(tokens=f"{self.tokens:,}")):
            runs = [*count, ("", " "), *runs]
        lines = [_drawable(fset.to_ansi(row)) for row in text_layout.field_rows(coloured(runs, "COLOR_REASONING"), width)]
        self._heading_size = len(lines) + 1
        if not collapsed:
            lines += self._body(width)
            if self._ended:
                self._unwrap()
        return [*lines, ""]

    def _folded_size(self, width: int) -> int:
        return self._heading_size

    def append(self, text: str) -> None:
        # Model text is cleaned here, before anything measures or wraps it.
        self.text += _drawable(self._cleaner.feed(text))
        self.owner._render_span(self, new_text=True)

    def answer_started(self) -> None:
        pass

    def finish(self, tokens: int | None = None) -> None:
        self.tokens = tokens
        self._ended = True
        self.text += _drawable(self._cleaner.flush())  # the text of a string sequence never ended
        self.owner._render_span(self)
