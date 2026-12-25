"""Markdown as js draws it, in rows of pieces (`js.pieces`).

Apart from `js.display`, so a run that prints plain text does not load the
Markdown parser.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.token import Token

from . import fset, settings as _settings
from .control_sequences import CODE_ROW
from .copy_rows import LINE, marked
from .pieces import Row, Theme, look, painted, with_codes, wrapped
from .text_layout import cells, char_width

# commonmark with HTML off, so a tag is text; text_join off, so an escape or
# an entity stays a text_special token that still holds its source; inline off,
# as `Reading` parses the text inside each block.
_PARSER = (MarkdownIt("commonmark", {"html": False})
                  .enable("strikethrough").enable("table").disable(["text_join", "inline"]))


# A bracket that opens no box to tick.
_LINK_NAME = re.compile(r"\[(?![ xX]?\])")


class Reading:
    """The parser of a text that grows. The text inside a block takes most of
    the time, so the text of a paragraph, a list item or a cell that is as it
    was at the last `parse` keeps the tokens it had."""

    def __init__(self) -> None:
        self._inline: dict[str, list[Token]] = {}
        self._references: Any = None

    def parse(self, source: str) -> list[Token]:
        environment: dict = {}
        tokens = _PARSER.parse(source, environment)
        # What `[a name]` links to, which may come after it.
        references = environment.get("references")
        known = self._inline if references == self._references else {}
        self._inline, self._references = {}, references
        for token in tokens:
            if token.type == "inline":
                children = known.get(token.content) or self._inline.get(token.content)
                if children is None:
                    children = []
                    _PARSER.inline.parse(token.content, _PARSER, environment, children)
                self._inline[token.content] = token.children = children
        return tokens

    def finished(self, tokens: list[Token]) -> int:
        """How many of the ``tokens`` last parsed are blocks that more text
        does not change: all but the last block, and none from the first that
        may name a link (`[docs]`) the text defines later. Text that defines
        links stays whole, as what follows may name them."""
        if self._references:
            return 0
        done = 0
        for index, token in enumerate(tokens):
            if not token.level and token.map:
                done = index
            if any(child.type == "text" and _LINK_NAME.search(child.content) for child in token.children or ()):
                break
        return done


_HEADINGS = {"h1": "1;4", "h5": "3", "h6": "2"}
_HEADING_SETTINGS = {"h2": "MARKDOWN_HEADING_TWO_STYLE", "h3": "MARKDOWN_HEADING_THREE_STYLE",
                     "h4": "MARKDOWN_HEADING_FOUR_STYLE"}


class _Page:
    """Parsed Markdown laid out as rows. Strong emphasis is drawn bold without
    its `**`. Italic and strikethrough keep their `*`, `_` and `~~` markers
    inside the style, a backslash escape or an entity is drawn as written, and
    HTML is text, so a shell command written outside a code fence copies off
    the screen with its glob stars. Inline code is a chip:
    MARKDOWN_INLINE_PADDING each side of it. Outside a table the text of a row
    starts with the mark a copy reads (`js.copy_rows`), but after a list's
    bullet, which is part of its line."""

    def __init__(self, tokens: list[Token], measure: Callable[[str], int]) -> None:
        self._tokens, self._at, self._measure = tokens, 0, measure
        self._theme, self._colour = Theme(), fset.colour_on()
        self._padding = _settings.display_value(None, "MARKDOWN_INLINE_PADDING")
        self._hard_breaks = _settings.display_value(None, "MARKDOWN_HARD_BREAKS")

    def rows(self, width: int) -> list[Row]:
        """Every block, a blank row before each; a rule brings the one after it."""
        rows: list[Row] = []
        ruled = False
        while self._at < len(self._tokens):
            kind = self._tokens[self._at].type
            block = self._block(width, "")
            if kind == "blockquote_open":
                ruled = self._tokens[self._at - 2].type == "hr"
            if rows and not (ruled and kind in ("paragraph_open", "heading_open", "hr", "blockquote_open")):
                rows.append([])
            rows += block
            ruled = kind == "hr"
        return rows

    def _next(self) -> Token:
        self._at += 1
        return self._tokens[self._at - 1]

    def _inside(self, end: str, width: int, codes: str) -> list[Row]:
        """The blocks up to the token ``end``, and past it."""
        rows: list[Row] = []
        while self._tokens[self._at].type != end:
            rows += self._block(width, codes)
        self._at += 1
        return rows

    def _block(self, width: int, codes: str) -> list[Row]:
        """The block that starts here, on text of ``codes``."""
        token = self._next()
        kind = token.type
        if kind in ("paragraph_open", "heading_open"):
            if kind == "heading_open":
                named = _HEADING_SETTINGS.get(token.tag)
                codes = with_codes(codes, with_codes(look(fset.setting_value(named), self._colour), self._theme.highlight)
                              if named else _HEADINGS[token.tag])
            text = self._text(self._next(), codes)
            self._at += 1
            return wrapped(text, width, "center" if token.tag == "h1" else "", marks=True)
        if kind == "blockquote_open":
            codes = with_codes(codes, self._theme.dim)
            return [[(codes, "▌ "), *row] for row in self._inside("blockquote_close", width - 4, codes)]
        if kind in ("bullet_list_open", "ordered_list_open"):
            return self._list(token, width, codes)
        if kind == "table_open":
            return self._table(width, codes)
        if kind == "hr":
            return [[(with_codes(codes, "2"), "-" * width)], []]
        if kind in ("fence", "code_block"):
            return _code_panel(token.content, token.info.partition(" ")[0], width)
        return []

    def _list(self, token: Token, width: int, codes: str) -> list[Row]:
        rows: list[Row] = []
        number, bullet = int(token.attrs.get("start", 1)), with_codes(codes, "1")
        margin = 3
        if token.type == "ordered_list_open":
            bullet = with_codes(codes, self._theme.highlight)
            margin, at = number, self._at
            while (other := self._tokens[at]).level > token.level:
                margin += other.type == "list_item_open" and other.level == token.level + 1
                at += 1
            margin = len(str(margin)) + 2
        while self._next().type == "list_item_open":
            item = self._inside("list_item_close", width - margin, codes)
            mark = " • " if token.type == "bullet_list_open" else f"{number}".rjust(margin - 1) + " "
            number += 1
            for row in item[:1]:
                rows.append([(bullet, mark), *(piece for piece in row if piece[1] != LINE)])
            rows += [[("", " " * margin), *row] for row in item[1:]]
        return rows

    def _text(self, inline: Token, codes: str) -> Row:
        """The text of a paragraph, a heading or a cell, a newline at each line break."""
        out: Row = []
        looks = [codes]
        address: str | None = None  # of the link it is in
        words: list[str] = []  # of that link, drawn in one colour

        def add(text: str) -> None:
            if address is not None:
                words.append(text)
            elif out and out[-1][0] == looks[-1]:
                out[-1] = looks[-1], out[-1][1] + text
            elif text:
                out.append((looks[-1], text))

        def styled(text: str, own: str) -> None:
            looks.append(with_codes(looks[-1], own))
            add(text)
            looks.pop()

        for child in inline.children or ():
            kind = child.type
            if kind == "text":
                add(child.content)
            elif kind == "text_special":
                add(child.markup)
            elif kind == "code_inline":
                styled(f"{self._padding}{child.content}{self._padding}", with_codes(self._theme.code, self._theme.panel))
            elif kind == "softbreak":
                add("\n" if self._hard_breaks else " ")
            elif kind == "hardbreak":
                add("\n")
            elif kind in _MARKERS:
                looks.append(with_codes(looks[-1], _MARKERS[kind]))
                add("" if kind == "strong_open" else child.markup)
            elif kind in ("em_close", "s_close", "strong_close"):
                add("" if kind == "strong_close" else child.markup)
                looks.pop()
            elif kind == "link_open":
                address = str(child.attrs.get("href", ""))
            elif kind == "link_close":
                text, to, address = "".join(words), address or "", None
                words.clear()
                styled(text, self._theme.highlight)
                add(" (")
                styled(to, with_codes("4", self._theme.dim))
                add(")")
            elif kind == "image":
                name = child.content or str(child.attrs.get("src", "")).strip("/").rsplit("/", 1)[-1]
                add(f"🌆 {name} ")
        return out

    def _table(self, width: int, codes: str) -> list[Row]:
        """A table whose cells wrap: an answer is never cut. One too wide even
        so is drawn a row at a time: each cell on its own line after its
        column's heading, a rule between rows; without a data row, its
        headings a line each."""
        grid: list[list[Row]] = []
        aligned: list[str] = []
        while (token := self._next()).type != "table_close":
            if token.type == "tr_open":
                grid.append([])
            elif token.type in ("th_open", "td_open"):
                if len(grid) == 1:
                    aligned.append(str(token.attrs.get("style", "")).partition("text-align:")[2])
                grid[-1].append(self._text(self._next(), codes))
        heading = with_codes("22", self._theme.highlight)
        grid[0] = [[(with_codes(own, heading), text) for own, text in cell] for cell in grid[0]]
        border = with_codes(codes, self._theme.separator)
        widths = _column_widths(grid, width, self._measure)
        if widths is None:
            if len(grid) == 1:
                return [row for cell in grid[0] for row in wrapped(cell, width)]
            rows: list[Row] = []
            for index, line in enumerate(grid[1:]):
                if index:
                    rows.append([(border, fset.setting_value("TABLE_RULE") * min(width, 3))])
                for name, cell in zip(grid[0], line, strict=True):
                    rows += wrapped([*name, ("", " "), *cell] if name else cell, width)
            return rows
        edge = [(border, " " * (sum(widths) + 2 * len(widths)))]
        rows = [edge]
        for index, line in enumerate(grid):
            drawn = [wrapped(cell, room, align, measure=self._measure)
                     for cell, room, align in zip(line, widths, aligned, strict=True)]
            height = max(map(len, drawn))
            for cell in drawn:
                # Headings stand on the rule under them, other cells hang from the top.
                blank: list[Row] = [[] for _ in range(height - len(cell))]
                cell[:] = cell + blank if index else blank + cell
            for pieces in zip(*drawn, strict=True):
                row: Row = [(border, " ")]
                for number, (piece, room) in enumerate(zip(pieces, widths, strict=True)):
                    row += piece
                    if number < len(widths) - 1:
                        row.append(("", " " * (room - self._measure(fset.to_plain(piece)) + 2)))
                rows.append(row)
            if not index:
                rows.append([(border, f" {'─' * (sum(widths) + 2 * len(widths) - 2)} ")])
        return [*rows, edge]


_MARKERS = {"em_open": "3", "s_open": "9", "strong_open": "1"}


def _column_widths(grid: list[list[Row]], width: int, measure: Callable[[str], int]) -> list[int] | None:
    """How wide each column of a table is in ``width`` columns: as wide as its
    widest cell, the widest columns narrowed to the next until all fit. None
    when a cell would not show whole. Two spaces go between columns, one of
    them counted here with the column before it, and one at each side."""
    columns = [[fset.to_plain(cell) for cell in column] for column in zip(*grid, strict=True)]
    last = len(columns) - 1
    room = width - last - 2
    # A cell is wrapped by `cells`, so a column holds its text in that measure too.
    whole = [max([each(line) for each in {cells, measure} for text in column for line in text.split("\n")]) + (number < last)
             for number, column in enumerate(columns)]
    widths = [min(each, room) or 1 for each in whole]
    if sum(widths) > room:
        while (over := sum(widths) - room) > 0 and (widest := max(widths)):
            step = min(over, widest - max((each for each in widths if each != widest), default=0))
            count = widths.count(widest)
            for number, each in enumerate(widths):
                if each == widest:
                    less = min(step, round(over / count))
                    widths[number] -= less
                    over -= less
                    count -= 1
        widths = list(map(min, widths, whole))
    widths = [each - (number < last) for number, each in enumerate(widths)]
    for column, each in zip(columns, widths, strict=True):
        if each < 2 and each < max((char_width(char) for text in column for char in text if not char.isspace()), default=0):
            return None
    return widths


def _code_panel(code: str, language: str, width: int) -> list[Row]:
    """A code block inside a list or a quote: word-wrapped, on the background
    of the code's style, a column and a row of it around."""
    from .code_colours import background, coloured

    style = fset.code_style()
    back = background(style)
    # Some lexers need the newline that ends a line, the last one's too.
    lines = coloured(code.rstrip().expandtabs(4) + "\n", language or "text", style, back)[:-1]
    if not fset.colour_on():
        back = ""
    rows: list[Row] = [[(back, " " * width)]]
    for line in lines:
        for row in wrapped(line, width - 2):
            rows.append([(back, " "), *row, (back, " " * (width - 1 - cells(fset.to_plain(row))))])
    return [*rows, rows[0]]


