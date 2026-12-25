"""The mouse in the REPL (`Mouse`): the wheel scrolls what it is over, a drag
over a window selects text and letting go copies it.

js asks the terminal for its mouse events, so a plain drag no longer selects
in the terminal; with Shift held it does, and js hears nothing of it. The
events are taken out of the keys before prompt_toolkit's key processor sees
them: one that arrives inside `Ctrl-W 2` or while Ctrl-R searches is no key of
it, and none can reach the input line.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import subprocess
import termios
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

from prompt_toolkit.application import Application
from prompt_toolkit.data_structures import Point
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.key_binding import KeyPress
from prompt_toolkit.key_binding.bindings.mouse import typical_mouse_events, xterm_sgr_mouse_events
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Window
from prompt_toolkit.layout.menus import MultiColumnCompletionMenuControl
from prompt_toolkit.layout.screen import _CHAR_CACHE
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType, MouseModifier
from prompt_toolkit.output import Output

from . import clipboard, copy_rows, messages as msgs, terminal_background
from .control_sequences import SGR
from .text_layout import TAB, char_width

if TYPE_CHECKING:
    from .screen import View, Windows
    from .screen_scrollback import Row, _Block

# The rows a notch of the wheel scrolls a window.
WHEEL_ROWS = 3
# Seconds within which a second press on a cell selects its word, a third its line.
CLICK_S = 0.4
# An event this many seconds ago says more may be on their way as js ends,
# and how long one takes to arrive.
IN_USE_S = 1.0
SENT_S = 0.1

_WHEEL = {MouseEventType.SCROLL_UP: -1, MouseEventType.SCROLL_DOWN: 1}
_PASTE, _PASTE_END = "\x1b[200~", "\x1b[201~"
# The start of a sequence at the end of what came, or nothing.
_UNFINISHED = re.compile(r"(?:\x1b(?:\[[<\d;]*|\](?:1(?:1(?:;[\w:/]*\x1b?)?)?)?)?)?\Z")
# A sequence whose first piece acted as Esc, Alt-[ or Alt-] before the rest came.
_LATE = re.compile(r"\x1b(?:\[(?:200~|<\d+;)|\]11;)")
# The background the terminal answers with; or a paste, in which it would be text.
_ANSWER = re.compile(r"\x1b\[200~.*?\x1b\[201~|(\x1b\]11;[\w:/]*(?:\x07|\x1b\\))", re.DOTALL)
_WORD = re.compile(r"[\w@%+~./:=?&#$-]+")
# A place in a scrollback: a line, as its block and which of its lines, and a
# cell of that line, counted on over the rows it wraps to.
Place = tuple[tuple["_Block", int], int]


def report_drags(output: Output) -> None:
    """Have ``output`` ask the terminal for presses, the wheel and moves with
    a button held. prompt_toolkit asks for every move of the mouse."""
    output.enable_mouse_support = lambda: output.write_raw("\x1b[?1002h\x1b[?1006h")  # type: ignore[method-assign]
    output.disable_mouse_support = lambda: output.write_raw("\x1b[?1006l\x1b[?1002l")  # type: ignore[method-assign]


def _hold_unfinished(parser: Vt100Parser, answered: Callable[[str], None], bound: Callable[[str], bool]) -> None:
    """Give ``parser`` a key's sequence once all of it came: over a slow line it
    comes in pieces, and the parser soon reads the first as Esc and typed text.
    A paste too, as the parser looks through all it has of one again at every
    kilobyte that comes. The terminal's answer to `terminal_background.ASK`,
    which may come late, is no key: ``answered`` gets it. Alt-[ and Alt-] start
    alike: one that is ``bound`` acts as soon as Esc does, else it would be a
    bracket typed ahead of a late paste or answer, and waits for what follows."""
    feed, flush = parser.feed, parser.flush
    held: list[str] = []
    pasting = False
    acted = tail = ""

    def give(data: str) -> None:
        parser.feed = feed  # type: ignore[method-assign]  # it calls itself with what follows a paste
        feed(data)
        parser.feed = take  # type: ignore[method-assign]

    def take(data: str) -> None:
        nonlocal pasting, acted, tail
        if acted and _LATE.match(acted + data):
            data = acted + data
        acted = ""
        if not held and "\x1b" not in data:
            give(data)
            return
        held.append(data)
        tail += data
        if not pasting or _PASTE_END in tail:
            data = "".join(held)
            held.clear()
            start = data.find(_PASTE, data.rfind(_PASTE_END) + 1)
            pasting = start >= 0
            if not pasting:
                start = _UNFINISHED.search(data, max(0, len(data) - 32)).start()
            if start < len(data):
                held.append(data[start:])
            data = data[:start]
            if "\x1b]11;" in data:
                for answer in _ANSWER.finditer(data):
                    if answer[1]:
                        answered(answer[1])
                data = _ANSWER.sub(lambda found: "" if found[1] else found[0], data)
            give(data)
        tail = tail[-len(_PASTE_END):]

    def give_up() -> None:
        nonlocal acted
        if held and (held[0] == "\x1b" or held[0] in ("\x1b[", "\x1b]") and bound(held[0][1])):
            acted = held.pop()
            feed(acted)
        flush()

    parser.feed = take  # type: ignore[method-assign]
    parser.flush = give_up  # type: ignore[method-assign]


def read(data: str) -> MouseEvent | None:
    """The event a terminal reports as ``data``, on cells counted from 0;
    None for one prompt_toolkit has no name for."""
    if data[2] == "M":
        code, x, y = (ord(char) % 0xDC00 for char in data[3:6])
        known, x, y = typical_mouse_events.get(code), x - 32, y - 32
    else:
        numbers = re.findall(r"\d+", data)
        if len(numbers) != 3:  # prompt_toolkit takes a colour, `ESC [ 31 m`, for an event
            return None
        code, x, y = map(int, numbers)
        known = xterm_sgr_mouse_events.get((code, data[-1]))
    if known is None:
        return None
    button, kind, modifiers = known
    return MouseEvent(Point(x - 1, y - 1), kind, button, modifiers)


def _cells(line: str, columns: int) -> list[tuple[str, int, int]]:
    """``line`` as its characters and escapes, each with the cells it takes in
    a window ``columns`` wide: the first, and the one after its last
    (`screen_scrollback._rows_of` lays them out so)."""
    found: list[tuple[str, int, int]] = []
    at = 0
    for match in re.finditer(rf"{SGR.pattern}|.", line, re.DOTALL):
        text = match[0]
        room = columns - at % columns
        width = 0 if len(text) > 1 else min(TAB - at % columns % TAB, room) if text == "\t" else char_width(text)
        if width > room:
            at += room
        found.append((text, at, at + width))
        at += width
    return found


def _between(line: str, columns: int, start: int, end: int | None) -> str:
    """``line`` with only the characters on its cells ``start`` to ``end``, and every escape."""
    return "".join(text for text, first, after in _cells(line, columns)
                   if len(text) > 1 or after > start and (end is None or first < end))


class Mouse:
    """The mouse over ``app``'s screen: ``windows`` are its windows, and
    ``wheels`` what a notch of the wheel does over a pane that scrolls."""

    def __init__(self, app: Application, windows: Windows, wheels: dict[Window, Callable[[int], None]]) -> None:
        self._app, self._windows, self._wheels = app, windows, wheels
        # The window a selection is in, from where to where; it stays marked
        # until the next press or key. ``_held``: the button is still down.
        self._view: View | None = None
        self._start: Place | None = None
        self._end: Place | None = None
        self._held = False
        # The last press: its cell, when, and how many came on it in a row.
        self._pressed: tuple[Point, float, int] = (Point(-1, -1), 0.0, 0)
        # The text copied last, which the middle button pastes when no program can say what is selected.
        self._copied = ""
        # One copy at a time: the last one made is the one the clipboard keeps.
        self._copying = asyncio.Lock()
        # When the last event came.
        self._used = float("-inf")
        # How the terminal reads its keys while no screen is up.
        self._terminal: list | None = None
        with contextlib.suppress(OSError, ValueError, termios.error, NotImplementedError):
            self._terminal = termios.tcgetattr(app.input.fileno())
        report_drags(app.output)
        keys, feed = app.key_processor, app.key_processor.feed_multiple
        keys.feed_multiple = lambda presses, first=False: feed(self.take(presses), first)  # type: ignore[method-assign]
        keys.before_key_press += lambda _: self._clear()
        if (parser := getattr(app.input, "vt100_parser", None)) is not None:
            _hold_unfinished(parser, self._background, self._bound)

    def _bound(self, key: str) -> bool:
        """Whether Alt with ``key`` does something now, alone or after the keys pressed."""
        processor = self._app.key_processor
        return any(Keys.Any not in binding.keys and binding.filter()
                   for pressed in ([], [press.key for press in processor.key_buffer])
                   for binding in processor._bindings.get_bindings_for_keys((*pressed, Keys.Escape, key)))

    def _background(self, answer: str) -> None:
        terminal_background.answered(answer)
        self._windows.invalidate()

    @contextlib.contextmanager
    def given_back(self) -> Iterator[None]:
        """What a mouse still turning had sent when this ends is dropped: a
        shell reads it as typed text."""
        try:
            yield
        finally:
            self._drop_sent()

    def give_back(self) -> None:
        """The terminal gets its own screen, paste, mouse and line editing
        back, from a js that is stuck or a program that died on it."""
        os.write(self._app.output.fileno(), b"\x1b[?1006l\x1b[?1002l\x1b[?2004l\x1b[?1049l\x1b[?25h")
        if self._terminal is not None:
            termios.tcsetattr(self._app.input.fileno(), termios.TCSANOW, self._terminal)
        self._drop_sent()

    def _drop_sent(self) -> None:
        """Drop the mouse events on their way when the terminal was told to
        stop; nothing when the mouse was not in use."""
        if time.monotonic() - self._used < IN_USE_S:
            time.sleep(SENT_S)
            with contextlib.suppress(OSError, ValueError, termios.error):
                termios.tcflush(self._app.input.fileno(), termios.TCIFLUSH)

    def take(self, presses: list[KeyPress]) -> list[KeyPress]:
        """``presses`` without the mouse's, which are acted on."""
        events = [read(press.data) for press in presses if press.key == Keys.Vt100MouseEvent]
        if events:
            self._used = time.monotonic()
        for event in events:
            if event is not None and MouseModifier.SHIFT not in event.modifiers:
                self._act(event)
                self._app.invalidate()
        return [press for press in presses if press.key != Keys.Vt100MouseEvent] if events else presses

    def _act(self, event: MouseEvent) -> None:
        x, y = event.position
        kind, step = event.event_type, _WHEEL.get(event.event_type)
        pane = self._pane(x, y)
        if not self._held and pane is not None and isinstance(pane.content, MultiColumnCompletionMenuControl):
            self._app.renderer.mouse_handlers.mouse_handlers[y][x](event)
        elif step is not None and pane in self._wheels:
            self._wheels[pane](step)
        elif step is not None:
            self._windows.turn(step * WHEEL_ROWS, self._window(y))
            if self._held:
                self._end = self._place(x, y)
        elif kind == MouseEventType.MOUSE_DOWN and event.button == MouseButton.MIDDLE:
            self._app.create_background_task(self._paste())
        elif kind == MouseEventType.MOUSE_DOWN and event.button == MouseButton.LEFT:
            self._press(event.position)
        elif kind == MouseEventType.MOUSE_MOVE and self._held:
            self._end = self._place(x, y)
            self._pressed = Point(-1, -1), 0.0, 1  # no click: the next press is a first one
        elif kind == MouseEventType.MOUSE_UP and self._held:
            self._held = False
            if self._start == self._end and self._pressed[2] == 1:
                self._clear()
            else:
                self._app.create_background_task(self._copy(self._view, self._taken()))

    # -- what is under it ------------------------------------------------------

    def _pane(self, x: int, y: int) -> Window | None:
        """The pane drawn at a cell, the topmost; None over a window."""
        screen = self._app.renderer.last_rendered_screen
        found = None
        for pane, at in screen.visible_windows_to_write_positions.items() if screen is not None else ():
            if at.xpos <= x < at.xpos + at.width and at.ypos <= y < at.ypos + at.height:
                found = pane
        return found

    def _window(self, y: int) -> View | None:
        """The window drawn on screen row ``y``."""
        numbers = sorted(self._windows.visible, key=lambda number: number != self._windows.current)
        views = [self._windows.view(number) for number in numbers]
        return next((view for view in views if view.window.y <= y < view.window.y + len(view.window.shown)), None)

    def _place(self, x: int, y: int) -> Place:
        """The place at a cell; at one outside the window the selection is in, the nearest."""
        window = self._view.window
        row = max(0, min(y - window.y, len(window.lines) - 1))
        x = 0 if y < window.y else window.columns - 1 if y >= window.y + len(window.lines) else x
        line = window.lines[row]
        above = row - window.lines.index(line) + (window.skip if line == window.lines[0] else 0)
        return self._view.scrollback.line_anchor(line), above * window.columns + x

    # -- selecting -------------------------------------------------------------

    def _press(self, at: Point) -> None:
        self._clear()
        cell, when, count = self._pressed
        now = time.monotonic()
        count = count % 3 + 1 if cell == at and now - when < CLICK_S else 1
        self._pressed = at, now, count
        view = self._window(at.y)
        if view is None or self._pane(*at) is not None or view.scrollback.line_anchor(0) is None:
            return
        self._view, self._held = view, True
        view.window.over = self._draw
        self._start = self._end = self._place(*at)
        if count == 2:
            self._word()
        elif count == 3:
            self._line()

    def _word(self) -> None:
        """Select the word pressed on, or nothing between words."""
        anchor, cell = self._start
        window = self._view.window
        cells = [each for each in _cells(self._view.scrollback.line(self._view.scrollback.anchored_line(anchor)),
                                         window.columns) if len(each[0]) == 1]
        for word in _WORD.finditer("".join(text for text, _, _ in cells)):
            first, last = cells[word.start()][1], cells[word.end() - 1][2] - 1
            if first <= cell <= last:
                self._start, self._end = (anchor, first), (anchor, last)
                return
        self._clear()

    def _line(self) -> None:
        """Select the line pressed on, all the rows it was broken into."""
        scrollback = self._view.scrollback
        first = last = scrollback.anchored_line(self._start[0])
        while first and copy_rows.goes_on(scrollback.line(first)):
            first -= 1
        while last + 1 < scrollback.line_count and copy_rows.goes_on(scrollback.line(last + 1)):
            last += 1
        after = max((cells[2] for cells in _cells(scrollback.line(last), self._view.window.columns)), default=1)
        self._start, self._end = (scrollback.line_anchor(first), 0), (scrollback.line_anchor(last), max(0, after - 1))

    def _clear(self) -> None:
        if self._view is not None:
            self._view.window.over = None
            self._view, self._held = None, False
            self._app.invalidate()

    def _selected(self) -> tuple[tuple[int, int], tuple[int, int]]:
        """The line and cell the selection starts at, and those it ends before."""
        first, last = sorted((self._view.scrollback.anchored_line(anchor), cell) for anchor, cell in (self._start, self._end))
        return first, (last[0], last[1] + 1)

    def _draw(self, shown: list[Row]) -> list[Row]:
        """``shown``, the rows of the selection's window, with what is selected in reverse."""
        window = self._view.window
        first, end = self._selected()
        drawn, above = list(shown), window.skip
        for index, line in enumerate(window.lines):
            above = above + 1 if index and line == window.lines[index - 1] else above if not index else 0
            at = above * window.columns
            start = first[1] - at if line == first[0] else 0
            stop = end[1] - at if line == end[0] else window.columns
            if not first[0] <= line <= end[0] or start >= window.columns or stop <= 0:
                continue
            row = drawn[index] = shown[index].copy()
            for x in range(max(0, start), min(stop, max(row, default=-1) + 1)):
                row[x] = _CHAR_CACHE[row[x].char, f"{row[x].style} reverse"]
        return drawn

    def _taken(self) -> list[str]:
        """The lines selected, the first and the last cut to what is."""
        scrollback, columns = self._view.scrollback, self._view.window.columns
        (first, start), (last, end) = self._selected()
        rows = [scrollback.line(line) for line in range(first, last + 1)]
        rows[-1] = _between(rows[-1], columns, 0, end)
        rows[0] = _between(rows[0], columns, start, None)
        return rows

    async def _copy(self, view: View, rows: list[str]) -> None:
        """Copy what ``rows`` hold; a failure is said in ``view``."""
        text = await asyncio.to_thread(copy_rows.text_of, rows)
        if not text.strip():
            return
        self._copied = text
        try:
            async with self._copying:
                await clipboard.copy(text, selected=True)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            view.pane.print(msgs.failure_line(str(error)) + "\n")

    async def _paste(self) -> None:
        """Paste what was selected last into the input line, as the terminal
        does with the middle button when it has the mouse."""
        selected = await clipboard.selection()
        text = self._copied if selected is None else selected
        if text:
            self._app.key_processor.feed(KeyPress(Keys.BracketedPaste, text))
            self._app.key_processor.process_keys()
