"""`js.frame` does the work of some of prompt_toolkit's private functions. Here
it is held against them: an upgrade that changes one, or a fault in js's, shows
as another screen, other rows or another key binding."""

from __future__ import annotations

import asyncio
import io
import random
from types import SimpleNamespace

import pyte
from prompt_toolkit import renderer
from prompt_toolkit.application.application import _CombinedRegistry
from prompt_toolkit.data_structures import Point, Size
from prompt_toolkit.key_binding.key_bindings import KeyBindingsBase
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Window
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.screen import Char, Screen, WritePosition
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import DummyStyleTransformation, default_ui_style
from repl_driver import live_screen

from js import agents_view, frame
from js.screen_scrollback import Row, rows_of

STYLES = ("", "bold", "#ff0000", "bg:#222222", "reverse", "bold #ff0000")
TEXTS = ("plain", " ", "     ", "日本", "é\u0301", "x\u0301y", "\u0301", "\u200b", "│─", "😀", "\x1b", "a\tb", "z" * 30)
WINDOW = Window()


def _writer(columns: int, height: int):
    """What a renderer of a terminal that size hands `_output_screen_diff`."""
    output = Vt100_Output(io.StringIO(), lambda: Size(height, columns))
    attrs = renderer._StyleStringToAttrsCache(default_ui_style().get_attrs_for_style_str, DummyStyleTransformation())
    return output, attrs, renderer._StyleStringHasStyleCache(attrs)


def _screen(rng: random.Random, columns: int, before: Screen | None) -> Screen:
    screen = Screen()
    screen.height = rng.randint(1, 8)
    for y in range(screen.height):
        kind = rng.random()
        if before is not None and kind < 0.3:
            # The same row again, here or elsewhere.
            screen.data_buffer[y] = before.data_buffer[rng.choice((y, rng.randrange(8)))]
        elif kind < 0.8:
            line = [(rng.choice(STYLES), rng.choice(TEXTS)) for _ in range(rng.randrange(8))]
            style = rng.choice(("", "", "bg:#333333"))
            screen.data_buffer[y] = rows_of(line, columns, style, first=True)[0]
            assert screen.data_buffer[y] == rows_of(line, columns, style)[0]
        elif kind < 0.9:
            # A row a window of prompt_toolkit's wrote, with holes in it.
            for x in rng.sample(range(columns), rng.randrange(columns)):
                screen.data_buffer[y][x] = Char(rng.choice("ab "), rng.choice(STYLES))
    if rng.random() < 0.2:
        screen.zero_width_escapes[0][0] = "\x1b[1q"
    screen.show_cursor = rng.random() < 0.5
    screen.set_cursor_position(WINDOW, Point(rng.randrange(columns), rng.randrange(screen.height)))
    return screen


def _shown(columns: int, written: list[str]) -> list[str]:
    terminal = pyte.Screen(columns, 8)
    stream = pyte.Stream(terminal)
    for char in "".join(["\x1b[?7l", *written]):
        stream.feed(char)  # it drops what follows a zero-width space in one piece
    # A bold blank looks as a blank does.
    return [repr([cell._replace(bold=False) if (cell := terminal.buffer[y][x]).data == " " else cell
                  for x in range(columns)]) for y in range(8)]


def test_a_frame_shows_what_prompt_toolkit_would_show():
    rng = random.Random(11)
    app = SimpleNamespace(layout=SimpleNamespace(current_window=WINDOW))
    for _ in range(300):
        width, before = 0, None
        theirs = ours = (Point(0, 0), None)
        written: tuple[list[str], list[str]] = ([], [])
        for _ in range(5):
            columns = width if width and rng.random() < 0.8 else rng.randint(2, 40)
            if columns != width:
                written = ([], [])  # the terminal clears for a frame of another width
            screen = _screen(rng, columns, before if columns == width else None)
            sides = []
            for write, (at, style), out in ((frame._write_frame, theirs, written[0]),
                                            (frame._write_changed_rows, ours, written[1])):
                output, attrs, styled = _writer(columns, 8)
                sides.append(write(app, output, screen, at, ColorDepth.DEPTH_24_BIT, before, style, False, True,
                                   attrs, styled, Size(8, columns), width))
                out.append("".join(output._buffer))
            theirs, ours = sides
            assert ours[0] == theirs[0]
            assert _shown(columns, written[1]) == _shown(columns, written[0])
            width, before = columns, screen


