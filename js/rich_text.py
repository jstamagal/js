"""What js draws with rich: a console that renders into a string, Markdown, and
the colours of an answer and of a tool exchange (`js.tool_display`), each one of
/fset's `COLOR_*` entries (`js.fset`).

Apart from `js.display`, so a run that prints plain text loads neither rich nor
the Markdown parser.
"""

from __future__ import annotations

import io
from collections import Counter
from dataclasses import dataclass
from typing import Any

from markdown_it import MarkdownIt
from markdown_it.token import Token
from rich.console import Console
from rich.markdown import Markdown, TableElement
from rich.text import Text
from rich.theme import Theme as _RichTheme

from . import fset, settings as _settings
from .control_sequences import CODE_ROW
from .copy_rows import DRAWN, LINE, flowed, marked
from .text_layout import block_width, cells, char_width, cut_points


@dataclass(frozen=True)
class Theme:
    """The colours of a tool exchange and an answer, each an /fset colour entry."""

    accent: str      # tool name, running mark
    highlight: str   # Markdown headings, links, list numbers
    ok: str          # finished mark
    error: str       # failed mark, error text
    warn: str        # stderr
    dim: str         # arguments, line numbers, metrics
    panel: str       # output panel background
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
    """The colours /fset gives now."""
    colours = fset.hexes(_THEME_ROLES.values())
    return Theme(**{field: colour or "default" for field, colour in zip(_THEME_ROLES, colours, strict=True)})


def render_console(width: int, styles: dict[str, str] | None = None) -> Console:
    """A console that renders into a string at ``width``: 24-bit colour, none
    under NO_COLOR."""
    return Console(
        theme=_RichTheme(styles) if styles else None,
        file=io.StringIO(),
        force_terminal=True,
        color_system="truecolor",
        no_color=not fset.colour_on(),
        width=width,
        highlight=False,
        markup=False,
        emoji=False,
        soft_wrap=False,
    )


def _rendered_text(console: Console, width: int | None = None) -> str:
    """What ``console`` drew, trailing spaces off each line. With ``width``, a
    line wider than that in `cells` (rich measures some emoji narrower than
    the screen does) is cut again to fit, its colours kept."""
    out = console.file.getvalue()  # type: ignore[attr-defined]
    lines: list[str] = []
    for line in out.split("\n"):
        if width is not None and cells(line) > width:
            text = Text.from_ansi(line)
            text.rstrip()
            if text.cell_len and cells(text.plain) > width:
                lines += [_ansi_of(piece) for piece in text.divide(cut_points(text.plain, width)[:-1])]
                continue
            line = _ansi_of(text)
        lines.append(line.rstrip(" "))
    return "\n".join(lines)


def _ansi_of(text: Text) -> str:
    """``text`` as ANSI, one line, nothing added."""
    console = render_console(max(cells(text.plain), 1) + 8)
    console.print(text, end="", soft_wrap=True)
    return console.file.getvalue()  # type: ignore[attr-defined]


def _markdown_styles(colours: Theme) -> dict[str, str]:
    """Rich's Markdown styles that carry a colour, in the theme's colours."""
    return {
        "markdown.code": f"{colours.code} on {colours.panel}",
        "markdown.code_block": colours.panel_text,
        "markdown.block_quote": colours.dim,
        "markdown.list": colours.highlight,
        "markdown.item.number": colours.highlight,
        "markdown.h2": f"{fset.setting_value('MARKDOWN_HEADING_TWO_STYLE')} {colours.highlight}",
        "markdown.h3": f"{fset.setting_value('MARKDOWN_HEADING_THREE_STYLE')} {colours.highlight}",
        "markdown.h4": f"{fset.setting_value('MARKDOWN_HEADING_FOUR_STYLE')} {colours.highlight}",
        "markdown.link": colours.highlight,
        "markdown.link_url": f"underline {colours.dim}",
        "markdown.table.border": colours.separator,
        "markdown.table.header": f"not bold {colours.highlight}",
    }


