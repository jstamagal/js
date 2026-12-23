"""/fset: how everything js prints looks.

`/set` is behavior; `/fset` is everything that looks like something. Its
entries are:

  formats    one per `js.messages` entry, named like it (`MODEL_SET`). The
             text the screen shows for that message.
  palette    `PALETTE_00` .. `PALETTE_98`: the mIRC 99-colour palette, each
             slot a `#rrggbb` js sends as 24-bit colour.
  colours    `COLOR_<ROLE>`: what each part of the screen is drawn in, a
             palette slot in `defaults/fset`.
  THEME      a palette under the entries the operator set: the file
             `~/.js/etc/themes/<THEME>`, else the built-in `defaults/themes/<THEME>`.
             None by default.
  HOST_COLOR this box's colour; `defaults/fset` points the prompt, the speaker
             marks and the status bar's accent at it.
  CODE_STYLE the Pygments style code is highlighted in.
  TURN_RULE  the line the REPL draws after each turn, one of `TURN_RULES`.
  STATUS_FORMAT the status bar, in its own %-codes (`js.status_bar.CODES`).
  TOPBAR_FORMAT the top bar, in the same %-codes; `none` hides it.

An entry is named in any case and spelling (`js.spelling`: COLOUR is COLOR),
typed or in a file; `name_for` gives the name it is held, printed and saved
under.

An entry's value is the operator's (an `fset` line in a jsrc, or typed), else
the theme's, else the default (`defaults/fset`). A theme sets palette slots only.

A format is literal text, colour codes, the banner glyph and holes. An event
hands its format one line of text, split on single spaces into words
numbered from 0; every field but the last is one word, and only the last
may contain spaces.

  $0 .. $9  that word.
  $N-       word N through the end of the line.
  $*        the whole line.
  %Cnn      what follows is drawn in palette slot nn, 00 to 98.
  %{NAME}   what follows is drawn in colour entry NAME, a role such as
            COLOR_DIM, HOST_COLOR or a PALETTE_nn, read when it is drawn.
  %{*NAME}  the same in bold.
  %C        what follows is drawn in the terminal's own colour.
  %G        the banner glyph, the BANNER setting.
  %%  $$    a literal % and $.

A format may use any word, in any order, or leave any out. Trailing spaces
are trimmed. Setting a format checks it (`format_error`); rendering never
raises.

A colour value is `#rrggbb`, a two-digit palette slot, or `$NAME` of another
colour entry; `a|b` takes the first that resolves to a colour.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Iterable, Iterator
from pathlib import Path
from time import monotonic
from typing import Any

from . import (
    jsrc_line,
    messages as _msgs,
    paths,
    settings as _s,
    spelling,
)
from .control_sequences import SGR

PALETTE_SIZE = 99
PACKAGE_FSET = paths.defaults_dir() / "fset"


RESET = "\x1b[0m"
BOLD = "\x1b[1m"
# How a run's colour says bold (`%{*NAME}`): "bold #rrggbb".
BOLD_STYLE = "bold"

# Every colour role; `defaults/help/fset.txt` says what each paints.
ROLES: tuple[str, ...] = (
    "COLOR_BACKGROUND", "COLOR_DIM", "COLOR_USER", "COLOR_USER_MARK", "COLOR_AGENT",
    "COLOR_AGENT_MARK", "COLOR_WARN", "COLOR_ERROR", "COLOR_OK", "COLOR_TOOL",
    "COLOR_TOOL_OUTPUT", "COLOR_PANEL", "COLOR_ACCENT", "COLOR_ADDED", "COLOR_REMOVED", "COLOR_CODE",
    "COLOR_REASONING", "COLOR_SEPARATOR", "COLOR_STATUS_BACKGROUND", "COLOR_STATUS_TEXT",
    "COLOR_STATUS_ACCENT", "COLOR_TURN_RULE", "COLOR_PANE_BG", "COLOR_BOARD_TEXT", "COLOR_BOARD_BACKGROUND",
    "COLOR_SUMMARY_FRAME", "COLOR_SUMMARY_TITLE", "COLOR_SUMMARY_LABEL", "COLOR_SUMMARY_VALUE",
    "COLOR_SUMMARY_QUIET", "COLOR_SUMMARY_MONEY", "COLOR_SUMMARY_GOOD", "COLOR_SUMMARY_BAD", "COLOR_SUMMARY_BAR",
)

THEME = "THEME"
HOST_COLOR = "HOST_COLOR"
CODE_STYLE = "CODE_STYLE"
TURN_RULE = "TURN_RULE"
# The status bar as the owner writes it, in %-codes (`js.status_bar`).
STATUS_FORMAT = "STATUS_FORMAT"
# The top bar above the scrollback, in the same %-codes; `none` hides it.
TOPBAR_FORMAT = "TOPBAR_FORMAT"
# The entries that are neither a colour, a palette slot nor a format.
FIXED: tuple[str, ...] = (THEME, HOST_COLOR, CODE_STYLE, "MARK_USER", "MARK_AGENT", "MARK_GAP", TURN_RULE,
                          STATUS_FORMAT, TOPBAR_FORMAT)

# Each TURN_RULE value: the character the line is drawn with and the blank
# rows above it, or None for no line.
TURN_RULES: dict[str, tuple[str, int] | None] = {
    "tight": ("─", 0),
    "dotted": ("┄", 0),
    "spaced": ("─", 1),
    "none": None,
}

_PALETTE_NAME = re.compile(r"PALETTE_(\d\d)")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")
_DIGITS = re.compile(r"[0-9]+")
_SLOT = re.compile(r"\d\d")
_TOKEN = re.compile(r"%%|%G|%C(\d\d)?|\$\$|\$\*|\$(\d)(-)?|%\{(\*?)([A-Za-z0-9_]*)\}")
# Variation selectors and skin-tone modifiers: terminals disagree on their width.
_MARK_MODIFIER = re.compile("[\uFE0E\uFE0F\U0001F3FB-\U0001F3FF]")


def palette_name(slot: int) -> str:
    return f"PALETTE_{slot:02d}"


# ---------------------------------------------------------------------------
# The three layers
# ---------------------------------------------------------------------------

_defaults: dict[str, str] | None = None
_defaults_path: Path | None = None
# The home and directory the defaults file was last looked up from, and when.
_looked: tuple[tuple[Path, str], float] | None = None
# How long a lookup of the defaults file stands, in seconds.
LOOKUP_S = 1.0
_themes: dict[Path, dict[str, str]] = {}
_overrides: dict[str, str] = {}
_settings: dict | None = None


def parse_line(line: str) -> tuple[str, str] | None:
    """``(NAME, value)`` of an `fset NAME value` line, else None, read the way
    a jsrc line is: words split at any whitespace (`jsrc_line.first_word`), a
    JSON string literal the string it spells (`jsrc_line.from_line_literal`)."""
    parsed = jsrc_line.split_command(line)
    if parsed is None or parsed[0] != "fset":
        return None
    name, value = jsrc_line.first_word(parsed[1])
    if not name:
        return None
    name = name_for(name) or name
    return name, held_value(name, jsrc_line.from_line_literal(value))


def read_file(path: Path) -> dict[str, str]:
    """The entries an fset file sets: `fset NAME value` lines; `#` comments and
    blank lines are skipped."""
    entries: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        parsed = parse_line(line)
        if parsed is not None:
            entries[parsed[0]] = parsed[1]
    return entries


def defaults() -> dict[str, str]:
    """The entries `defaults/fset` sets: the palette, THEME and the formats that are
    not their message's own text."""
    global _defaults, _defaults_path, _looked
    # Every string drawn asks for several entries, and looking the file up
    # asks the disk about each directory above this one.
    where = (paths.home(), os.getcwd())
    now = monotonic()
    if _defaults is not None and _looked is not None and _looked[0] == where and now - _looked[1] < LOOKUP_S:
        return _defaults
    path = paths.find("fset") or PACKAGE_FSET
    _looked = (where, now)
    if _defaults is None or _defaults_path != path:
        _defaults = read_file(path)
        _defaults_path = path
    return _defaults


