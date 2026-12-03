"""The operator's agents view: every subagent the main agent's tasks started,
at every depth, one row each, live.

The view reads the same tree the `task` tool reports (`toolkit.task_jobs`,
`toolkit.task_tree.activity`), so what the operator sees and what the agent
is told never differ. Rows are grouped by the state of the main agent's own
subagents (needs you, running, finished); each one's subagents nest beneath
it whatever their state. A row says the node's state mark, its label, the
last thing it wrote, and on the right its name (`task_jobs.agent_name`: its
handle and run's path), model, tokens and age.

The view is a pane above the status bar (`screen.build_app`'s ``agents``):
it stays on screen while the operator types, and takes the keys while it has
focus. Enter opens or folds a row; o shows its window, m puts a message to
it on the input line, p pauses or resumes it and everything beneath it, x
twice stops it and everything beneath it, n starts a new task from the
input line. Every action is also a command (`/agents`), by handle.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import messages as msgs, text_layout
from .toolkit import task_jobs, task_tree
from .toolkit.task_jobs import TaskJob, Worker

# How long a rendered view is reused while nothing in it was touched.
RENDER_REUSE_S = 0.5

# How long the header's note of what new work runs on is reused.
DEFAULTS_REUSE_S = 5.0

# Sections, in the order they show, by the state of a top-level subagent.
NEEDS_YOU, RUNNING, FINISHED = "needs_you", "running", "finished"
_SECTION_OF = {"paused": NEEDS_YOU, "pausing": NEEDS_YOU, "error": NEEDS_YOU, "interrupted": NEEDS_YOU,
               "done": FINISHED, "stopped": FINISHED, "restarted": FINISHED}
_SECTION_TITLE = {NEEDS_YOU: msgs.AGENTS_SECTION_NEEDS_YOU, RUNNING: msgs.AGENTS_SECTION_RUNNING,
                  FINISHED: msgs.AGENTS_SECTION_FINISHED}

# The mark of each state as `task_tree.activity` names it.
_MARK = {"queued": msgs.AGENTS_MARK_QUEUED, "paused": msgs.AGENTS_MARK_PAUSED,
         "pausing": msgs.AGENTS_MARK_PAUSED, "done": msgs.AGENTS_MARK_DONE,
         "error": msgs.AGENTS_MARK_ERROR, "stopped": msgs.AGENTS_MARK_STOPPED,
         "interrupted": msgs.AGENTS_MARK_ERROR, "restarted": msgs.AGENTS_MARK_STOPPED,
         "waiting": msgs.AGENTS_MARK_WAITING}

# The header's counts, in order.
_COUNTED = (("running", msgs.AGENTS_COUNT_RUNNING), ("queued", msgs.AGENTS_COUNT_QUEUED),
            ("paused", msgs.AGENTS_COUNT_PAUSED), ("error", msgs.AGENTS_COUNT_ERROR),
            ("done", msgs.AGENTS_COUNT_DONE), ("stopped", msgs.AGENTS_COUNT_STOPPED))


def section_of(state: str) -> str:
    return _SECTION_OF.get(state, RUNNING)


@dataclass
class Row:
    worker: Worker
    depth: int
    state: str
    doing: str
    # Subagents beneath it that are folded away.
    folded: int = 0
    # Detail lines shown under it while it is open.
    detail: tuple[str, ...] = ()


def _cut(text: str, room: int) -> str:
    """``text`` in at most ``room`` cells, with an ellipsis when it is cut."""
    if room <= 0:
        return ""
    if text_layout.cells(text) <= room:
        return text
    head = text[:text_layout.cut_points(text, max(room - 1, 0), words=False)[0]]
    return head + "…"


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


async def tick(view: AgentsView) -> None:
    """Redraw the pane once every `RENDER_REUSE_S` while it is on screen and
    anything in its tree runs: subagents streaming into hidden windows ask
    for no redraw of their own (`screen.Windows`), and the status bar ticks
    fast only while the window on screen runs a turn."""
    while True:
        await asyncio.sleep(RENDER_REUSE_S)
        if view.shown and any(job.running() for job in view.jobs()):
            view.invalidate()


class AgentsView:
    """What the agents pane shows and what its keys do.

    ``jobs`` gives the main agent's tasks, oldest first. ``defaults`` is the
    header's note of what new work runs on. ``open_window`` shows a worker's
    window and says whether it could. ``start`` starts a task from the view
    (agent, prompt) and returns what to tell the operator."""

    def __init__(self, jobs: Callable[[], list[TaskJob]], *,
                 defaults: Callable[[], str] = lambda: "",
                 open_window: Callable[[task_jobs.Worker], bool] | None = None,
                 invalidate: Callable[[], None] = lambda: None) -> None:
        self.jobs = jobs
        self.defaults = defaults
        self.open_window = open_window
        self.invalidate = invalidate
        self.shown = False
        self.help = False
        # The handle of the selected row; None selects the first row.
        self.selected: str | None = None
        # Rows opened (True) or folded (False) by the operator, by handle.
        self.opened: dict[str, bool] = {}
        # A stop asked for once, by handle: the next x stops it.
        self.armed: str | None = None
        self.note = ""
        # Set by the screen: move the focus to the pane, or back to the input.
        self.focus_pane: Callable[[], None] | None = None
        self.focus_input: Callable[[], None] | None = None
        self._touched = 0
        self._cache: tuple[float, tuple, list] | None = None
        self._defaults: tuple[float, str] | None = None

    # -- what it shows -----------------------------------------------------

    def _touch(self) -> None:
        self._touched += 1
        self.invalidate()

    def _rows_under(self, worker: Worker, depth: int, now: float, out: list[Row]) -> None:
        state, doing = task_tree.activity(worker, now)
        below = [child for job in list(worker.children) for child in list(job.workers)]
        # Opened: its detail and subagents show; folded: neither; by default
        # its subagents show while any of them runs.
        opened = self.opened.get(worker.handle)
        show = opened if opened is not None else any(w.running() for w in worker.descendants())
        row = Row(worker, depth, state, doing,
                  folded=0 if show or not below else len(worker.descendants()),
                  detail=tuple(worker.detail()) if opened else ())
        out.append(row)
        if show:
            for child in below:
                self._rows_under(child, depth + 1, now, out)

    def sections(self, now: float | None = None) -> list[tuple[str, list[Row]]]:
        """Each section that has rows, in order, with its rows."""
        now = time.monotonic() if now is None else now
        grouped: dict[str, list[Row]] = {NEEDS_YOU: [], RUNNING: [], FINISHED: []}
        for job in self.jobs():
            for worker in list(job.workers):
                state = task_tree.activity(worker, now)[0]
                self._rows_under(worker, 0, now, grouped[section_of(state)])
        return [(name, rows) for name, rows in grouped.items() if rows]

    def rows(self, now: float | None = None) -> list[Row]:
        return [row for _name, rows in self.sections(now) for row in rows]

    def current(self, rows: list[Row] | None = None) -> Row | None:
        rows = self.rows() if rows is None else rows
        if not rows:
            return None
        return next((row for row in rows if row.worker.handle == self.selected), rows[0])

    def header(self, now: float | None = None) -> str:
        jobs = self.jobs()
        nodes = [worker for job in jobs for worker in job.nodes()]
        states = [task_tree.bucket(task_tree.activity(worker, now)[0]) for worker in nodes]
        counts = [message.words(n=states.count(state)) for state, message in _COUNTED if states.count(state)]
        usage = task_tree.total_usage(jobs)
        moment = time.monotonic()
        if self._defaults is None or moment - self._defaults[0] > DEFAULTS_REUSE_S:
            self._defaults = (moment, self.defaults())
        return msgs.AGENTS_HEADER.words(
            counts=" · ".join(counts) or msgs.AGENTS_NONE.words(),
            tokens=task_tree.tokens(usage) if usage.calls else "",
            defaults=self._defaults[1])

    def _row_text(self, row: Row, width: int) -> str:
        worker = row.worker
        mark = _MARK.get(row.state, msgs.AGENTS_MARK_RUNNING).words()
        last = _one_line(row.doing if row.state not in ("done", "error", "stopped") and row.doing
                         else worker.latest_text() or worker.prompt)
        folded = msgs.AGENTS_FOLDED.words(n=row.folded) if row.folded else ""
        usage = worker.usage()
        right = msgs.AGENTS_ROW_RIGHT.words(
            name=worker.name, model=worker.model or worker.agent,
            tokens=task_tree.tokens(usage) if usage.calls else "",
            age=task_tree.age(worker.age())).strip()
        left = "  " * row.depth + f"{mark} {worker.label}"
        room = width - text_layout.cells(right) - 2
        left = _cut(left, room)
        rest = room - text_layout.cells(left)
        middle = _cut(f"  {folded}{'  ' if folded else ''}{last}", rest) if rest > 4 else ""
        pad = max(1, width - text_layout.cells(left) - text_layout.cells(middle) - text_layout.cells(right))
        return f"{left}{middle}{' ' * pad}{right}"

    def fragments(self, width: int, height: int | None = None) -> list[tuple[str, str]]:
        """The pane as prompt_toolkit (style, text) fragments, ``height`` rows
        at most, the selected row in view."""
        key = (width, height, self._touched, self.selected, self.help, self.armed, self.note)
        now = time.monotonic()
        if self._cache is not None and self._cache[1] == key and now - self._cache[0] < RENDER_REUSE_S:
            return self._cache[2]
        fragments = self._render(width, height, now)
        self._cache = (now, key, fragments)
        return fragments

    def _render(self, width: int, height: int | None, now: float) -> list[tuple[str, str]]:
        width = max(20, width)
        head = [("bold", _cut(self.header(now), width))]
        body: list[tuple[str, str]] = []
        selected_at = 0
        sections = self.sections(now)
        current = self.current([row for _name, rows in sections for row in rows])
        if not sections:
            body.append(("", msgs.AGENTS_EMPTY.words()))
        for name, rows in sections:
            body.append(("bold", _SECTION_TITLE[name].words(n=len([r for r in rows if r.depth == 0]))))
            for row in rows:
                chosen = current is not None and row.worker is current.worker
                if chosen:
                    selected_at = len(body)
                body.append(("reverse" if chosen else "", self._row_text(row, width)))
                indent = "  " * (row.depth + 2)
                body.extend(("", _cut(indent + line, width)) for line in row.detail for line in line.splitlines())
        foot: list[tuple[str, str]] = []
        if self.note:
            foot.append(("", _cut(self.note, width)))
        help_lines = msgs.AGENTS_HELP.words().splitlines() if self.help else [msgs.AGENTS_KEYS.words()]
        foot.extend(("", _cut(line, width)) for line in help_lines)
        if height is not None:
            room = max(1, height - len(head) - len(foot))
            if len(body) > room:
                start = min(max(0, selected_at - room // 2), len(body) - room)
                body = body[start:start + room]
        lines = head + body + foot
        out: list[tuple[str, str]] = []
        for n, (style, text) in enumerate(lines):
            out.append((style, text + ("\n" if n < len(lines) - 1 else "")))
        return out

    # -- what its keys do ----------------------------------------------------

    def move(self, step: int) -> None:
        rows = self.rows()
        if not rows:
            return
        current = self.current(rows)
        at = next(n for n, row in enumerate(rows) if row.worker is current.worker)
        self.selected = rows[max(0, min(len(rows) - 1, at + step))].worker.handle
        self.armed = None
        self._touch()

    def toggle(self) -> None:
        """Open the selected row, or fold it when it is open."""
        row = self.current()
        if row is None:
            return
        handle = row.worker.handle
        self.opened[handle] = not self.opened.get(handle, False)
        self.selected = handle
        self._touch()

    def stop(self) -> str:
        """The first press arms the stop of the selected row and what is
        beneath it; the second stops them."""
        row = self.current()
        if row is None:
            return ""
        worker = row.worker
        if self.armed != worker.handle:
            self.armed = worker.handle
            self.note = msgs.AGENTS_STOP_ARMED.words(handle=worker.handle, below=len(worker.descendants()))
        else:
            self.armed = None
            kill = task_jobs.kill_tree(worker)
            self.note = _one_line(task_tree.kill_text(kill, 0))
        self._touch()
        return self.note

    def pause(self) -> str:
        """Pause the selected row and everything beneath it, or resume it."""
        row = self.current()
        if row is None:
            return ""
        worker = row.worker
        paused = not worker.paused
        self.note = _one_line(task_tree.pause_text(worker, task_jobs.pause_tree(worker, paused), paused))
        self._touch()
        return self.note

    def window(self) -> str:
        """Show the selected row's window."""
        row = self.current()
        if row is None:
            return ""
        if self.open_window is not None and self.open_window(row.worker):
            self.note = ""
        else:
            self.note = msgs.AGENTS_NO_WINDOW.words(handle=row.worker.handle)
        self._touch()
        return self.note

    def message_line(self) -> str:
        """The input line that sends the selected row a message."""
        row = self.current()
        return f"/agents send {row.worker.handle} " if row is not None else ""

    def toggle_help(self) -> None:
        self.help = not self.help
        self._touch()

    def say(self, note: str) -> None:
        self.note = _one_line(note)
        self._touch()


def find(handle: str, jobs: list[TaskJob]) -> TaskJob | Worker | None:
    """The job or subagent ``handle`` names among ``jobs``' trees."""
    for job in jobs:
        for each in job.subtree_jobs():
            if each.id == handle:
                return each
            for worker in each.workers:
                if worker.handle == handle:
                    return worker
    return None
