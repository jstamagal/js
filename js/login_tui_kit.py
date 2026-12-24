"""The parts every tab of `js auth login` draws with (`js.login_tui`).

A screen line is a list of parts, each a palette name and its text
(`Part`); `palette` turns the names into the theme's colours, read from the
/fset roles COLOR_SUMMARY_* and COLOR_STATUS_*, so a theme recolours the
whole screen. The house look is js's exit summary: a `┌──────[ title ]` top
line that fades out as `---─--──-- -- -   -`, teal labels, bright values,
gold for money and green and red for good and bad.

`LineEdit` is the one-line text field every form and search box uses,
`TextEdit` the small multi-line editor for JSON values, and `View` what each
screen of a tab is: what it draws (`Body`) and what each key does to it. A
view that is a list is a `ListView`, with a filter to type a `SearchList`:
it says what its rows are and how one is drawn, and only the rows on the
screen are drawn (`Drawn`).
Everything here is plain data and text, so a screen can be drawn and driven
without a terminal.
"""

from __future__ import annotations

import textwrap
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from prompt_toolkit.utils import get_cwidth

from . import fset, messages as msgs
from .text_layout import elide

Part = tuple[str, str]   # (a palette name, text)
Line = list[Part]

TOP = "┌──────"
MID = "├──────"
BOTTOM = "└──"
EDGE = "│"
FADE_EDGE = ":"
RULE = "─"
FADE = "---─--──-- -- -   -"
ON = "●"
OFF = "○"
CHECKED = "[x]"
UNCHECKED = "[ ]"
POINTER = "❯"
THUMB = "┃"
TRACK = "│"
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

_COLOURS = {
    "frame": "COLOR_SUMMARY_FRAME", "title": "COLOR_SUMMARY_TITLE", "label": "COLOR_SUMMARY_LABEL",
    "value": "COLOR_SUMMARY_VALUE", "quiet": "COLOR_SUMMARY_QUIET", "money": "COLOR_SUMMARY_MONEY",
    "good": "COLOR_SUMMARY_GOOD", "bad": "COLOR_SUMMARY_BAD", "bar": "COLOR_SUMMARY_BAR",
    "status_text": "COLOR_STATUS_TEXT", "status_bg": "COLOR_STATUS_BACKGROUND",
}
# Parts a highlighted row keeps the colour of; the rest take its text colour.
KEEP_ON_SELECTED = frozenset({"good", "bad", "money", "cursor"})


def palette() -> dict[str, str]:
    """Each part's prompt_toolkit style in the theme's colours; without
    colour (NO_COLOR) bold and reverse stand in."""
    if not fset.colour_on():
        return {"frame": "", "title": "bold", "label": "", "value": "bold", "plain": "", "quiet": "",
                "money": "", "good": "bold", "bad": "bold", "pill": "reverse bold", "tab": "",
                "selected": "reverse", "selected_text": "", "cursor": "reverse", "field": "underline",
                "alert": "reverse bold", "heading": "bold underline", "": ""}
    c = {name: colour or "" for name, colour in zip(_COLOURS, fset.hexes(_COLOURS.values()), strict=True)}

    def fg(name: str, *extra: str) -> str:
        return " ".join(part for part in (f"fg:{c[name]}" if c[name] else "", *extra) if part)

    status = " ".join(part for part in (f"bg:{c['status_bg']}" if c["status_bg"] else "reverse",
                                        f"fg:{c['status_text']}" if c["status_text"] else "") if part)
    return {
        "frame": fg("frame"), "title": fg("title", "bold"), "label": fg("label"), "value": fg("value", "bold"),
        "plain": fg("value"), "quiet": fg("quiet"), "money": fg("money", "bold"), "good": fg("good", "bold"),
        "bad": fg("bad", "bold"), "pill": f"{status} bold", "tab": fg("label"),
        "selected": f"bg:{c['bar']}" if c["bar"] else "reverse", "selected_text": fg("value", "bold"),
        "cursor": "reverse", "field": fg("value", "underline"),
        "alert": " ".join(part for part in (f"bg:{c['bad']}" if c["bad"] else "reverse",
                                            f"fg:{c['status_text']}" if c["status_text"] else "", "bold") if part),
        "heading": fg("title", "bold", "underline"),
        "": "",
    }


