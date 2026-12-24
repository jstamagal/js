"""What finds a key's bindings and draws a frame of the REPL's screen where
prompt_toolkit does work that changes nothing: the whole layout walked for a
key, rows shared out one at a time, text laid out again that reads as it did,
and every cell compared with the last frame's. A row that shows the same is
the same object as in the last frame, and only the others are compared and
written."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterator
from itertools import repeat

from prompt_toolkit import renderer
from prompt_toolkit.application import application, get_app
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
from prompt_toolkit.layout.screen import _CHAR_CACHE, Screen

from .screen_scrollback import _HALF, Row, _rows_of

Line = tuple[tuple[str, str], ...]

# A screen row nothing is drawn on.
_NOTHING = _rows_of("", 0, "")[0]

# What prompt_toolkit writes for a frame, given it and the one before.
_write_frame = renderer._output_screen_diff


def _write_changed_rows(app, output, screen, cursor, color_depth, previous, last_style, is_done, full_screen,
                        attrs_for_style_string, style_string_has_style, size, previous_width):
    """`_write_frame`, which goes over every cell, for a frame that fills the
    screen: the same bytes from the rows that are other objects."""
    columns, height = size.columns, size.rows
    if is_done or not full_screen:
        return _write_frame(app, output, screen, cursor, color_depth, previous, last_style, is_done, full_screen,
                            attrs_for_style_string, style_string_has_style, size, previous_width)
    output.hide_cursor()
    at_x, at_y = cursor
    text: list[str] = []  # of one style, from cells side by side

    def write() -> None:
        if text:
            output.write("".join(text))
            text.clear()

    def move(x: int, y: int) -> None:
        nonlocal at_x, at_y, last_style
        write()
        if y > at_y:
            # A newline would draw a background colour.
            output.reset_attributes()
            last_style = None
            output.write("\r\n" * (y - at_y))
            output.cursor_forward(x)
        else:
            if y < at_y:
                output.cursor_up(at_y - y)
            if at_x >= columns - 1:
                output.write("\r")
                output.cursor_forward(x)
            elif x < at_x:
                output.cursor_backward(at_x - x)
            elif x > at_x:
                output.cursor_forward(x - at_x)
        at_x, at_y = x, y

    def end(row: Row) -> int:
        """The last column that shows something."""
        x = min(columns - 1, max(row, default=0))
        while x and (cell := row[x]).char == " " and not style_string_has_style[cell.style]:
            x -= 1
        return x

    if previous is None:
        output.reset_attributes()
        output.disable_autowrap()
    if previous is None or previous_width != columns:
        move(0, 0)
        output.reset_attributes()
        last_style = None
        output.erase_down()
        previous = Screen()
    rows, before = screen.data_buffer, previous.data_buffer
    for y in sorted(rows.keys() | before.keys()):
        row, old = rows.get(y, _NOTHING), before.get(y, _NOTHING)
        if row is old or y >= height or row == old:
            continue
        escapes = screen.zero_width_escapes[y]
        last, old_last = end(row), end(old)
        x = 0
        while x <= last:
            cell, was = row[x], old[x]
            if cell is was or cell.char == was.char and cell.style == was.style:
                x += cell.width or 1
                continue
            if x != at_x or y != at_y or x == columns - 1:
                move(x, y)
            if x in escapes:
                write()
                output.write_raw(escapes[x])
            if cell.style != last_style:
                attrs = attrs_for_style_string[cell.style]
                if not last_style or attrs != attrs_for_style_string[last_style]:
                    write()
                    output.set_attributes(attrs, color_depth)
                last_style = cell.style
            text.append(cell.char)
            x += cell.width or 1
            at_x = x
        write()
        if last < old_last:
            move(last + 1, y)
            output.reset_attributes()
            last_style = None
            output.erase_end_of_line()
    if min(screen.height, height) > previous.height:
        move(0, min(screen.height, height) - 1)
    move(*screen.get_cursor_position(app.layout.current_window))
    output.reset_attributes()
    if screen.show_cursor:
        output.show_cursor()
    return Point(at_x, at_y), None


renderer._output_screen_diff = _write_changed_rows

# prompt_toolkit makes its own 1,100 bindings again for each application; a
# picker over the REPL has the REPL's.
application.load_key_bindings = functools.cache(application.load_key_bindings)


class Stack(HSplit):
    """`HSplit` with the same rows for each child, shared out in as many
    steps as there are children instead of one row at a time."""

    @property
    def _all_children(self) -> list[Container]:
        return self.children  # no empty window between two

    def _divide_heights(self, write_position) -> list[int] | None:
        height = write_position.height
        wanted = [child.preferred_height(write_position.width, height) for child in self.children]
        sizes = [each.min for each in wanted]
        if sum(sizes) > height:
            return None
        limits = [[each.preferred for each in wanted]]
        if not get_app().is_done:
            limits.append([each.max for each in wanted])
        turn = 0
        for limit in limits:
            rows = min(height, sum(limit)) - sum(sizes)
            while rows > 0:
                # A row each in turn: those with room, from the one whose turn it is.
                short = sorted((i for i in range(len(sizes)) if sizes[i] < limit[i]), key=lambda i: (i < turn, i))
                rounds = min((rows - 1) // len(short), min(limit[i] - sizes[i] for i in short))
                each, given = (rounds, short) if rounds else (1, short[:rows])
                for i in given:
                    sizes[i] += each
                rows -= each * len(given)
                turn = given[-1] + 1
        return sizes


def _completing() -> bool:
    """Whether the completions may be drawn over other rows of this frame."""
    buffer = get_app().layout.current_buffer
    return buffer is not None and buffer.complete_state is not None


class Text(Container):
    """Lines of text with colour escapes over the whole width, each cut at
    the last column, on ``height`` rows."""

    def __init__(self, text: Callable[[], str], style: str | Callable[[], str] = "",
                 height: Callable[[], int] = lambda: 1) -> None:
        self._text, self._style, self._height = text, style, height
        self._drawn: tuple = ()
        self._rows: list[Row] = []

    def reset(self) -> None:
        pass

    def get_children(self) -> list[Container]:
        return []

    def preferred_width(self, max_available_width: int) -> Dimension:
        return Dimension()

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        return Dimension.exact(self._height())

    def write_to_screen(self, screen, mouse_handlers, write_position, parent_style, erase_bg, z_index) -> None:
        own = self._style() if callable(self._style) else self._style
        drawn = self._text(), f"{parent_style} {own}".strip(), write_position.width, write_position.height
        if drawn != self._drawn:
            text, style, columns, height = self._drawn = drawn
            lines = text.split("\n")[:height]
            self._rows = [_rows_of(line, columns, style)[0] for line in lines + [""] * (height - len(lines))]
        rows = [row.copy() for row in self._rows] if _completing() else self._rows
        screen.data_buffer.update(enumerate(rows, write_position.ypos))
        screen.height = max(screen.height, write_position.ypos + write_position.height)


class Lines(Window):
    """Lines over the whole width, each (style, text) pieces cut at the last
    column. Given the columns and rows there are, ``lines`` returns them; one
    that was in the last frame is the same row again. It takes the rows it is
    given, or with ``most`` one a line and no more than that says."""

    def __init__(self, lines: Callable[[int, int], list[Line]], key_bindings: KeyBindings | None = None,
                 most: Callable[[], int] | None = None) -> None:
        super().__init__(FormattedTextControl(focusable=True, key_bindings=key_bindings), always_hide_cursor=True)
        self._lines, self._most = lines, most
        self._drawn: dict[tuple, Row] = {}

    def preferred_height(self, width: int, max_available_height: int) -> Dimension:
        if self._most is None:
            return Dimension()
        rows = max(1, min(len(self._lines(width, max_available_height)), self._most()))
        return Dimension(min=1, max=rows, preferred=rows)

    def write_to_screen(self, screen, mouse_handlers, write_position, parent_style, erase_bg, z_index) -> None:
        columns, height, top = write_position.width, write_position.height, write_position.ypos
        lines = self._lines(columns, height)[:height]
        last, self._drawn, completing = self._drawn, {}, _completing()
        for y, line in enumerate(lines + [()] * (height - len(lines)), top):
            key = line, columns, parent_style
            row = last.get(key) or self._drawn.get(key) or _row(line, columns, parent_style)
            self._drawn[key] = row
            screen.data_buffer[y] = row.copy() if completing else row
        screen.height = max(screen.height, top + height)
        screen.visible_windows_to_write_positions[self] = write_position
        screen.set_cursor_position(self, Point(write_position.xpos, top))


def lines_of(fragments: StyleAndTextTuples) -> list[Line]:
    return [tuple(line) for line in split_lines(fragments)]


# Runs of characters of one column each, and what is between them.
_PLAIN = re.compile("[ -~]+|[^ -~]+")


def _row(line: Line, columns: int, own: str) -> Row:
    row = _NOTHING.copy()
    x = 0
    for style, text in ((f"{own} {style}".strip(), part) for style, text in line for part in _PLAIN.findall(text)):
        if text.isascii() and text.isprintable():
            text = text[:columns - x]
            row.update(enumerate(map(_CHAR_CACHE.__getitem__, zip(text, repeat(style))), x))
            x += len(text)
            continue
        for char in text:
            if x >= columns:
                return row
            cell = _CHAR_CACHE[char, style]
            if not cell.width:
                # A combining character joins the one before it.
                before = max(row, default=None)
                while before and not row[before].width:
                    before -= 1  # over the right half of a wide one
                if before is not None:
                    row[before] = _CHAR_CACHE[row[before].char + char, row[before].style]
                continue
            row[x] = cell
            for half in range(x + 1, x + cell.width):
                row[half] = _HALF
            x += cell.width
    if own:
        row.update(dict.fromkeys(range(x, columns), _CHAR_CACHE[" ", own]))
    return row


class Input(Window):
    """The window of the input line. A `Stack` never gives it more rows than
    it asked for, and nothing of js's has a style for a window's last line."""

    def write_to_screen(self, screen, mouse_handlers, write_position, parent_style, erase_bg, z_index) -> None:
        self._write_to_screen_at_index(screen, mouse_handlers, write_position, parent_style, erase_bg)

    def _apply_style(self, new_screen, write_position, parent_style) -> None:
        new_screen.fill_area(write_position, parent_style)


class Bindings(_CombinedRegistry):
    """The key bindings in force, found for the one key pressed: a registry
    of them all is some 1,100 to make, with those prompt_toolkit comes with.
    They change with the window that has the focus and with the application's
    own; no other part of the layout has any."""

    def __init__(self, app) -> None:
        super().__init__(app)
        self._found: tuple = ()
        # Those that start with a key, or with any.
        self._starting: SimpleCache[Keys | str, KeyBindings] = SimpleCache(maxsize=200)
        # Each binding under the condition of a registry that holds it: one
        # object, by which prompt_toolkit knows a key that repeats another.
        self._held: dict[tuple[KeyBindingsBase, Binding], Binding] = {}

    def _with(self, key: Keys | str) -> KeyBindings:
        found = self.app.layout.current_window, self.app.key_bindings._version
        if found != self._found:
            self._found = found
            self._starting.clear()
            self._held.clear()

        def starting() -> KeyBindings:
            own = KeyBindings()
            own.bindings.extend(self._under(self._key_bindings, (key, Keys.Any)))
            return own

        return self._starting.get(key, starting)

    def _under(self, registry: KeyBindingsBase, first: tuple) -> Iterator[Binding]:
        """The bindings of ``registry`` that start with one of ``first``."""
        if isinstance(registry, _MergedKeyBindings):
            for each in registry.registries:
                yield from self._under(each, first)
        elif isinstance(registry, ConditionalKeyBindings):
            for binding in self._under(registry.key_bindings, first):
                held = self._held.get((registry, binding))
                if held is None:
                    held = self._held[registry, binding] = Binding(
                        binding.keys, binding.handler, registry.filter & binding.filter, binding.eager,
                        binding.is_global, binding.save_before, binding.record_in_macro)
                yield held
        else:
            yield from (binding for binding in registry.bindings if binding.keys[0] in first)

    def get_bindings_for_keys(self, keys):
        return self._with(keys[0]).get_bindings_for_keys(keys)

    def get_bindings_starting_with_keys(self, keys):
        return self._with(keys[0]).get_bindings_starting_with_keys(keys)
