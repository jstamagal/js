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
import math
import re
from bisect import bisect_right
from collections.abc import Callable

from . import fset
from .copy_rows import LINE, SPLIT, WRAP
from .text_layout import TAB, cells, char_width, slice_runs

Piece = tuple[str, str]
Row = list[Piece]


_ROLES = {
    "accent": "COLOR_TOOL",             # tool name, running mark
    "highlight": "COLOR_ACCENT",        # Markdown headings, links, list numbers
    "ok": "COLOR_OK",                   # finished mark
    "error": "COLOR_ERROR",             # failed mark, error text
    "warn": "COLOR_WARN",               # stderr
    "dim": "COLOR_DIM",                 # arguments, line numbers, metrics
    "panel": "COLOR_PANEL",             # output panel background, as a background
    "panel_text": "COLOR_TOOL_OUTPUT",  # output panel text
    "added": "COLOR_ADDED",             # diff: added line
    "removed": "COLOR_REMOVED",         # diff: removed line
    "code": "COLOR_CODE",               # inline code in an answer
    "separator": "COLOR_SEPARATOR",     # rules and table borders
}


class Theme:
    """The colours of a tool exchange and an answer (`_ROLES`), each the codes
    of what /fset gives when it is first asked for; no codes under NO_COLOR."""

    def __getattr__(self, role: str) -> str:
        codes = fset.codes(fset.hex_for(_ROLES[role]), 48 if role == "panel" else 38) if fset.colour_on() else ""
        setattr(self, role, codes)
        return codes


_LOOKS = {"bold": "1", "dim": "2", "italic": "3", "underline": "4", "blink": "5", "reverse": "7", "strike": "9"}
_HEX = re.compile(r"#[0-9a-fA-F]{6}")


@functools.lru_cache(64)
def look(style: str, colour: bool) -> str:
    """The codes of a style setting ("bold underline", "italic #rrggbb on
    #rrggbb"), its colours left out without ``colour``; in full it is what
    rich takes for a style, and what rich cannot read is none."""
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
            from rich.errors import StyleSyntaxError
            from rich.style import Style

            try:
                whole = Style.parse(style)
            except StyleSyntaxError:
                return ""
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
    if not any("\t" in text for _, text in line):
        return line
    out: Row = []
    column = 0
    for codes, text in line:
        *before, last = text.split("\t")
        drawn: list[str] = []
        for part in before:
            column += cells(part)
            gap = TAB - column % TAB
            drawn += part, " " * gap
            column += gap
        out.append((codes, "".join((*drawn, last))))
        column += cells(last)
    return out


def divided(line: Row, cuts: list[int]) -> list[Row]:
    """``line`` as rows, cut after so many characters each of ``cuts``."""
    rows: list[Row] = [[]]
    position = 0
    coming = iter((*cuts, math.inf))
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


def wrapped(text: Row, width: int, align: str = "", *, marks: bool = False,
            measure: Callable[[str], int] = cells) -> list[Row]:
    """``text`` word-wrapped to ``width``; with ``marks``, each row starting
    with the one a copy reads. A row is moved by its columns in ``measure``."""
    moved = align in ("center", "right")
    rows: list[Row] = []
    for line in fset.split_lines(text):
        line = expanded(line)
        plain = fset.to_plain(line)
        cuts = word_breaks(plain, width)
        start = 0
        for row, end in zip(divided(line, cuts), (*cuts, len(plain)), strict=True):
            part = plain[start:end]
            used = cells(part)
            if used > width or moved:
                # Without the spaces at its end that do not fit, or without any when the row is moved.
                part = part[:max(len(part.rstrip()), 0 if moved else len(part) - used + width)]
                row = slice_runs(row, 0, len(part))
            if marks and part.strip():
                row.insert(0, ("", LINE if not start else WRAP if plain[start - 1].isspace() else SPLIT))
            if moved and (room := width - measure(part)) > 0:
                row.insert(0, ("", " " * (room // 2 if align == "center" else room)))
            rows.append(row)
            start = end
    return rows