# ---------------------------------------------------------------------------
# Text that fits
# ---------------------------------------------------------------------------

def width(parts: Sequence[Part]) -> int:
    return sum(get_cwidth(text) for _name, text in parts)


def pad(text: str, cells: int) -> str:
    """``text`` cut or padded with spaces to ``cells`` cells."""
    text = elide(text, cells)
    return text + " " * (cells - get_cwidth(text))


def rpad(text: str, cells: int) -> str:
    """``text`` cut or right-aligned in ``cells`` cells."""
    text = elide(text, cells)
    return " " * (cells - get_cwidth(text)) + text


def fit(parts: Sequence[Part], room: int, fill: str = "") -> Line:
    """``parts`` cut to ``room`` cells in all and padded to fill them, the
    padding in part ``fill``."""
    out: Line = []
    used = 0
    for name, text in parts:
        left = room - used
        if left <= 0:
            break
        piece = elide(text, left) if get_cwidth(text) > left else text
        out.append((name, piece))
        used += get_cwidth(piece)
    if used < room:
        out.append((fill, " " * (room - used)))
    return out


def wrap(text: str, room: int) -> list[str]:
    """``text`` wrapped to ``room`` cells, its own line breaks kept."""
    out: list[str] = []
    for paragraph in text.split("\n"):
        out.extend(textwrap.wrap(paragraph, max(8, room), break_on_hyphens=False) or [""])
    return out


def wrapped(name: str, text: str, room: int) -> list[Line]:
    """`wrap`, each line a part ``name``."""
    return [[(name, line)] for line in wrap(text, room)]


def fade_rule(room: int, lead: str = "") -> str:
    """A rule ``room`` cells wide after ``lead``, fading out at its end."""
    fill = room - get_cwidth(lead)
    fade = FADE if fill >= get_cwidth(FADE) + 4 else ""
    return lead + RULE * max(0, fill - get_cwidth(fade)) + fade


def frame_line(corner: str, title: Sequence[Part], room: int) -> Line:
    """`┌──────[ title ]────---─--──-- -- -   -` across ``room`` cells; the
    title's own parts keep their colours."""
    if not title:
        return fit([("frame", fade_rule(room, corner))], room)
    inner = list(title)
    budget = max(4, room - get_cwidth(corner) - 4 - 6)
    if width(inner) > budget:
        inner = fit(inner, budget)
        while inner and not inner[-1][1].strip():
            inner.pop()
    head: Line = [("frame", corner), ("frame", "["), ("", " "), *inner, ("", " "), ("frame", "]")]
    rest = room - width(head)
    return fit([*head, ("frame", fade_rule(rest))], room)


def keys_hint(text: str, room: int | None = None) -> Line:
    """A hint bar from a hint message, `KEY what it does · KEY …`: each key
    in the label colour, what it does quiet. Past ``room`` cells the items
    before the last go, from the end, until it fits."""
    items = [part for part in text.split(" · ") if part]
    if room is not None:
        while len(items) > 2 and get_cwidth(" " + " · ".join(items)) > room:
            del items[-2]
    out: Line = [("", " ")]
    for index, item in enumerate(items):
        key, _space, does = item.partition(" ")
        if index:
            out.append(("quiet", " · "))
        out.extend([("label", key), ("quiet", " " + does if does else "")])
    return out


def humanize_tokens(count: int | None) -> str:
    """1000000 as 1m, 200000 as 200k; "" for none."""
    if not count:
        return ""
    if count >= 1_000_000:
        value = count / 1_000_000
        return f"{value:.1f}".rstrip("0").rstrip(".") + "m"
    if count >= 1000:
        return f"{round(count / 1000)}k"
    return str(count)


def money(value: float | None) -> str:
    if value is None:
        return "?"
    if value >= 10 or value == int(value):
        return f"{value:g}"
    return f"{value:.2f}".rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------
# Text fields
# ---------------------------------------------------------------------------

def is_text_key(key: str) -> bool:
    """Whether ``key`` (a `key_name`) is a character to type."""
    return len(key) == 1 and key.isprintable()


