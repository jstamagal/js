"""Text laid out in terminal columns: how many cells a text takes
(`cells`), where a line breaks into rows (`cut_points`), text and coloured
runs wrapped to a width, and the width of the terminal itself."""

from __future__ import annotations

import functools
import itertools
import re
import shutil
from bisect import bisect_right

from wcwidth import wcwidth

from . import fset

# What `field_rows` breaks a line at: put before each field in
# place of its separator before the line is rendered.
FIELD_BREAK = "\x00"


def slice_runs(parts: list[fset.Run], start: int, end: int) -> list[fset.Run]:
    """The runs covering characters ``start``..``end`` of their plain text."""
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
    the column and goes on under the first field. A line with no field is
    word-wrapped. Wrapping works on the plain text; the colours ride along."""
    parts = [(colour, text.expandtabs(TAB)) for colour, text in parts]
    plain = fset.to_plain(parts)
    pieces = plain.split(FIELD_BREAK)
    spans: list[tuple[int, int]] = []
    position = 0
    for piece in pieces:
        spans.append((position, position + len(piece)))
        position += len(piece) + len(FIELD_BREAK)
    if len(pieces) == 1:
        return [slice_runs(parts, low, high) for low, high in word_rows(plain, width)]
    head_low, head_high = spans[0]
    head = plain[head_low:head_high]
    rows: list[list[fset.Run]] = []
    start = 0
    head_cuts = cut_points(head, width) if head else [0]
    for end in head_cuts:
        # The text before the first field wraps like any line.
        rows.append(slice_runs(parts, head_low + start, head_low + end))
        start = end
    used = cells(head[head_cuts[-2]:] if len(head_cuts) > 1 else head)
    lead = used if used < width // 2 else 0
    for index, (low, high) in enumerate(spans[1:]):
        field = plain[low:high]
        size = cells(field)
        gap = 2 if index else 0
        if used + gap + size > width and used > lead:
            rows.append([("", " " * lead)] if lead else [])
            used, gap = lead, 0
        room = width - used - gap
        if gap:
            rows[-1].append(("", " " * gap))
        if size <= room:
            rows[-1] += slice_runs(parts, low, high)
            used += gap + size
            continue
        # Wider than what is left of the row: it breaks at the column.
        start = 0
        cuts = cut_points(field, max(room, 1), max(width - lead, 1), words=False)
        for number, end in enumerate(cuts):
            if number:
                rows.append([("", " " * lead)] if lead else [])
            rows[-1] += slice_runs(parts, low + start, low + end)
            start = end
        used = (lead if len(cuts) > 1 else used + gap) + cells(field[cuts[-2] if len(cuts) > 1 else 0:])
    return rows


def drawn_rows(parts: list[fset.Run], width: int, base: str = "") -> list[str]:
    """Runs word-wrapped to ``width`` columns (`field_rows`), each row as
    drawn text; a run with no colour of its own in colour entry ``base``."""
    colour = fset.hex_for(base) if base else None
    parts = [(own or colour or "", text) for own, text in parts]
    return [fset.to_ansi(row) for row in field_rows(parts, width)]


def hanging_rows(parts: list[fset.Run], width: int, indent: int) -> list[str]:
    """Coloured runs word-wrapped with subsequent rows under ``indent`` cells."""
    width = max(2, width)
    indent = indent if 0 <= indent <= width - 2 else min(4, width // 2, width - 2)
    rows: list[str] = []
    for line in fset.split_lines([(colour, text.expandtabs(TAB)) for colour, text in parts]):
        room = width - indent if rows else width
        for low, high in word_rows(fset.to_plain(line), room, width - indent):
            rows.append((" " * indent if rows else "") + fset.to_ansi(slice_runs(line, low, high)))
    return rows


# Columns between tab stops.
TAB = 8


# What may take another number of columns than one.
_OTHER = re.compile("[^ -~]")


@functools.cache
def char_width(char: str) -> int:
    """Columns ``char`` takes, a control character none: prompt_toolkit's
    `get_cwidth`, without the 115 modules that loads."""
    return max(0, wcwidth(char))


def cells(text: str) -> int:
    """Terminal columns ``text`` takes on one line from column 0: colour
    escapes not counted, a tab out to the next stop, a wide character two.
    Every measure in js goes through here."""
    if text.isascii() and text.isprintable():
        return len(text)
    text = fset.plain(text).expandtabs(TAB)
    return len(text) + sum([char_width(char) - 1 for char in _OTHER.findall(text)])


def elide(text: str, columns: int) -> str:
    """``text`` in at most ``columns`` columns, ending in … when it is cut."""
    if columns <= 0:
        return ""
    if cells(text) <= columns:
        return text
    head = text[:cut_points(text, columns - 1, words=False)[0]]
    return (head if cells(head) < columns else "") + "…"


def cut_points(plain: str, room: int, rest: int | None = None, *, words: bool = True) -> list[int]:
    """Where ``plain`` (one line, no newline) breaks into rows: the end of
    each row, the last one ``len(plain)``. The first row holds ``room``
    columns, the rest ``rest`` (``room`` by default). With ``words`` a row
    ends after its last space that fits, else at the column; a row always
    holds at least one character.
    Every wrapping in js goes through here."""
    # The columns used up to the end of each character.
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
    """Where the rows of ``plain``, cut at its words (`cut_points`), start and
    end. The spaces at a break are the break: they end no row and start none,
    and a row of nothing else is none."""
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
    """``text`` with each line wider than ``width`` columns broken at the
    last space that fits, or at the column when no space does (`word_rows`).
    A row broken off the one above starts with ``wrap`` or, inside a word,
    with ``split``."""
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
    """Columns a drawn block may fill: one short of the terminal. The async
    screen's scrollback keeps a cursor cell after every line, so a row as wide
    as the window wraps onto a blank second row."""
    return terminal_width() - 1