def themes() -> list[str]:
    """Every theme THEME can name: the operator's in `~/.js/etc/themes`, then
    the built-ins, by name."""
    return [name for name in paths.names("themes")
            if not name.startswith(".") and paths.find(Path("themes") / name) is not None]


def theme_path(name: str) -> Path | None:
    """The file theme ``name`` is read from: `~/.js/etc/themes/<name>`, else the
    built-in; None when neither exists."""
    if not name or "/" in name or name in {".", ".."}:
        return None
    return paths.find(Path("themes") / name)



def theme_entries(name: str) -> dict[str, str]:
    """The palette slots theme ``name`` sets; none for no theme."""
    if not name:
        return {}
    path = theme_path(name)
    if path is None:
        raise ValueError(theme_error(name))
    if path not in _themes:
        _themes[path] = read_file(path)
    return _themes[path]



def theme_error(name: str) -> str | None:
    """Why ``name`` cannot be THEME, or None: no such theme, or a theme
    file with an entry that is neither a palette slot's colour nor its
    CODE_STYLE (the Pygments style that reads on the theme's background)."""

    if not name:
        return None
    path = theme_path(name)
    if path is None:
        from . import setting_choices

        return _msgs.FSET_NO_THEME.said(error=setting_choices.for_fset(THEME).refusal(name),
                                        searched=paths.searched("themes"))
    _themes.pop(path, None)
    for entry, value in theme_entries(name).items():
        if entry == CODE_STYLE:
            continue
        if not _PALETTE_NAME.fullmatch(entry) or int(entry[-2:]) >= PALETTE_SIZE or not _HEX.fullmatch(value):
            return _msgs.FSET_THEME_NOT_PALETTE.said(path=str(path), name=entry)
    return None


