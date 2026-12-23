"""The screen's scrollback: the blocks it holds, each drawn once and kept;
the answer and tool spans redrawn in place, the reasoning blocks and tool
exchanges that fold, and the control that lays out only the rows on screen.

One block that folds is marked (`Scrollback.marked`): the one the fold_toggle
key unfolds or folds. Its first row names that key; every other block that
folds names the keys that move the mark. The mark sits on the block that
folds whose first row is lowest among those with a row on screen
(`Scrollback.mark_on_screen`); a block the fold keys toggled or moved the
mark to keeps it while a row of it is on screen, until a scroll key moves the
view or a line is sent.

A change costs work in the size of the block that changed, and a frame in
the rows it draws, however long the scrollback is: no whole text is joined,
split, copied or parsed for either. `Scrollback` keeps its blocks in order
and, for each, how many newlines the blocks up to it hold, so a row number
finds its block by bisection (`Scrollback.line`)."""

from __future__ import annotations

import asyncio
import itertools
import os
import re
import time
from bisect import bisect_left, bisect_right
from collections.abc import Callable
from operator import itemgetter

from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples, to_formatted_text
from prompt_toolkit.layout.controls import UIContent, UIControl

from . import control_sequences, fset, keys, messages as msgs, text_layout
from .reasoning_display import grey, settled_rows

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
    text = _VARIATION_SELECTORS.sub("", text)
    return _CONSOLE_UNDRAWABLE.sub("", text) if _ON_CONSOLE else text


# Rows of parsed text a `ScrollbackControl` keeps: several screens of them.
_LEXED_ROWS_MAX = 4096

# A run of plain text takes appended text until it holds this many rows or
# characters; the next append starts a new run. An append copies its run.
_RUN_ROWS_MAX = 64
_RUN_CHARS_MAX = 16384
# How long unfolding every block may hold the loop at a time, in seconds.
UNFOLD_S = 0.02


class ScrollbackControl(UIControl):
    """Draws a scrollback: only the rows its window asks for, each row's
    colour escapes parsed once and kept by its text. It has no cursor,
    search or selection highlighting, and no redraw of its own when the
    scrollback changes; the window it shows in asks for the redraw
    (`Scrollback.changed`), only while it is on screen."""

    def __init__(self, scrollback: Scrollback) -> None:
        self.scrollback = scrollback
        self._lexed: dict[str, StyleAndTextTuples] = {}
        self._content: tuple[tuple, UIContent] | None = None

    def is_focusable(self) -> bool:
        return False

    def _fragments(self, line: str) -> StyleAndTextTuples:
        fragments = self._lexed.get(line)
        if fragments is None:
            if len(self._lexed) >= _LEXED_ROWS_MAX:
                self._lexed.clear()
            # `ANSI` gives a tuple for every character; a run of one style is one here.
            fragments = self._lexed[line] = [(style, "".join(text for _, text in run)) for style, run
                                             in itertools.groupby(to_formatted_text(ANSI(line)), itemgetter(0))]
        return fragments

    def create_content(self, width: int, height: int) -> UIContent:
        scrollback = self.scrollback
        row = scrollback.cursor_row()
        key = (scrollback.generation, row)
        if self._content is not None and self._content[0] == key:
            # Unchanged since the last frame: the same content, whose row
            # heights prompt_toolkit has measured already.
            return self._content[1]
        line = scrollback.line
        content = UIContent(get_line=lambda n: self._fragments(line(n)), line_count=scrollback.line_count,
                            cursor_position=Point(x=0, y=row), show_cursor=False)
        self._content = (key, content)
        return content

    def get_invalidate_events(self):
        return iter(())


class _Form:
    """A block drawn one way: the text, the newlines in it, the rows it
    shows beyond the block's folded form (`extra`), its lines split when
    first read, and what it was drawn from (``source``), to tell whether it
    still stands."""

    __slots__ = ("extra", "rows", "source", "text", "_lines")

    def __init__(self, text: str, source: tuple = (), extra: int = 0) -> None:
        self.text = text
        self.rows = text.count("\n")
        self.extra = extra
        self.source = source
        self._lines: list[str] | None = None

    def lines(self) -> list[str]:
        if self._lines is None:
            self._lines = self.text.split("\n")
        return self._lines

    def extend(self, text: str) -> None:
        self.text += text
        self.rows += text.count("\n")
        if self._lines is not None:
            first, *rest = text.split("\n")
            self._lines[-1] += first
            self._lines.extend(rest)


