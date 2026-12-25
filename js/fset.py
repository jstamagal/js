"""The operator's value, else the theme's, else defaults/etc/fset; defaults/etc/help/fset.txt
describes entries and format codes."""

from __future__ import annotations

import contextlib
import functools
import os
import re
from collections.abc import Callable, Iterable, Iterator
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
PACKAGE_FSET = paths.stock_etc_dir() / "fset"


RESET = "\x1b[0m"
BOLD = "\x1b[1m"
BOLD_STYLE = "bold"

# Every colour role; `defaults/etc/help/fset.txt` says what each paints.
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
FIXED: tuple[str, ...] = (THEME, HOST_COLOR, CODE_STYLE, "MARK_USER", "MARK_AGENT", "MARK_GAP", TURN_RULE,
                          STATUS_FORMAT, TOPBAR_FORMAT)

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


_files: dict[Path, dict[str, str]] = {}
_looked: tuple[tuple[Path, str, str | None], float, tuple[dict[str, str], dict[str, str]]] | None = None
LOOKUP_S = 1.0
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
    return dict(filter(None, map(parse_line, path.read_text(encoding="utf-8").splitlines())))


def _entries(path: Path) -> dict[str, str]:
    if path not in _files:
        _files[path] = read_file(path)
    return _files[path]


def defaults() -> dict[str, str]:
    """The entries `defaults/etc/fset` sets: the palette, THEME and the formats that are
    not their message's own text."""
    return _entries(paths.find("fset") or PACKAGE_FSET)


def themes() -> list[str]:
    return [name for name in paths.names("themes")
            if not name.startswith(".") and paths.find(Path("themes") / name) is not None]


def theme_path(name: str) -> Path | None:
    if not name or "/" in name or name in {".", ".."}:
        return None
    return paths.find(Path("themes") / name)


def theme_entries(name: str) -> dict[str, str]:
    """The palette slots theme ``name`` sets; none for no theme, or when its
    file is gone: what is drawn reads them, an error message too."""
    path = theme_path(name)
    return _entries(path) if path else {}


def theme_error(name: str) -> str | None:
    """Why name cannot be THEME, or None. The file is read again, past the caches."""
    global _looked
    if not name:
        return None
    path = theme_path(name)
    if path is None:
        from . import setting_choices

        return _msgs.FSET_NO_THEME.said(error=setting_choices.for_fset(THEME).refusal(name),
                                        searched=paths.searched("themes"))
    _files.pop(path, None)
    _looked = None
    for entry, value in theme_entries(name).items():
        if entry == CODE_STYLE:
            continue
        if not _PALETTE_NAME.fullmatch(entry) or int(entry[-2:]) >= PALETTE_SIZE or not _HEX.fullmatch(value):
            return _msgs.FSET_THEME_NOT_PALETTE.said(path=str(path), name=entry)
    return None


def theme_name() -> str:
    return _overrides.get(THEME) or defaults().get(THEME, "")


def _layers() -> tuple[dict[str, str], dict[str, str]]:
    """Cached for LOOKUP_S, since finding them stats each directory above the cwd."""
    global _looked
    chosen, last = _overrides.get(THEME), _looked
    try:
        where = (paths.home(), os.getcwd(), chosen)
    except FileNotFoundError:
        if last is None:
            raise
        return last[2]
    now = monotonic()
    if last is None or last[0] != where or now - last[1] >= LOOKUP_S:
        stock = defaults()
        _looked = last = (where, now, (theme_entries(chosen or stock.get(THEME, "")), stock))
    return last[2]


def kept(draw: Callable[..., Any]) -> Callable[..., Any]:
    """``draw``, whose result follows from the entries and its arguments, with
    what it gave for the last few of them kept until an entry reads otherwise."""
    results, drawn_from = functools.lru_cache(8)(draw), None

    @functools.wraps(draw)
    def again(*args: Any, **kwargs: Any) -> Any:
        nonlocal drawn_from
        now = (*_layers(), dict(_overrides), _msgs.BANNER, colour_on())
        if now != drawn_from:
            results.cache_clear()
            drawn_from = now
        return results(*args, **kwargs)
    return again


def lookup(name: str, *, layers: tuple[dict[str, str], dict[str, str]] | None = None) -> str | None:
    if name in _overrides:
        return _overrides[name]
    if name == THEME:
        return theme_name()
    theme, stock = layers or _layers()
    if name in theme:
        return theme[name]
    return stock.get(name)


def entry_value(name: str) -> str | None:
    name = name_for(name) or name
    found = lookup(name)
    if found is None:
        entry = _msgs.ENTRIES.get(name)
        found = entry.default_format() if entry is not None else None
    return found


def overrides() -> dict[str, str]:
    return dict(_overrides)


def reset() -> None:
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
    return _s.knob(_settings, name)


def bind_settings(settings: dict | None) -> None:
    global _settings
    _settings = settings

    _s.bind_live_settings(settings)


def read_when_drawn(name: str) -> bool:
    """Format and colour entries keep their $NAME until drawn; others expand at load."""

    name = name_for(name) or name
    return name in _msgs.ENTRIES or is_colour_name(name) or name in (STATUS_FORMAT, TOPBAR_FORMAT)


def banner_text() -> str:
    return _msgs.BANNER


def _is_colour(name: str) -> bool:
    return name in ROLES or name == HOST_COLOR or _PALETTE_NAME.fullmatch(name) is not None and \
        int(name[-2:]) < PALETTE_SIZE