def render_code_fence(code: str, info: str) -> str:
    """A top-level code block as drawn: every line at column 0, coloured by
    Pygments when it knows the language (``info``, the fence's info string).
    No indent, no padding, no background, and a line is never broken: the
    terminal wraps a long one and a copy joins it again, so a copy holds the
    code as written. ``code`` is the fence's raw source; its ``` lines are
    dropped."""
    lines = code.split("\n")
    fence = ("```", "~~~")
    if lines and lines[0].lstrip().startswith(fence):
        lines = lines[1:]
        if lines and lines[-1].lstrip().startswith(fence):
            lines = lines[:-1]
    if fset.colour_on():
        from .code_colours import coloured

        lines = [painted(row) for row in coloured("\n".join(lines), info.split()[0] if info else "text", fset.code_style())]
    return "\n".join([CODE_ROW + line for line in lines])


def render_markdown(source: str, width: int, tokens: list[Token] | None = None,
                    measure: Callable[[str], int] = cells) -> str:
    """ANSI rendering of Markdown source at `width` columns: no blank lines
    before or after, ending in one newline. A top-level code block goes to
    `render_code_fence`. ``tokens`` is ``source`` parsed, from a caller that
    has it; ``measure`` counts a table's columns as what shows it draws them."""
    if tokens is None:
        tokens = Reading().parse(source)
    lines = source.split("\n")
    pieces: list[str] = []
    prose: list[Token] = []

    def end_prose() -> None:
        if prose:
            rows = [painted(row).rstrip(" ") for row in _Page(prose, measure).rows(width)]
            pieces.append(marked("\n".join(rows).strip("\n")))
            prose.clear()

    for token in tokens:
        if not token.level and token.type in {"fence", "code_block"} and token.map:
            end_prose()
            pieces.append(render_code_fence("\n".join(lines[token.map[0]:token.map[1]]), token.info.strip()))
        else:
            prose.append(token)
    end_prose()
    return "\n\n".join(pieces) + "\n"