_NOTHING = _Form("")


class _Block:
    """One piece of the scrollback, shown in one of its forms (`_Form`):
    ``shown``, ``rows`` and ``extra`` are that form's. ``seq`` numbers it in
    its scrollback; -1 when it is not in one."""

    def __init__(self) -> None:
        self.seq = -1
        self.show(_NOTHING)

    def show(self, form: _Form) -> None:
        self.form = form
        self.shown = form.text
        self.rows = form.rows
        self.extra = form.extra

    def lines(self) -> list[str]:
        return self.form.lines()


class _Run(_Block):
    """Plain text appended to the scrollback."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.show(_Form(text))

    def extend(self, text: str) -> None:
        self.form.extend(text)
        self.show(self.form)


class Scrollback:
    """A read-only text that follows its own tail. `append` is loop-thread only;
    `_ScreenStdout` is what gets it there from anywhere.

    The text is a list of blocks (`_Block`): runs of appended text, and the
    spans that are redrawn in place (reasoning blocks, tool exchanges, the
    live answer block). ``_ends[k]`` is the newlines in blocks 0 to k, kept
    for the blocks below ``_ends_from`` and brought up to date when a row is
    read. A block's index is its ``seq`` less ``_first``: blocks are added at
    the end and trimmed from the front, never inserted."""

    def __init__(self) -> None:
        self._blocks: list[_Block] = []
        self._first = 0
        self._ends: list[int] = []
        self._ends_from = 0
        # Newlines in all the blocks, and the rows unfolded blocks add.
        self._newlines = 0
        self._extra = 0
        self._pending = ""
        # The last block, while it is a run that more text may join.
        self._run: _Run | None = None
        # Replaceable regions (reasoning blocks, exchanges, the live answer
        # block), in order.
        self._spans: dict[_Block, None] = {}
        self._answer: AnswerSpan | None = None
        # The cursor the scroll keys move: a block and a line of it, or None
        # to follow the tail.
        self._anchor: tuple[_Block, int] | None = None
        # Whether the anchor is one set while it followed the tail, by a fold
        # (`hold`) or by output the owner did not ask for (`unasked`), which
        # a sent line lets go (`line_sent`).
        self._fold_held = False
        # Whether output the owner did not ask for is arriving now: while it
        # is, output that lands under a view following the tail leaves the
        # view where it was, held at the line it ended on.
        self.unasked: Callable[[], bool] = lambda: False
        # Whether output has landed under the view since it last followed the tail.
        self.below = False
        # Counts every change to what it shows; the control's frame key.
        self.generation = 0
        # The fold_toggle key the marked block names, and the keys that move
        # the mark, which every other block that folds names; "" names none,
        # and a toggle_key of "" shows no hint at all.
        self.toggle_key, self.choose_keys = fold_key_names(keys.default_keymap())
        # The block the fold_toggle key acts on, and whether the fold keys put
        # it there (`mark_on_screen` keeps such a mark while it is on screen).
        self.marked: _Block | None = None
        self._pinned = False
        # The one block that names the keys that move the mark (`fold_hints`).
        self._chooser: _Block | None = None
        # The blocks `toggle_all` has still to unfold, the newest last.
        self._unfolding: list[_Block] = []
        # Called after each change to the text (`Windows` asks for a redraw
        # with it, or marks the window active).
        self.changed: Callable[[], None] | None = None
        # Whether its window is on screen now (`Windows` sets it for its own).
        self.on_screen: Callable[[], bool] = lambda: True
        # The replies streaming here, and the notices waiting for them to end.
        self._replies = 0
        self._held: list[str] = []
        # The lines it keeps; None is SCROLLBACK_LINES_MAX, 0 or less keeps every line.
        self.lines_max: int | None = None

    # --- reading -------------------------------------------------------

    @property
    def text(self) -> str:
        """The text it holds, without what `append` has not committed yet."""
        return "".join(block.shown for block in self._blocks)

    @property
    def line_count(self) -> int:
        return self._newlines + 1

    def _index(self, block: _Block) -> int | None:
        """``block``'s place in the blocks, None when it is not there."""
        index = block.seq - self._first
        if 0 <= index < len(self._blocks) and self._blocks[index] is block:
            return index
        return None

    def _rows_changed(self, index: int) -> None:
        """Block ``index`` holds a different number of newlines now."""
        if index < self._ends_from:
            del self._ends[index:]
            self._ends_from = index

    def _current_ends(self) -> list[int]:
        start = self._ends_from
        if start < len(self._blocks):
            base = self._ends[-1] if self._ends else 0
            self._ends.extend(itertools.islice(
                itertools.accumulate((block.rows for block in self._blocks[start:]), initial=base), 1, None))
            self._ends_from = len(self._blocks)
        return self._ends

    def line(self, number: int) -> str:
        """Line ``number`` (from 0) of the text: the line of the block it
        starts in, and of the blocks after it until a newline ends it."""
        ends = self._current_ends()
        index = bisect_left(ends, number)
        blocks = self._blocks
        if index >= len(blocks):
            return ""
        block = blocks[index]
        offset = number - (ends[index] - block.rows)
        lines = block.lines()
        text = lines[offset]
        while offset == block.rows and index + 1 < len(blocks):
            # The line runs on into the next block.
            index += 1
            block = blocks[index]
            offset = 0
            text += block.lines()[0]
        return text

    def cursor_row(self) -> int:
        """The line the cursor is on: the last while it follows the tail."""
        if self._anchor is None:
            return self._newlines
        block, offset = self._anchor
        index = self._index(block)
        if index is None:
            return 0
        return self._current_ends()[index] - block.rows + offset

    def following(self) -> bool:
        """Whether it shows its tail as text arrives."""
        return self._anchor is None

    def _follow(self) -> None:
        """Follow the tail again: nothing is below the view."""
        self._anchor = None
        self._fold_held = self.below = False

    def _arriving(self, block: _Block | None = None) -> None:
        """Output lands at the tail, or in span ``block``: a view following
        the tail while it is output the owner did not ask for is held, as a
        fold holds it (`hold`), on the last line the text ended, so nothing
        on screen moves (the open line after it may fill, and wrap, under
        it); and output lands under a view that does not follow."""
        if self._anchor is None:
            if not self._newlines or not self.unasked():
                return
            self._place(self._newlines - 1)
            self._fold_held = True
        if block is not None:
            index, held = self._index(block), self._index(self._anchor[0])
            if index is None or held is None or index < held:
                return
        self.below = True

    def scroll(self, rows: int, top: int | None = None, bottom: int | None = None) -> None:
        """Move the cursor ``rows`` lines down (up when negative); at the last
        line it follows the tail again. Given the lines on screen, ``top`` to
        ``bottom``, it moves from the top line going up and from the bottom
        line going down, so the view moves by ``rows`` lines. The mark is the
        screen's again (`mark_on_screen`)."""
        self._pinned = False
        self._fold_held = False
        base = self.cursor_row() if top is None or bottom is None else (top if rows < 0 else bottom)
        self._place(base + rows)

    def line_anchor(self, row: int) -> tuple[_Block, int] | None:
        """Locate a line in its block so it can be found after earlier rows change."""
        ends = self._current_ends()
        if not ends:
            return None
        index = min(bisect_right(ends, row), len(ends) - 1)
        block = self._blocks[index]
        return block, row - (ends[index] - block.rows)

    def anchored_line(self, anchor: tuple[_Block, int]) -> int:
        """The current line for a saved location, or the top if it was trimmed."""
        block, offset = anchor
        start = self.first_line(block)
        return 0 if start is None else start + min(offset, block.rows)

    def _place(self, row: int) -> None:
        """Put the cursor on line ``row``; at the last line it follows the tail."""
        if row >= self._newlines or not self._blocks:
            self._follow()
        else:
            ends = self._current_ends()
            row = max(0, row)
            index = bisect_left(ends, row)
            block = self._blocks[index]
            self._anchor = (block, row - (ends[index] - block.rows))

    def hold(self, row: int | None) -> None:
        """Keep the cursor on line ``row``, or follow the tail with None or a
        row at the last line: where the screen puts the cursor after a fold, so
        the view stays where it was. A hold that stops it following the tail
        lasts until a line is sent (`line_sent`) or a scroll key moves it."""
        if row is None or row >= self._newlines:
            self._follow()
            return
        if self._anchor is None:
            self._fold_held = True
        self._place(row)

    def line_sent(self) -> None:
        """A line was sent from the input: the mark is the screen's again, and
        a view held while it followed the tail follows it again."""
        self._pinned = False
        self.release()

    def release(self) -> None:
        """A view held while it followed the tail, by a fold or by output the
        owner did not ask for, follows it again; a view the scroll keys moved
        stays."""
        if self._fold_held:
            self._follow()

    # --- folds ---------------------------------------------------------

    @staticmethod
    def foldable(block: _Block) -> bool:
        """Whether ``block`` unfolds and folds: reasoning with text, at a
        level that shows it, or a tool exchange with a whole form."""
        if isinstance(block, ReasoningBlock):
            return bool(block.level and block.text)
        return isinstance(block, AnswerSpan) and block.expanded is not None and bool(block.text.strip())

    def first_line(self, block: _Block) -> int | None:
        """The line ``block`` starts on; None when it is not here."""
        index = self._index(block)
        if index is None:
            return None
        return self._current_ends()[index] - block.rows

    def folds_on_screen(self, top: int, bottom: int) -> list[_Block]:
        """The blocks that fold with a row in lines ``top`` to ``bottom``, in
        order. Reads only the blocks in those lines."""
        ends = self._current_ends()
        blocks = self._blocks
        found = []
        for index in range(bisect_left(ends, top), len(blocks)):
            block = blocks[index]
            if ends[index] - block.rows > bottom:
                break
            last = ends[index] - (1 if block.shown.endswith("\n") else 0)
            if last >= top and self.foldable(block):
                found.append(block)
        return found

    def _shows(self, block: _Block, top: int, bottom: int) -> bool:
        """Whether a row of ``block`` is in lines ``top`` to ``bottom``."""
        start = self.first_line(block)
        if start is None:
            return False
        last = start + block.rows - (1 if block.shown.endswith("\n") else 0)
        return start <= bottom and last >= top

    def _last_fold(self) -> _Block | None:
        return next((block for block in reversed(self._spans) if self.foldable(block)), None)

    def mark_on_screen(self, top: int, bottom: int) -> None:
        """Place the mark for lines ``top`` to ``bottom`` on screen: a mark
        the fold keys placed stays while a row of its block is there; else it
        goes to the block that folds whose first row is lowest among those
        with a row there, or nowhere when none has."""
        marked = self.marked
        if (marked is not None and self._pinned and self.foldable(marked)
                and self._shows(marked, top, bottom)):
            return
        folds = self.folds_on_screen(top, bottom)
        self._mark(folds[-1] if folds else None, pinned=False)

    def _mark(self, block: _Block | None, *, pinned: bool) -> None:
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
                 else [block for block in self._spans if self.foldable(block)])
        if not folds:
            return False
        if self.marked in folds:
            index = max(0, min(len(folds) - 1, folds.index(self.marked) + step))
        else:
            index = len(folds) - 1 if step < 0 else 0
        self._mark(folds[index], pinned=True)
        return True

    def fold_target(self, top: int | None = None, bottom: int | None = None) -> _Block | None:
        """The block the fold_toggle key acts on: the marked one; with no
        mark, the one `mark_on_screen` would mark for lines ``top`` to
        ``bottom``, or without them the last block that folds."""
        marked = self.marked
        if marked is not None and self.foldable(marked) and self._index(marked) is not None:
            return marked
        if top is not None and bottom is not None:
            folds = self.folds_on_screen(top, bottom)
            return folds[-1] if folds else None
        return self._last_fold()

    def toggle(self, block: _Block) -> None:
        """Unfold ``block``, or fold it when it is open; it keeps the mark
        while a row of it is on screen."""
        self.flush()
        block.manual = True
        block.collapsed = not block.collapsed
        old, self.marked = self.marked, block
        self._pinned = True
        width = text_layout.block_width()
        if old is not None and old is not block and old in self._spans:
            self._redraw(old, width)
        self._redraw(block, width)
        self._done()

    # --- changing ------------------------------------------------------

    def _add(self, block: _Block) -> None:
        block.seq = self._first + len(self._blocks)
        self._blocks.append(block)
        if self._ends_from == len(self._blocks) - 1:
            self._ends.append((self._ends[-1] if self._ends else 0) + block.rows)
            self._ends_from += 1
        self._newlines += block.rows
        self._extra += block.extra

    def notice(self, text: str) -> None:
        """A notice: appended now, or, while a reply streams here, held and
        appended when the reply ends, so the reply stays in one piece."""
        if self._replies:
            self._held.append(text)
        else:
            self.append(text)

    def reply_open(self) -> None:
        """A reply has started streaming here."""
        self._replies += 1

    def reply_close(self) -> None:
        """A reply that streamed here has ended; once none streams, the notices
        held while it did follow it."""
        self._replies = max(0, self._replies - 1)
        if not self._replies and self._held:
            held, self._held = "".join(self._held), []
            self.append(held)
            self.flush()

    def append(self, text: str) -> None:
        self._pending += _drawable(text)
        if "\n" not in self._pending and len(self._pending) < 200:
            return
        self._commit()

    def _commit(self) -> None:
        if not self._pending:
            return
        self._arriving()
        text, self._pending = self._pending, ""
        run = self._run
        if run is not None and run.rows < _RUN_ROWS_MAX and len(run.shown) < _RUN_CHARS_MAX:
            index = len(self._blocks) - 1
            before = run.rows
            run.extend(text)
            self._newlines += run.rows - before
            if self._ends_from > index:
                self._ends[index] += run.rows - before
        else:
            run = _Run(text)
            self._add(run)
            self._run = run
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
        dropped whole or kept whole; other blocks are cut at a line."""
        cap = int(fset.setting_value("SCROLLBACK_LINES_MAX")) if self.lines_max is None else self.lines_max
        if cap <= 0:
            return
        excess = self._newlines + 1 - cap - self._extra
        if excess <= 0:
            return
        blocks = self._blocks
        dropped = 0
        while excess > 0 and dropped < len(blocks):
            block = blocks[dropped]
            retained = block.rows - block.extra
            if retained < excess or (retained == excess and block.shown.endswith("\n")):
                excess -= retained
                dropped += 1
                continue
            if block not in self._spans:
                self._newlines -= excess
                block.show(_Form(block.shown.split("\n", excess)[-1]))
                if self._anchor is not None and self._anchor[0] is block:
                    self._anchor = (block, max(0, self._anchor[1] - excess))
            break
        if dropped:
            for block in blocks[:dropped]:
                self._newlines -= block.rows
                self._extra -= block.extra
                block.seq = -1
                self._spans.pop(block, None)
                if block is self._run:
                    self._run = None
                if block is self.marked:
                    self.marked, self._pinned = None, False
            del blocks[:dropped]
            self._first += dropped
            if self._anchor is not None and self._anchor[0].seq < 0:
                if blocks:
                    self._anchor = (blocks[0], 0)
                else:
                    self._follow()
        self._ends.clear()
        self._ends_from = 0

    def flush(self) -> None:
        self._commit()

    def clear(self) -> None:
        """Drop every line and every block it holds; it follows its tail again."""
        for block in self._blocks:
            block.seq = -1
        self._first += len(self._blocks)
        self._blocks.clear()
        self._ends.clear()
        self._ends_from = 0
        self._newlines = 0
        self._extra = 0
        self._pending = ""
        self._run = None
        self._spans.clear()
        self._answer = None
        self._follow()
        self.marked = self._chooser = None
        self._pinned = False
        self._held.clear()
        self._done()

    def reasoning(self, level: int) -> ReasoningBlock:
        self.flush()
        block = ReasoningBlock(self, level)
        self._open(block)
        return block

    def _open(self, block: _Block) -> None:
        """Put ``block`` at the end as a span; text appended later starts a run after it."""
        self._arriving()
        self._run = None
        self._add(block)
        self._spans[block] = None

    def answer_update(self, rendered: str) -> None:
        """Show `rendered` as the live answer block, replacing the previous one."""
        if self._answer is None:
            self.flush()
            self._answer = AnswerSpan(self)
            self._open(self._answer)
        self._answer.text = rendered
        self._render_span(self._answer, new_text=True)

    def answer_commit(self, rendered: str) -> None:
        """Replace the live answer block with its final text and close it."""
        self.answer_update(rendered)
        self._spans.pop(self._answer, None)
        self._answer = None

    def exchange_open(self, rendered: str) -> AnswerSpan:
        """Show `rendered` at the tail as a block `exchange_close` can replace
        after later text has been appended."""
        self.flush()
        span = AnswerSpan(self)
        span.text = rendered
        self._open(span)
        self._render_span(span)
        return span

    def exchange_update(self, span: AnswerSpan, rendered: str, expanded: str | Whole | None = None) -> None:
        """Redraw an open exchange where it stands; it stays open. With
        ``expanded``, the whole form of what it holds so far, the
        fold keys unfold it already."""
        span.text = rendered
        if expanded is not None:
            span.expanded = expanded
        self._render_span(span)

    def exchange_close(self, span: AnswerSpan, rendered: str, expanded: str | Whole | None = None) -> None:
        """Replace an open exchange with its final text, where it stands.
        With ``expanded``, its whole form, the exchange stays folded with the
        fold hint, and the fold keys unfold and fold it."""
        span.text = rendered
        span.expanded = expanded
        self._render_span(span)
        if expanded is None:
            self._spans.pop(span, None)

    def _render_span(self, block: ReasoningBlock | AnswerSpan, *, new_text: bool = False) -> None:
        self.flush()
        if block not in self._spans:
            if not new_text:
                return
            # Trimmed away while it was still growing: it starts again at the end.
            self._open(block)
        else:
            self._arriving(block)
        self._redraw(block, text_layout.block_width())
        self._done()

    def _redraw(self, block: ReasoningBlock | AnswerSpan, width: int) -> None:
        """Show ``block`` as it renders now at ``width``, where it stands."""
        index = self._index(block)
        if index is None:
            return
        rows, extra = block.rows, block.extra
        block.show(block.drawn(width))
        self._newlines += block.rows - rows
        self._extra += block.extra - extra
        if block.rows != rows:
            self._rows_changed(index)
        if self._anchor is not None and self._anchor[0] is block and self._anchor[1] > block.rows:
            self._anchor = (block, block.rows)

    def fold_hints(self, block: _Block, collapsed: bool) -> tuple[list[fset.Run], list[list[fset.Run]], tuple]:
        """The hint ``block`` shows on its first row in its ``collapsed`` form,
        every hint a block in that form may show (laid out for the widest, a
        block keeps its rows as the mark moves), and what they were drawn
        from. No hints while `toggle_key` is "" or ``block`` does not fold."""
        if not self.toggle_key or not self.foldable(block):
            return [], [], ()
        message = msgs.FOLD_HINT_EXPAND if collapsed else msgs.FOLD_HINT_FOLD
        marked = _coloured(message.body_runs(key=self.toggle_key), "COLOR_ACCENT")
        here = block is self.marked
        if self._chooser is None and not here:
            self._chooser = block
        # The keys that move the mark are named once: by the first block that
        # showed them, while it is not the marked one.
        choose = (_coloured(msgs.FOLD_HINT_CHOOSE.body_runs(keys=self.choose_keys), "COLOR_DIM")
                  if self.choose_keys and block is self._chooser else [])
        return (marked if here else choose), [marked, choose], (here, self.toggle_key, self.choose_keys if choose else "")

    def toggle_all(self, collapse: bool | None = None) -> bool:
        """Unfold every block that folds (``collapse`` False), fold them all
        (True), or, with None, unfold them all, or fold them all back when
        none is folded. False when none folds. Blocks whose whole form was
        never drawn unfold from the newest back, a slice of `UNFOLD_S` at a
        time where a loop runs, so the keys keep working meanwhile."""
        blocks = [block for block in self._spans if self.foldable(block)]
        if not blocks:
            return False
        if collapse is None:
            collapse = bool(self._unfolding) or not any(block.collapsed for block in blocks)
        self._unfolding = []
        if not collapse:
            self._unfolding = [block for block in blocks if block.collapsed and isinstance(block, AnswerSpan)
                               and isinstance(block.expanded, Whole) and not block.expanded.drawn]
        later = set(self._unfolding)
        self._fold([block for block in blocks if block not in later], collapse)
        self._unfold_some()
        return True

    def _fold(self, blocks: list[_Block], collapse: bool) -> None:
        self.flush()
        width = text_layout.block_width()
        for block in blocks:
            block.manual = True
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
    """The whole form of a folded block, drawn the first time it is read as
    a string: a long tool result takes some 75 ms of computing to draw, and
    most are never unfolded."""

    def __init__(self, draw: Callable[[], str]) -> None:
        self._draw: Callable[[], str] | None = draw
        self._text = ""

    @property
    def drawn(self) -> bool:
        return self._draw is None

    def __str__(self) -> str:
        if self._draw is not None:
            self._text = self._draw()
            self._draw = None
        return self._text


class AnswerSpan(_Block):
    """The live answer block, or a tool exchange: rendered text that is
    replaced until committed. A folded exchange keeps its whole form in
    `expanded` and shows `text` while `collapsed`, either form with the fold
    hint (`Scrollback.fold_hints`) on its first row. Each form is drawn once
    for what it shows and kept."""

    def __init__(self, owner: Scrollback | None = None) -> None:
        super().__init__()
        self.text = ""
        self.expanded: str | Whole | None = None
        self.collapsed = True
        self.manual = False
        self.owner = owner
        # The form drawn last for each value of `collapsed`.
        self._forms: dict[bool, _Form] = {}

    def render(self, width: int | None = None) -> str:
        return self.drawn(width).text

    def drawn(self, width: int | None = None) -> _Form:
        """What it shows now, at ``width`` (the window's by default),
        drawn again only when what it shows it from has changed. Unfolded,
        its extra rows are those its whole form has beyond its folded one."""
        width = text_layout.block_width() if width is None else width
        hint, variants, drawn_from = (self.owner.fold_hints(self, self.collapsed) if self.owner is not None
                                      else ([], [], ()))
        source = (self.text, self.expanded, drawn_from, width)
        form = self._forms.get(self.collapsed)
        if form is not None and form.source == source:
            return form
        extra = 0
        if self.expanded is None or not self.text.strip():
            drawn = self.text
        elif not self.collapsed:
            drawn = _hinted(str(self.expanded), hint, variants, width, above=True)
            # The folded and whole headers can leave different room for a hint,
            # and their hints can wrap to different heights.
            folded_hint, folded_variants, _ = (self.owner.fold_hints(self, True) if self.owner is not None
                                              else ([], [], ()))
            folded = _hinted(self.text, folded_hint, folded_variants, width)
            extra = drawn.count("\n") - folded.count("\n")
        else:
            drawn = _hinted(self.text, hint, variants, width)
        form = self._forms[self.collapsed] = _Form(_drawable(drawn), source, extra)
        return form


def _hinted(text: str, hint: list[fset.Run], variants: list[list[fset.Run]], width: int, *,
            above: bool = False) -> str:
    """``text`` with ``hint`` after its first row, or on rows of its own
    after the block (before it, ``above``) when the widest of ``variants``
    does not fit there, so each of them takes the same rows; a shorter one
    is padded with empty rows. ``text`` itself with no variants."""
    if not any(variants):
        return text
    first, sep, rest = text.partition("\n")
    widest = max(text_layout.cells(fset.to_plain(variant)) for variant in variants)
    if text_layout.cells(first) + 2 + widest <= width and not _goes_on(first, rest, width):
        return f"{first}  {text_layout.drawn_rows(hint, width)[0]}{sep}{rest}" if hint else text
    # On rows of its own after the block, wrapped like any row, so a header
    # that wraps stays in one piece.
    room = max(width - 2, 1)
    rows = text_layout.drawn_rows(hint, room) if hint else []
    tallest = max(len(text_layout.drawn_rows(variant, room)) for variant in variants if variant)
    rows += [""] * (tallest - len(rows))
    if above:
        return "".join(f"  {row}\n" if row else "\n" for row in rows) + text
    body = text.rstrip("\n")
    return body + "".join(f"\n  {row}" if row else "\n" for row in rows) + text[len(body):]


def _coloured(runs: list[fset.Run], colour: str) -> list[fset.Run]:
    """``runs`` with colour entry ``colour`` on each run of no colour of its own."""
    value = fset.hex_for(colour) or ""
    return [(own or value, text) for own, text in runs]


def fold_key_names(keymap: keys.Keymap) -> tuple[str, str]:
    """The fold_toggle key and the keys that move the fold mark as a fold
    hint names them (`Alt-Up/Alt-Down`); "" for an action with no key."""
    def first(action: str) -> str:
        sequences = keymap.get(action, ())
        return msgs.describe_keys(sequences[0]) if sequences else ""

    return first("fold_toggle"), "/".join(name for name in (first("fold_previous"), first("fold_next")) if name)


def _goes_on(first: str, rest: str, width: int) -> bool:
    """Whether the row after ``first`` may be ``first`` word-wrapped onto it:
    its first word would not have fit on ``first``, so a wrap could have put
    it there."""
    following = fset.plain(rest.partition("\n")[0]).removeprefix(fset.setting_value("EXCHANGE_RAIL")).split()
    if not following:
        return False
    return text_layout.cells(first.rstrip(" ")) + 1 + text_layout.cells(following[0]) > width


class ReasoningBlock(_Block):
    """A replaceable scrollback region retaining the provider's original text."""

    def __init__(self, owner: Scrollback, level: int) -> None:
        super().__init__()
        self.owner = owner
        self.level = level
        self.text = ""
        self.collapsed = False
        self.manual = False
        self.tokens: int | None = None
        self._cleaner = control_sequences.StreamCleaner()
        # The finished lines of `text` wrapped, kept between renders: a chunk
        # rewraps only the line still open. (width, length of text wrapped, rows)
        self._wrapped: tuple[int, int, str] = (0, 0, "")
        # The rows of the open line that more text cannot change, tabs
        # expanded: (columns of the line they hold, rows)
        self._open: tuple[int, str] = (0, "")
        # The form drawn last for each value of `collapsed`.
        self._forms: dict[bool, _Form] = {}

    def _body(self, width: int) -> str:
        """`text` word-wrapped to ``width``, reusing the rows wrapped before:
        a chunk rewraps only the last row of the open line."""
        done_width, done, rows = self._wrapped
        if done_width != width:
            done, rows = 0, ""
            self._open = (0, "")
        last = self.text.rfind("\n") + 1
        if last > done:
            rows += text_layout.wrap_words(self.text[done:last - 1], width) + "\n"
            done = last
            self._open = (0, "")
        self._wrapped = (width, done, rows)
        if done == len(self.text):
            return rows
        line = self.text[done:].expandtabs(text_layout.TAB)
        held, open_rows = self._open
        settled, start = settled_rows(line, held, width, whole=False)
        open_rows += "".join(row + "\n" for row in settled)
        self._open = (start, open_rows)
        return rows + open_rows + (line[start:].lstrip(" ") if start else line)

    def render(self, width: int | None = None) -> str:
        """Collapsed: `N tok reasoning` and the fold hint, the count the
        provider gave or none. Open: the same heading, then the text wrapped
        at word boundaries to the window."""
        return self.drawn(width).text

    def drawn(self, width: int | None = None) -> _Form:
        """What `render` shows, at ``width`` (the window's by default), drawn
        again only when what it shows it from has changed. Open at the level
        that folds it, its extra rows are all but the heading's first."""
        if self.level == 0:
            return _NOTHING
        width = text_layout.block_width() if width is None else width
        tokens = self.tokens if self.collapsed or self.level == 3 else None
        # The text only grows, so its length tells whether it changed.
        hint, variants, drawn_from = self.owner.fold_hints(self, self.collapsed)
        source = (len(self.text), self.tokens, drawn_from, width)
        form = self._forms.get(self.collapsed)
        if form is not None and form.source == source:
            return form
        count = msgs.REASONING_COUNT.body_runs(tokens=f"{tokens:,}") if tokens is not None else []
        drawn = self._heading(count, hint, variants, width)
        if not self.collapsed:
            body = self._body(width)
            drawn += grey(body + ("" if body.endswith("\n") else "\n"))
        form = _Form(_drawable(drawn), source)
        if not self.collapsed and self.text:
            folded_hint, folded_variants, _ = self.owner.fold_hints(self, True)
            folded_count = (msgs.REASONING_COUNT.body_runs(tokens=f"{self.tokens:,}")
                            if self.tokens is not None else [])
            folded = self._heading(folded_count, folded_hint, folded_variants, width)
            form.extra = form.rows - folded.count("\n")
        self._forms[self.collapsed] = form
        return form

    @staticmethod
    def _heading(count: list[fset.Run], hint: list[fset.Run], variants: list[list[fset.Run]], width: int) -> str:
        """`N tok reasoning` and the hint after it, in COLOR_REASONING,
        wrapped to ``width``, padded with empty rows to the rows the tallest
        of ``variants`` takes there."""
        def rows(shown: list[fset.Run]) -> list[str]:
            parts = [*count, *([("", " ")] if count else []), *msgs.REASONING_HEADING.body_runs(),
                     *([("", "  "), *shown] if shown else [])]
            return text_layout.drawn_rows(parts, width, "COLOR_REASONING")

        drawn = rows(hint)
        tallest = max((len(rows(variant)) for variant in variants), default=len(drawn))
        return "\n".join(drawn + [""] * (tallest - len(drawn))) + "\n"

    def append(self, text: str) -> None:
        # Model text is cleaned here, before anything measures or wraps it.
        self.text += self._cleaner.feed(text)
        self.owner._render_span(self, new_text=True)

    def answer_started(self) -> None:
        if self.level == 1 and not self.manual and not self.collapsed:
            self.collapsed = True
            self.owner._render_span(self)

    def finish(self, tokens: int | None = None) -> None:
        self.tokens = tokens
        self.text += self._cleaner.flush()  # the text of a string sequence never ended
        self.answer_started()
        self.owner._render_span(self)
