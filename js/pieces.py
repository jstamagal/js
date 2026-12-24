"""Rows of pieces, as Markdown and a tool exchange are drawn (`js.rich_text`,
`js.tool_display`), and the colours they are drawn in, each one of /fset's
`COLOR_*` entries (`js.fset`).

A piece is a text and the codes of the escape that paints it, "" for none; of
two codes for one thing the later wins, so a look inside another is the
other's codes and then its own.
"""

from __future__ import annotations

import functools
import itertools
import re
from bisect import bisect_right
from dataclasses import dataclass

from . import fset
from .copy_rows import LINE, SPLIT, WRAP
from .text_layout import TAB, cells, char_width, slice_runs

Piece = tuple[str, str]
Row = list[Piece]


@dataclass(frozen=True)
class Theme:
    """The colours of a tool exchange and an answer, each the codes of an /fset colour entry."""

    accent: str      # tool name, running mark
    highlight: str   # Markdown headings, links, list numbers
    ok: str          # finished mark
    error: str       # failed mark, error text
    warn: str        # stderr
    dim: str         # arguments, line numbers, metrics
    panel: str       # output panel background, as a background
    panel_text: str  # output panel text
    added: str       # diff: added line
    removed: str     # diff: removed line
    code: str        # inline code in an answer
    separator: str   # rules and table borders


_THEME_ROLES = {
    "accent": "COLOR_TOOL", "highlight": "COLOR_ACCENT", "ok": "COLOR_OK", "error": "COLOR_ERROR", "warn": "COLOR_WARN",
    "dim": "COLOR_DIM", "panel": "COLOR_PANEL", "panel_text": "COLOR_TOOL_OUTPUT",
    "added": "COLOR_ADDED", "removed": "COLOR_REMOVED", "code": "COLOR_CODE", "separator": "COLOR_SEPARATOR",
}


def theme() -> Theme:
    """The colours /fset gives now; no codes under NO_COLOR."""
    colours = fset.hexes(_THEME_ROLES.values())
    on = fset.colour_on()
    return Theme(**{field: fset.codes(colour, 48 if field == "panel" else 38) if on else ""
                    for field, colour in zip(_THEME_ROLES, colours, strict=True)})


_LOOKS = {"bold": "1", "dim": "2", "italic": "3", "underline": "4", "blink": "5", "reverse": "7", "strike": "9"}
_HEX = re.compile(r"#[0-9a-fA-F]{6}")


@functools.lru_cache(64)
def look(style: str, colour: bool) -> str:
    """The codes of a style setting ("bold underline", "italic #rrggbb on
    #rrggbb"), its colours left out without ``colour``; in full it is what
    rich takes for a style."""
    codes: list[str] = []
    ground = 38
    for word in style.split():
        if word == "on" and ground == 38:
            ground = 48
        elif word in _LOOKS and ground == 38:
            codes.append(_LOOKS[word])
        elif _HEX.fullmatch(word):
            if colour:
                codes.append(fset.codes(word, ground))
            ground = 38
        else:
            from rich.color import ColorSystem
            from rich.style import Style

            whole = Style.parse(style)
            return (whole if colour else whole.without_color)._make_ansi_codes(ColorSystem.TRUECOLOR)
    return ";".join(codes)


def with_codes(*codes: str) -> str:
    return ";".join(filter(None, codes))


def painted(row: Row) -> str:
    """``row`` as text with colour escapes."""
    return "".join([f"\x1b[{codes}m{text}\x1b[0m" if codes else text for codes, text in row])


def run_pieces(parts: str | list[fset.Run], codes: str) -> Row:
    """Plain text, or a message's colour runs, on ``codes``."""
    if isinstance(parts, str):
        return [(codes, parts)]
    on = fset.colour_on()
    return [(with_codes(codes, look(colour, on)) if on and colour else codes, text) for colour, text in parts]


def expanded(line: Row) -> Row:
    """``line`` with each tab spaces to the next stop."""
    out: Row = []
    column = 0
    for codes, text in line:
        if "\t" in text:
            drawn = ""
            for index, part in enumerate(text.split("\t")):
                if index:
                    drawn += " " * (TAB - (column + cells(drawn)) % TAB)
                drawn += part
            text = drawn
        out.append((codes, text))
        column += cells(text)
    return out


def divided(line: Row, cuts: list[int]) -> list[Row]:
    """``line`` as rows, cut after so many characters each of ``cuts``."""
    rows: list[Row] = [[]]
    position = 0
    coming = iter((*cuts, sum([len(text) for _, text in line]) + 1))
    cut = next(coming)
    for codes, text in line:
        while position + len(text) > cut:
            if cut > position:
                rows[-1].append((codes, text[:cut - position]))
                text, position = text[cut - position:], cut
            rows.append([])
            cut = next(coming)
        rows[-1].append((codes, text))
        position += len(text)
    return rows


_SPACE = re.compile(r"\s")


def word_breaks(plain: str, width: int) -> list[int]:
    """Where ``plain`` (one line, tabs expanded) breaks into rows of ``width``
    columns: after the spaces that follow the last word that fits, or at the
    column in a word longer than a row, which starts one of its own."""
    if plain.isascii() and plain.isprintable():
        if len(plain) <= width:
            return []
        used = range(1, len(plain) + 1)
    else:
        used = list(itertools.accumulate(map(char_width, plain)))
        plain = _SPACE.sub(" ", plain)
    text = len(plain) - len(plain.lstrip(" "))
    cuts: list[int] = []
    start = before = 0
    while True:
        end = max(start + 1, bisect_right(used, before + width))
        if end >= len(plain):
            return cuts
        if plain[end] != " ":
            end = plain.rfind(" ", max(start, text), end) + 1 or end
        elif end >= text:
            end = len(plain) - len(plain[end:].lstrip(" "))
            if end == len(plain):
                return cuts
        cuts.append(end)
        start, before = end, used[end - 1]


def wrapped(text: Row, width: int, align: str = "", *, marks: bool = False) -> list[Row]:
    """``text`` word-wrapped to ``width``; with ``marks``, each row starting
    with the one a copy reads."""
    rows: list[Row] = []
    for line in fset.split_lines(text):
        if any("\t" in piece for _, piece in line):
            line = expanded(line)
        plain = fset.to_plain(line)
        cuts = word_breaks(plain, width)
        start = 0
        for row, end in zip(divided(line, cuts), (*cuts, len(plain)), strict=True):
            part = plain[start:end]
            if (over := cells(part) - width) > 0 or align in ("center", "right"):
                # The spaces at the end that do not fit, or all when the row is moved.
                kept = len(part.rstrip())
                part = part[:max(kept, len(part) - over)] if align not in ("center", "right") else part[:kept]
                row = slice_runs(row, 0, len(part))
            if marks and part.strip():
                row.insert(0, ("", LINE if not start else WRAP if plain[start - 1].isspace() else SPLIT))
            room = width - cells(part)
            if align in ("center", "right") and room > 0:
                row.insert(0, ("", " " * (room // 2 if align == "center" else room)))
            rows.append(row)
            start = end
    return rows
