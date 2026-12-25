"""Text laid out in terminal columns."""

from __future__ import annotations

import functools
import itertools
import shutil
from bisect import bisect_right

from wcwidth import wcswidth, wcwidth

from . import fset

# Callers put this before each field; `field_rows` breaks between fields first.
FIELD_BREAK = "\x00"


def slice_runs(parts: list[fset.Run], start: int, end: int) -> list[fset.Run]:
    out: list[fset.Run] = []
    position = 0
    for colour, text in parts:
        low, high = max(start - position, 0), min(end - position, len(text))
        if low < high:
            out.append((colour, text[low:high]))
        position += len(text)
    return out


def field_rows(parts: list[fset.Run], width: int) -> list[list[fset.Run]]:
    """Runs whose fields each follow a `FIELD_BREAK` as rows of runs at most
    ``width`` columns wide, broken between two fields; the rows after the
    first start under the first field. A field wider than its row breaks at
    the column. A line with no field is word-wrapped."""
    parts = [(colour, text.expandtabs(TAB)) for colour, text in parts]
    plain = fset.to_plain(parts)
    head, *fields = plain.split(FIELD_BREAK)
    if not fields:
        return [slice_runs(parts, low, high) for low, high in word_rows(plain, width)]
    cuts = [0, *cut_points(head, width)]
    rows = [slice_runs(parts, low, high) for low, high in itertools.pairwise(cuts)]
    used = cells(head[cuts[-2]:])
    lead = used if used < width // 2 else 0
    margin = [("", " " * lead)] if lead else []
    start, gap = len(head), 0
    for field in fields:
        start += len(FIELD_BREAK)
        if used > lead and used + gap + cells(field) > width:
            rows.append([*margin])
            used, gap = lead, 0
        if gap:
            rows[-1].append(("", " " * gap))
        cuts = [0, *cut_points(field, max(width - used - gap, 1), max(width - lead, 1), words=False)]
        for low, high in itertools.pairwise(cuts):
            if low:
                rows.append([*margin])
                used, gap = lead, 0
            rows[-1] += slice_runs(parts, start + low, start + high)
        used += gap + cells(field[cuts[-2]:])
        start, gap = start + len(field), 2
    return rows


def hanging_rows(parts: list[fset.Run], width: int, indent: int) -> list[str]:
    width = max(2, width)
    indent = indent if 0 <= indent <= width - 2 else min(4, width // 2, width - 2)
    rows: list[str] = []
    for line in fset.split_lines([(colour, text.expandtabs(TAB)) for colour, text in parts]):
        room = width - indent if rows else width
        for low, high in word_rows(fset.to_plain(line), room, width - indent):
            rows.append((" " * indent if rows else "") + fset.to_ansi(slice_runs(line, low, high)))
    return rows


TAB = 8


@functools.cache
def char_width(char: str) -> int:
    """Columns ``char`` takes, a control character none: prompt_toolkit's
    `get_cwidth`, without the 115 modules that loads."""
    return max(0, wcwidth(char))


def cells(text: str) -> int:
    if text.isascii() and text.isprintable():
        return len(text)
    return sum(map(char_width, fset.plain(text).expandtabs(TAB)))


def joined_cells(text: str) -> int:
    """The terminal draws an emoji sequence as one glyph; js's own screen does not."""
    if text.isascii():
        return cells(text)
    columns = wcswidth(fset.plain(text))
    return columns if columns >= 0 else cells(text)


def elide(text: str, columns: int) -> str:
    if columns <= 0:
        return ""
    return text if cells(text) <= columns else head(text, columns - 1) + "…"


def head(text: str, columns: int) -> str:
    start = text[:cut_points(text, columns, words=False)[0]] if columns > 0 else ""
    return start if cells(start) <= columns else ""


def cut_points(plain: str, room: int, rest: int | None = None, *, words: bool = True) -> list[int]:
    """Where ``plain`` (one line, no newline) breaks into rows: the end of
    each row, the last one ``len(plain)``. The first row holds ``room``
    columns, the rest ``rest`` (``room`` by default). With ``words`` a row
    ends after its last space that fits, else at the column; a row always
    holds at least one character. Markdown answers break their rows in
    `pieces.word_breaks` instead."""
    if plain.isascii() and plain.isprintable():
        used = range(1, len(plain) + 1)
    else:
        used = list(itertools.accumulate(map(char_width, plain)))
    cuts: list[int] = []
    start, before = 0, 0
    while True:
        end = max(start + 1, bisect_right(used, before + room))
        if end >= len(plain):
            return [*cuts, len(plain)]
        start = (plain.rfind(" ", start, end) + 1 if words else 0) or end
        cuts.append(start)
        before = used[start - 1]
        room = rest if rest is not None else room


def word_rows(plain: str, room: int, rest: int | None = None) -> list[tuple[int, int]]:
    """Where the rows of ``plain`` start and end. The spaces at a break are
    the break: they end no row and start none, and a row of nothing else is none."""
    rows: list[tuple[int, int]] = []
    start = 0
    for end in cut_points(plain, room, rest):
        row = plain[start:end]
        low = end - len(row.lstrip(" ")) if start else 0
        if low < end or not start:
            rows.append((low, end if end == len(plain) else start + len(row.rstrip(" "))))
        start = end
    return rows


def wrap_words(text: str, width: int, *, wrap: str = "", split: str = "") -> str:
    """Rows broken inside a word start with ``split``, rows at a space with ``wrap``."""
    rows: list[str] = []
    for line in text.expandtabs(TAB).split("\n"):
        end = 0
        for low, high in word_rows(line, width):
            rows.append(("" if not low else split if low == end else wrap) + line[low:high])
            end = high
    return "\n".join(rows)


def terminal_width() -> int:
    return max(20, shutil.get_terminal_size((80, 24)).columns)


def block_width() -> int:
    """Columns a drawn block may fill: one short of the terminal."""
    return terminal_width() - 1