def is_held(name: str) -> bool:
    return name in FIXED or _is_colour(name) or name in _msgs.ENTRIES


_folded: tuple[int, int, dict[str, str]] | None = None


def name_for(name: str) -> str | None:
    """The entry ``name`` names, in any case and spelling (`js.spelling`):
    `colour_error` is `COLOR_ERROR`. None when it names none."""
    global _folded
    if is_held(name):
        return name
    folded = spelling.fold(name)
    if is_held(folded):
        return folded
    stamp = (id(_msgs.ENTRIES), len(_msgs.ENTRIES))
    if _folded is None or _folded[:2] != stamp:
        _folded = (*stamp, {spelling.fold(entry): entry for entry in (*FIXED, *ROLES, *_msgs.ENTRIES)})
    return _folded[2].get(folded)


def is_colour_name(name: str) -> bool:
    found = name_for(name)
    return found is not None and _is_colour(found)


def held_value(name: str, value: str) -> str:
    if not _is_colour(name) or "$" not in value:
        return value
    return "|".join("$" + (name_for(part[1:]) or part[1:]) if part.startswith("$") else part
                    for part in value.split("|"))


def names() -> list[str]:
    return [*FIXED, *ROLES, *(palette_name(n) for n in range(PALETTE_SIZE)),
            *sorted(_msgs.ENTRIES)]


def check(name: str, value: str) -> str | None:
    named = name_for(name)
    if named is None:
        return _msgs.FSET_UNKNOWN.said(name=name)
    name = named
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
    error = check(name, value)
    if error is None:
        name = name_for(name) or name
        _overrides[name] = held_value(name, value)
    return error


def unset_entry(name: str) -> bool:
    return _overrides.pop(name_for(name) or name, None) is not None


def hex_for(name: str, _depth: int = 0, _read: tuple[dict[str, str], dict[str, str]] | None = None) -> str | None:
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
    layers = _layers()
    return [hex_for(name, 0, layers) for name in names]


def _rgb(colour: str) -> str:
    return f"{int(colour[1:3], 16)};{int(colour[3:5], 16)};{int(colour[5:7], 16)}"


def codes(colour: str | None, ground: int = 38) -> str:
    return f"{ground};2;{_rgb(colour)}" if colour else str(ground + 1)


def fg(name: str) -> str:
    if not colour_on():
        return ""
    colour = hex_for(name)
    return f"\x1b[38;2;{_rgb(colour)}m" if colour else ""


def tint(name: str, text: str) -> str:
    """``text``, which may carry colour of its own, in colour entry ``name``
    wherever its own colour is reset."""
    code = fg(name)
    if not code or not text:
        return text
    return code + text.replace(RESET, RESET + code) + RESET


def strong(name: str, text: str) -> str:
    return f"{BOLD}{fg(name)}{text}{RESET}" if text else text


def paint(name: str, text: str) -> str:
    code = fg(name)
    return f"{code}{text}{RESET}" if code and text else text


def code_style() -> str:
    from pygments.styles import STYLE_MAP, get_all_styles

    style = lookup(CODE_STYLE) or ""
    # Looking for styles installed beside pygments' own reads every package's metadata.
    return style if style in STYLE_MAP or style in get_all_styles() else "default"


def plain(text: str) -> str:
    return SGR.sub("", text)


def escape(text: str) -> str:
    return text.replace("%", "%%").replace("$", "$$")


# "#rrggbb", "" for the terminal's own, "bold #rrggbb" or "bold"; rich parses it as a style.
Run = tuple[str, str]
# A word an event passes: text, or runs (a message inside another, which
# keeps its own colours).
Word = str | list[Run]


def _split_word(value: Word) -> list[Word]:
    return value.split(" ") if isinstance(value, str) else split_lines(value, " ")


def words(fields: list[Word]) -> list[Word]:
    if not fields:
        return []
    return [*fields[:-1], *_split_word(fields[-1])]


def format_error(fmt: str, fields: int) -> str | None:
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
    """An unknown %{NAME} is dropped; %Cnn past the palette is drawn as written."""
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


def mark_gap() -> int:
    gap = lookup("MARK_GAP") or ""
    return int(gap) if _DIGITS.fullmatch(gap) else 1


def turn_rule() -> tuple[str, int] | None:
    return TURN_RULES.get(lookup(TURN_RULE) or "")


def colour_on() -> bool:
    """Whether js draws colour at all: not under NO_COLOR (no-color.org)."""
    return not os.environ.get("NO_COLOR")


def split_lines(parts: list[Run], at: str = "\n") -> list[list[Run]]:
    lines: list[list[Run]] = [[]]
    for colour, text in parts:
        first, *rest = text.split(at)
        if first:
            lines[-1].append((colour, first))
        for piece in rest:
            lines.append([(colour, piece)] if piece else [])
    return lines


def to_plain(parts: list[Run]) -> str:
    return "".join(text for _colour, text in parts)


def to_ansi(parts: list[Run]) -> str:
    if not any(colour for colour, _text in parts) or not colour_on():
        return to_plain(parts)
    return "".join(_ansi_run(colour, text) for colour, text in parts)


def _ansi_run(colour: str, text: str) -> str:
    if not colour:
        return text
    bold = colour.startswith(BOLD_STYLE)
    colour = colour.removeprefix(BOLD_STYLE).strip()
    code = (BOLD if bold else "") + (f"\x1b[38;2;{_rgb(colour)}m" if colour else "")
    return f"{code}{text}{RESET}"
