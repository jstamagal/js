"""Three-region screen for the async REPL: scrollback, status bar, input line.

Output never touches the input line because it is a different window. Every
`sys.stdout`/`sys.stderr` write during the REPL is marshalled onto the loop and
appended to the scrollback buffer; the input buffer is untouched.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import subprocess
import sys
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass

from prompt_toolkit.application import Application, get_app, run_in_terminal
from prompt_toolkit.application.current import set_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER, EditingMode
from prompt_toolkit.filters import (
    Condition,
    FilterOrBool,
    has_focus,
    is_searching,
    to_filter,
    vi_insert_mode,
    vi_mode,
    vi_navigation_mode,
)
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.key_binding import KeyBindings, KeyBindingsBase, KeyPress, merge_key_bindings
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.layout import (
    ConditionalContainer,
    DynamicContainer,
    Float,
    FloatContainer,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import MultiColumnCompletionsMenu
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.processors import HighlightIncrementalSearchProcessor
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.output import ColorDepth, DummyOutput
from prompt_toolkit.output.vt100 import _EscapeCodeCache
from prompt_toolkit.styles import DynamicStyle, default_ui_style, merge_styles
from prompt_toolkit.widgets import SearchToolbar

from . import (
    display,
    fset,
    keys,
    media_preview,
    messages as msgs,
    pastes,
    screen_scrollback,
    status_bar,
    text_layout,
)

# --- status bar ------------------------------------------------------------

# The scrollback that ``sys.stdout`` writes made in this context land in; None
# is the original conversation's. A subagent's window sets it for that
# subagent's task, so what it prints lands in its window.
writing_to: ContextVar[screen_scrollback.Scrollback | None] = ContextVar("js_screen_writing_to", default=None)


@contextlib.contextmanager
def writing(scrollback: screen_scrollback.Scrollback):
    """Send this context's ``sys.stdout`` writes to ``scrollback``."""
    token = writing_to.set(scrollback)
    try:
        yield
    finally:
        writing_to.reset(token)


class View:
    """One window: its number, its name ("" for none), its scrollback, what it
    shows (``owner``: None for the original conversation, else the object that opened it),
    whether it has output not yet seen (``active``), and the rows it asks for
    on a split screen (``height``; None shares the rows left over)."""

    def __init__(self, number: int, scrollback: screen_scrollback.Scrollback, owner=None) -> None:
        self.number = number
        self.name = ""
        self.scrollback = scrollback
        self.owner = owner
        self.active = False
        self.height: int | None = None
        self.window: Window | None = None
        self.label_window: Window | None = None
        self.layout_pending = False

    def rows(self) -> int | None:
        """The rows it filled at the last paint; None before its first."""
        info = self.window.render_info if self.window is not None else None
        return info.window_height if info is not None else None


def _pane_height(rows: int | None) -> Dimension:
    """Sized panes ask for their rows first. Unsized panes share what is left."""
    if rows:
        return Dimension(min=1, max=rows, preferred=rows)
    return Dimension(min=1, preferred=1)


