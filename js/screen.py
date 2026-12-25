"""The async REPL's full-screen layout, built around its scrollback and input line.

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
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass

from prompt_toolkit.application import Application, get_app, run_in_terminal
from prompt_toolkit.application.current import create_app_session, set_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.enums import DEFAULT_BUFFER, EditingMode
from prompt_toolkit.filters import (
    Condition,
    FilterOrBool,
    has_completions,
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
from prompt_toolkit.key_binding.key_processor import KeyProcessor
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.layout import (
    ConditionalContainer,
    DynamicContainer,
    Float,
    FloatContainer,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import MultiColumnCompletionsMenu
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.processors import HighlightIncrementalSearchProcessor
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.output import ColorDepth, DummyOutput
from prompt_toolkit.output.vt100 import _EscapeCodeCache
from prompt_toolkit.search import stop_search
from prompt_toolkit.styles import DynamicStyle, default_ui_style, merge_styles
from prompt_toolkit.widgets import SearchToolbar

from . import (
    display,
    frame as frames,
    fset,
    keys,
    media_preview,
    messages as msgs,
    mouse,
    pastes,
    screen_scrollback,
    second_press,
    status_bar,
    text_layout,
)

# How long after a key SCREEN_REDRAWS_MAX holds no frame back, in seconds:
# what a key does (a turn stopped, a tool ended) shows a few ms after it.
KEY_CAUSES_S = 0.03
# How long what the bars read stands while a turn prints, in seconds: longer
# than from one tick to the next, which reads them then.
BARS_OLD_S = 2 * status_bar.TICK_BUSY_S


class _Drawn:
    """One block of a window as its writer holds it, on any thread: each call
    is queued on the loop, in order with whatever else the window is sent,
    and the first one puts the block there (``make``)."""

    def __init__(self, loop, make: Callable[[], object]) -> None:
        self._loop, self._make = loop, make
        self._block: object = None

    def __getattr__(self, method: str) -> Callable[..., None]:
        return functools.partial(self._loop.call_soon_threadsafe, self._call, method)

    def _call(self, method: str, *args) -> None:
        if self._block is None:
            self._block = self._make()
        getattr(self._block, method)(*args)


class _Answer(_Drawn):
    """`display.LiveSurface` over an open reply (`screen_scrollback.Reply`)."""

    def __init__(self, pane: Pane, thought: str) -> None:
        super().__init__(pane.loop, lambda: pane.scrollback.reply(thought))
        self.width, self.shown = pane.width, pane.scrollback.on_screen


class Pane:
    """Where one window's turns and commands draw, from any thread. Each call
    is queued on the loop and asks for no redraw: the scrollback's window does
    when it is on screen (`Windows`). While a reply streams it is the last
    thing in the window, and what else is drawn goes above it
    (`Scrollback._end`)."""

    def __init__(self, loop, scrollback: screen_scrollback.Scrollback, app: Application) -> None:
        self.loop, self.scrollback, self._app = loop, scrollback, app

    def width(self) -> int:
        """The columns a line drawn in it may fill."""
        return max(20, self._app.output.get_size().columns - 1)

    def print(self, text: str) -> None:
        self.loop.call_soon_threadsafe(self.scrollback.append, text)

    def flush(self) -> None:
        self.loop.call_soon_threadsafe(self.scrollback.flush)

    def folded(self, folded: str, whole: str) -> None:
        """A block shown as ``folded`` that the fold keys unfold to ``whole``,
        as a folded tool row is."""
        self.exchange().close(folded, whole)

    def reply(self, markdown: bool, thought: str = "") -> display.Display:
        """What one streamed answer draws with: rendered Markdown, else its
        text as it comes. `Display.end` closes the reply, which the fold keys
        then unfold to ``thought``, the thinking before it."""
        answer = _Answer(self, thought)
        return display.Display(answer.commit, live=answer if markdown else None, on_end=answer.end)

    def reasoning(self) -> _Drawn:
        """One stretch of reasoning (`screen_scrollback.ReasoningBlock`)."""
        return _Drawn(self.loop, lambda: self.scrollback.reasoning())

    def exchange(self) -> _Drawn:
        """One tool exchange (`screen_scrollback.Exchange`): opened when the
        call starts, redrawn in place while it runs, closed when it ends."""
        return _Drawn(self.loop, self.scrollback.exchange)


# The pane that ``sys.stdout`` writes made in this context land in; None is
# the original conversation's. A subagent's window sets it for that subagent's
# task, so what it prints lands in its window.
writing_to: ContextVar[Pane | None] = ContextVar("js_screen_writing_to", default=None)


@contextlib.contextmanager
def writing(pane: Pane):
    """Send this context's ``sys.stdout`` writes to ``pane``."""
    token = writing_to.set(pane)
    try:
        yield
    finally:
        writing_to.reset(token)


