"""The parts every tab of `js --login` draws with (`js.login_tui`).

A screen line is a list of parts, each a palette name and its text
(`Part`); `palette` turns the names into the theme's colours, read from the
/fset roles COLOR_SUMMARY_* and COLOR_STATUS_*, so a theme recolours the
whole screen. The house look is js's exit summary: a `┌──────[ title ]` top
line that fades out as `---─--──-- -- -   -`, teal labels, bright values,
gold for money and green and red for good and bad.

`LineEdit` is the one-line text field every form and search box uses,
`TextEdit` the small multi-line editor for JSON values, and `View` what each
screen of a tab is: what it draws (`Body`) and what each key does to it.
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


def cut(text: str, room: int) -> str:
    """``text`` cut to ``room`` cells, with … where it was cut."""
    if room <= 0:
        return ""
    if get_cwidth(text) <= room:
        return text
    out: list[str] = []
    used = 0
    for char in text:
        cells = get_cwidth(char)
        if used + cells > room - 1:
            break
        out.append(char)
        used += cells
    return "".join(out) + "…"


def pad(text: str, cells: int) -> str:
    """``text`` cut or padded with spaces to ``cells`` cells."""
    text = cut(text, cells)
    return text + " " * (cells - get_cwidth(text))


def rpad(text: str, cells: int) -> str:
    """``text`` cut or right-aligned in ``cells`` cells."""
    text = cut(text, cells)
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
        piece = cut(text, left) if get_cwidth(text) > left else text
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
    if value == 0:
        return "0"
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
        self.text = text
        self.pos = len(text)
        self.secret = secret

    def set(self, text: str) -> None:
        self.text = text
        self.pos = len(text)

    def key(self, key: str, data: str = "") -> bool:
        """Apply ``key``; whether it was an editing key."""
        text, pos = self.text, self.pos
        if key == "paste":
            data = data.replace("\r\n", "\n").replace("\r", "\n").split("\n")[0]
            self.text, self.pos = text[:pos] + data + text[pos:], pos + len(data)
        elif is_text_key(key):
            self.text, self.pos = text[:pos] + key + text[pos:], pos + 1
        elif key == "backspace":
            if pos:
                self.text, self.pos = text[:pos - 1] + text[pos:], pos - 1
        elif key in ("delete", "c-d"):
            self.text = text[:pos] + text[pos + 1:]
        elif key in ("left", "c-b"):
            self.pos = max(0, pos - 1)
        elif key in ("right", "c-f"):
            self.pos = min(len(text), pos + 1)
        elif key in ("home", "c-a"):
            self.pos = 0
        elif key in ("end", "c-e"):
            self.pos = len(text)
        elif key == "c-u":
            self.text, self.pos = text[pos:], 0
        elif key == "c-k":
            self.text = text[:pos]
        elif key == "c-w":
            start = pos
            while start and text[start - 1] == " ":
                start -= 1
            while start and text[start - 1] != " ":
                start -= 1
            self.text, self.pos = text[:start] + text[pos:], start
        else:
            return False
        return True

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
        # Keep the cursor inside the room: start late enough for it to show.
        start = 0
        while get_cwidth(text[start:pos]) > room - 2:
            start += 1
        visible = text[start:]
        cursor = pos - start
        if not focused:
            return fit([(style, visible)], room)
        before, at, after = visible[:cursor], visible[cursor:cursor + 1] or " ", visible[cursor + 1:]
        return fit([(style, before), ("cursor", at), (style, after)], room)


class TextEdit:
    """Several lines of text being typed, for a JSON value."""

    def __init__(self, text: str = "") -> None:
        self.lines = text.split("\n") or [""]
        self.row = len(self.lines) - 1
        self.col = len(self.lines[-1])
        self.top = 0

    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    def key(self, key: str, data: str = "") -> bool:
        line = self.lines[self.row]
        if key == "paste":
            for index, piece in enumerate(data.replace("\r\n", "\n").replace("\r", "\n").split("\n")):
                if index:
                    self.key("enter")
                line = self.lines[self.row]
                self.lines[self.row] = line[:self.col] + piece + line[self.col:]
                self.col += len(piece)
        elif is_text_key(key):
            self.lines[self.row] = line[:self.col] + key + line[self.col:]
            self.col += 1
        elif key == "enter":
            indent = len(line) - len(line.lstrip(" "))
            self.lines[self.row:self.row + 1] = [line[:self.col], " " * indent + line[self.col:]]
            self.row += 1
            self.col = indent
        elif key == "tab":
            self.lines[self.row] = line[:self.col] + "  " + line[self.col:]
            self.col += 2
        elif key == "backspace":
            if self.col:
                self.lines[self.row] = line[:self.col - 1] + line[self.col:]
                self.col -= 1
            elif self.row:
                above = self.lines[self.row - 1]
                self.lines[self.row - 1:self.row + 1] = [above + line]
                self.row -= 1
                self.col = len(above)
        elif key == "delete":
            if self.col < len(line):
                self.lines[self.row] = line[:self.col] + line[self.col + 1:]
            elif self.row + 1 < len(self.lines):
                self.lines[self.row:self.row + 2] = [line + self.lines[self.row + 1]]
        elif key == "left":
            if self.col:
                self.col -= 1
            elif self.row:
                self.row -= 1
                self.col = len(self.lines[self.row])
        elif key == "right":
            if self.col < len(line):
                self.col += 1
            elif self.row + 1 < len(self.lines):
                self.row += 1
                self.col = 0
        elif key == "up":
            if self.row:
                self.row -= 1
                self.col = min(self.col, len(self.lines[self.row]))
        elif key == "down":
            if self.row + 1 < len(self.lines):
                self.row += 1
                self.col = min(self.col, len(self.lines[self.row]))
        elif key in ("home", "c-a"):
            self.col = 0
        elif key in ("end", "c-e"):
            self.col = len(line)
        elif key == "c-k":
            self.lines[self.row] = line[:self.col]
        elif key == "c-u":
            self.lines[self.row] = line[self.col:]
            self.col = 0
        else:
            return False
        return True

    def render(self, room: int, height: int) -> list[Line]:
        if self.row < self.top:
            self.top = self.row
        elif self.row >= self.top + height:
            self.top = self.row - height + 1
        out: list[Line] = []
        for index in range(self.top, min(len(self.lines), self.top + height)):
            line = self.lines[index]
            number = ("quiet", f"{index + 1:>3} ")
            if index == self.row:
                start = max(0, self.col - (room - 6))
                shown = line[start:]
                col = self.col - start
                out.append(fit([number, ("value", shown[:col]), ("cursor", shown[col:col + 1] or " "),
                                ("value", shown[col + 1:])], room))
            else:
                out.append(fit([number, ("value", line)], room))
        return out


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

@dataclass
class Body:
    """What a view draws inside the frame.

    ``lines`` scroll, with ``cursor`` the one highlighted (its index) and a
    scrollbar when they do not fit; ``head`` stays above them (a search box,
    a row of tabs) and ``foot`` below them, under a rule titled
    ``foot_title`` (the highlighted row's description). ``clicks`` maps a
    line of ``lines`` to what a click on it does, given the column;
    ``head_clicks`` the same for ``head``."""

    lines: list[Line] = field(default_factory=list)
    cursor: int | None = None
    head: list[Line] = field(default_factory=list)
    foot: list[Line] = field(default_factory=list)
    foot_title: Line = field(default_factory=list)
    clicks: dict[int, Callable[[int], None]] = field(default_factory=dict)
    head_clicks: dict[int, Callable[[int], None]] = field(default_factory=dict)
    # How many rows the foot may take at most, when it has more.
    foot_max: int | None = None


class View:
    """One screen of a tab. The screen (`js.login_tui.LoginScreen`) asks it
    for its `title`, `body` and `hints`, and hands it each key; a view goes
    to another by `app.push` and back by `app.pop`."""

    # Whether typed characters belong to this view (a text field or search
    # box has the focus), so the tab keys and digits are not the screen's.
    typing = False
    # The row under the cursor, in a view of rows.
    cursor = 0

    def __init__(self, app: Any) -> None:
        self.app = app
        self.top = 0

    def title(self) -> Line:
        return []

    def body(self, room: int, height: int) -> Body:
        return Body()

    def hints(self) -> str:
        """The hint bar: `KEY what it does · KEY …` (`keys_hint`)."""
        return ""

    def key(self, key: str, data: str = "") -> bool:
        """Handle ``key``; whether it did anything."""
        return False

    def press(self) -> None:
        """A click on the row under the cursor."""
        self.key("enter")

    def click(self, index: int) -> Callable[[int], None]:
        """What a click on row ``index`` does (`Body.clicks`): the cursor
        goes to it, or `press` when it is there."""
        def clicked(_column: int) -> None:
            if index == self.cursor:
                self.press()
            else:
                self.cursor = index
        return clicked

    def scroll(self, step: int) -> None:
        """The mouse wheel turned ``step`` rows."""
        self.key("down" if step > 0 else "up")


class Cursor:
    """A cursor over ``count`` rows, some of which it skips."""

    @staticmethod
    def step(index: int, step: int, count: int, skip: Callable[[int], bool] = lambda _i: False) -> int:
        if count <= 0:
            return 0
        target = max(0, min(count - 1, index + step))
        direction = 1 if step > 0 else -1
        probe = target
        while 0 <= probe < count and skip(probe):
            probe += direction
        if 0 <= probe < count:
            return probe
        probe = target
        while 0 <= probe < count and skip(probe):
            probe -= direction
        return probe if 0 <= probe < count else index


def page_keys(key: str, *, letters: bool = False) -> int | None:
    """How far a movement key moves a list cursor, `j` and `k` among them
    with ``letters``; None for another key."""
    if letters and key in ("j", "k"):
        return 1 if key == "j" else -1
    return {"up": -1, "down": 1, "c-p": -1, "c-n": 1, "pageup": -10, "pagedown": 10,
            "home": -10**6, "end": 10**6}.get(key)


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
    lines: list[Line] = [[("plain", line)] for line in wrap(help_text, room)] if help_text else []
    return lines + list(extra)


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
            lines += [[], *[[("bad", text)] for text in wrap(self.error, room)]]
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


class ListPicker(View):
    """A list to pick one row from, filtered as you type. Enter closes the
    picker and hands the row's value to ``on_pick``."""

    typing = True

    def __init__(self, app: Any, title: str, items: Sequence[PickItem], on_pick: Callable[[Any], None], *,
                 current: Any = None, placeholder: str = "", foot_title: str = "",
                 match: Callable[[str, str], bool] = matches) -> None:
        super().__init__(app)
        self._title = title
        self.match = match
        self.items = list(items)
        self.on_pick = on_pick
        self.edit = LineEdit()
        self.placeholder = placeholder
        self.foot_title = foot_title
        self.rows = self._filtered()
        self.cursor = next((i for i, item in enumerate(self.rows) if not item.heading and item.value == current),
                           Cursor.step(-1, 1, len(self.rows), lambda i: self.rows[i].heading))

    def _filtered(self) -> list[PickItem]:
        query = self.edit.text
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

    def title(self) -> Line:
        return [("title", self._title)]

    def body(self, room: int, height: int) -> Body:
        pickable = [item for item in self.rows if not item.heading]
        total = sum(1 for item in self.items if not item.heading)
        head = [search_line(self.edit, room, shown=len(pickable), total=total, placeholder=self.placeholder), []]
        lines: list[Line] = []
        clicks: dict[int, Callable[[int], None]] = {}
        for index, item in enumerate(self.rows):
            if item.heading:
                lines.append(item.parts)
                continue
            lines.append(item.parts)
            clicks[index] = self.click(index)
        if not pickable:
            lines.append([("quiet", msgs.LOGIN_PICK_NOTHING.text())])
        chosen = self.rows[self.cursor] if pickable and 0 <= self.cursor < len(self.rows) else None
        foot = described(chosen.help, room) if chosen is not None and chosen.help else []
        return Body(lines=lines, cursor=self.cursor if chosen is not None else None, head=head, foot=foot,
                    foot_title=[("label", self.foot_title)] if foot and self.foot_title else [], clicks=clicks)

    def hints(self) -> str:
        return msgs.LOGIN_HINT_PICK.text()

    def key(self, key: str, data: str = "") -> bool:
        step = page_keys(key)
        if step is not None and key not in ("home", "end"):
            self.cursor = Cursor.step(self.cursor, step, len(self.rows), lambda i: self.rows[i].heading)
            return True
        if key == "escape":
            if self.edit.text:
                self.edit.set("")
                self._refilter()
            else:
                self.app.pop()
            return True
        if key == "enter":
            if self.rows and 0 <= self.cursor < len(self.rows) and not self.rows[self.cursor].heading:
                self.app.pop()
                self.on_pick(self.rows[self.cursor].value)
            return True
        if self.edit.key(key, data):
            self._refilter()
            return True
        return False

    def _refilter(self) -> None:
        self.rows = self._filtered()
        self.cursor = Cursor.step(-1, 1, len(self.rows), lambda i: self.rows[i].heading)
