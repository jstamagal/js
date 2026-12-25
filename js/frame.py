"""Frames and key bindings of js's screen without prompt_toolkit's repeated work.

A row that shows the same is the same object as in the last frame, and only the
others are written. This replaces parts prompt_toolkit keeps to itself: after an
upgrade a renamed one can go unused without an error. tests/test_frame.py holds
frames, rows and bindings against prompt_toolkit's own."""

from __future__ import annotations

import functools
from collections.abc import Callable, Iterator

from prompt_toolkit import renderer
from prompt_toolkit.application import Application, application, get_app
from prompt_toolkit.application.application import _CombinedRegistry
from prompt_toolkit.cache import SimpleCache
from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import StyleAndTextTuples, split_lines
from prompt_toolkit.key_binding import ConditionalKeyBindings, KeyBindings, KeyBindingsBase
from prompt_toolkit.key_binding.key_bindings import Binding, _MergedKeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Container, HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.screen import Screen
from prompt_toolkit.utils import in_main_thread

from .screen_scrollback import Row, _rows_of, rows_of

Line = tuple[tuple[str, str], ...]

_NOTHING = Row()
_write_frame = renderer._output_screen_diff


def _write_changed_rows(app, output, screen, cursor, color_depth, previous, last_style, is_done, full_screen,
                        attrs_for_style_string, style_string_has_style, size, previous_width):
    """`_write_frame` for a frame that fills the screen: a row that changed is
    written from its first other cell on."""
    if is_done or not full_screen:
        return _write_frame(app, output, screen, cursor, color_depth, previous, last_style, is_done, full_screen,
                            attrs_for_style_string, style_string_has_style, size, previous_width)
    columns = size.columns
    output.hide_cursor()
    if previous is None or previous_width != columns:
        output.disable_autowrap()
        output.reset_attributes()
        output.erase_screen()
        previous = Screen()
    rows, before = screen.data_buffer, previous.data_buffer
    for y in sorted(rows.keys() | before.keys()):
        row, old = rows.get(y, _NOTHING), before.get(y, _NOTHING)
        if row is old or y >= size.rows or row == old:
            continue
        # Blanks at the end are erased: a terminal's own selection would copy written ones.
        end = min(columns, max(row, default=-1) + 1)
        while end and (cell := row[end - 1]).char == " " and not style_string_has_style[cell.style]:
            end -= 1
        x = 0
        while x < end and ((cell := row[x]) is (was := old[x]) or cell == was):
            x += cell.width or 1
        output.cursor_goto(y + 1, x + 1)
        text, style = [], None
        while x < end:
            cell = row[x]
            if cell.style != style:
                output.write("".join(text))
                text, style = [], cell.style
                output.set_attributes(attrs_for_style_string[style], color_depth)
            text.append(cell.char)
            x += cell.width or 1
        output.write("".join(text))
        output.reset_attributes()
        if x < columns:
            output.erase_end_of_line()
    at = screen.get_cursor_position(app.layout.current_window)
    output.cursor_goto(at.y + 1, at.x + 1)
    if screen.show_cursor:
        output.show_cursor()
    return at, None


renderer._output_screen_diff = _write_changed_rows

# prompt_toolkit builds its default bindings per application; a picker shares the REPL's.
application.load_key_bindings = functools.cache(application.load_key_bindings)

_poll_size = Application._poll_output_size


async def _poll_size_without_signal(app: Application) -> None:
    """On the main thread SIGWINCH redraws already; the poll would erase and draw again."""
    if not in_main_thread():
        await _poll_size(app)


Application._poll_output_size = _poll_size_without_signal


