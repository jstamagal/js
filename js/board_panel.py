"""Reads the room's log (board.Received), not the seat's inbox, so the model gets its messages."""

from __future__ import annotations

from collections.abc import Callable

from . import board, fset, messages as msgs, swarm, text_layout
from .toolkit import task_jobs


def line(msg: swarm.Msg, columns: int) -> str:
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
    def __init__(self, seat: swarm.Agent, jobs: Callable[[], list[task_jobs.TaskJob]]) -> None:
        self.received = board.Received(seat)
        self._jobs = jobs
        self.invalidate: Callable[[], None] = lambda: None

    def _notes(self) -> list[swarm.Msg]:
        newest = self.received.newest
        return [newest[worker.handle] for job in self._jobs() for worker in job.workers
                if worker.handle in newest and (worker.running() or task_jobs.result_due(job))]

    def poll(self) -> bool:
        return self.received.read()

    def rows(self, screen_rows: int) -> int:
        wanted = fset.setting_value("BOARD_LINES_MAX")
        wanted = wanted if isinstance(wanted, int) else 0
        return max(0, min(len(self._notes()), wanted, screen_rows // 4))

    def lines(self, columns: int, screen_rows: int) -> list[str]:
        rows, notes = self.rows(screen_rows), self._notes()
        latest = sorted(notes, key=lambda msg: msg.seq)[-rows:] if rows else []
        return [line(msg, columns) for msg in notes if msg in latest]
