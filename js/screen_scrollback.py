"""The screen's scrollback: the blocks it holds, each drawn once and kept;
the answer and tool spans redrawn in place, the reasoning blocks and tool
exchanges that fold, and the control that lays out only the rows on screen.

A change costs work in the size of the block that changed, and a frame in
the rows it draws, however long the scrollback is: no whole text is joined,
split, copied or parsed for either. `Scrollback` keeps its blocks in order
and, for each, how many newlines the blocks up to it hold, so a row number
finds its block by bisection (`Scrollback.line`)."""

from __future__ import annotations

import itertools
import os
import re
from bisect import bisect_left
from collections.abc import Callable

from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import ANSI, StyleAndTextTuples, to_formatted_text
from prompt_toolkit.layout.controls import UIContent, UIControl

from . import control_sequences, fset, keys, messages as msgs, text_layout, tool_display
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
            fragments = self._lexed[line] = to_formatted_text(ANSI(line))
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
        # Counts every change to what it shows; the control's frame key.
        self.generation = 0
        # The reasoning_toggle key a collapsed block names; "" names none.
        self.toggle_key = msgs.describe_keys(keys.ACTION_BY_NAME["reasoning_toggle"].keys[0])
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

    def scroll(self, rows: int) -> None:
        """Move the cursor ``rows`` lines down (up when negative); at the last
        line it follows the tail again."""
        row = self.cursor_row() + rows
        if row >= self._newlines or not self._blocks:
            self._anchor = None
        else:
            ends = self._current_ends()
            row = max(0, row)
            index = bisect_left(ends, row)
            block = self._blocks[index]
            self._anchor = (block, row - (ends[index] - block.rows))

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
            if block.rows < excess or (block.rows == excess and block.shown.endswith("\n")):
                excess -= block.rows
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
            del blocks[:dropped]
            self._first += dropped
            if self._anchor is not None and self._anchor[0].seq < 0:
                self._anchor = (blocks[0], 0) if blocks else None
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
        self._anchor = None
        self._held.clear()
        self._done()

    def reasoning(self, level: int) -> ReasoningBlock:
        self.flush()
        block = ReasoningBlock(self, level)
        self._open(block)
        return block

    def _open(self, block: _Block) -> None:
        """Put ``block`` at the end as a span; text appended later starts a run after it."""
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

    def exchange_update(self, span: AnswerSpan, rendered: str, expanded: str | None = None) -> None:
        """Redraw an open exchange where it stands; it stays open. With
        ``expanded``, the whole form of what it holds so far, the
        reasoning_toggle key unfolds it already."""
        span.text = rendered
        if expanded is not None:
            span.expanded = expanded
        self._render_span(span)

    def exchange_close(self, span: AnswerSpan, rendered: str, expanded: str | None = None) -> None:
        """Replace an open exchange with its final text, where it stands.
        With ``expanded``, its whole form, the exchange stays folded with an
        expand hint, and the reasoning_toggle key unfolds and folds it."""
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

    def toggle_reasoning(self) -> bool:
        """Unfold every reasoning block and folded tool exchange, or fold them
        all back when none is folded."""
        blocks = [
            block for block in self._spans
            if (isinstance(block, ReasoningBlock) and block.level and block.text)
            or (isinstance(block, AnswerSpan) and block.expanded is not None)
        ]
        if not blocks:
            return False
        self.flush()
        collapse = not any(block.collapsed for block in blocks)
        width = text_layout.block_width()
        for block in blocks:
            block.manual = True
            block.collapsed = collapse
            self._redraw(block, width)
        self._done()
        return True


class AnswerSpan(_Block):
    """The live answer block, or a tool exchange: rendered text that is
    replaced until committed. A folded exchange keeps its whole form in
    `expanded` and shows `text` with an expand hint while `collapsed`. Each
    form is drawn once for what it shows and kept."""

    def __init__(self, owner: Scrollback | None = None) -> None:
        super().__init__()
        self.text = ""
        self.expanded: str | None = None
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
        key = self.owner.toggle_key if self.owner is not None else ""
        source = (self.text, self.expanded, key, width)
        form = self._forms.get(self.collapsed)
        if form is not None and form.source == source:
            return form
        extra = 0
        if self.expanded is None or not self.text.strip():
            drawn = self.text
        elif not self.collapsed:
            drawn = self.expanded
            extra = max(0, self.expanded.count("\n") - self.text.count("\n"))
        else:
            drawn = self._folded(key, width)
        form = self._forms[self.collapsed] = _Form(_drawable(drawn), source, extra)
        return form

    def _folded(self, key: str, width: int) -> str:
        if not key:
            return self.text
        first, sep, rest = self.text.partition("\n")
        hint = msgs.TOOL_EXPAND.body_runs(key=key)
        if text_layout.cells(first) + 2 + text_layout.cells(fset.to_plain(hint)) <= width and not _goes_on(first, rest, width):
            return f"{first}  {text_layout.drawn_rows(hint, width, 'COLOR_DIM')[0]}{sep}{rest}"
        # On rows of its own after the block, wrapped like any row, so a
        # header that wraps stays in one piece.
        rows = text_layout.drawn_rows(hint, max(width - 2, 1), "COLOR_DIM")
        body = self.text.rstrip("\n")
        return body + "".join(f"\n  {row}" for row in rows) + self.text[len(body):]


def _goes_on(first: str, rest: str, width: int) -> bool:
    """Whether the row after ``first`` may be ``first`` word-wrapped onto it:
    its first word would not have fit on ``first``, so a wrap could have put
    it there."""
    following = fset.plain(rest.partition("\n")[0]).removeprefix(tool_display.RAIL).split()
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
        """Collapsed: `N tok reasoning  KEY to expand`, the count the provider
        gave or none. Open: the same heading, then the text wrapped at word
        boundaries to the window."""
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
        source = (len(self.text), tokens, self.owner.toggle_key, width)
        form = self._forms.get(self.collapsed)
        if form is not None and form.source == source:
            return form
        count = msgs.REASONING_COUNT.body_runs(tokens=f"{tokens:,}") if tokens is not None else []
        if self.collapsed:
            hint = msgs.REASONING_EXPAND.body_runs(key=self.owner.toggle_key) if self.owner.toggle_key else []
            drawn = self._heading(count, hint, width)
        else:
            body = self._body(width)
            drawn = self._heading(count, [], width) + grey(body + ("" if body.endswith("\n") else "\n"))
        form = _Form(_drawable(drawn), source)
        if self.level == 1 and not self.collapsed:
            form.extra = max(0, form.rows - 1)
        self._forms[self.collapsed] = form
        return form

    @staticmethod
    def _heading(count: list[fset.Run], hint: list[fset.Run], width: int) -> str:
        """`N tok reasoning` and the hint after it, in COLOR_REASONING,
        wrapped to ``width``."""
        parts = [*count, *([("", " ")] if count else []), *msgs.REASONING_HEADING.body_runs(), *hint]
        return "\n".join(text_layout.drawn_rows(parts, width, "COLOR_REASONING")) + "\n"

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