class _Wants(Window):
    def __init__(self, rows: Dimension) -> None:
        super().__init__()
        self.rows = rows

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        return self.rows


def test_a_stack_gives_its_children_the_rows_hsplit_gives_them():
    rng = random.Random(5)
    for _ in range(3000):
        children = []
        for _ in range(rng.randint(1, 9)):
            least = rng.choice((0, 0, 1, 1, 2, 5))
            wanted = least + rng.choice((0, 0, 1, 3, 20))
            children.append(_Wants(Dimension(min=least, preferred=wanted, max=wanted + rng.choice((0, 0, 1, 7, 10**6)))))
        room = WritePosition(0, 0, 80, rng.randint(0, 60))
        rows = HSplit(children)._divide_heights(room)
        # HSplit has an empty window between each two and after the last.
        assert frame.Stack(children)._divide_heights(room) == (None if rows is None else rows[:: 2])


def _starts(registry: KeyBindingsBase) -> set[tuple]:
    return {binding.keys[:n] for binding in registry.bindings for n in range(1, len(binding.keys) + 1)}


def test_a_key_finds_the_bindings_prompt_toolkit_finds():
    def found(bindings) -> list[tuple]:
        return [(binding.keys, binding.handler, binding.filter(), binding.eager(), binding.is_global())
                for binding in bindings]

    async def main() -> None:
        async with live_screen(agents=agents_view.AgentsView(lambda: [])) as live:
            ours, theirs = live.app.key_processor._bindings, _CombinedRegistry(live.app)
            assert isinstance(ours, frame.Bindings)
            theirs._cache = ours._cache  # the completions' menu makes its bindings anew for each that asks
            windows = [window for window in live.app.layout.find_all_windows() if window.content.is_focusable()]
            assert len(windows) >= 4  # the input line, the : line, the search and the agents pane
            for window in windows:
                live.app.layout.focus(window)
                for keys in {*_starts(theirs._key_bindings), ("q",), ("é",), (Keys.Any,), (Keys.Escape, "q")}:
                    mine = ours.get_bindings_for_keys(keys)
                    assert found(mine) == found(theirs.get_bindings_for_keys(keys)), keys
                    assert (found(ours.get_bindings_starting_with_keys(keys))
                            == found(theirs.get_bindings_starting_with_keys(keys))), keys
                    # A key that repeats another is known by its binding, the same object.
                    assert all(one is other for one, other in zip(mine, ours.get_bindings_for_keys(keys)))

    asyncio.run(main())


def _drawn(lines: frame.Lines, columns: int = 30) -> str:
    screen = Screen()
    lines.write_to_screen(screen, None, WritePosition(0, 0, columns, 1), "", False, None)
    return "".join(screen.data_buffer[0][x].char for x in range(columns)).rstrip()


def test_reading_a_row_leaves_it_as_it_is():
    # A row is shared by the frames that show it, and an empty one by all.
    row = rows_of([("", "ab")], 30, "")[0]
    assert [row[x].char for x in range(4)] == ["a", "b", " ", " "]
    assert isinstance(row.copy(), Row) and len(row) == len(row.copy()) == 2


def test_an_accent_stays_on_its_letter_after_other_frames():
    async def main() -> None:
        async with live_screen() as live:
            live.paint()
            assert _drawn(frame.Lines(lambda _columns, _rows: [(("", "cafe\u0301 日\u0301 x"),)])) == "cafe\u0301 日\u0301 x"

    asyncio.run(main())