class LineEdit:
    """One line of text being typed: the text and where the cursor is."""

    def __init__(self, text: str = "", *, secret: bool = False) -> None:
        self.set(text)
        self.secret = secret

    def set(self, text: str) -> None:
        self.text = text
        self.pos = len(text)

    def insert(self, text: str) -> None:
        self.text = self.text[:self.pos] + text + self.text[self.pos:]
        self.pos += len(text)

    def paste(self, data: str) -> None:
        self.insert(data.split("\n")[0])

    def line(self) -> tuple[int, int]:
        """Where the line the cursor is on starts and ends in the text."""
        end = self.text.find("\n", self.pos)
        return self.text.rfind("\n", 0, self.pos) + 1, len(self.text) if end < 0 else end

    def key(self, key: str, data: str = "") -> bool:
        """Apply ``key``; whether it was an editing key."""
        pos = self.pos
        start, end = self.line()
        if key == "paste":
            self.paste(data.replace("\r\n", "\n").replace("\r", "\n"))
        elif is_text_key(key):
            self.insert(key)
        elif key in ("left", "c-b"):
            self.pos = max(0, pos - 1)
        elif key in ("right", "c-f"):
            self.pos = min(len(self.text), pos + 1)
        elif key in ("home", "c-a"):
            self.pos = start
        elif key in ("end", "c-e"):
            self.pos = end
        elif key == "backspace":
            self.cut(max(0, pos - 1), pos)
        elif key in ("delete", "c-d"):
            self.cut(pos, pos + 1)
        elif key == "c-u":
            self.cut(start, pos)
        elif key == "c-k":
            self.cut(pos, end)
        elif key == "c-w":
            word = self.text[start:pos].rstrip(" ")
            self.cut(start + word.rfind(" ") + 1, pos)
        else:
            return False
        return True

    def cut(self, start: int, end: int) -> None:
        self.text = self.text[:start] + self.text[end:]
        self.pos = start

    def shown(self, hide: bool) -> str:
        return "•" * len(self.text) if hide and self.secret else self.text

    def render(self, room: int, *, focused: bool, hide: bool = False, placeholder: str = "",
               style: str = "value") -> Line:
        """The field ``room`` cells wide: its text scrolled so the cursor
        shows, the cursor drawn when ``focused``; ``placeholder`` quiet in an
        empty field."""
        text = self.shown(hide)
        if not text and not focused:
            return fit([("quiet", placeholder)], room)
        if not text and focused:
            return fit([("cursor", " "), ("quiet", " " + placeholder if placeholder else "")], room)
        pos = self.pos
        # Keep the cursor inside the room: as much before it as fits.
        start, left = pos, room - 2
        while start and (left := left - get_cwidth(text[start - 1])) >= 0:
            start -= 1
        visible = text[start:]
        cursor = pos - start
        if not focused:
            return fit([(style, visible)], room)
        before, at, after = visible[:cursor], visible[cursor:cursor + 1] or " ", visible[cursor + 1:]
        return fit([(style, before), ("cursor", at), (style, after)], room)


class TextEdit(LineEdit):
    """Several lines of text being typed, for a JSON value."""

    top = 0

    def paste(self, data: str) -> None:
        first, *rest = data.split("\n")
        self.insert(first)
        for piece in rest:
            self.key("enter")
            self.insert(piece)

    def key(self, key: str, data: str = "") -> bool:
        start, end = self.line()
        column = self.pos - start
        if key == "enter":
            line = self.text[start:end]
            self.insert("\n" + " " * (len(line) - len(line.lstrip(" "))))
        elif key == "tab":
            self.insert("  ")
        elif key == "up":
            if start:
                self.pos = min(self.text.rfind("\n", 0, start - 1) + 1 + column, start - 1)
        elif key == "down":
            if end < len(self.text):
                self.pos = end + 1
                self.pos = min(end + 1 + column, self.line()[1])
        else:
            return super().key(key, data)
        return True

    def draw(self, room: int, height: int) -> list[Line]:
        """The ``height`` lines around the cursor, numbered."""
        lines = self.text.split("\n")
        row = self.text.count("\n", 0, self.pos)
        column = self.pos - self.line()[0]
        self.top = max(row - height + 1, min(self.top, row))
        out: list[Line] = []
        for index, line in enumerate(lines[self.top:self.top + height], self.top):
            number = ("quiet", f"{index + 1:>3} ")
            if index == row:
                start = max(0, column - (room - 6))
                out.append(fit([number, ("value", line[start:column]), ("cursor", line[column:column + 1] or " "),
                                ("value", line[column + 1:])], room))
            else:
                out.append(fit([number, ("value", line)], room))
        return out


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

