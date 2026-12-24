"""The board panel: the newest note of each of the main agent's subagents,
pinned at the top of the REPL screen.

One row a subagent, in the order they started: its handle, the note's kind
and the first line of its body (`BOARD_PANEL_LINE`), cut to the width. A
note is a post, a question, an observer flag, or the line js posts when the
subagent ends (`board.RESULT`). Its row goes once it has ended and the main
agent has its result. The panel shows the `BOARD_LINES_MAX` subagents heard
from last, a quarter of the screen at most; 0 hides it. Its colours are
COLOR_BOARD_TEXT on COLOR_BOARD_BACKGROUND (`status_bar.board_style`).

It reads the room's log (`board.Received`), never the seat's inbox, so the
model still gets every message as it did.
"""

from __future__ import annotations

from collections.abc import Callable

from . import board, fset, messages as msgs, swarm, text_layout
from .toolkit import task_jobs


def line(msg: swarm.Msg, columns: int) -> str:
    """``msg`` as one row of the panel, ``columns`` wide at most."""
    text = next((part.strip() for part in msg.body.splitlines() if part.strip()), "")
    fields = {"seat": msg.sender, "kind": msg.kind, "text": text}
    over = text_layout.cells(msgs.BOARD_PANEL_LINE.line(colour=False, **fields)) - columns
    if over > 0 and text:
        fields["text"] = text_layout.elide(text, max(text_layout.cells(text) - over, 1))
    shown = msgs.BOARD_PANEL_LINE.line(**fields)
    if text_layout.cells(shown) > columns:
        shown = text_layout.elide(fset.plain(shown), columns)
    return shown


class BoardPanel:
    """What the board panel shows of ``seat``'s board, read as its log grows,
    for the subagents of ``jobs()``. ``invalidate`` redraws the screen;
    `tick` calls it when a message came."""

    def __init__(self, seat: swarm.Agent, jobs: Callable[[], list[task_jobs.TaskJob]]) -> None:
        self.received = board.Received(seat)
        self._jobs = jobs
        self.invalidate: Callable[[], None] = lambda: None

    def _notes(self) -> list[swarm.Msg]:
        """The newest note of each subagent that runs or whose result the main agent has not had."""
        newest = self.received.newest
        return [newest[worker.handle] for job in self._jobs() for worker in job.workers
                if worker.handle in newest and (worker.running() or task_jobs.result_due(job))]

    def poll(self) -> bool:
        """Read what the board gained; whether a message for the seat came."""
        return self.received.read()

    def rows(self, screen_rows: int) -> int:
        """How many rows the panel takes on a screen ``screen_rows`` tall: one
        a subagent, `BOARD_LINES_MAX` and a quarter of the screen at most; 0
        hides it."""
        wanted = fset.setting_value("BOARD_LINES_MAX")
        wanted = wanted if isinstance(wanted, int) else 0
        return max(0, min(len(self._notes()), wanted, screen_rows // 4))

    def lines(self, columns: int, screen_rows: int) -> list[str]:
        """The panel's rows: the subagents heard from last, in the order they started."""
        rows, notes = self.rows(screen_rows), self._notes()
        latest = sorted(notes, key=lambda msg: msg.seq)[-rows:] if rows else []
        return [line(msg, columns) for msg in notes if msg in latest]


async def tick(panel: BoardPanel) -> None:
    """Read the board every `swarm.POLL_S`, and redraw when a message came."""
    while True:
        if panel.poll():
            panel.invalidate()
        await swarm.next_look()