def theme_name() -> str:
    """The theme THEME names; "" for none."""
    return _overrides.get(THEME) or defaults().get(THEME, "")


def _layers() -> tuple[dict[str, str], dict[str, str]]:
    """The theme's entries and the defaults, as they are now."""
    stock = defaults()
    return theme_entries(_overrides.get(THEME) or stock.get(THEME, "")), stock


def lookup(name: str, *, transform_default=None, layers: tuple[dict[str, str], dict[str, str]] | None = None) -> str | None:
    """Entry ``name``'s value: the operator's, the theme's, else the default;
    None when none of them sets it. ``layers`` is a `_layers()` already read."""
    if name in _overrides:
        return _overrides[name]
    if name == THEME:
        return theme_name()
    theme, stock = layers or _layers()
    if name in theme:
        return theme[name]
    value = stock.get(name)
    return transform_default(value) if value is not None and transform_default is not None else value


def entry_value(name: str) -> str | None:
    """What `$NAME` of an /fset entry stands for: its value (`lookup`), or for
    a format nobody set, the format its message has by default."""
    name = name_for(name) or name
    found = lookup(name)
    if found is None:
        entry = _msgs.ENTRIES.get(name)
        found = entry.default_format() if entry is not None else None
    return found


def overrides() -> dict[str, str]:
    """The entries the operator set, as `/save` writes them."""
    return dict(_overrides)


def reset() -> None:
    """Forget every entry the operator set."""
    _overrides.clear()


@contextlib.contextmanager
def held() -> Iterator[None]:
    """A block that starts with no entry set and, when it ends, gives the
    operator's entries back as they were."""
    saved = dict(_overrides)
    _overrides.clear()
    try:
        yield
    finally:
        _overrides.clear()
        _overrides.update(saved)


def setting_value(name: str):
    """A registered setting from the bound live store, or its shipped default."""

    return _s.knob(_settings, name)