class Windows:
    """ircII-style windows over the scrollback region. The main conversation
    starts in slot 1. ``open`` uses the lowest free positive number.
    ``visible`` lists the windows on screen, top to bottom; the rest
    are hidden and keep running. ``current`` is the visible window that
    lines, scroll keys and the status bar act on. Output to a window on
    screen asks for a redraw (``invalidate``); output to a hidden one marks
    it active until it is shown, and asks for one only to show the mark.
    ``WINDOW_MAX`` caps how many windows are open at once. ``parent_of``
    names the window of whatever started a window's owner, for `up`;
    ``left`` hears of each window that leaves the screen and stays open,
    ``closed`` of each window closed."""

    # Ctrl-W then a digit reaches windows 1 to 9; `/window N` and Ctrl-W g
    # reach any number.
    KEYED = 9

    def __init__(self) -> None:
        self._views: dict[int, View] = {}
        self.main: View | None = None
        self.visible: list[int] = []
        self.current = 1
        # The window that was current before this one, for `back`.
        self.previous: int | None = None
        self.invalidate: Callable[[], None] = lambda: None
        # The line under each window of a split screen.
        self.label: Callable[[View], str] = lambda view: f"[{view.number}] {view.name}"
        # The sixel pictures drawn on the terminal: the terminal's size, and
        # each picture's number and screen row and column (`place_sixels`).
        self.sixels_drawn: tuple[Size | None, frozenset[tuple[int, int, int]]] = (None, frozenset())
        # What killing a window stops besides closing it (`kill`).
        self.stop: Callable[[View], None] = lambda view: None
        # The number of the open window whose owner started this one's; None
        # when there is none open.
        self.parent_of: Callable[[View], int | None] = lambda view: None
        self.left: Callable[[View], None] = lambda view: None
        self.closed: Callable[[View], None] = lambda view: None

    @staticmethod
    def limit() -> int:
        return max(1, int(fset.setting_value("WINDOW_MAX")))

    def set_main(self, scrollback: screen_scrollback.Scrollback) -> None:
        """Window 1 shows ``scrollback``."""
        if self.main is None:
            self.main = self._views[1] = View(1, scrollback)
            self.visible = [1]
            scrollback.changed = functools.partial(self._changed, self._views[1])
            scrollback.on_screen = functools.partial(self._on_screen, self._views[1])

    def view(self, number: int | None = None) -> View | None:
        return self._views.get(self.current if number is None else number)

    def find(self, word: str) -> View | None:
        """The window ``word`` names: its number, else its name."""
        if word.isdigit():
            return self._views.get(int(word))
        return next((view for view in self._views.values() if view.name and view.name == word), None)

    def scrollback(self) -> screen_scrollback.Scrollback:
        """The scrollback of the current window."""
        return self._views[self.current].scrollback

    def numbers(self) -> list[int]:
        return sorted(self._views)

    def open(self, owner=None) -> View | None:
        """A new hidden window numbered with the lowest free positive number,
        its output marking it active; None when `WINDOW_MAX` are open."""
        if len(self._views) >= self.limit():
            return None
        view = View(self._free(), screen_scrollback.Scrollback(), owner)
        main = self.main
        view.scrollback.toggle_key = main.scrollback.toggle_key if main is not None else ""
        view.scrollback.choose_keys = main.scrollback.choose_keys if main is not None else ""
        view.scrollback.changed = functools.partial(self._changed, view)
        view.scrollback.on_screen = functools.partial(self._on_screen, view)
        self._views[view.number] = view
        self.invalidate()
        return view

    def _on_screen(self, view: View) -> bool:
        return view.number in self.visible and self._views.get(view.number) is view

    def _free(self) -> int:
        return next(n for n in range(1, len(self._views) + 2) if n not in self._views)

    def reopen(self, view: View) -> bool:
        """Open a closed window's ``view`` again, hidden, numbered with the
        lowest free positive number; False when `WINDOW_MAX` are open."""
        if len(self._views) >= self.limit():
            return False
        view.number, view.active = self._free(), False
        self._views[view.number] = view
        self.invalidate()
        return True

    def _leaving(self, before: list[int]) -> None:
        """Tell ``left`` of each window that was on screen in ``before``
        and is open but off screen now."""
        for number in before:
            view = self._views.get(number)
            if view is not None and number not in self.visible:
                self.left(view)

    def _changed(self, view: View) -> None:
        if self._views.get(view.number) is not view:
            return
        if view.number in self.visible:
            self.invalidate()
        elif not view.active:
            view.active = True
            self.invalidate()

    def _make_current(self, number: int) -> None:
        if number != self.current:
            self.previous = self.current
        self.current = number
        view = self._views[number]
        view.active = False
        self.invalidate()

    def switch(self, number: int) -> bool:
        """Make window ``number`` current: a hidden one takes the current
        window's place on screen. False when there is no such window."""
        if number not in self._views:
            return False
        before = list(self.visible)
        if number not in self.visible:
            self.visible[self.visible.index(self.current)] = number
        self._make_current(number)
        self._leaving(before)
        return True

    def show(self, number: int) -> bool:
        """Put window ``number`` on screen, under the current window, and make
        it current. False when there is no such window."""
        if number not in self._views:
            return False
        if number not in self.visible:
            self.visible.insert(self.visible.index(self.current) + 1, number)
        self._make_current(number)
        return True

    def swap(self, number: int) -> bool:
        """Trade places on screen with window ``number`` and make it current:
        a hidden one takes the current window's place and the current window
        is hidden; a visible one swaps rows with it. False when there is no
        such window."""
        if number not in self._views:
            return False
        if number in self.visible:
            here, there = self.visible.index(self.current), self.visible.index(number)
            self.visible[here], self.visible[there] = number, self.current
            self._make_current(number)
            return True
        return self.switch(number)

    def _hand_over(self, number: int) -> None:
        """Before window ``number`` leaves the screen, make another window
        current if it is the current one: the previous window when it is on
        screen, else the one above it, else the one below. When it is the
        only window on screen, the previous window (else the main window) takes its
        place."""
        if number != self.current:
            return
        rest = [n for n in self.visible if n != number]
        if self.previous in rest:
            self._make_current(self.previous)
        elif rest:
            self._make_current(rest[max(0, self.visible.index(number) - 1)])
        else:
            heir = self.previous if self.previous in self._views and self.previous != number else self.main.number
            self.visible = [heir, number]
            self._make_current(heir)

    def hide(self, number: int | None = None) -> bool:
        """Take window ``number`` (the current one without it) off the
        screen. False when it is not on screen or is the last one there."""
        number = self.current if number is None else number
        if number not in self.visible or len(self.visible) == 1:
            return False
        before = list(self.visible)
        self._hand_over(number)
        self.visible.remove(number)
        self.invalidate()
        self._leaving(before)
        return True

    def hide_others(self) -> None:
        """Leave only the current window on screen."""
        before, self.visible = self.visible, [self.current]
        self.invalidate()
        self._leaving(before)

    def close(self, number: int) -> View | None:
        """Close window ``number``; the main window stays. The view closed, or None
        when there was none to close."""
        if number not in self._views or self._views[number] is self.main:
            return None
        if number in self.visible:
            self._hand_over(number)
            self.visible.remove(number)
        if self.previous == number:
            self.previous = None
        view = self._views.pop(number)
        self.invalidate()
        self.closed(view)
        return view

    def kill(self, number: int) -> View | None:
        """Stop what runs in window ``number`` (`stop`) and close it; the main window
        stays. The view killed, or None when there was none to kill."""
        view = self._views.get(number)
        if view is None or view is self.main:
            return None
        self.stop(view)
        return self.close(number)

    def focus_next(self) -> None:
        """Focus the next visible pane in screen order, wrapping to the top."""
        self._make_current(self.visible[(self.visible.index(self.current) + 1) % len(self.visible)])

    def cycle(self, step: int) -> int:
        """Make the window ``step`` places on in number order current (wrapping),
        as `switch` does; the number it made current."""
        numbers = self.numbers()
        number = numbers[(numbers.index(self.current) + step) % len(numbers)]
        self.switch(number)
        return number

    def next_active(self) -> int | None:
        """The first hidden window with output not yet seen after the
        current one in number order, wrapping; None when there is none."""
        active = self.activity()
        if not active:
            return None
        return next((n for n in active if n > self.current), active[0])

    def up(self) -> bool:
        """Make the window whose owner started the current one's current, as
        `switch` does. False when it has none open."""
        view = self._views.get(self.current)
        parent = self.parent_of(view) if view is not None and view is not self.main else None
        return parent is not None and self.switch(parent)

    def renumber(self, number: int) -> bool:
        """Give the current window ``number``, trading numbers with the
        window that has it. False for a nonpositive number."""
        old = self.current
        if number < 1:
            return False
        if number == old:
            return True
        other = self._views.pop(number, None)
        view = self._views.pop(old)
        view.number = number
        self._views[number] = view
        if other is not None:
            other.number = old
            self._views[old] = other
        swap = {old: number, number: old} if other is not None else {old: number}
        self.visible = [swap.get(n, n) for n in self.visible]
        self.previous = swap.get(self.previous, self.previous) if self.previous is not None else None
        self.current = number
        self.invalidate()
        return True

    def move(self, step: int) -> None:
        """Move the current window ``step`` rows of windows down the screen
        (up when negative), stopping at the top and bottom."""
        here = self.visible.index(self.current)
        there = max(0, min(len(self.visible) - 1, here + step))
        self.visible.insert(there, self.visible.pop(here))
        self.invalidate()

    def resize(self, rows: int | None = None, *, by: int = 0) -> None:
        """Ask for ``rows`` rows for the current window, or ``by`` more than it
        has now; at least one. None with no ``by`` shares the rows again."""
        view = self._views[self.current]
        if rows is None and not by:
            view.height = None
        else:
            base = rows if rows is not None else (view.height or view.rows() or 1)
            view.height = max(1, base + by)
        self.invalidate()

    def balance(self) -> None:
        """Share the rows evenly among the windows on screen."""
        for number in self.visible:
            self._views[number].height = None
        self.invalidate()

    def activity(self) -> list[int]:
        """The hidden windows with output not yet seen, in number order."""
        return [n for n in self.numbers() if self._views[n].active and n not in self.visible]

    def below(self) -> bool:
        """Whether output has landed under the current window's view since it
        last followed the tail, and its last line was not on screen at the
        last paint."""
        view = self._views[self.current]
        scrollback = view.scrollback
        if scrollback.following() or not scrollback.below:
            return False
        info = view.window.render_info if view.window is not None else None
        lines = info.displayed_lines if info is not None else None
        return not lines or lines[-1] < scrollback.line_count - 1

    def page(self) -> int:
        """Rows a scroll key moves the current window: its height less two."""
        rows = self._views[self.current].rows()
        return max(1, (rows or 3) - 2)

    # --- the screen's view of a scrollback: scrolling and folds ---------

    def shown_lines(self, view: View) -> tuple[int, int] | None:
        """The first and last visible scrollback line, if the view has been painted."""
        window = view.window
        info = window.render_info if window is not None else None
        if info is None or not self._on_screen(view):
            return None
        pending = view.layout_pending
        if pending:
            # A second key may arrive before the redraw. Lay out just this
            # window in memory using the same wrapping as the terminal paint.
            position = WritePosition(0, 0, info.window_width, info.window_height)
            window.write_to_screen(Screen(), MouseHandlers(), position, "", False, None)
            info = window.render_info
            view.layout_pending = False
        lines = info.displayed_lines
        if not lines:
            return None
        top, bottom = lines[0], lines[-1]
        if pending:
            view.scrollback.mark_on_screen(top, bottom)
        return top, bottom

    def scroll(self, rows: int) -> None:
        """Move the current window's view ``rows`` lines down (up when negative)."""
        view = self._views[self.current]
        view.scrollback.scroll(rows, *(self.shown_lines(view) or (None, None)))
        view.layout_pending = True

    def mark_folds(self) -> None:
        """Place the fold mark of each window on screen for the lines it
        shows (`Scrollback.mark_on_screen`)."""
        for number in self.visible:
            view = self._views.get(number)
            if view is None:
                continue
            view.layout_pending = False
            shown = self.shown_lines(view)
            if shown is not None:
                view.scrollback.mark_on_screen(*shown)

    def _sixels_shown(self) -> set[tuple[int, int, int]]:
        """Each sixel picture a window on screen shows whole: its number and
        the screen row and column of its first cell."""
        shown: set[tuple[int, int, int]] = set()
        for number in self.visible:
            view = self._views.get(number)
            window = view.window if view is not None else None
            info = window.render_info if window is not None else None
            if info is None:
                continue
            # The rows as the window's ScrollbackControl parsed them for this frame.
            lex = window.content._fragments
            cells: dict[int, dict[int, tuple[int, int]]] = {}
            for line in dict.fromkeys(info.displayed_lines):
                for picture, row, column in media_preview.sixel_marks(lex(view.scrollback.line(line))):
                    where = info._rowcol_to_yx.get((line, column))
                    if where is not None:
                        cells.setdefault(picture, {})[row] = where
            for picture, rows in cells.items():
                top = rows.get(0)
                if top is not None and all(rows.get(row) == (top[0] + row, top[1])
                                           for row in range(media_preview.sixel_rows(picture))):
                    shown.add((picture, *top))
        return shown

    def place_sixels(self, app: Application, erased: bool) -> None:
        """Draw each sixel picture a window on screen shows whole over its
        blank rows (`media_preview.sixel_marks`), when it was not drawn there
        already. ``erased``: the frame drawn was drawn on a clean screen. The
        frame that moves a picture writes over the cells it was drawn on,
        which takes it off the terminal."""
        if not media_preview.has_sixels():
            return
        size = app.output.get_size()
        before, drawn = self.sixels_drawn
        if erased or before != size:
            drawn = frozenset()
        shown = frozenset(self._sixels_shown())
        new = shown - drawn
        if new:
            out = app.output
            for picture, row, column in sorted(new):
                out.write_raw(f"\x1b7\x1b[{row + 1};{column + 1}H{media_preview.sixel(picture)}\x1b8")
            out.flush()
        self.sixels_drawn = (size, shown)

    def fold_toggle(self) -> bool:
        """Unfold or fold the marked block of the current window, its first
        row kept on the screen row it was on. False when nothing there folds."""
        view = self._views[self.current]
        shown = self.shown_lines(view)
        block = view.scrollback.fold_target(*(shown or (None, None)))
        if block is None:
            return False
        row = self._row_of(view, block)
        view.scrollback.toggle(block)
        self._keep(view, block, row)
        view.layout_pending = True
        return True

    def fold_step(self, step: int) -> bool:
        """Move the current window's fold mark ``step`` blocks down (up when
        negative) among those on screen. False when none there folds."""
        view = self._views[self.current]
        return view.scrollback.step_mark(step, *(self.shown_lines(view) or (None, None)))

    def fold_all(self, collapse: bool | None = None) -> bool:
        """`Scrollback.toggle_all` on the current window, the marked block's
        first row kept on the screen row it was on, or the top line kept
        when the scrolled view shows no fold. False when nothing folds."""
        view = self._views[self.current]
        shown = self.shown_lines(view)
        block = view.scrollback.marked
        row = self._row_of(view, block) if block is not None else None
        anchor = (view.scrollback.line_anchor(shown[0])
                  if row is None and shown is not None and not view.scrollback.following() else None)
        if not view.scrollback.toggle_all(collapse):
            return False
        if row is not None:
            self._keep(view, block, row)
        elif anchor is not None:
            self._show_from(view, view.scrollback.anchored_line(anchor))
        view.layout_pending = True
        return True

    def _row_of(self, view: View, block) -> int | None:
        """The screen row ``block``'s first line was on at the last paint: 0
        when it starts above the screen, None when it is not on screen."""
        shown = self.shown_lines(view)
        start = view.scrollback.first_line(block)
        if shown is None or start is None or start > shown[1]:
            return None
        if start < shown[0]:
            return 0 if block in view.scrollback.folds_on_screen(*shown) else None
        return view.window.render_info.input_line_to_visible_line.get(start)

    def _keep(self, view: View, block, row: int | None) -> None:
        """Scroll ``view`` so ``block``'s first line is on screen row ``row``,
        the cursor on the last line that fits under it; the view follows
        the tail when that is the last line. Nothing when ``row`` is None."""
        if row is None:
            return
        start = view.scrollback.first_line(block)
        if start is None:
            return
        rows = self._line_height(view.window)
        top, above = start, 0
        while top > 0 and above + rows(top - 1) <= row:
            above += rows(top - 1)
            top -= 1
        self._show_from(view, top)

    @staticmethod
    def _line_height(window: Window) -> Callable[[int], int]:
        info = window.render_info
        width = info.window_width
        content = window.content.create_content(width, info.window_height)
        return lambda line: content.get_height_for_line(line, width, window.get_line_prefix)

    def _show_from(self, view: View, top: int, height: int | None = None) -> None:
        """Show a page from ``top``, with the cursor on its last full line;
        ``height`` is the window's rows when the next frame gives it others."""
        window = view.window
        height = window.render_info.window_height if height is None else height
        rows = self._line_height(window)
        window.vertical_scroll, window.vertical_scroll_2 = top, 0
        line, used, last = top, 0, view.scrollback.line_count - 1
        while line <= last and used + rows(line) <= height:
            used += rows(line)
            line += 1
        view.scrollback.hold(max(top, line - 1))

    def keep_bottom(self, rows: int) -> None:
        """``rows`` rows are taken from the top of the scrollback region (given
        back when negative), as the board panel above it grows: the window on
        screen keeps each line on its screen row, the top ones going under the
        panel. A window that follows the tail keeps its bottom anyway; with
        more than one window on screen, which one gives up the rows is the
        layout's, and nothing is moved."""
        views = [self._views[n] for n in self.visible if n in self._views] or [self.main]
        if len(views) != 1 or not rows:
            return
        view = views[0]
        window = view.window
        info = window.render_info if window is not None else None
        if info is None or not info.displayed_lines or view.scrollback.following():
            return
        line_rows = self._line_height(window)
        top, moved, last = info.displayed_lines[0], 0, view.scrollback.line_count - 1
        if rows > 0:
            while moved < rows and top < last:
                moved += line_rows(top)
                top += 1
        else:
            while moved < -rows and top > 0:
                top -= 1
                moved += line_rows(top)
        self._show_from(view, top, max(1, info.window_height - rows))

    def container(self, make: Callable[[screen_scrollback.Scrollback], Window]) -> DynamicContainer:
        """The scrollback region: the windows on screen stacked top to bottom,
        each over a line naming it when there is more than one, each view
        keeping its own prompt_toolkit Window (and so its own scroll
        position). Only the windows drawn read rows of their scrollback."""
        def pane(view: View, *, split: bool = True) -> Window:
            if view.window is None:
                view.window = make(view.scrollback)
            view.window.height = _pane_height(view.height if split else None)
            return view.window

        def label(view: View) -> Window:
            if view.label_window is None:
                def text():
                    try:
                        return ANSI(self.label(view))
                    except Exception:  # noqa: BLE001 - a label must never take the screen down
                        return f"[{view.number}]"
                view.label_window = Window(FormattedTextControl(text), height=1, style="class:status")
            return view.label_window

        def current() -> HSplit | Window:
            views = [self._views[n] for n in self.visible if n in self._views] or [self.main]
            if len(views) == 1:
                return pane(views[0], split=False)
            rows = get_app().output.get_size().rows
            # Leave room for the input, status and an auxiliary line on short terminals.
            if rows < len(views) + 3:
                return pane(self._views[self.current], split=False)
            if rows < 2 * len(views) + 3:
                return HSplit([pane(view) for view in views])
            parts = []
            for view in views:
                parts += [pane(view), label(view)]
            return HSplit(parts)

        return DynamicContainer(current)