class View:
    """One window: its number, its name ("" for none), its scrollback and the
    pane that draws there (`Windows.attach`), what it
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
        self.pane: Pane | None = None
        self.window = screen_scrollback.ScrollbackWindow(scrollback)
        self.label_row: frames.Text | None = None

    def rows(self) -> int | None:
        """The rows it filled at the last paint; None before its first."""
        return self.window.rows or None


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
    ``closed`` of each window closed. Once `attach` has told it the loop and
    the application, each window has its `Pane`."""

    # Ctrl-W then a digit reaches windows 1 to 9; `/window N` and Ctrl-W g
    # reach any number.
    KEYED = 9

    def __init__(self) -> None:
        self._views: dict[int, View] = {}
        self.main: View | None = None
        self._screen: tuple | None = None
        self.visible: list[int] = []
        self.current = 1
        # The window that was current before this one, for `back`.
        self.previous: int | None = None
        self.invalidate: Callable[[], None] = lambda: None
        # Redraw for output in a window on screen.
        self.grown: Callable[[], None] = lambda: self.invalidate()
        # Redraw if a line with a clock of its own would now read otherwise.
        self.refresh: Callable[[], None] = lambda: None
        # Says something in the row under the input line for EXIT_ARM_TIMEOUT.
        self.hint: Callable[[str], None] = lambda text: None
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
        # The mouse over them, once they are on a screen (`build_app`).
        self.mouse: mouse.Mouse | None = None

    @staticmethod
    def limit() -> int:
        return max(1, int(fset.setting_value("WINDOW_MAX")))

    def set_main(self, scrollback: screen_scrollback.Scrollback) -> None:
        """Window 1 shows ``scrollback``."""
        if self.main is None:
            self.main = self._new(1, scrollback)
            self.visible = [1]

    def _new(self, number: int, scrollback: screen_scrollback.Scrollback, owner=None) -> View:
        view = self._views[number] = View(number, scrollback, owner)
        scrollback.changed = functools.partial(self._changed, view)
        scrollback.on_screen = functools.partial(self._on_screen, view)
        if self._screen is not None:
            view.pane = Pane(self._screen[0], scrollback, self._screen[1])
        return view

    def attach(self, loop, app: Application) -> None:
        """The windows are on ``app``'s screen, which runs on ``loop``."""
        self._screen = loop, app
        for view in self._views.values():
            view.pane = Pane(loop, view.scrollback, app)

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
        view = self._new(self._free(), screen_scrollback.Scrollback(), owner)
        main = self.main
        view.scrollback.toggle_key = main.scrollback.toggle_key if main is not None else ""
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
            if number not in self.visible:
                view = self._views[number]
                view.window.leave()
                self.left(view)

    def _changed(self, view: View) -> None:
        if self._views.get(view.number) is not view:
            return
        if view.number in self.visible:
            self.grown()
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
        view.window.leave()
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
        lines = view.window.lines
        return not lines or lines[-1] < scrollback.line_count - 1

    def page(self) -> int:
        """Rows a scroll key moves the current window: its height less two."""
        rows = self._views[self.current].rows()
        return max(1, (rows or 3) - 2)

    # --- the screen's view of a scrollback: scrolling and folds ---------

    def shown_lines(self, view: View) -> tuple[int, int] | None:
        """The first and last line of its scrollback ``view`` shows; None when
        it is off the screen or not painted yet."""
        lines = view.window.lines
        return (lines[0], lines[-1]) if lines and self._on_screen(view) else None

    def _moved(self, view: View) -> None:
        """A key moved ``view``: lay it out there now, so that a key read
        before the next frame acts on what it shows. The frame draws the same
        rows, and what the bars say of the view, also when the input line
        changes in the same frame."""
        if self.shown_lines(view) is not None:
            view.window.place()
            self._mark_fold(view)
            self.invalidate()

    def scroll(self, rows: int) -> None:
        """Move the current window's view ``rows`` lines down (up when negative)."""
        view = self._views[self.current]
        view.scrollback.scroll(rows, *(self.shown_lines(view) or (None, None)))
        self._moved(view)

    def turn(self, rows: int, view: View | None = None) -> None:
        """Move ``view``, else the current window's view, ``rows`` rows down
        (up when negative), as the wheel does."""
        view = view or self._views[self.current]
        if self.shown_lines(view) is not None:
            view.window.turn(rows)
            self._moved(view)

    def show_reply(self) -> None:
        """Put the first line of the last reply at the top of the current
        window. One that the end of the output shows whole stays there, and
        the view with it while more of the reply comes."""
        view = self._views[self.current]
        scrollback = view.scrollback
        top = scrollback.reply_line()
        if top is not None and self.shown_lines(view) is not None:
            view.window.show_from(top)
            if scrollback.streaming() and scrollback.following():
                scrollback.hold(scrollback.line_count - 1)
            scrollback.moved()
            self._moved(view)

    def mark_folds(self) -> None:
        """Place the fold mark of each window on screen for the lines it shows."""
        for number in self.visible:
            self._mark_fold(self._views[number])

    def _mark_fold(self, view: View) -> None:
        shown = self.shown_lines(view)
        if shown is not None:
            view.scrollback.mark_on_screen(*shown)

    def _sixels_shown(self) -> set[tuple[int, int, int]]:
        """Each sixel picture a window on screen shows whole: its number and
        the screen row and column of its first cell."""
        shown: set[tuple[int, int, int]] = set()
        for number in self.visible:
            view = self._views[number]
            window = view.window
            starts: dict[int, dict[int, tuple[int, int]]] = {}
            for y, (line, row) in enumerate(zip(window.lines, window.shown), window.y):
                if "\x1b[8;38;2;" not in view.scrollback.line(line):
                    continue
                cells = [(row[x].style, " " if row[x].char == " " else "x") for x in range(window.columns)]
                for picture, part, column in media_preview.sixel_marks(cells):
                    starts.setdefault(picture, {}).setdefault(part, (y, column))
            for picture, parts in starts.items():
                top = parts.get(0)
                if top is not None and all(parts.get(part) == (top[0] + part, top[1])
                                           for part in range(media_preview.sixel_rows(picture))):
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
        self._moved(view)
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
            view.window.show_from(view.scrollback.anchored_line(anchor))
        self._moved(view)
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
        return view.window.lines.index(start)

    def _keep(self, view: View, block, row: int | None) -> None:
        """Scroll ``view`` so ``block``'s first line is on screen row ``row``,
        the cursor on the last line that fits under it; the view follows
        the tail when that is the last line. Nothing when ``row`` is None."""
        start = view.scrollback.first_line(block)
        if row is not None and start is not None:
            view.window.keep(start, row)

    def keep_bottom(self, rows: int) -> None:
        """``rows`` rows are taken from the top of the scrollback region (given
        back when negative), as the board panel above it grows: the window on
        screen keeps each line on its screen row, the top ones going under the
        panel. A window that follows the tail keeps its bottom anyway; with
        more than one window on screen, which one gives up the rows is the
        layout's, and nothing is moved."""
        views = [self._views[n] for n in self.visible]
        if len(views) != 1 or not rows:
            return
        window = views[0].window
        if window.lines and not window.scrollback.following():
            window.shift(rows)

    def container(self, watched: Callable[..., Callable], panels: Callable[[int], int]) -> DynamicContainer:
        """The scrollback region: the windows on screen stacked top to bottom,
        each over a line naming it when there is more than one, each view
        keeping its own window (and so its own scroll position). Only the
        windows drawn read rows of their scrollback. ``watched`` wraps the
        text of a line whose clock runs by itself; ``panels`` is the rows the
        panels around the region need of a screen so many rows tall."""
        def pane(view: View, *, split: bool = True) -> screen_scrollback.ScrollbackWindow:
            view.window.height = view.height if split else None
            return view.window

        def label(view: View) -> frames.Text:
            if view.label_row is None:
                view.label_row = frames.Text(watched(lambda: self.label(view), f"[{view.number}]"),
                                             "class:status")
            return view.label_row

        def current() -> frames.Stack | screen_scrollback.ScrollbackWindow:
            views = [self._views[n] for n in self.visible]
            if len(views) == 1:
                return pane(views[0], split=False)
            rows = get_app().output.get_size().rows
            rows -= panels(rows)
            # Leave room for the input, status and an auxiliary line on short terminals.
            if rows < len(views) + 3:
                return pane(self._views[self.current], split=False)
            if rows < 2 * len(views) + 3:
                return frames.Stack([pane(view) for view in views])
            parts = []
            for view in views:
                parts += [pane(view), label(view)]
            return frames.Stack(parts)

        return DynamicContainer(current)