def bind_settings(settings: dict | None) -> None:
    """The live settings `$NAME` reads."""
    global _settings
    _settings = settings

    _s.bind_live_settings(settings)


def read_when_drawn(name: str) -> bool:
    """Whether entry ``name`` keeps its `$NAME`s until it is drawn: a format
    or a colour. Any other entry's line expands when it loads, as `set` does."""

    name = name_for(name) or name
    return name in _msgs.ENTRIES or is_colour_name(name) or name in (STATUS_FORMAT, TOPBAR_FORMAT)


def banner_text() -> str:
    """The banner slot, the BANNER setting: what starts every line where js
    reports its state."""

    return _msgs.BANNER


# ---------------------------------------------------------------------------
# Names and values
# ---------------------------------------------------------------------------

def format_names() -> list[str]:
    return sorted(_msgs.ENTRIES)


def _is_colour(name: str) -> bool:
    return name in ROLES or name == HOST_COLOR or _PALETTE_NAME.fullmatch(name) is not None and \
        int(name[-2:]) < PALETTE_SIZE


def _is_held(name: str) -> bool:
    return name in FIXED or _is_colour(name) or name in _msgs.ENTRIES


# `spelling.fold` of each named entry -> the entry, for the `ENTRIES` dict it was read from.
_folded: tuple[int, int, dict[str, str]] | None = None


def name_for(name: str) -> str | None:
    """The entry ``name`` names, in any case and spelling (`js.spelling`):
    `colour_error` is `COLOR_ERROR`. None when it names none."""
    global _folded
    if _is_held(name):
        return name
    folded = spelling.fold(name)
    if _is_held(folded):
        return folded
    stamp = (id(_msgs.ENTRIES), len(_msgs.ENTRIES))
    if _folded is None or _folded[:2] != stamp:
        _folded = (*stamp, {spelling.fold(entry): entry for entry in (*FIXED, *ROLES, *_msgs.ENTRIES)})
    return _folded[2].get(folded)


def is_colour_name(name: str) -> bool:
    """``name``, in any spelling, is a colour entry: a role, HOST_COLOR or a
    palette slot."""
    found = name_for(name)
    return found is not None and _is_colour(found)


def is_name(name: str) -> bool:
    """``name``, in any case and spelling, is an fset entry this module holds."""

    return name_for(name) is not None


def held_value(name: str, value: str) -> str:
    """``value`` as entry ``name`` holds it: for a colour, each `$NAME` it
    names in the entry's own spelling (`name_for`), any other value as it is."""
    if not _is_colour(name) or "$" not in value:
        return value
    return "|".join("$" + (name_for(part[1:]) or part[1:]) if part.startswith("$") else part
                    for part in value.split("|"))


def names() -> list[str]:
    """Every entry this module holds, in the order `/fset` lists them."""
    return [*FIXED, *ROLES, *(palette_name(n) for n in range(PALETTE_SIZE)),
            *format_names()]


def check(name: str, value: str) -> str | None:
    """Why ``value`` cannot be entry ``name``'s, or None."""

    if not is_name(name):
        return _msgs.FSET_UNKNOWN.said(name=name)
    name = name_for(name) or name
    if name == THEME:
        return theme_error(value)
    if name in (CODE_STYLE, TURN_RULE):
        from . import setting_choices

        choices = setting_choices.for_fset(name)
        if value not in choices.values:
            return choices.refusal(value)
    if name == "MARK_GAP" and not _DIGITS.fullmatch(value):
        from . import setting_choices

        return _msgs.EXPECTED_BOUND.said(bound=setting_choices.bound_for_fset(name).text(integer=True))
    if name in ("MARK_USER", "MARK_AGENT") and _MARK_MODIFIER.search(value):
        return _msgs.FSET_MARK_MODIFIER.said()
    if _PALETTE_NAME.fullmatch(name) and not _HEX.fullmatch(value):
        return _msgs.EXPECTED_COLOUR.said(value=value)
    if name in _msgs.ENTRIES:
        return format_error(value, len(_msgs.ENTRIES[name].fields()))
    if name in ROLES or name == HOST_COLOR:
        if value and not all(_HEX.fullmatch(part) or _SLOT.fullmatch(part) or part.startswith("$")
                             for part in value.split("|")):
            return _msgs.EXPECTED_COLOUR_VALUE.said(value=value)
    return None