class _FoldingTable(TableElement):
    """A Markdown table whose cells wrap: rich's own cuts a long cell short
    with an ellipsis, and an answer is never cut. A table too wide for the
    width even with its cells wrapped, where rich would drop columns, is
    drawn a row at a time instead: each cell on its own line after its
    column's heading, a rule between rows; a table with no data row, its
    headings a line each."""

    def __rich_console__(self, console: Console, options: Any) -> Any:
        rows = [[cell.content for cell in row.cells] for row in (self.body.rows if self.body else [])]
        headings: list[Text] = []
        if self.header is not None and self.header.row is not None:
            for column in self.header.row.cells:
                heading = column.content.copy()
                heading.stylize("markdown.table.header")
                headings.append(heading)
        if _shows_every_cell(console, options, headings, rows):
            yield _table(headings, rows, len(rows[0]) if rows else 0)
            return
        if not rows:
            # Headings and no data row: the headings, a line each.
            yield from headings
            return
        for index, row in enumerate(rows):
            if index:
                yield Text(fset.setting_value("TABLE_RULE") * min(options.max_width, 3), "markdown.table.border")
            for column, cell in enumerate(row):
                heading = headings[column] if column < len(headings) else Text("")
                yield Text.assemble(heading, " ", cell, overflow="fold") if heading.plain else cell


def _table(headings: list[Text], rows: list[list[Text]], columns: int) -> Any:
    """A Markdown table as rich lays it out, its cells folding."""
    from rich import box
    from rich.table import Table

    table = Table(box=box.SIMPLE, pad_edge=False, style="markdown.table.border", show_edge=True,
                  collapse_padding=True, show_header=bool(headings))
    for heading in headings or [Text("")] * columns:
        table.add_column(heading, overflow="fold")
    for row in rows:
        table.add_row(*row)
    return table


# Private-use characters, one per cell of a table being checked.
_PROBE_BASE = 0xF0000


def _shows_every_cell(console: Console, options: Any, headings: list[Text], rows: list[list[Text]]) -> bool:
    """Whether the table of ``headings`` and ``rows`` drawn at ``options``'
    width shows every cell whole: rich leaves out a column it has no room for.
    The table is drawn once more with each cell's text spelled in a character
    of its own, every character the width it stands for and the spaces kept,
    so the layout is the same; every cell must come back whole."""
    cells_ = [*headings, *(cell for row in rows for cell in row)]
    if len(cells_) > 0xFFFD:
        return False

    def probe(index: int, cell: Text) -> Text:
        mark = chr(_PROBE_BASE + index)
        return Text("".join(char if char.isspace() else mark * max(char_width(char), 1) for char in cell.plain))

    probed = iter(probe(index, cell) for index, cell in enumerate(cells_))
    probe_headings = [next(probed) for _heading in headings]
    probe_rows = [[next(probed) for _cell in row] for row in rows]
    columns = len(rows[0]) if rows else len(headings)
    table = _table(probe_headings, probe_rows, columns)
    drawn = Counter(char for line in console.render_lines(table, options, pad=False)
                    for segment in line for char in segment.text if not char.isspace())
    return all(drawn[chr(_PROBE_BASE + index)]
               == sum(max(char_width(char), 1) for char in cell.plain if not char.isspace())
               for index, cell in enumerate(cells_))


class _Markdown(Markdown):
    """rich's Markdown with tables that wrap their cells. Strong emphasis is
    drawn bold without its `**`. Italic and strikethrough keep their `*`, `_`
    and `~~` markers inside the style, a backslash escape or an entity is
    drawn as written, and HTML is text, so a shell command written outside a
    code fence copies off the screen with its glob stars. Inline code is a
    chip: MARKDOWN_INLINE_PADDING each side of it."""

    elements = {**Markdown.elements, "table_open": _FoldingTable}

    def __init__(self, tokens: list[Token]) -> None:
        # Not rich's own, which builds a parser and parses with it.
        self.parsed = tokens
        self.code_theme = self.inline_code_theme = fset.code_style()
        self.inline_code_lexer = self.justify = None
        self.style = "none"
        self.hyperlinks = False
        padding, hard_breaks = _settings.display_value(None, "MARKDOWN_INLINE_PADDING"), _settings.display_value(None, "MARKDOWN_HARD_BREAKS")
        table = False
        for token in tokens:
            table = token.type != "table_close" and (table or token.type == "table_open")
            if token.children:
                token.children = _with_source(token.children, padding, hard_breaks, line="" if table else LINE)


# commonmark with HTML off, so a tag is text; text_join off, so an escape or
# an entity stays a text_special token that still holds its source.
_PARSER = (MarkdownIt("commonmark", {"html": False})
                  .enable("strikethrough").enable("table").disable("text_join"))


def parse(source: str) -> list[Token]:
    return _PARSER.parse(source)