class Stack(HSplit):
    """`HSplit`, its rows shared out in batches instead of one at a time. A
    `Dimension`'s weight is ignored."""

    @property
    def _all_children(self) -> list[Container]:
        return self.children  # no empty window between two

    def _divide_heights(self, write_position) -> list[int] | None:
        height = write_position.height
        wanted = [child.preferred_height(write_position.width, height) for child in self.children]
        sizes = [each.min for each in wanted]
        if sum(sizes) > height:
            return None
        turn = 0
        for limit in [each.preferred for each in wanted], [each.max for each in wanted]:
            rows = min(height, sum(limit)) - sum(sizes)
            while rows > 0:
                # A row each in turn: those with room, from the one whose turn it is.
                short = [i for i in (*range(turn, len(sizes)), *range(turn)) if sizes[i] < limit[i]][:rows]
                each = min(rows // len(short), *(limit[i] - sizes[i] for i in short))
                for i in short:
                    sizes[i] += each
                rows -= each * len(short)
                turn = short[-1] + 1
        return sizes


class Text(Window):
    """Lines of text with colour escapes over the whole width, each cut at
    the last column, on ``height`` rows. A line that was in the last frame is
    drawn as the same row object."""

    def __init__(self, text: Callable[[], str], style: str | Callable[[], str] = "",
                 height: Callable[[], int] = lambda: 1) -> None:
        super().__init__(style=style)
        self._text, self._height = text, height
        self._drawn: dict[tuple, Row] = {}

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        return Dimension.exact(self._height())

    def write_to_screen(self, screen, mouse_handlers, write_position, parent_style, erase_bg, z_index) -> None:
        own = self.style() if callable(self.style) else self.style
        self._draw(screen, write_position, f"{parent_style} {own}".strip(), self._text().split("\n"), "", _rows_of)

    def _draw(self, screen, at, style: str, lines: list, blank, laid_out: Callable[..., list[Row]]) -> None:
        last, self._drawn = self._drawn, {}
        buffer = get_app().layout.current_buffer
        # The completions may be drawn over other rows of this frame.
        completing = buffer is not None and buffer.complete_state is not None
        for index in range(at.height):
            key = lines[index] if index < len(lines) else blank, at.width, style
            if key not in last:
                last[key] = laid_out(*key)[0]
            row = self._drawn[key] = last[key]
            screen.data_buffer[at.ypos + index] = row.copy() if completing else row
        screen.height = max(screen.height, at.ypos + at.height)


class Lines(Text):
    """Lines that can take the focus, each (style, text) pieces. Given the
    columns and rows there are, ``lines`` returns them. It takes the rows it
    is given, or with ``most`` one a line and no more than that says."""

    def __init__(self, lines: Callable[[int, int], list[Line]], key_bindings: KeyBindings | None = None,
                 most: Callable[[], int] | None = None) -> None:
        Window.__init__(self, FormattedTextControl(focusable=True, key_bindings=key_bindings))
        self._lines, self._most = lines, most
        self._drawn = {}

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        if self._most is None:
            return Dimension()
        rows = max(1, min(len(self._lines(width, max_available_height)), self._most()))
        return Dimension(min=1, max=rows, preferred=rows)

    def write_to_screen(self, screen, mouse_handlers, write_position, parent_style, erase_bg, z_index) -> None:
        columns, height, top = write_position.width, write_position.height, write_position.ypos
        self._draw(screen, write_position, parent_style, self._lines(columns, height), (),
                   functools.partial(rows_of, first=True))
        screen.visible_windows_to_write_positions[self] = write_position
        screen.set_cursor_position(self, Point(write_position.xpos, top))


def lines_of(fragments: StyleAndTextTuples) -> list[Line]:
    return [tuple(line) for line in split_lines(fragments)]


class Input(Window):
    """Drops Window's style and last-line class; relies on dont_extend_height to cap its rows."""

    def write_to_screen(self, screen, mouse_handlers, write_position, parent_style, erase_bg, z_index) -> None:
        self._write_to_screen_at_index(screen, mouse_handlers, write_position, parent_style, erase_bg)

    def _apply_style(self, new_screen, write_position, parent_style) -> None:
        new_screen.fill_area(write_position, parent_style)


class Bindings(_CombinedRegistry):
    """The key bindings in force, found for the one key pressed: a registry
    of them all is some 1,100 to make. They change with the window that has
    the focus and with the application's own; the rest of the layout has the
    same ones all along."""

    def __init__(self, app) -> None:
        super().__init__(app)
        self._starting: SimpleCache[tuple, KeyBindings] = SimpleCache(maxsize=200)

    def _with(self, key: Keys | str) -> KeyBindings:
        def starting() -> KeyBindings:
            own = KeyBindings()
            own.bindings.extend(_under(self._key_bindings, (key, Keys.Any)))
            return own

        return self._starting.get((self.app.layout.current_window, self.app.key_bindings._version, key), starting)

    def get_bindings_for_keys(self, keys):
        return self._with(keys[0]).get_bindings_for_keys(keys)

    def get_bindings_starting_with_keys(self, keys):
        return self._with(keys[0]).get_bindings_starting_with_keys(keys)


def _under(registry: KeyBindingsBase, first: tuple) -> Iterator[Binding]:
    """The bindings of ``registry`` that start with one of ``first``."""
    if isinstance(registry, _MergedKeyBindings):
        for each in registry.registries:
            yield from _under(each, first)
    elif isinstance(registry, ConditionalKeyBindings):
        for binding in _under(registry.key_bindings, first):
            yield _held(registry, binding)
    else:
        yield from (binding for binding in registry.bindings if binding.keys[0] in first)


# One object for each: prompt_toolkit knows a key that repeats another by its binding.
@functools.lru_cache(2000)
def _held(registry: ConditionalKeyBindings, binding: Binding) -> Binding:
    return Binding(binding.keys, binding.handler, registry.filter & binding.filter, binding.eager,
                   binding.is_global, binding.save_before, binding.record_in_macro)