def set_entry(name: str, value: str) -> str | None:
    """Set entry ``name`` (any spelling) to ``value``; why not, or None. The
    entry is held under its own name, a colour's `$NAME`s in theirs
    (`held_value`)."""
    error = check(name, value)
    if error is None:
        name = name_for(name) or name
        _overrides[name] = held_value(name, value)
    return error


def unset_entry(name: str) -> bool:
    """Drop the operator's value of ``name`` (any spelling); whether there was one."""
    return _overrides.pop(name_for(name) or name, None) is not None


# ---------------------------------------------------------------------------
# Colours
# ---------------------------------------------------------------------------

def hex_for(name: str, _depth: int = 0, _read: tuple[dict[str, str], dict[str, str]] | None = None) -> str | None:
    """Colour entry ``name`` as `#rrggbb`, or None when it resolves to none."""
    if _depth > 8:
        return None
    layers = _read or _layers()
    value = lookup(name, layers=layers) or ""
    for part in value.split("|"):
        part = part.strip()
        if _HEX.fullmatch(part):
            return part.lower()
        if _SLOT.fullmatch(part):
            found = hex_for(palette_name(int(part)), _depth + 1, layers) if int(part) < PALETTE_SIZE else None
        elif part.startswith("$") and is_colour_name(part[1:]):
            found = hex_for(name_for(part[1:]) or part[1:], _depth + 1, layers)
        else:
            found = None
        if found is not None:
            return found
    return None


def hexes(names: Iterable[str]) -> list[str | None]:
    """`hex_for` of each of ``names``, from one read of the theme and the defaults."""
    layers = _layers()
    return [hex_for(name, 0, layers) for name in names]


def _rgb(colour: str) -> str:
    return f"{int(colour[1:3], 16)};{int(colour[3:5], 16)};{int(colour[5:7], 16)}"


def no_color() -> bool:
    """NO_COLOR is set (no-color.org)."""
    return bool(os.environ.get("NO_COLOR"))


def fg(name: str) -> str:
    """The escape that paints text in colour entry ``name``; "" for none, or
    under NO_COLOR."""
    if not colour_on():
        return ""
    colour = hex_for(name)
    return f"\x1b[38;2;{_rgb(colour)}m" if colour else ""


def bg(name: str) -> str:
    """The escape that paints the background in colour entry ``name``; "" for
    none, or under NO_COLOR."""
    if not colour_on():
        return ""
    colour = hex_for(name)
    return f"\x1b[48;2;{_rgb(colour)}m" if colour else ""


def tint(name: str, text: str) -> str:
    """``text``, which may carry colour of its own, in colour entry ``name``
    wherever its own colour is reset."""
    code = fg(name)
    if not code or not text:
        return text
    return code + text.replace(RESET, RESET + code) + RESET


def strong(name: str, text: str) -> str:
    """``text`` in bold and colour entry ``name``, closed by a reset; no
    colour under NO_COLOR or when ``name`` resolves to none."""
    return f"{BOLD}{fg(name)}{text}{RESET}" if text else text


def paint(name: str, text: str) -> str:
    """``text`` in colour entry ``name``."""
    code = fg(name)
    return f"{code}{text}{RESET}" if code and text else text


def code_style() -> str:
    """The Pygments style code is highlighted in."""
    from pygments.styles import get_all_styles

    style = lookup(CODE_STYLE) or ""
    return style if style in set(get_all_styles()) else "default"


def plain(text: str) -> str:
    """``text`` without colour escapes."""
    return SGR.sub("", text)