class _ScreenStdout:
    """`sys.stdout` for the life of the app: what is written lands in the pane
    of the context it is written in, else in ``pane``."""

    def __init__(self, pane: Pane, real) -> None:
        self._pane = pane
        self._real = real
        self.encoding = getattr(real, "encoding", "utf-8")

    @property
    def pane(self) -> Pane:
        return writing_to.get() or self._pane

    def write(self, s: str) -> int:
        self.pane.print(s)
        return len(s)

    def flush(self) -> None:
        self.pane.flush()

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._real.fileno()


class InputEditor:
    """The input line as a buffer the `:` ex line acts on."""

    def __init__(self, buffer: Buffer, submit: Callable[[], None]) -> None:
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
    eager: FilterOrBool = False


# An Alt key is read as Esc and its key together: Esc acts at once only when nothing came with it.
_esc_alone = Condition(lambda: not get_app().key_processor.input_queue)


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
    on_line: Callable[[str], None],
    on_interrupt: Callable[[], bool | None],
    on_eof: Callable[[], Awaitable | None],
    on_idle_interrupt: Callable[[], object] = lambda: None,
    on_rewind: Callable[[], Awaitable | None] = lambda: None,
    turn_active: Callable[[], bool] = lambda: False,
    status: Callable[[int], str] = lambda width: "",
    topbar: Callable[[int], str | None] | None = None,
    editing_mode: Callable[[], str] = lambda: "emacs",
    on_ex: Callable[[str, InputEditor], Coroutine] | None = None,
    key_bindings: KeyBindingsBase | None = None,
    keymap: keys.Keymap | None = None,
    echo: Callable[[str], bool] = lambda line: True,
    application_factory: Callable | None = None,
    handler_factory: Callable[[dict[str, Handler]], dict[str, Handler]] | None = None,
    windows: Windows | None = None,
    agents=None,
    board=None,
) -> tuple[Application, screen_scrollback.Scrollback]:
    """`status(width)` renders the bar; `topbar(width)`, when given, renders
    the bar across the top in the same style (None from it hides that bar).
    In vi mode
    the input is a multi-line buffer: Enter is a newline and `:` in normal mode
    opens the ex line, whose text goes to ``on_ex``. ``keymap`` names the keys
    of each action (`js.keys`); None is the defaults. The history_search key
    opens a reverse incremental search over ``history``. ``key_bindings`` are
    added after the screen's own and win a shared key.

    ``on_interrupt`` stops what runs in the window on screen and is false when
    nothing there could be stopped. The interrupt and the cancel_turn key both
    call it, and a press that stopped something does nothing else. In a window
    other than the first, interrupt goes back to that one, and so does
    cancel_turn when nothing ran; a cancel_turn that stopped something there
    is a first press too. Else an act that would cost something takes a second
    press within `EXIT_ARM_TIMEOUT` (`second_press.SecondPress`), and the row
    under the input says so meanwhile:
    - interrupt clears the input line, which the history keeps, calls
      ``on_idle_interrupt``, and pressed again quits.
    - cancel_turn closes the completion menu; else it clears a line with text
      when pressed again, and on an empty line calls ``on_rewind``. In vi's
      normal mode a line with text stays.
    - eof deletes the character under the cursor; on an empty line it quits
      when pressed again, also while a turn runs.
    ``on_eof`` quits: it ends the app with `app.exit()`. An awaitable that it
    or ``on_rewind`` returns runs as the key's handler.

    A sent line's pastes (`js.pastes`) are put back before ``on_line`` gets it; the
    scrollback echoes the line as it was drawn when ``echo`` of the expanded line is true.
    A sent line is echoed and handed to ``on_line`` as its Enter is read,
    before the keys after it: what follows `/window 2` goes to window 2.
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
    (`KeysPane`) has the focus the status bar shows its keys instead.
    ``board`` (`js.board_panel.BoardPanel`) is the board panel pinned at the
    top of the screen, shown while it has a message to show."""
    scrollback = screen_scrollback.Scrollback()
    windows = Windows() if windows is None else windows
    windows.set_main(scrollback)
    input_buffer = Buffer(
        name=DEFAULT_BUFFER,  # the buffer js.pastes collapses large pastes in
        history=history,
        completer=completer,
        complete_while_typing=False,
        enable_history_search=True,
        multiline=vi_mode,
    )
    ex_buffer = Buffer(multiline=False)
    search_toolbar = SearchToolbar(ignore_case=True)
    kb = KeyBindings()
    # The focusable panes that put their keys on the status bar.
    panes: list[KeysPane] = []

    hint = second_press.SecondPress(lambda: app.invalidate())

    def send() -> None:
        line = input_buffer.text
        input_buffer.append_to_history()
        input_buffer.reset()
        hint.clear()
        sent = pastes.expand(line).strip()
        windows.scrollback().line_sent()
        if sent and echo(sent):
            windows.scrollback().sent(sent, display.user_line(pastes.shown(line)))
        on_line(sent)

    editor = InputEditor(input_buffer, send)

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

    def _armed(message: msgs.Message, action: str) -> None:
        """Say what the action's next press does, after what the row says already."""
        sequences = keymap.get(action, ())
        again = message.body(key=msgs.describe_keys(sequences[0]) if sequences else "")
        hint.say(" · ".join(filter(None, (hint.text, again))))

    def _quit():
        input_buffer.append_to_history()
        return on_eof()

    def _ctrl_c(event):
        hint.clear()
        if event.app.layout.is_searching:
            stop_search()
            return None
        stopped = on_interrupt()
        if event.current_buffer is ex_buffer and not stopped:
            _ex_close(event.app)
            return None
        if stopped or windows.current != windows.main.number:
            windows.switch(windows.main.number)
            return None
        if hint.due("quit"):
            return _quit()
        input_buffer.reset(append_to_history=True)
        on_idle_interrupt()
        _armed(msgs.EXIT_ARMED, "interrupt")
        return None

    def _cancel_turn(event):
        hint.clear()
        if event.app.layout.is_searching:
            stop_search()
        elif input_buffer.complete_state is not None:
            input_buffer.cancel_completion()
        else:
            stopped = on_interrupt()
            if windows.current == windows.main.number:
                if stopped:
                    return None
            elif not stopped:
                windows.switch(windows.main.number)
                if input_buffer.text and not hint.waiting("clear"):
                    return None
            if not input_buffer.text:
                if hint.due("rewind"):
                    return on_rewind()
            elif event.app.editing_mode is EditingMode.VI:
                pass
            elif hint.due("clear"):
                input_buffer.reset(append_to_history=True)
            else:
                _armed(msgs.CLEAR_ARMED, "cancel_turn")
        return None

    def _ctrl_d(event):
        if event.app.layout.is_searching:
            return None
        if event.current_buffer is ex_buffer:
            ex_buffer.delete()
        elif input_buffer.text:
            input_buffer.delete()
        else:
            hint.clear()
            if hint.due("quit"):
                return _quit()
            _armed(msgs.EXIT_ARMED, "eof")
        return None

    def _act(act: Callable[..., object], *args) -> Callable:
        # A frame follows every key's handler: prompt_toolkit asks for it.
        return lambda event: act(*args)

    def _window_goto(event) -> None:
        if input_buffer.text.strip():
            input_buffer.append_to_history()
        text = "/window "
        input_buffer.set_document(Document(text, len(text)), bypass_readonly=True)
        event.app.layout.focus(input_buffer)
        event.app.vi_state.input_mode = InputMode.INSERT

    def _window_active(event) -> None:
        number = windows.next_active()
        if number is not None:
            windows.switch(number)

    def _window_back(event) -> None:
        if windows.previous is not None:
            windows.switch(windows.previous)

    def _tab(event) -> None:
        # The first Tab fills in what every match shares and lists them all;
        # each Tab after that selects the next one.
        b = event.current_buffer
        if b.complete_state:
            b.complete_next()
        else:
            b.start_completion(insert_common_part=True)

    keymap = keymap if keymap is not None else keys.default_keymap()
    handlers = {
        "submit": Handler(lambda event: send(), has_focus(input_buffer) & ~vi_mode),
        "history_search": Handler(keys.history_search, has_focus(input_buffer) | is_searching),
        "ex_open": Handler(_ex_open, has_focus(input_buffer) & vi_navigation_mode),
        "ex_run": Handler(_ex_run, has_focus(ex_buffer)),
        "ex_cancel": Handler(_ex_cancel, has_focus(ex_buffer), eager=True),
        "interrupt": Handler(_ctrl_c),
        "cancel_turn": Handler(
            _cancel_turn,
            is_searching | has_focus(input_buffer) & ~vi_insert_mode & (Condition(turn_active) | ~vi_mode | vi_navigation_mode),
            eager=_esc_alone,
        ),
        "eof": Handler(_ctrl_d),
        "suspend": Handler(lambda event: event.app.suspend_to_background()),
        "fold_toggle": Handler(_act(windows.fold_toggle)),
        "fold_previous": Handler(_act(windows.fold_step, -1)),
        "fold_next": Handler(_act(windows.fold_step, 1)),
        "fold_all": Handler(_act(windows.fold_all)),
        "redraw": Handler(lambda event: event.app.renderer.clear()),
        "scroll_up": Handler(lambda event: windows.scroll(-windows.page())),
        "scroll_down": Handler(lambda event: windows.scroll(windows.page())),
        "scroll_half_up": Handler(lambda event: windows.turn(-max(1, windows.page() // 2))),
        "scroll_half_down": Handler(lambda event: windows.turn(max(1, windows.page() // 2))),
        "scroll_line_up": Handler(lambda event: windows.turn(-1)),
        "scroll_line_down": Handler(lambda event: windows.turn(1)),
        "scroll_reply": Handler(lambda event: windows.show_reply()),
        "complete": Handler(_tab),
        **{f"window_{n}": Handler(_act(windows.switch, n)) for n in range(1, Windows.KEYED + 1)},
        "window_focus_next": Handler(_act(windows.focus_next), Condition(lambda: len(windows.visible) > 1)),
        "window_next": Handler(_act(windows.cycle, 1)),
        "window_previous": Handler(_act(windows.cycle, -1)),
        "window_back": Handler(_window_back),
        "window_active": Handler(_window_active),
        "window_up": Handler(_act(windows.up)),
        "window_goto": Handler(_window_goto),
        "window_list": Handler(_act(on_line, "/window")),
        "window_keys": Handler(_act(on_line, "/window keys")),
        "window_hide": Handler(_act(windows.hide)),
        "window_kill": Handler(lambda event: windows.kill(windows.current)),
        # Without an agents pane the agents key does nothing.
        "agents": Handler(lambda event: None),
    }
    # What each text that changes by itself (a clock, a spinner, a setting)
    # read when the last frame drew it. A frame that only a key in the input
    # line, `_refresh` or a running turn's output asked for reads none of them
    # again (`_before_render`).
    drawn: dict[Callable[[], object], object] = {}

    def _watched(text: Callable[[], object], broken: object = " ") -> Callable[[], object]:
        def read() -> object:
            try:
                return text()
            except Exception:  # noqa: BLE001 - a line of its own must never take the screen down
                return broken

        def draw() -> object:
            if read not in drawn:
                drawn[read] = read()
            return drawn[read]
        return draw

    def _refresh() -> None:
        """Ask for a frame when one of those texts reads otherwise now. It
        draws what was read here."""
        frame["ticked_at"] = time.monotonic()
        now = {text: text() for text in list(drawn)}
        if now != drawn:
            drawn.update(now)
            frame["read"] = True
            app.invalidate()

    agents_pane = (_agents_pane(agents, input_buffer, handlers, panes, _watched, _watched(status_bar.pane_style))
                   if agents is not None else None)
    bind_actions(kb, keymap, handlers if handler_factory is None else handler_factory(handlers))
    scrollback.toggle_key = screen_scrollback.fold_key_name(keymap)

    @_watched
    def _status_text() -> str:
        columns = _screen_size().columns
        focused = next((pane for pane in panes if get_app().layout.has_focus(pane.window)), None)
        if focused is not None:
            # The pane's keys stand in for the bar while it has the focus.
            return text_layout.elide(focused.keys(columns), columns)
        return status(columns)

    @_watched
    def _topbar_text() -> str:
        line = topbar(_screen_size().columns) if topbar is not None else None
        return line or " "

    # What the settings say of a frame: its style sheet, whether it has a top
    # bar, the editing mode and the redraw cap.
    frame: dict = {"ticked_at": 0.0}

    def _settings() -> dict:
        cap = float(fset.setting_value("SCREEN_REDRAWS_MAX") or 0)
        return {"sheet": status_bar.status_style_sheet(status_bar.status_style()),
                "topbar": topbar is not None and status_bar.topbar_format() is not None,
                "editing": EditingMode.VI if editing_mode() == "vi" else EditingMode.EMACS,
                "interval": 1.0 / cap if cap > 0 else None}

    # Settings it cannot read leave the frame as it was.
    _frame_settings = _watched(_settings, {})
    frame.update(_frame_settings())

    def _panel_rows(rows: int) -> int:
        # The agents pane gives way down to its title and a row.
        return (board.rows(rows) if board is not None else 0) + (2 if agents is not None and agents.shown else 0)

    def _input_height() -> Dimension:
        return Dimension(min=1, max=max(10, _screen_size().rows // 2))

    @_watched
    def _prompt() -> str:
        return prompt() if callable(prompt) else prompt

    def _before_input(lineno: int, wrap: int):
        shown = _prompt()
        return to_formatted_text(ANSI(shown if lineno == 0 and not wrap else " " * text_layout.cells(shown)))

    layout = Layout(
        FloatContainer(
            frames.Stack([
                ConditionalContainer(frames.Text(_topbar_text, "class:status"), Condition(lambda: frame["topbar"])),
                *([_board_panel(board, _watched, _watched(status_bar.board_style))] if board is not None else []),
                windows.container(_watched, _panel_rows),
                *([agents_pane] if agents_pane is not None else []),
                frames.Text(_status_text, "class:status"),
                frames.Input(BufferControl(buffer=input_buffer,
                                           input_processors=[HighlightIncrementalSearchProcessor(), pastes.PartLabels()],
                                           search_buffer_control=search_toolbar.control,
                                           lexer=None),
                             # A long line wraps; the box grows to half the screen before it scrolls.
                             height=_input_height, dont_extend_height=True, wrap_lines=True,
                             get_line_prefix=_before_input),
                ConditionalContainer(frames.Text(lambda: fset.tint("COLOR_WARN", hint.text)),
                                     Condition(lambda: bool(hint.text))),
                ConditionalContainer(
                    Window(BufferControl(buffer=ex_buffer, input_processors=[pastes.PartLabels()]),
                           height=1, get_line_prefix=lambda *_: ":"),
                    filter=has_focus(ex_buffer),
                ),
                search_toolbar,
            ], style=_watched(status_bar.screen_style)),
            floats=[Float(xcursor=True, ycursor=True, transparent=True,
                          content=MultiColumnCompletionsMenu(
                              # prompt_toolkit divides by the width its arrows leave, 0 in 3 columns.
                              extra_filter=has_completions & Condition(lambda: _screen_size().columns > 3)))],
        ),
        focused_element=input_buffer,
    )
    # Whether the frame being drawn starts from a clean screen.
    erased = [False]

    def _ask() -> None:
        frame["asked"] = True
        app.invalidate()

    def _grown() -> None:
        """Ask for a frame of a window's new output. What it says of the turn
        the bars say too, but a turn may print a hundred times a second: while
        one runs they are read every TICK_BUSY_S (`status_bar.tick`), or here
        when that sleeps still."""
        running = turn_active()
        if not running or not frame.get("running") or time.monotonic() - frame["ticked_at"] >= BARS_OLD_S:
            frame["running"] = running
            _ask()
            return
        frame["grown"] = True
        app.invalidate()
        if frame.get("later") is None:
            frame["later"] = asyncio.get_running_loop().call_later(BARS_OLD_S, _later)

    def _later() -> None:
        frame["later"] = None
        if app.is_running and time.monotonic() - frame["ticked_at"] >= BARS_OLD_S:
            _refresh()

    def _before_render(app: Application) -> None:
        erased[0] = app.renderer._last_screen is None
        line = layout.current_window, input_buffer.document
        focused, typed = frame.get("line", (None, None))
        frame["line"] = line
        read, grown = frame.pop("read", False), frame.pop("grown", False)
        if (frame.pop("asked", False) or erased[0] or focused is not line[0]
                or typed == line[1] and not read and not grown):
            drawn.clear()
            frame["ticked_at"] = time.monotonic()
        elif not read:
            return
        frame.update(_frame_settings())
        app.editing_mode, app.min_redraw_interval = frame["editing"], frame["interval"]
        if board is not None:
            # The board panel grew or shrank: what the window shows stays on its rows.
            rows = board.rows(app.output.get_size().rows)
            moved, frame["board_rows"] = rows - frame.get("board_rows", 0), rows
            if moved:
                windows.keep_bottom(moved)

    def _after_render(app: Application) -> None:
        # The mark follows what the frame showed; moving it redraws two
        # blocks and asks for the next frame.
        if time.monotonic() - frame.get("key", 0.0) < KEY_CAUSES_S:
            # The next frame may show what the key did: it is not held back either.
            app._last_redraw_time = 0.0
        windows.mark_folds()
        windows.place_sixels(app, erased[0])

    factory = Application if application_factory is None else application_factory
    app = factory(
        layout=layout,
        key_bindings=kb if key_bindings is None else merge_key_bindings([kb, key_bindings]),
        style=DynamicStyle(lambda: frame["sheet"]),
        # Truecolor always: on TERM=linux prompt_toolkit would otherwise pick
        # 4-bit and snap the bar's hex to the nearest of sixteen colours.
        color_depth=ColorDepth.DEPTH_24_BIT,
        editing_mode=frame["editing"],
        before_render=_before_render,
        after_render=_after_render,
        full_screen=True,
        mouse_support=True,
        min_redraw_interval=frame["interval"],
    )
    # Seconds a lone Esc byte waits to be the start of an arrow or Alt key.
    app.ttimeoutlen = 0.05
    # prompt_toolkit's private names below: without `_update_invalidate_events`
    # js does not start, without `_last_redraw_time` the first key fails.
    # A frame is drawn when it is due, not once the loop has nothing else to do.
    app.max_render_postpone_time = None
    app.key_processor = KeyProcessor(frames.Bindings(app))

    def _key_draws_now(_processor: object) -> None:
        # SCREEN_REDRAWS_MAX paces text that arrives: a key does not wait for
        # the frame that is held back, it gets its own.
        frame["key"] = time.monotonic()
        if app.min_redraw_interval and time.time() - app._last_redraw_time < app.min_redraw_interval:
            app._last_redraw_time, app._invalidated = 0.0, False

    app.key_processor.before_key_press += _key_draws_now
    # The controls that ask for a frame are the same ones at every frame.
    subscribe = app._update_invalidate_events
    app._update_invalidate_events = lambda: None if app._invalidate_events else subscribe()
    windows.invalidate, windows.grown, windows.refresh, windows.hint = _ask, _grown, _refresh, hint.say
    windows.mouse = mouse.Mouse(app, windows, {pane.window: pane.wheel for pane in panes})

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
    the pane is on screen, ``wheel`` what a notch of the wheel over it does."""

    window: Window
    keys: Callable[[int], str]
    shown: Callable[[], bool]
    wheel: Callable[[int], None]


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




def _screen_size() -> Size:
    return get_app().output.get_size()


def _board_panel(board, watched: Callable[..., Callable], style: Callable[[], str]) -> ConditionalContainer:
    """The board panel at the top of the screen: ``board``'s rows on
    ``style`` (COLOR_BOARD_TEXT on COLOR_BOARD_BACKGROUND), the full width,
    one row a subagent; hidden while it has none to show."""

    def _lines() -> list[str]:
        size = _screen_size()
        return board.lines(size.columns, size.rows)

    lines = watched(_lines, [])
    return ConditionalContainer(frames.Text(lambda: "\n".join(lines()), style, lambda: len(lines())),
                                filter=Condition(lambda: bool(lines())))


def _agents_pane(agents, input_buffer: Buffer, handlers: dict[str, Handler], panes: list[KeysPane],
                 watched: Callable[..., Callable], style: Callable[[], str]) -> ConditionalContainer:
    """The agents pane: a title rule over ``agents`` rendered to fit, half
    the screen at most, or all but a few rows of it while its keys' help or
    an opened row needs them, every row of it on ``style`` (COLOR_PANE_BG), with
    the keys it takes while it has the focus; the status bar names those
    keys meanwhile. Adds the agents key's handler to ``handlers`` and the
    pane to ``panes``."""

    def _most(rows: int) -> int:
        # What the screen spares it: its title, the status bar, the input
        # line and a row of the window above it stay on screen.
        return max(3, rows - 4)

    def _lines() -> list[frames.Line]:
        size = _screen_size()
        return frames.lines_of(agents.fragments(size.columns, max(3, size.rows // 2 - 1), _most(size.rows)))

    lines = watched(_lines, [])

    def _title() -> str:
        # A rule across the pane's top naming it, as a window's label names
        # the window under it.
        lead = f"── {msgs.AGENTS_TITLE.words()} "
        return lead + "─" * max(0, _screen_size().columns - text_layout.cells(lead))

    kb = KeyBindings()
    pane = frames.Lines(lambda _columns, _rows: lines(), kb, lambda: _most(_screen_size().rows))

    def focus_pane() -> None:
        agents.shown = True
        get_app().layout.focus(pane)
        get_app().invalidate()

    def focus_input() -> None:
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
                kb.add(*sequence, eager=_esc_alone if sequence == ("escape",) else False)(lambda event, act=act: _press(act))
    panes.append(KeysPane(pane, lambda columns: pane_keys(msgs.AGENTS_PANE, table, columns), lambda: agents.shown,
                          agents.move))

    def _toggle(event) -> None:
        if not agents.shown or not get_app().layout.has_focus(pane):
            focus_pane()
        else:
            focus_input()

    handlers["agents"] = Handler(_toggle)
    return ConditionalContainer(frames.Stack([frames.Text(_title, "bold"), pane], style=style), filter=Condition(lambda: agents.shown))


def type_keys(app: Application, text: str) -> None:
    """``text``, as a terminal sends keys, read by ``app`` as if typed."""
    keys: list[KeyPress] = []
    parser = Vt100Parser(keys.append)
    parser.feed_and_flush(text)
    app.key_processor.feed_multiple(keys)
    app.key_processor.process_keys()


def give_back(app: Application, text: str) -> None:
    """Put ``text``, sent lines that no turn took, ahead of what is in the
    input line; the cursor stays where it was in that."""
    buffer = app.layout.get_buffer_by_name(DEFAULT_BUFFER)
    typed = buffer.document
    text = "\n".join(filter(None, (pastes.collapse(text), typed.text)))
    buffer.set_document(Document(text, len(text) - len(typed.text) + typed.cursor_position), bypass_readonly=True)
    app.invalidate()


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
        # A session of its own: the one it would share is where the REPL's thread looks up which app a key is for.
        with create_app_session(), set_app(app):
            app.layout.container.write_to_screen(
                painted, MouseHandlers(), WritePosition(0, 0, size.columns, size.rows), "", False, None)
            painted.draw_all_floats()
        await asyncio.sleep(0)

    asyncio.run(paint())
    attrs_of = functools.cache(merge_styles([default_ui_style(), app.style]).get_attrs_for_style_str)
    escapes = _EscapeCodeCache(ColorDepth.DEPTH_24_BIT)
    rows: list[str] = []
    for y in range(size.rows):
        cells = painted.data_buffer[y]
        row, last, x = "", None, 0
        while x < size.columns:
            char = cells[x]
            attrs = attrs_of(char.style)
            if attrs != last:
                row += fset.RESET + escapes[attrs]
                last = attrs
            row += char.char
            x += max(char.width, 1)
        rows.append(row + fset.RESET)
    while rows and not fset.plain(rows[-1]).strip():
        rows.pop()
    return "\n".join(rows) + "\n"


@contextlib.contextmanager
def capture_stdio(pane: Pane):
    """Route sys.stdout/sys.stderr into ``pane`` while the app runs."""
    proxy = _ScreenStdout(pane, sys.__stdout__)
    with contextlib.redirect_stdout(proxy), contextlib.redirect_stderr(proxy):
        yield