class Drawn(Sequence):
    """``count`` lines, each drawn by ``draw`` when it is looked at: of a
    long list only the lines on the screen are."""

    def __init__(self, count: int, draw: Callable[[int], Line]) -> None:
        self.count = count
        self.draw = draw

    def __len__(self) -> int:
        return self.count

    def __getitem__(self, index: int) -> Line:
        return self.draw(index)


@dataclass
class Body:
    """What a view draws inside the frame.

    ``lines`` scroll, with ``cursor`` the one highlighted (its index) and a
    scrollbar when they do not fit; ``head`` stays above them (a search box,
    a row of tabs) and ``foot`` below them, under a rule titled
    ``foot_title`` (the highlighted row's description). What a click on a
    line does is the view's `click`."""

    lines: Sequence[Line] = field(default_factory=list)
    cursor: int | None = None
    head: list[Line] = field(default_factory=list)
    foot: list[Line] = field(default_factory=list)
    foot_title: Line = field(default_factory=list)
    # How many rows the foot may take at most, when it has more.
    foot_max: int | None = None


Click = Callable[[int], None]   # what a click does, given its column


class View:
    """One screen of a tab. The screen (`js.login_tui.LoginScreen`) asks it
    for its `title`, `body` and `hints`, and hands it each key; a view goes
    to another by `app.push` and back by `app.pop`."""

    # Whether typed characters belong to this view (a text field or search
    # box has the focus), so the tab keys and digits are not the screen's.
    typing = False

    def __init__(self, app: Any) -> None:
        self.app = app
        self.top = 0

    def title(self) -> Line:
        raise NotImplementedError

    def body(self, room: int, height: int) -> Body:
        raise NotImplementedError

    def hints(self) -> str:
        """The hint bar: `KEY what it does · KEY …` (`keys_hint`)."""
        raise NotImplementedError

    def key(self, key: str, data: str = "") -> bool:
        """Handle ``key``; whether it did anything."""
        raise NotImplementedError

    def click(self, line: int) -> Click | None:
        """What a click on line ``line`` of the body does."""
        return None

    def head_click(self, line: int) -> Click | None:
        """The same for a line of the head."""
        return None

    def scroll(self, step: int) -> None:
        """The mouse wheel turned ``step`` rows."""
        self.key("down" if step > 0 else "up")


class ListView(View):
    """A view of ``rows`` with a cursor on one. ``adds`` are the lines under
    them that make a new row; the cursor goes on to those."""

    rows: Sequence[Any] = ()
    adds: tuple[msgs.Message, ...] = ()

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.cursor = 0
        self.above = 0  # how many lines the body has over the first row

    def heading(self, index: int) -> bool:
        """Whether row ``index`` is a section title, which the cursor skips."""
        return False

    def current(self) -> Any:
        """The row under the cursor; None on a line that adds one."""
        rows = self.rows
        return rows[self.cursor] if self.cursor < len(rows) else None

    def move(self, step: int) -> None:
        """The cursor ``step`` rows on, past headings; back over them at an end."""
        count = len(self.rows) + len(self.adds)
        target = max(0, min(count - 1, self.cursor + step))
        ahead, behind = range(target, count), range(min(target, count - 1), -1, -1)
        for index in (*ahead, *behind) if step > 0 else (*behind, *ahead):
            if not self.heading(index):
                self.cursor = index
                return

    def listed(self, rows: Sequence[Any], draw: Callable[[int, Any], Line], *, above: Sequence[Line] = (),
               **rest: Any) -> Body:
        """The body of ``rows``, each drawn by ``draw`` from its index and
        itself, under the lines ``above`` them."""
        self.above = len(above)
        self.cursor = max(0, min(self.cursor, len(rows) + len(self.adds) - 1))
        add_at = self.above + len(rows) + 1

        def line(index: int) -> Line:
            if index < self.above:
                return above[index]
            if index >= add_at:
                return [("label", self.adds[index - add_at].text())]
            index -= self.above
            return draw(index, rows[index]) if index < len(rows) else []

        return Body(lines=Drawn(add_at + len(self.adds) if self.adds else add_at - 1, line),
                    cursor=self.above + self.cursor + (self.cursor >= len(rows)), **rest)

    def click(self, line: int) -> Click | None:
        """The cursor goes to the row, or `press` when it is there."""
        index, count = line - self.above, len(self.rows)
        if index > count:
            index -= 1
        elif index == count:
            return None
        if not 0 <= index < count + len(self.adds) or self.heading(index):
            return None

        def clicked(_column: int) -> None:
            if index == self.cursor:
                self.press()
            else:
                self.cursor = index
        return clicked

    def press(self) -> None:
        """A click on the row under the cursor."""
        self.key("enter")