_MARKER_OPEN = {"em_open", "s_open"}
_MARKER_CLOSE = {"em_close", "s_close"}


def _with_source(children: list[Token], padding: str, hard_breaks: bool, line: str) -> list[Token]:
    """Inline tokens with escapes, entities and the italic and strikethrough
    markers markdown-it consumed put back as text, ``padding`` around inline
    code, and with ``hard_breaks`` each newline a line break. ``line`` goes
    before each line of the text."""
    kept: list[Token] = [Token("text", "", 0, content=line)]
    for child in children:
        if child.type == "text_special":
            child.type, child.content = "text", child.markup
        elif child.type == "code_inline":
            child.content = f"{padding}{child.content}{padding}"
        elif child.type == "softbreak" and hard_breaks:
            child.type = "hardbreak"
        if child.type in _MARKER_CLOSE:
            kept.append(Token("text", "", 0, content=child.markup))
        kept.append(child)
        if child.type in _MARKER_OPEN:
            kept.append(Token("text", "", 0, content=child.markup))
        elif child.type == "hardbreak":
            kept.append(Token("text", "", 0, content=line))
    return kept


def render_code_fence(code: str, info: str) -> str:
    """A top-level code block as drawn: a dim rule naming its language
    (``info``, the fence's info string) above, a dim rule below, and between
    them every line at column 0, coloured by Pygments when it knows the
    language. No indent, no padding, no background, and a line is never
    broken: the terminal wraps a long one and a copy joins it again, so a copy
    holds the code as written. ``code`` is the fence's raw source; its ```
    lines are dropped."""
    lines = code.split("\n")
    fence = ("```", "~~~")
    if lines and lines[0].lstrip().startswith(fence):
        lines = lines[1:]
        if lines and lines[-1].lstrip().startswith(fence):
            lines = lines[:-1]
    width = max(1, block_width())
    language = info.split()[0] if info else ""
    top = (f"── {language} " if language else "").ljust(width, "─")[:width]
    body = _highlighted("\n".join(lines), info).split("\n") if lines else []
    rows = [marked(DRAWN) + fset.paint("COLOR_DIM", top), *body, marked(DRAWN) + fset.paint("COLOR_DIM", "─" * width)]
    return "\n".join(CODE_ROW + row for row in rows)


def _highlighted(code: str, info: str) -> str:
    """``code`` coloured as language ``info`` in 24-bit colour, line for line;
    as it is when colour is off or the language unknown."""
    if not code or not fset.colour_on():
        return code
    from pygments import highlight
    from pygments.formatters import TerminalTrueColorFormatter
    from pygments.lexers import get_lexer_by_name
    from pygments.util import ClassNotFound

    try:
        lexer = get_lexer_by_name(info.split()[0] if info else "text", stripnl=False, ensurenl=False)
    except ClassNotFound:
        return code
    drawn = highlight(code, lexer, TerminalTrueColorFormatter(style=fset.code_style()))
    return drawn[:-1] if drawn.endswith("\n") and not code.endswith("\n") else drawn


def render_markdown(source: str, width: int, tokens: list[Token] | None = None) -> str:
    """ANSI rendering of Markdown source at `width` columns: no blank lines
    before or after, ending in one newline. A top-level code block skips rich
    and goes to `render_code_fence`; the text between goes to rich.
    ``tokens`` is ``source`` parsed, from a caller that has it; they are
    used up."""
    if tokens is None:
        tokens = parse(source)
    blocks = [token for token in tokens
              if not token.level and token.type in {"fence", "code_block"} and token.map]
    if not blocks:
        return _render_rich(tokens, width) + "\n"
    lines = source.split("\n")
    pieces: list[str] = []
    start = 0

    def prose(end: int | None) -> None:
        text = "\n".join(lines[start:end])
        if text.strip():
            pieces.append(_render_rich(parse(text), width))

    for block in blocks:
        first, after = block.map
        prose(first)
        pieces.append(render_code_fence("\n".join(lines[first:after]), block.info.strip()))
        start = after
    prose(None)
    return "\n\n".join(pieces) + "\n"


def _render_rich(tokens: list[Token], width: int) -> str:
    """rich's rendering of parsed Markdown with no top-level code block, no
    blank lines before or after."""
    console = render_console(width, _markdown_styles(theme()))
    console.print(_Markdown(tokens))
    return marked(flowed(_rendered_text(console, width).strip("\n"), width))