# The writers below change a scrollback on the loop and ask for no redraw:
# the scrollback's window does that when it is on screen (`Windows`).


class ScreenReasoningDisplay:
    """Schedule reasoning and ordinary stdout writes on the same loop queue."""

    def __init__(self, loop, scrollback: screen_scrollback.Scrollback, level: int) -> None:
        self._loop, self._scrollback = loop, scrollback
        self._level = level
        self._block: screen_scrollback.ReasoningBlock | None = None

    def _apply(self, method: str, *args) -> None:
        if self._block is None:
            self._block = self._scrollback.reasoning(self._level)
        getattr(self._block, method)(*args)

    def append(self, text: str) -> None:
        self._loop.call_soon_threadsafe(self._apply, "append", text)

    def answer_started(self) -> None:
        self._loop.call_soon_threadsafe(self._apply, "answer_started")

    def finish(self, tokens: int | None = None) -> None:
        self._loop.call_soon_threadsafe(self._apply, "finish", tokens)


class ScreenLive:
    """`display.LiveSurface` over the scrollback. Calls are queued on the loop
    in the same order as ordinary stdout writes."""

    def __init__(self, loop, scrollback: screen_scrollback.Scrollback, app: Application) -> None:
        self._loop, self._scrollback, self._app = loop, scrollback, app

    def width(self) -> int:
        try:
            return max(20, self._app.output.get_size().columns - 1)
        except Exception:  # noqa: BLE001 - output not attached yet
            return 79

    def _apply(self, method: str, rendered: str) -> None:
        getattr(self._scrollback, method)(rendered)

    def shown(self) -> bool:
        return self._scrollback.on_screen()

    def update(self, rendered: str) -> None:
        self._loop.call_soon_threadsafe(self._apply, "answer_update", rendered)

    def commit(self, rendered: str) -> None:
        self._loop.call_soon_threadsafe(self._apply, "answer_commit", rendered)