# ---------------------------------------------------------------------------
# Formats
# ---------------------------------------------------------------------------

def escape(text: str) -> str:
    """``text`` as a format that renders it as written."""
    return text.replace("%", "%%").replace("$", "$$")


# A run of text and the colour it is drawn in: "#rrggbb", or "" for the
# terminal's own; "bold #rrggbb" (or "bold" alone) draws it in bold too, a
# style rich reads as it is. What a format renders to, before any output target sees it.
Run = tuple[str, str]
# A word an event passes: text, or runs (a message inside another, which
# keeps its own colours).
Word = str | list[Run]


def _split_word(value: Word) -> list[Word]:
    """``value`` cut at each single space into words."""
    if isinstance(value, str):
        return value.split(" ")
    words: list[Word] = [[]]
    for colour, text in value:
        for index, piece in enumerate(text.split(" ")):
            if index:
                words.append([])
            if piece:
                words[-1].append((colour, piece))
    return words


def words(fields: list[Word]) -> list[Word]:
    """The words of the line an event hands its format: every field but the
    last is one word, and the last is cut at each single space."""
    if not fields:
        return []
    return [*fields[:-1], *_split_word(fields[-1])]


def format_error(fmt: str, fields: int) -> str | None:
    """Why ``fmt`` is not a format for an event that passes ``fields``
    fields, or None. Each `%` and `$` starts a code or a hole; a hole names
    a field the event passes."""

    pos = 0
    for match in _TOKEN.finditer(fmt):
        stray = re.search(r"[%$]", fmt[pos:match.start()])
        if stray:
            return _msgs.FSET_BAD_CODE.said(code=fmt[pos + stray.start():pos + stray.start() + 2])
        pos = match.end()
        token = match.group(0)
        slot = match.group(1)
        if slot is not None and int(slot) >= PALETTE_SIZE:
            return _msgs.FSET_BAD_SLOT.said(code=token)
        word = match.group(2)
        if word is not None and int(word) >= fields:
            return (_msgs.FSET_NO_HOLES.said(hole=token) if not fields
                    else _msgs.FSET_BAD_HOLE.said(hole=token, last=fields - 1))
        if token == "$*" and not fields:
            return _msgs.FSET_NO_HOLES.said(hole=token)
        if match.group(5) is not None and not is_colour_name(match.group(5)):
            return _msgs.FSET_BAD_COLOUR_CODE.said(code=token)
    stray = re.search(r"[%$]", fmt[pos:])
    if stray:
        return _msgs.FSET_BAD_CODE.said(code=fmt[pos + stray.start():pos + stray.start() + 2])
    return None


def _joined(found: list[Word]) -> list[Run] | str:
    if all(isinstance(word, str) for word in found):
        return " ".join(found)  # type: ignore[arg-type]
    out: list[Run] = []
    for index, word in enumerate(found):
        if index:
            out.append(("", " "))
        out.extend([("", word)] if isinstance(word, str) else word)
    return out