_STEPS = {"up": -1, "down": 1, "c-p": -1, "c-n": 1, "pageup": -10, "pagedown": 10, "home": -10**6, "end": 10**6}


def page_keys(key: str, *, letters: bool = False) -> int | None:
    """How far a movement key moves a list cursor, `j` and `k` among them
    with ``letters``; None for another key."""
    if letters and key in ("j", "k"):
        return 1 if key == "j" else -1
    return _STEPS.get(key)


def matches(text: str, query: str) -> bool:
    """Whether every word of ``query`` is in ``text``, any case; or, for one
    word, its letters in order at the start of a word of ``text``."""
    words = query.lower().split()
    if not words:
        return True
    lowered = text.lower()
    if all(word in lowered for word in words):
        return True
    squeezed = "".join(words)
    parts = lowered.replace("/", " ").replace("-", " ").replace("_", " ").split()
    return any("".join(parts[start:]).startswith(squeezed) for start in range(len(parts)))


def typeahead_matches(text: str, query: str) -> bool:
    """Whether ``query``, spaces and case ignored, begins at a word of ``text``
    and runs on through the words after it: `open r` finds OpenRouter,
    `router` does not. The provider list is long; this keeps what a few
    letters find short."""
    prefix = "".join(query.casefold().split())
    words = text.casefold().split()
    return not prefix or any("".join(words[start:]).startswith(prefix) for start in range(len(words)))


def search_line(edit: LineEdit, room: int, *, shown: int, total: int, focused: bool = True,
                placeholder: str = "") -> Line:
    """A search box: `› text` and, at its right, how many rows match."""
    count = f"{shown}/{total}" if edit.text else str(total)
    field_room = max(4, room - 4 - get_cwidth(count))
    return [("label", "› "), *edit.render(field_room, focused=focused, placeholder=placeholder),
            ("", "  "), ("quiet", count)]


def described(help_text: str, room: int, extra: Sequence[Line] = ()) -> list[Line]:
    """A description area: ``help_text`` wrapped quiet, then ``extra``."""
    return [*(wrapped("plain", help_text, room) if help_text else []), *extra]


class PromptView(View):
    """One line to type, alone in the frame: a name, a key, a model id.
    Enter hands the text to ``on_submit``, which returns why it cannot take
    it (the field stays) or None (the view closes first, so ``on_submit``
    may open the next one)."""

    typing = True

    def __init__(self, app: Any, title: str, label: str, on_submit: Callable[[str], str | None], *,
                 text: str = "", secret: bool = False, help_text: str = "", placeholder: str = "") -> None:
        super().__init__(app)
        self._title = title
        self.label = label
        self.edit = LineEdit(text, secret=secret)
        self.on_submit = on_submit
        self.help_text = help_text
        self.placeholder = placeholder
        self.error = ""

    def title(self) -> Line:
        return [("title", self._title)]

    def body(self, room: int, height: int) -> Body:
        label = self.label + "  "
        field_room = max(8, room - get_cwidth(label))
        line: Line = [("label", label), *self.edit.render(field_room, focused=True, hide=self.app.hidden,
                                                         placeholder=self.placeholder)]
        lines: list[Line] = [[], line]
        if self.error:
            lines += [[], *wrapped("bad", self.error, room)]
        return Body(lines=lines, foot=described(self.help_text, room), foot_title=[("label", self.label)])

    def hints(self) -> str:
        return msgs.LOGIN_HINT_PROMPT.text()

    def key(self, key: str, data: str = "") -> bool:
        if key == "escape":
            self.app.pop()
            return True
        if key == "enter":
            self.app.pop()
            error = self.on_submit(self.edit.text)
            if error:
                self.error = error
                self.app.push(self)
            return True
        if self.edit.key(key, data):
            self.error = ""
            return True
        return False