def reply_display(loop, scrollback: screen_scrollback.Scrollback, app: Application, markdown: bool,
                  write: Callable[[str], object], flush: Callable[[], None]) -> display.Display:
    """The Display one streamed reply draws in ``scrollback`` with: rendered
    Markdown on a `ScreenLive` when ``markdown``, else the text through
    ``write``. From now until its `end`, notices for ``scrollback`` wait
    (`Scrollback.notice`). Its calls are queued on the loop in the same order
    as ordinary stdout writes; the notices a reply's end lets through ask for
    their own redraw (`Scrollback.changed`)."""
    loop.call_soon_threadsafe(scrollback.reply_open)
    return display.Display(write, live=ScreenLive(loop, scrollback, app) if markdown else None, flush=flush,
                           on_end=lambda: loop.call_soon_threadsafe(scrollback.reply_close))


class ScreenExchange:
    """One tool exchange on the scrollback: drawn when the call starts,
    redrawn in place while it runs, and replaced by the finished exchange when
    it ends. Calls are queued on the loop in the same order as ordinary stdout
    writes."""

    def __init__(self, loop, scrollback: screen_scrollback.Scrollback) -> None:
        self._loop, self._scrollback = loop, scrollback
        self._span: screen_scrollback.AnswerSpan | None = None

    def _open(self, rendered: str) -> None:
        self._span = self._scrollback.exchange_open(rendered)

    def _close(self, rendered: str, expanded: str | None) -> None:
        if self._span is None:
            self._span = self._scrollback.exchange_open(rendered)
        self._scrollback.exchange_close(self._span, rendered, expanded)

    def _update(self, rendered: str, expanded: str | None) -> None:
        if self._span is not None:
            self._scrollback.exchange_update(self._span, rendered, expanded)

    def open(self, rendered: str) -> None:
        self._loop.call_soon_threadsafe(self._open, rendered)

    def update(self, rendered: str, expanded: str | None = None) -> None:
        """Redraw the running exchange; ``expanded`` is the whole form of the
        calls in it that have returned."""
        self._loop.call_soon_threadsafe(self._update, rendered, expanded)

    def close(self, rendered: str, expanded: str | None = None) -> None:
        """Finish the exchange; ``expanded`` is its whole form when ``rendered``
        is folded."""
        self._loop.call_soon_threadsafe(self._close, rendered, expanded)


class _ScreenStdout:
    """`sys.stdout` for the life of the app. Writes from executor threads are
    marshalled onto the loop; the app repaints on its own schedule."""

    def __init__(self, loop: asyncio.AbstractEventLoop, scrollback: screen_scrollback.Scrollback, real) -> None:
        self._loop = loop
        self._scrollback = scrollback
        self._real = real
        self.encoding = getattr(real, "encoding", "utf-8")

    def _target(self) -> screen_scrollback.Scrollback:
        return writing_to.get() or self._scrollback

    def write(self, s: str) -> int:
        self._loop.call_soon_threadsafe(self._target().append, s)
        return len(s)

    def flush(self) -> None:
        self._loop.call_soon_threadsafe(self._target().flush)

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._real.fileno()

    def write_folded(self, folded: str, whole: str) -> None:
        """A block shown as ``folded`` that the fold keys unfold to
        ``whole``, as a folded tool row is."""
        self._loop.call_soon_threadsafe(self._fold, self._target(), folded, whole)

    def _fold(self, scrollback: screen_scrollback.Scrollback, folded: str, whole: str) -> None:
        span = scrollback.exchange_open(folded)
        scrollback.exchange_close(span, folded, whole)

    def write_notice(self, text: str) -> None:
        """A notice line, held while a reply streams in its window
        (`Scrollback.notice`)."""
        self._loop.call_soon_threadsafe(self._target().notice, text)


def drawing_into(telemetry, loop, scrollback: screen_scrollback.Scrollback, app):
    """``telemetry`` with its answer, reasoning and tool exchanges drawn in
    ``scrollback``, as a window other than the main one draws them."""
    out = _ScreenStdout(loop, scrollback, sys.__stdout__)
    telemetry.reasoning_factory = lambda level: ScreenReasoningDisplay(loop, scrollback, level)
    telemetry.display_factory = lambda markdown: reply_display(loop, scrollback, app, markdown, out.write, out.flush)
    telemetry.exchange_factory = lambda: ScreenExchange(loop, scrollback)
    return telemetry


