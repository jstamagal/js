"""Console rendering for kernel execution and activity events."""

from __future__ import annotations

import io
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import fset as _fset, messages as msgs, settings as _settings
from .control_sequences import clean
from .copy_rows import LINE, flowed, marked
from .text_layout import block_width
from .toolkit.sanitize import int_or_default


def render_max_lines(context: Any) -> int:
    """KERNEL_LINES_MAX as it is drawn now (`settings.display_value`), for the
    agent ``context`` runs."""
    agent_settings = getattr(getattr(context, "config", None), "settings", None)
    return int_or_default(_settings.display_value(agent_settings if isinstance(agent_settings, dict) else None,
                                                  "KERNEL_LINES_MAX"),
                          _settings.default_value("KERNEL_LINES_MAX"), minimum=1)


def _style(role: str) -> str:
    """Rich style for /fset colour entry ``role``; "" when it has none."""
    return _fset.hex_for(role) or ""


def _piece(runs: list, style: str = "") -> Any:
    """A message's colour runs (`Message.body_runs`) as rich text on ``style``."""
    return _fset.to_rich(runs, style)


def _console(file: Any) -> Any:
    """A console the kernel panel draws on, writing to ``file`` in the colour
    stderr takes (`messages.color_system`), one column short of the window as
    every block js draws (`text_layout.block_width`)."""
    from rich.console import Console

    system = msgs.color_system(sys.stderr)
    return Console(file=file, width=block_width(), soft_wrap=False, highlight=False, color_system=system,
                   force_terminal=system is not None, no_color=system is None)


def _clip(text: str, limit: int | None) -> tuple[str, int]:
    lines = text.splitlines()
    if limit is None or len(lines) <= limit:
        return text, 0
    return "\n".join(lines[:limit]), len(lines) - limit


def _drawn(draw: Callable[[Any, int | None], None], limit: int | None) -> str:
    """What ``draw`` prints with sections capped at ``limit`` lines, as text
    for stderr."""
    drawn = io.StringIO()
    draw(_console(drawn), limit)
    # The last column holds the panel's edge and the one before it is empty.
    return marked(flowed(drawn.getvalue(), block_width() - 2, framed=True))


def _show(draw: Callable[[Any, int | None], None], limit: int) -> None:
    """Print a kernel render. KERNEL_LINES_MAX caps it only on the screen,
    as a fold the fold keys unfold to the whole render; anywhere
    else nothing can unfold it, so it prints whole."""
    pane, whole = getattr(sys.stderr, "pane", None), _drawn(draw, None)
    if pane is not None and (capped := _drawn(draw, limit)) != whole:
        pane.folded(capped, whole)
    else:
        print(msgs.for_stream(whole, sys.stderr), end="", file=sys.stderr, flush=True)


def render_execution(
    context: Any,
    *,
    level: str,
    code: str,
    stdout: str,
    stderr: str,
    display: str,
    error: str,
    elapsed: float,
    cell: int,
    added: list[str],
    removed: list[str],
    namespace: list[str],
    images: list[Path],
) -> None:
    if level == "quiet" and not error:
        return
    code, stdout, stderr, display, error = (clean(part) for part in (code, stdout, stderr, display, error))
    _show(lambda console, limit: _draw_execution(
        console, limit, level=level, code=code, stdout=stdout, stderr=stderr, display=display, error=error,
        elapsed=elapsed, cell=cell, added=added, removed=removed, namespace=namespace, images=images), render_max_lines(context))