@dataclass
class PickItem:
    """A row of a `ListPicker`: the value it picks, how it is drawn, the text
    a search matches and what the description area says about it. A
    ``heading`` row is a section title the cursor skips."""

    value: Any
    parts: Line
    search: str = ""
    help: str = ""
    heading: bool = False


class SearchList(ListView):
    """A list to pick one row from, filtered as you type. Enter closes it
    and hands the row under the cursor to `pick`. A subclass says which rows
    answer a search (`found`)."""

    typing = True

    def __init__(self, app: Any, title: str, on_pick: Callable[[Any], None]) -> None:
        super().__init__(app)
        self._title = title
        self.on_pick = on_pick
        self.edit = LineEdit()

    def found(self, query: str) -> list[Any]:
        raise NotImplementedError

    def pick(self, row: Any) -> None:
        self.on_pick(row)

    def title(self) -> Line:
        return [("title", self._title)]

    def refilter(self) -> None:
        self.rows = self.found(self.edit.text)
        self.cursor = 0
        self.move(0)

    def key(self, key: str, data: str = "") -> bool:
        step = page_keys(key)
        if step is not None and key not in ("home", "end"):
            self.move(step)
        elif key == "escape" and not self.edit.text:
            self.app.pop()
        elif key == "escape":
            self.edit.set("")
            self.refilter()
        elif key == "enter":
            if self.rows and not self.heading(self.cursor):
                self.app.pop()
                self.pick(self.rows[self.cursor])
        elif self.edit.key(key, data):
            self.refilter()
        else:
            return False
        return True


class ListPicker(SearchList):
    """A `SearchList` of `PickItem`s; ``on_pick`` gets the row's value."""

    def __init__(self, app: Any, title: str, items: Sequence[PickItem], on_pick: Callable[[Any], None], *,
                 current: Any = None, placeholder: str = "", foot_title: str = "",
                 match: Callable[[str, str], bool] = matches) -> None:
        super().__init__(app, title, on_pick)
        self.match = match
        self.items = items
        self.total = sum(not item.heading for item in items)
        self.placeholder = placeholder
        self.foot_title = foot_title
        self.refilter()
        self.cursor = next((i for i, item in enumerate(self.rows) if not item.heading and item.value == current),
                           self.cursor)

    def heading(self, index: int) -> bool:
        return self.rows[index].heading

    def pick(self, row: PickItem) -> None:
        self.on_pick(row.value)

    def found(self, query: str) -> list[PickItem]:
        if not query:
            return list(self.items)
        out: list[PickItem] = []
        heading: PickItem | None = None
        for item in self.items:
            if item.heading:
                heading = item
            elif self.match(item.search or "".join(text for _n, text in item.parts), query):
                if heading is not None:
                    out.append(heading)
                    heading = None
                out.append(item)
        return out

    def body(self, room: int, height: int) -> Body:
        shown = sum(not item.heading for item in self.rows)
        head = [search_line(self.edit, room, shown=shown, total=self.total, placeholder=self.placeholder), []]
        if not shown:
            return Body(lines=[*(item.parts for item in self.rows), [("quiet", msgs.LOGIN_PICK_NOTHING.text())]], head=head)
        text = self.rows[self.cursor].help
        return self.listed(self.rows, lambda _index, item: item.parts, head=head, foot=described(text, room),
                           foot_title=[("label", self.foot_title)] if text and self.foot_title else [])

    def hints(self) -> str:
        return msgs.LOGIN_HINT_PICK.text()