class InputEditor:
    """The input line as a buffer the `:` ex line acts on."""

    def __init__(self, buffer: Buffer, submit: Callable[[], Coroutine]) -> None:
        self._buffer = buffer
        self.submit = submit

    @property
    def text(self) -> str:
        return self._buffer.text

    @text.setter
    def text(self, value: str) -> None:
        self._buffer.set_document(Document(value, len(value)), bypass_readonly=True)

    def insert(self, text: str) -> None:
        self._buffer.insert_text(text)

    @staticmethod
    async def run(argv: list[str]) -> int:
        """Run a program on the real terminal, the screen suspended until it
        exits; its exit status."""
        return await run_in_terminal(lambda: subprocess.call(argv), in_executor=True)


@dataclass(frozen=True)
class Handler:
    """What an action runs, and where: prompt_toolkit's handler, filter and eager flag."""

    fn: Callable
    filter: FilterOrBool = True
    eager: bool = False


def bind_actions(kb: KeyBindings, keymap: keys.Keymap, handlers: dict[str, Handler]) -> None:
    """Add each key sequence ``keymap`` gives an action to ``kb``, running that
    action's handler. Every action in ``keymap`` has one in ``handlers``."""
    for name, sequences in keymap.items():
        handler = handlers[name]
        for sequence in sequences:
            active = handler.filter
            # Escape leaves vi insert mode before an Alt sequence can complete.
            if name.startswith("fold_") and len(sequence) > 1 and sequence[0] == "escape":
                active = to_filter(active) & ~vi_insert_mode
            kb.add(*sequence, filter=active, eager=handler.eager)(handler.fn)