def _draw_execution(console: Any, limit: int | None, *, level: str, code: str, stdout: str, stderr: str,
                    display: str, error: str, elapsed: float, cell: int, added: list[str], removed: list[str],
                    namespace: list[str], images: list[Path]) -> None:
    """One kernel call's render on ``console``, each section capped at
    ``limit`` lines (None for whole)."""
    from rich.panel import Panel
    from rich.syntax import Syntax
    from rich.table import Table
    from rich.text import Text

    dim = _style("COLOR_DIM")

    if level == "quiet":
        body, hidden = _clip(error, limit)
        console.print(_piece(msgs.KERNEL_CELL.body_runs(cell=cell), style="bold " + _style("COLOR_ERROR"))
                      + Text(" " + body))
        if hidden:
            console.print(Text("  ") + _piece(msgs.KERNEL_MORE_LINES.body_runs(count=hidden), style=dim))
        return

    grid = Table.grid(padding=(0, 1))
    grid.add_column(no_wrap=True, style="bold " + _style("COLOR_ACCENT"))
    grid.add_column(overflow="fold")

    def row(label: str, text: Text) -> None:
        grid.add_row(label, Text("\n").join(Text(LINE) + line for line in text.split("\n", allow_blank=True)))

    def section(label: str, body: str, style: str = "") -> None:
        shown, hidden = _clip(body.rstrip("\n"), limit)
        row(label, Text(shown, style=style))
        if hidden:
            row("", _piece(msgs.KERNEL_MORE_LINES.body_runs(count=hidden), style=dim))

    shown_code, code_hidden = _clip(code.strip(), limit)
    code_lines = Syntax(shown_code, "python", theme=_fset.code_style(), background_color="default").highlight(shown_code)
    code_lines.rstrip()
    row("code", code_lines)
    if code_hidden:
        row("", _piece(msgs.KERNEL_MORE_CODE_LINES.body_runs(count=code_hidden), style=dim))

    if level == "verbose":
        sections = (("stdout", stdout, ""), ("stderr", stderr, _style("COLOR_WARN")),
                    ("display", display, _style("COLOR_ACCENT")))
    else:
        sections = (("out", stdout + stderr + display, ""),)
    for label, body, style in sections:
        if body.strip():
            section(label, body, style)
    if error:
        section("error", error, _style("COLOR_ERROR"))
    if added:
        row("defined", Text(", ".join(added), style=_style("COLOR_OK")))
    if removed:
        row("gone", Text(", ".join(removed), style=_style("COLOR_ERROR")))
    row("namespace", Text(", ".join(namespace)) if namespace else _piece(msgs.NONE_VALUE.body_runs()))
    for image in images:
        row("image", Text(str(image), style=_style("COLOR_ACCENT")))

    console.print(Panel(grid, title=_piece(msgs.KERNEL_PANEL_TITLE.body_runs(cell=cell)),
                        subtitle=f"{elapsed:.2f}s", title_align="left",
                        subtitle_align="right", border_style=_style("COLOR_SEPARATOR")))


def render_note(context: Any, kind: str, level: str, content: Any, *, style: str, verbose_only: bool) -> None:
    """Lines as `· ` notes in ``style``, the /fset colour entry a run without
    its own colour is drawn in. An "event" (kernel died, tool saved, a toolbox
    listing) is text, which is cleaned; an "entry" (kernel started, restarted)
    is a catalogue entry's colour runs (`Message.body_runs`), drawn as its
    format says.

    Multi-line messages print one line per line. Folding them onto one line with
    separators is how a five-tool toolbox listing became an unreadable ribbon.
    """
    if level == "quiet":
        return
    if verbose_only and level != "verbose":
        return
    from rich.text import Text

    dim = _style("COLOR_DIM")
    lines = _fset.split_lines(content) if kind == "entry" else [[("", line)] for line in clean(content).splitlines()]
    lines = lines or [[]]

    def draw(console: Any, limit: int | None) -> None:
        shown = lines if limit is None else lines[:limit]
        for runs in shown:
            console.print(Text("· ", style=dim) + _piece(runs, _style(style)))
        if len(shown) < len(lines):
            console.print(Text("  ") + _piece(msgs.KERNEL_EVENT_MORE_LINES.body_runs(count=len(lines) - len(shown)),
                                              style=dim))

    _show(draw, render_max_lines(context))
