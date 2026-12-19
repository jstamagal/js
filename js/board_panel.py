"""The board panel: what the main agent's seat received on the board,
pinned at the top of the REPL screen.

One row a message, newest at the bottom: its sender's handle, its kind and
the first line of its body (`BOARD_PANEL_LINE`), cut to the width. That is
its subagents' posts, questions and observer flags, the line js posts when
one of them ends (`board.RESULT`), and what `js say` sends. The panel shows
the latest `BOARD_LINES_MAX` of them, a quarter of the screen at most, and
is hidden until the first one comes; 0 hides it. Its colours are
COLOR_BOARD_TEXT on COLOR_BOARD_BACKGROUND (`status_bar.board_style`).

It reads the room's log (`board.Received`), never the seat's inbox, so the
model still gets every message as it did.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

from . import board, fset, messages as msgs, swarm, text_layout


def line(msg: swarm.Msg, columns: int) -> str:
    """``msg`` as one row of the panel, ``columns`` wide at most."""
    text = next((part.strip() for part in msg.body.splitlines() if part.strip()), "")
    fields = {"seat": msg.sender, "kind": msg.kind, "text": text}
    over = text_layout.cells(msgs.BOARD_PANEL_LINE.plain(**fields)) - columns
    if over > 0 and text:
        room = text_layout.cells(text) - over - 1
        fields["text"] = text[:text_layout.cut_points(text, room, words=False)[0]] + "…" if room > 0 else "…"
    shown = msgs.BOARD_PANEL_LINE.line(**fields)
    if text_layout.cells(shown) > columns:
        plain = fset.plain(shown)
        shown = plain[:text_layout.cut_points(plain, max(columns - 1, 0), words=False)[0]] + "…"
    return shown


class BoardPanel:
    """What the board panel shows of ``seat``'s board, read as its log grows.
    ``invalidate`` redraws the screen; `tick` calls it when a message came."""

    def __init__(self, seat: swarm.Agent) -> None:
        self.received = board.Received(seat)
        self.invalidate: Callable[[], None] = lambda: None

    def poll(self) -> bool:
        """Read what the board gained; whether a message for the seat came."""
        return self.received.read()

    def rows(self, screen_rows: int) -> int:
        """How many rows the panel takes on a screen ``screen_rows`` tall: one
        a message, `BOARD_LINES_MAX` and a quarter of the screen at most; 0
        hides it."""
        wanted = fset.setting_value("BOARD_LINES_MAX")
        wanted = wanted if isinstance(wanted, int) else 0
        return max(0, min(len(self.received.messages), wanted, screen_rows // 4))

    def lines(self, columns: int, screen_rows: int) -> list[str]:
        """The panel's rows, oldest first, newest at the bottom."""
        rows = self.rows(screen_rows)
        return [line(msg, columns) for msg in self.received.messages[-rows:]] if rows else []


async def tick(panel: BoardPanel) -> None:
    """Read the board every `swarm.POLL_S`, and redraw when a message came."""
    while True:
        if panel.poll():
            panel.invalidate()
        await asyncio.sleep(swarm.POLL_S)