def build_app(
    *,
    prompt: str | Callable[[], str],
    history,
    completer,
    on_line: Callable[[str], Coroutine],
    on_interrupt: Callable[[], bool | None],
    on_eof: Callable[[], Awaitable | None],
    turn_active: Callable[[], bool] = lambda: False,
    status: Callable[[int], str] = lambda width: "",
    topbar: Callable[[int], str | None] | None = None,
    status_colours: Callable[[], str] = status_bar.status_style,
    editing_mode: Callable[[], str] = lambda: "emacs",
    on_ex: Callable[[str, InputEditor], Coroutine] | None = None,
    key_bindings: KeyBindingsBase | None = None,
    keymap: keys.Keymap | None = None,
    echo: Callable[[str], bool] = lambda line: True,
    quits: Callable[[str], bool] = lambda line: False,
    running: Callable[[], bool] = lambda: True,
    user_line: Callable[[str], str] | None = None,
    layout_factory: Callable[[Layout], Layout] | None = None,
    application_factory: Callable | None = None,
    complete_while_typing: bool = False,
    complete_tab: Callable | None = None,
    handler_factory: Callable[[dict[str, Handler]], dict[str, Handler]] | None = None,
    windows: Windows | None = None,
    agents=None,
    board=None,
) -> tuple[Application, screen_scrollback.Scrollback]:
    """`status(width)` renders the bar; `topbar(width)`, when given, renders
    the bar across the top in the same style (None from it hides that bar);
    `status_colours()` is their style, read on
    every repaint so a changed setting shows on the next invalidate. In vi mode
    the input is a multi-line buffer: Enter is a newline and `:` in normal mode
    opens the ex line, whose text goes to ``on_ex``. ``keymap`` names the keys
    of each action (`js.keys`); None is the defaults. The history_search key
    opens a reverse incremental search over ``history``. ``key_bindings`` are
    added after the screen's own and win a shared key. ``on_eof`` quits: it
    ends the app with `app.exit()`, and an awaitable it returns runs as the
    key's handler. The interrupt key calls ``on_interrupt``; when that returns
    false (no turn to cancel), the key clears an input line with text and
    arms the exit, and on an empty line a press within `EXIT_ARM_TIMEOUT` of
    the last one quits, else arms. The eof key quits at an empty line,
    deletes the character under the cursor inside a line, and at the end of
    a line with text arms the exit, quitting on a second press within the
    same window. While an exit is armed a row under the input says so. A
    sent line's paste markers (`js.pastes`) are expanded before ``on_line`` gets it; the
    scrollback echoes the line as typed when ``echo`` of the expanded line is true.
    Sent lines are handled one at a time, in the order typed: a line waits,
    not yet echoed, until ``on_line`` has returned for the one before it, so
    what follows `/window 2` goes to window 2. A line ``quits`` is true of
    does not wait, and a line whose turn comes while that one is handled, or
    once ``running()`` is false, is dropped.
    ``windows`` holds the scrollback region's windows (`Windows`); the
    returned scrollback is the original conversation's. The window_N keys show window N, and
    the scroll keys, the fold keys and echo act on the window on screen;
    the mark of each window on screen follows each frame (`Windows.mark_folds`).
    window_list and window_keys send `/window` and `/window keys` to
    ``on_line``, so their output lands in the window on screen; window_goto
    starts `/window ` on the input line, a line typed there kept in the
    history. ``agents`` (`js.agents_view.AgentsView`) is the agents pane
    above the status bar, shown while ``agents.shown``; the agents key brings
    it up and moves the focus between it and the input line. While a pane
    (`KeysPane`) has the focus the status bar shows its keys instead, and a
    pane a sent line's handler gave the focus keeps it once the line is done.
    ``board`` (`js.board_panel.BoardPanel`) is the board panel pinned at the
    top of the screen, shown while it has a message to show."""
    scrollback = screen_scrollback.Scrollback()
    windows = Windows() if windows is None else windows
    windows.set_main(scrollback)
    input_buffer = Buffer(
        name=DEFAULT_BUFFER,  # the buffer js.pastes collapses large pastes in
        history=history,
        completer=completer,
        complete_while_typing=complete_while_typing,
        enable_history_search=True,
        multiline=vi_mode,
    )
    ex_buffer = Buffer(multiline=False)
    search_toolbar = SearchToolbar(ignore_case=True)
    kb = KeyBindings()
    # The focusable panes that put their keys on the status bar.
    panes: list[KeysPane] = []

    # Held while a sent line is handled; the lines after it wait here in order.
    handling = asyncio.Lock()
    # The quitting lines being handled: `/quit` takes a while to end the
    # session when it saves a note or a command still runs.
    quitting: list[str] = []

    def take_line() -> str:
        line = input_buffer.text
        input_buffer.append_to_history()
        input_buffer.reset()
        return line

    async def send(line: str) -> None:
        sent = pastes.expand(line).strip()
        if not sent:
            await handle(line, sent)
        elif quits(sent):
            quitting.append(sent)
            try:
                await handle(line, sent)
            finally:
                quitting.remove(sent)
        else:
            async with handling:
                if running() and not quitting:
                    await handle(line, sent)

    async def handle(line: str, sent: str) -> None:
        windows.scrollback().line_sent()
        if sent and echo(sent):
            windows.scrollback().append((display.user_line if user_line is None else user_line)(line))
        for pane in panes:
            pane.asked = False
        await on_line(sent)
        # A pane the line gave the focus (`/agents`) keeps it, whatever ran
        # after the command asked for it.
        for pane in panes:
            if pane.asked and pane.shown():
                pane.asked = False
                get_app().layout.focus(pane.window)
                get_app().invalidate()

    editor = InputEditor(input_buffer, lambda: send(take_line()))

    def _enter(event) -> Coroutine:
        # The line is taken as the key is read: the keys after it may already
        # be in, and the coroutine runs only once they have been.
        return send(take_line())

    def _ex_open(event) -> None:
        event.app.layout.focus(ex_buffer)
        event.app.vi_state.input_mode = InputMode.INSERT

    def _ex_close(app) -> str:
        text = ex_buffer.text
        ex_buffer.reset()
        app.layout.focus(input_buffer)
        app.vi_state.input_mode = InputMode.NAVIGATION
        return text

    async def _ex_run(event) -> None:
        text = _ex_close(event.app).strip()
        if text and on_ex is not None:
            await on_ex(text, editor)

    def _ex_cancel(event) -> None:
        _ex_close(event.app)

    # The action whose next press quits, and the loop time its window closes;
    # empty when no exit is armed. While it is set, the hint row shows.
    armed: dict = {}

    def _expire(until: float) -> None:
        if armed.get("until") == until:
            armed.clear()
            get_app().invalidate()

    def _arm(action: str) -> None:
        loop = asyncio.get_running_loop()
        until = loop.time() + float(fset.setting_value("EXIT_ARM_TIMEOUT"))
        armed.update(action=action, until=until)
        loop.call_at(until, _expire, until)

    def _arm_or_quit(action: str):
        armed_now = armed.get("action") == action and asyncio.get_running_loop().time() < armed["until"]
        if armed_now:
            armed.clear()
            return on_eof()
        _arm(action)
        return None

    def _ctrl_c(event):
        if on_interrupt():
            armed.clear()
            return None
        if event.current_buffer is ex_buffer:
            armed.clear()
            _ex_close(event.app)
            return None
        if input_buffer.text:
            input_buffer.reset()
            _arm("interrupt")
            return None
        return _arm_or_quit("interrupt")

    def _cancel_turn(event):
        if turn_active() and on_interrupt():
            armed.clear()

    def _ctrl_d(event):
        if event.current_buffer is ex_buffer:
            ex_buffer.delete()
            return None
        if not input_buffer.text:
            return on_eof()
        if input_buffer.document.is_cursor_at_the_end:
            return _arm_or_quit("eof")
        input_buffer.delete()
        return None

    def _exit_hint():
        sequences = keymap.get(armed.get("action", ""), ())
        key = msgs.describe_keys(sequences[0]) if sequences else ""
        return ANSI(msgs.EXIT_ARMED.body(key=key))

    def _fold(act: Callable[[], bool]):
        def handler(event) -> None:
            if act():
                event.app.invalidate()
        return handler

    def _switch(number: int):
        def handler(event) -> None:
            if windows.switch(number):
                event.app.invalidate()
        return handler

    def _window(act: Callable[[], object]):
        def handler(event) -> None:
            act()
            event.app.invalidate()
        return handler

    def _window_command(line: str):
        async def handler(event) -> None:
            await on_line(line)
            event.app.invalidate()
        return handler

    def _window_goto(event) -> None:
        if input_buffer.text.strip():
            input_buffer.append_to_history()
        text = "/window "
        input_buffer.set_document(Document(text, len(text)), bypass_readonly=True)
        event.app.layout.focus(input_buffer)
        event.app.vi_state.input_mode = InputMode.INSERT

    def _window_active() -> None:
        number = windows.next_active()
        if number is not None:
            windows.switch(number)

    def _tab(event) -> None:
        if complete_tab is not None:
            complete_tab(event)
            return
        # The first Tab fills in what every match shares and lists them all;
        # each Tab after that selects the next one.
        b = event.current_buffer
        if b.complete_state:
            b.complete_next()
        else:
            b.start_completion(insert_common_part=True)

    keymap = keymap if keymap is not None else keys.default_keymap()
    handlers = {
        "submit": Handler(_enter, has_focus(input_buffer) & ~vi_mode),
        "history_search": Handler(keys.history_search, has_focus(input_buffer) | is_searching),
        "ex_open": Handler(_ex_open, has_focus(input_buffer) & vi_navigation_mode),
        "ex_run": Handler(_ex_run, has_focus(ex_buffer)),
        "ex_cancel": Handler(_ex_cancel, has_focus(ex_buffer), eager=True),
        "interrupt": Handler(_ctrl_c),
        "cancel_turn": Handler(
            _cancel_turn,
            has_focus(input_buffer) & ~is_searching & ~vi_insert_mode
            & Condition(lambda: turn_active() and input_buffer.complete_state is None),
        ),
        "eof": Handler(_ctrl_d),
        "suspend": Handler(lambda event: event.app.suspend_to_background()),
        "fold_toggle": Handler(_fold(windows.fold_toggle)),
        "fold_previous": Handler(_fold(lambda: windows.fold_step(-1))),
        "fold_next": Handler(_fold(lambda: windows.fold_step(1))),
        "fold_all": Handler(_fold(windows.fold_all)),
        "redraw": Handler(lambda event: event.app.renderer.clear()),
        "scroll_up": Handler(lambda event: windows.scroll(-windows.page())),
        "scroll_down": Handler(lambda event: windows.scroll(windows.page())),
        "complete": Handler(_tab),
        **{f"window_{n}": Handler(_switch(n)) for n in range(1, Windows.KEYED + 1)},
        "window_focus_next": Handler(_window(windows.focus_next), Condition(lambda: len(windows.visible) > 1)),
        "window_next": Handler(_window(lambda: windows.cycle(1))),
        "window_previous": Handler(_window(lambda: windows.cycle(-1))),
        "window_back": Handler(_window(lambda: windows.previous is not None and windows.switch(windows.previous))),
        "window_active": Handler(_window(_window_active)),
        "window_up": Handler(_window(windows.up)),
        "window_goto": Handler(_window_goto),
        "window_list": Handler(_window_command("/window")),
        "window_keys": Handler(_window_command("/window keys")),
        "window_hide": Handler(_window(windows.hide)),
        "window_kill": Handler(_window(lambda: windows.kill(windows.current))),
        # Without an agents pane the agents key does nothing.
        "agents": Handler(lambda event: None),
    }
    agents_pane = (_agents_pane(agents, input_buffer, handlers, panes, lambda: frame["pane"])
                   if agents is not None else None)
    bind_actions(kb, keymap, handlers if handler_factory is None else handler_factory(handlers))
    scrollback.toggle_key, scrollback.choose_keys = screen_scrollback.fold_key_names(keymap)

    def _status_text():
        try:
            columns = get_app().output.get_size().columns
            focused = next((pane for pane in panes if get_app().layout.has_focus(pane.window)), None)
            if focused is not None:
                # The pane's keys stand in for the bar while it has the focus.
                return _cut_cells(focused.keys(columns), columns)
            return ANSI(status_bar.accent_clock(status(columns)))
        except Exception:  # noqa: BLE001 — the bar must never take the screen down
            return " "

    def _topbar_text():
        try:
            columns = get_app().output.get_size().columns
            line = topbar(columns) if topbar is not None else None
            return ANSI(status_bar.accent_clock(line)) if line else " "
        except Exception:  # noqa: BLE001 — the bar must never take the screen down
            return " "

    def _topbar_shown() -> bool:
        try:
            return topbar is not None and status_bar.topbar_format() is not None
        except Exception:  # noqa: BLE001
            return False

    # The bar's style sheet and the screen's own style, resolved from the
    # colour settings once a frame (`_before_render`); prompt_toolkit asks
    # for them two or three times while it draws one.
    frame: dict = {}

    def _resolve_colours() -> None:
        try:
            colours = status_colours()
        except Exception:  # noqa: BLE001
            colours = ""
        frame["sheet"] = status_bar.status_style_sheet(colours)
        frame["screen"] = status_bar.screen_style()
        frame["pane"] = status_bar.pane_style()
        frame["board"] = status_bar.board_style()

    _resolve_colours()

    def _input_height() -> Dimension:
        try:
            rows = get_app().output.get_size().rows
        except Exception:  # noqa: BLE001 - output not attached yet
            rows = 24
        return Dimension(min=1, max=max(10, rows // 2))

    def _prompt() -> str:
        return prompt() if callable(prompt) else prompt

    layout = Layout(
        FloatContainer(
            HSplit([
                ConditionalContainer(
                    Window(FormattedTextControl(_topbar_text), height=1, style="class:status"),
                    filter=Condition(_topbar_shown),
                ),
                *([_board_panel(board, lambda: frame["board"])] if board is not None else []),
                windows.container(lambda shown: Window(screen_scrollback.ScrollbackControl(shown), wrap_lines=True)),
                *([agents_pane] if agents_pane is not None else []),
                Window(FormattedTextControl(_status_text), height=1, style="class:status"),
                Window(BufferControl(buffer=input_buffer,
                                     input_processors=[HighlightIncrementalSearchProcessor()],
                                     search_buffer_control=search_toolbar.control,
                                     lexer=None),
                       # A long line wraps; the box grows to half the screen before it scrolls.
                       height=_input_height, dont_extend_height=True, wrap_lines=True,
                       get_line_prefix=lambda lineno, wrap: to_formatted_text(ANSI(_prompt() if lineno == 0 and not wrap
                                                                                   else " " * text_layout.cells(_prompt())))),
                ConditionalContainer(
                    Window(FormattedTextControl(_exit_hint), height=1),
                    filter=Condition(lambda: bool(armed)),
                ),
                ConditionalContainer(
                    Window(BufferControl(buffer=ex_buffer), height=1, get_line_prefix=lambda *_: ":"),
                    filter=has_focus(ex_buffer),
                ),
                search_toolbar,
            ], style=lambda: frame["screen"]),
            floats=[Float(xcursor=True, ycursor=True, transparent=True,
                          content=MultiColumnCompletionsMenu())],
        ),
        focused_element=input_buffer,
    )
    def _editing_mode() -> EditingMode:
        return EditingMode.VI if editing_mode() == "vi" else EditingMode.EMACS

    def _redraw_interval() -> float | None:
        cap = float(fset.setting_value("SCREEN_REDRAWS_MAX") or 0)
        return 1.0 / cap if cap > 0 else None

    # Whether the frame being drawn starts from a clean screen.
    erased = [False]

    def _before_render(app: Application) -> None:
        app.editing_mode = _editing_mode()
        app.min_redraw_interval = _redraw_interval()
        _resolve_colours()
        if board is not None:
            # The board panel grew or shrank: what the window shows stays on its rows.
            try:
                rows = board.rows(app.output.get_size().rows)
            except Exception:  # noqa: BLE001 - the panel must never take the screen down
                rows = 0
            moved, frame["board_rows"] = rows - frame.get("board_rows", 0), rows
            if moved:
                windows.keep_bottom(moved)
        erased[0] = app.renderer._last_screen is None

    def _after_render(app: Application) -> None:
        # The mark follows what the frame showed; moving it redraws two
        # blocks and asks for the next frame.
        windows.mark_folds()
        windows.place_sixels(app, erased[0])

    if layout_factory is not None:
        layout = layout_factory(layout)
    factory = Application if application_factory is None else application_factory
    app = factory(
        layout=layout,
        key_bindings=kb if key_bindings is None else merge_key_bindings([kb, key_bindings]),
        style=DynamicStyle(lambda: frame["sheet"]),
        # Truecolor always: on TERM=linux prompt_toolkit would otherwise pick
        # 4-bit and snap the bar's hex to the nearest of sixteen colours.
        color_depth=ColorDepth.DEPTH_24_BIT,
        editing_mode=_editing_mode(),
        before_render=_before_render,
        after_render=_after_render,
        full_screen=True,
        mouse_support=False,
        min_redraw_interval=_redraw_interval(),
    )
    windows.invalidate = app.invalidate

    def _to_terminal(text: str) -> None:
        def write() -> None:
            app.output.write_raw(text)
            app.output.flush()

        if app.is_running and app.loop is not None:
            app.loop.call_soon_threadsafe(write)
        else:
            write()

    media_preview.bind_terminal(_to_terminal)
    return app, scrollback


@dataclass(eq=False)
class KeysPane:
    """A pane on the screen that takes the focus and, while it has it, puts
    its own keys on the status bar in place of the bar (`build_app`).
    ``window`` is what takes the focus, ``keys`` the line the bar shows on
    a terminal so many columns wide (`msgs.PANE_KEYS`), ``shown`` whether
    the pane is on screen. ``asked``
    is set when a sent line's handler gives the pane the focus, so the
    screen gives it again once the line is done."""

    window: Window
    keys: Callable[[int], str]
    shown: Callable[[], bool]
    asked: bool = False


# How a pane's keys line names a key.
_KEY_GLYPHS = {"up": "↑", "down": "↓", "left": "←", "right": "→", "escape": "esc"}


# The entries at the end of a pane's key table that its keys line always
# names: the keys that close the pane and that list all its keys.
_PANE_KEYS_KEPT = 2


def pane_keys(pane: msgs.Message, table, columns: int) -> str:
    """The status bar's line for a pane on a terminal ``columns`` wide: its
    name, then each entry of ``table`` (label, ((sequences, act), ...)) as
    the first key of each of its bindings and the label, `↑↓ move`. The
    last two entries (close, and the key that lists them all) are always
    named; the others, in order, as many as fit."""
    entries = ["".join(" ".join(_KEY_GLYPHS.get(key, key) for key in sequences[0]) for sequences, _act in bindings)
               + " " + label.words() for label, bindings in table]
    optional, kept = entries[:-_PANE_KEYS_KEPT], entries[-_PANE_KEYS_KEPT:]

    def line(shown: list[str]) -> str:
        return msgs.PANE_KEYS.words(pane=pane.words(), keys=" · ".join(shown))

    shown = list(optional)
    while shown and text_layout.cells(line([*shown, *kept])) > columns:
        shown.pop()
    return line([*shown, *kept])


def _cut_cells(text: str, columns: int) -> str:
    if text_layout.cells(text) <= columns:
        return text
    return text[:text_layout.cut_points(text, max(columns - 1, 0), words=False)[0]] + "…"


def _board_panel(board, style: Callable[[], str]) -> ConditionalContainer:
    """The board panel at the top of the screen: ``board``'s rows on
    ``style`` (COLOR_BOARD_TEXT on COLOR_BOARD_BACKGROUND), the full width,
    one row a message; hidden while it has none to show."""

    def _size() -> tuple[int, int]:
        try:
            size = get_app().output.get_size()
            return size.columns, size.rows
        except Exception:  # noqa: BLE001 - output not attached yet
            return 80, 24

    def _rows() -> int:
        try:
            return board.rows(_size()[1])
        except Exception:  # noqa: BLE001 - the panel must never take the screen down
            return 0

    def _text():
        columns, rows = _size()
        try:
            return ANSI("\n".join(board.lines(columns, rows)))
        except Exception:  # noqa: BLE001
            return [("", " ")]

    panel = Window(FormattedTextControl(_text), height=lambda: Dimension.exact(max(1, _rows())),
                   dont_extend_height=True, wrap_lines=False, style=style)
    return ConditionalContainer(panel, filter=Condition(lambda: _rows() > 0))


def _agents_pane(agents, input_buffer: Buffer, handlers: dict[str, Handler], panes: list[KeysPane],
                 style: Callable[[], str]) -> ConditionalContainer:
    """The agents pane: a title rule over ``agents`` rendered to fit, half
    the screen at most, or all but a few rows of it while its keys' help or
    an opened row needs them, every row of it on ``style`` (COLOR_PANE_BG), with
    the keys it takes while it has the focus; the status bar names those
    keys meanwhile. Adds the agents key's handler to ``handlers`` and the
    pane to ``panes``."""

    def _size() -> tuple[int, int]:
        try:
            size = get_app().output.get_size()
            return size.columns, size.rows
        except Exception:  # noqa: BLE001 - output not attached yet
            return 80, 24

    def _most(rows: int) -> int:
        # What the screen spares it: its title, the status bar, the input
        # line and a row of the window above it stay on screen.
        return max(3, rows - 4)

    def _text():
        columns, rows = _size()
        try:
            return agents.fragments(columns, max(3, rows // 2 - 1), _most(rows))
        except Exception:  # noqa: BLE001 - the pane must never take the screen down
            return [("", " ")]

    def _title():
        # A rule across the pane's top naming it, as a window's label names
        # the window under it.
        lead = f"── {msgs.AGENTS_TITLE.words()} "
        return [("bold", lead + "─" * max(0, _size()[0] - text_layout.cells(lead)))]

    kb = KeyBindings()
    control = FormattedTextControl(_text, focusable=True, key_bindings=kb, show_cursor=False)
    pane = Window(control, height=lambda: Dimension(min=1, max=_most(_size()[1])),
                  dont_extend_height=True, wrap_lines=False)
    title = Window(FormattedTextControl(_title), height=1)

    def focus_pane() -> None:
        agents.shown = True
        keys_pane.asked = True
        get_app().layout.focus(pane)
        get_app().invalidate()

    def focus_input() -> None:
        keys_pane.asked = False
        get_app().layout.focus(input_buffer)
        get_app().invalidate()

    def to_input(text: str) -> None:
        input_buffer.text = text
        input_buffer.cursor_position = len(text)
        focus_input()

    def close() -> None:
        agents.shown = False
        focus_input()

    def _press(act: Callable[[], object]) -> None:
        # Any key but x calls off a stop x asked for once.
        if act != agents.stop:
            agents.disarm()
        act()

    agents.focus_pane, agents.focus_input = focus_pane, focus_input
    # Each key the pane takes, under the label the status bar gives it.
    table = (
        (msgs.AGENTS_KEY_MOVE, (((("up",), ("k",)), lambda: agents.move(-1)),
                                ((("down",), ("j",)), lambda: agents.move(1)))),
        (msgs.AGENTS_KEY_FOLD, (((("enter",),), agents.toggle),)),
        (msgs.AGENTS_KEY_WINDOW, (((("o",),), agents.window),)),
        (msgs.AGENTS_KEY_MESSAGE, (((("m",),), lambda: to_input(agents.message_line())),)),
        (msgs.AGENTS_KEY_PAUSE, (((("p",),), agents.pause),)),
        (msgs.AGENTS_KEY_STOP, (((("x",),), agents.stop),)),
        (msgs.AGENTS_KEY_NEW, (((("n",),), lambda: to_input("/agents new ")),)),
        (msgs.AGENTS_KEY_INPUT, (((("escape",),), focus_input),)),
        (msgs.AGENTS_KEY_CLOSE, (((("q",),), close),)),
        (msgs.AGENTS_KEY_HELP, (((("?",),), agents.toggle_help),)),
    )
    for _label, bindings in table:
        for keys_of, act in bindings:
            for sequence in keys_of:
                kb.add(*sequence, eager=sequence == ("escape",))(lambda event, act=act: _press(act))
    keys_pane = KeysPane(pane, lambda columns: pane_keys(msgs.AGENTS_PANE, table, columns), lambda: agents.shown)
    panes.append(keys_pane)

    def _toggle(event) -> None:
        if not agents.shown or not get_app().layout.has_focus(pane):
            focus_pane()
        else:
            focus_input()

    handlers["agents"] = Handler(_toggle)
    return ConditionalContainer(HSplit([title, pane], style=style), filter=Condition(lambda: agents.shown))


def type_keys(app: Application, text: str) -> None:
    """``text``, as a terminal sends keys, read by ``app`` as if typed."""
    keys: list[KeyPress] = []
    parser = Vt100Parser(keys.append)
    parser.feed_and_flush(text)
    app.key_processor.feed_multiple(keys)
    app.key_processor.process_keys()


class FixedOutput(DummyOutput):
    """An output that writes nothing, ``columns`` by ``rows`` cells: what
    `snapshot` paints an application on."""

    def __init__(self, columns: int, rows: int) -> None:
        self._size = Size(rows=rows, columns=columns)

    def get_size(self) -> Size:
        return self._size


def snapshot(app: Application) -> str:
    """What ``app`` paints on its output's cells (a `FixedOutput`), as text
    with the escapes a 24-bit terminal gets, a line a row, blank rows at
    the bottom dropped. The picker or the REPL screen itself, drawn into a
    scrollback or a file. It paints on an event loop of its own, which the
    background work a paint starts (a buffer loading its history) runs on,
    so it is called from a thread that runs no loop."""
    size = app.output.get_size()
    painted = Screen()

    async def paint() -> None:
        with set_app(app):
            app.layout.container.write_to_screen(
                painted, MouseHandlers(), WritePosition(0, 0, size.columns, size.rows), "", False, None)
            painted.draw_all_floats()
        await asyncio.sleep(0)

    asyncio.run(paint())
    style = merge_styles([default_ui_style(), app.style])
    escapes = _EscapeCodeCache(ColorDepth.DEPTH_24_BIT)
    rows: list[str] = []
    for y in range(size.rows):
        cells = painted.data_buffer[y]
        row, last, x = "", None, 0
        while x < size.columns:
            char = cells[x]
            attrs = style.get_attrs_for_style_str(char.style)
            if attrs != last:
                row += fset.RESET + escapes[attrs]
                last = attrs
            row += char.char
            x += max(char.width, 1)
        rows.append(row + fset.RESET)
    while rows and not fset.plain(rows[-1]).strip():
        rows.pop()
    return "\n".join(rows) + "\n"


class capture_stdio:
    """Route sys.stdout/sys.stderr into the scrollback while the app runs."""

    def __init__(self, loop, scrollback: screen_scrollback.Scrollback) -> None:
        self._proxy = _ScreenStdout(loop, scrollback, sys.__stdout__)

    def __enter__(self):
        self._saved = (sys.stdout, sys.stderr)
        sys.stdout = sys.stderr = self._proxy
        return self

    def __exit__(self, *exc) -> None:
        sys.stdout, sys.stderr = self._saved