def runs(fmt: str, line: list[Word]) -> list[Run]:
    """Format ``fmt`` drawn with ``line``, the words its event passes
    (`words`), as runs. `$N` is word N, `$N-` word N through the end of the
    line, `$*` the whole line; a hole past the line is empty. `%Cnn` turns
    what follows to palette slot nn, `%{NAME}` to colour entry NAME (a
    role), `%{*NAME}` to it in bold, `%C` back to the terminal's own colour,
    `%G` is the banner glyph. A hole given runs keeps each run's own colour
    and takes the one in force where a run has none. Trailing spaces are
    trimmed. Never raises: a code it cannot read is drawn as written."""
    current = ""
    out: list[Run] = []

    def add(colour: str, text: str) -> None:
        if text and out and out[-1][0] == colour:
            out[-1] = (colour, out[-1][1] + text)
        elif text:
            out.append((colour, text))

    pos = 0
    for match in _TOKEN.finditer(fmt):
        add(current, fmt[pos:match.start()])
        pos = match.end()
        token = match.group(0)
        if token in ("%%", "$$"):
            add(current, token[0])
        elif token == "%G":
            add(current, banner_text())
        elif match.group(5) is not None:
            name = match.group(5)
            if is_colour_name(name):
                colour = hex_for(name_for(name) or name) or ""
                current = (f"{BOLD_STYLE} {colour}".rstrip() if match.group(4) else colour)
        elif token.startswith("%C"):
            slot = match.group(1)
            if slot is None:
                current = ""
            elif int(slot) < PALETTE_SIZE:
                current = hex_for(palette_name(int(slot))) or ""
            else:
                add(current, token)
        else:
            if token == "$*":
                value: Word = _joined(line)
            elif match.group(3):
                value = _joined(line[int(match.group(2)):])
            else:
                index = int(match.group(2))
                value = line[index] if index < len(line) else ""
            for own, text in value if isinstance(value, list) else [("", value)]:
                add(own or current, text)
    add(current, fmt[pos:])
    while out and out[-1][1].rstrip(" ") != out[-1][1]:
        colour, text = out.pop()
        add(colour, text.rstrip(" "))
        if text.strip(" "):
            break
    return out


# ---------------------------------------------------------------------------
# Output targets. Each turns runs into what one target draws; NO_COLOR is
# applied here and in `fg`/`bg`, through `colour_on`, and nowhere else.
# ---------------------------------------------------------------------------

def mark_gap() -> int:
    """The spaces between a speaker's mark and its text: MARK_GAP, or 1 when
    it is not a number."""
    gap = lookup("MARK_GAP") or ""
    return int(gap) if _DIGITS.fullmatch(gap) else 1


def turn_rule() -> tuple[str, int] | None:
    """What TURN_RULE draws (`TURN_RULES`): its character and the blank rows
    above it, or None for no line, as when it is unset or not a value."""
    return TURN_RULES.get(lookup(TURN_RULE) or "")


def colour_on() -> bool:
    """Whether js draws colour at all: not under NO_COLOR (no-color.org)."""
    return not no_color()


def split_lines(parts: list[Run]) -> list[list[Run]]:
    """Runs cut at each newline into the runs of each line."""
    lines: list[list[Run]] = [[]]
    for colour, text in parts:
        for index, piece in enumerate(text.split("\n")):
            if index:
                lines.append([])
            if piece:
                lines[-1].append((colour, piece))
    return lines


def to_plain(parts: list[Run]) -> str:
    """Runs as plain text: a log, a pipe, a channel that adds its own colour."""
    return "".join(text for _colour, text in parts)


def to_ansi(parts: list[Run]) -> str:
    """Runs as text with 24-bit colour escapes (`38;2;r;g;b`, never a palette
    index), for stdout, stderr and the scrollback."""
    if not colour_on():
        return to_plain(parts)
    return "".join(_ansi_run(colour, text) for colour, text in parts)


def _ansi_run(colour: str, text: str) -> str:
    if not colour:
        return text
    bold = colour.startswith(BOLD_STYLE)
    colour = colour.removeprefix(BOLD_STYLE).strip()
    code = (BOLD if bold else "") + (f"\x1b[38;2;{_rgb(colour)}m" if colour else "")
    return f"{code}{text}{RESET}"


def to_rich(parts: list[Run], style: str = "") -> Any:
    """Runs as a rich `Text` on ``style``, for tool exchanges and the kernel
    panel; a run's own colour wins over ``style``'s."""
    from rich.text import Text

    text = Text(style=style)
    on = colour_on()
    for colour, piece in parts:
        text.append(piece, colour if on and colour else None)
    return text


def render(fmt: str, fields: list[Word], *, colour: bool = True) -> str:
    """`runs` of ``fields`` (`words`) as `to_ansi`, or `to_plain` when
    ``colour`` is False."""
    parts = runs(fmt, words(fields))
    return to_ansi(parts) if colour else to_plain(parts)
