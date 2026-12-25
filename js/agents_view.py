"""The operator's agents view: every subagent the main agent's tasks started,
at every depth, one row each, live.

The view reads the same tree the `task` tool reports (`toolkit.task_jobs`,
`toolkit.task_tree.activity`), so what the operator sees and what the agent
is told never differ. Rows are grouped by the state of the main agent's own
subagents (needs you, running, finished); each one's subagents nest beneath
it whatever their state. A row says the node's state mark, its label, the
last thing it wrote, and on the right its name (`task_jobs.agent_name`: its
handle and run's path), model, tokens and age.

The view is a pane above the status bar (`screen.build_app`'s ``agents``),
under a title rule: it stays on screen while the operator types, and takes
the keys while it has focus, the status bar naming them meanwhile. Enter
opens or folds a row: an opened row lists its task, tools, latest text, the
latest lines of its board (`js.board`), session and window, each on a line of
its own after its label. A subagent waiting on the answer to a question it
asked is in the needs-you section. o shows its
window, m puts a message to it on the input line, p pauses or resumes it
and everything beneath it, x twice stops it and everything beneath it, n
starts a new task from the input line. Every action is also a command
(`/agents`), by handle.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit.formatted_text import ANSI, to_formatted_text

from . import (
    board,
    display,
    fset,
    messages as msgs,
    paths,
    rich_text,
    settings_file,
    swarm,
    text_layout,
)
from .toolkit import task_jobs, task_tree
from .toolkit.task_jobs import TaskJob, Worker

RENDER_REUSE_S = 0.5

DEFAULTS_REUSE_S = 5.0

NEEDS_YOU, RUNNING, FINISHED = "needs_you", "running", "finished"
_SECTION_OF = {"paused": NEEDS_YOU, "pausing": NEEDS_YOU, "error": NEEDS_YOU, "interrupted": NEEDS_YOU,
               "asking": NEEDS_YOU,
               "done": FINISHED, "stopped": FINISHED, "restarted": FINISHED}
_SECTION_TITLE = {NEEDS_YOU: msgs.AGENTS_SECTION_NEEDS_YOU, RUNNING: msgs.AGENTS_SECTION_RUNNING,
                  FINISHED: msgs.AGENTS_SECTION_FINISHED}

_MARK = {"queued": msgs.AGENTS_MARK_QUEUED, "paused": msgs.AGENTS_MARK_PAUSED,
         "pausing": msgs.AGENTS_MARK_PAUSED, "done": msgs.AGENTS_MARK_DONE,
         "error": msgs.AGENTS_MARK_ERROR, "stopped": msgs.AGENTS_MARK_STOPPED,
         "interrupted": msgs.AGENTS_MARK_ERROR, "restarted": msgs.AGENTS_MARK_STOPPED,
         "waiting": msgs.AGENTS_MARK_WAITING, "asking": msgs.AGENTS_MARK_ASKING}

_ROW_MESSAGES = (*dict.fromkeys(_MARK.values()), msgs.AGENTS_MARK_RUNNING, msgs.AGENTS_FOLDED, msgs.AGENTS_ROW_RIGHT)

# Closed windows are kept, so they can open again.
WINDOW_OPEN, WINDOW_CLOSED, WINDOW_NONE = "open", "closed", "none"

LATEST_ROWS = 4
TASK_ROWS = 2
BOARD_ROWS = 6

_COUNTED = (("running", msgs.AGENTS_COUNT_RUNNING), ("queued", msgs.AGENTS_COUNT_QUEUED),
            ("paused", msgs.AGENTS_COUNT_PAUSED), ("error", msgs.AGENTS_COUNT_ERROR),
            ("done", msgs.AGENTS_COUNT_DONE), ("stopped", msgs.AGENTS_COUNT_STOPPED))


LABEL_CELLS = 24
_ROW_GAPS = re.compile(r" {3,}")


def section_of(state: str) -> str:
    return _SECTION_OF.get(state, RUNNING)


@dataclass
class Row:
    worker: Worker
    depth: int
    state: str
    doing: str
    folded: int = 0
    detail: tuple[tuple[str, str, bool], ...] = ()


def _one_line(text: str) -> str:
    return " ".join(str(text).split())


def _lines_in_one(text: str) -> str:
    return "; ".join(_one_line(line) for line in str(text).splitlines() if line.strip())


def help_lines(width: int) -> list[str]:
    """Keys come from AGENTS_HELP, two spaces between each key and what it does."""
    pairs = []
    for line in msgs.AGENTS_HELP.words().splitlines():
        keys, _gap, does = line.partition("  ")
        pairs.append((keys.strip(), does.strip()))
    column = max(text_layout.cells(keys) for keys, _does in pairs) + 2
    room = max(10, width - column)
    rows = []
    for keys, does in pairs:
        for n, piece in enumerate(text_layout.wrap_words(does, room).split("\n")):
            lead = keys + " " * (column - text_layout.cells(keys)) if n == 0 else " " * column
            rows.append(lead + piece)
    return rows


async def tick(view: AgentsView) -> None:
    """Hidden windows redraw only to set their activity mark, so the pane ticks itself."""
    while True:
        await swarm.next_look(RENDER_REUSE_S)
        if view.shown and any(job.running() for job in view.jobs()):
            view.invalidate()


class AgentsView:
    """What the agents pane shows and what its keys do.

    ``jobs`` gives the main agent's tasks, oldest first. ``defaults`` is the
    header's note of what new work runs on. ``open_window`` shows a worker's
    open window and says whether it could;
    ``window_of`` says where that window is, (`WINDOW_OPEN`, its number),
    (`WINDOW_CLOSED`, None) or (`WINDOW_NONE`, None), so what an opened row
    says of it and what o does agree: o shows an open window and says why
    there is none to show otherwise."""

    def __init__(self, jobs: Callable[[], list[TaskJob]], *,
                 defaults: Callable[[], str] = lambda: "",
                 open_window: Callable[[task_jobs.Worker], bool] | None = None,
                 window_of: Callable[[task_jobs.Worker], tuple[str, int | None]] | None = None,
                 invalidate: Callable[[], None] = lambda: None) -> None:
        self.jobs = jobs
        self.defaults = defaults
        self.open_window = open_window
        self.window_of = window_of
        self.invalidate = invalidate
        self.shown = False
        self.help = False
        # The handle of the selected row; None selects the first row.
        self.selected: str | None = None
        self.opened: dict[str, bool] = {}
        self.armed: str | None = None
        self.note = ""
        # Set by the screen: move the focus to the pane, or back to the input.
        self.focus_pane: Callable[[], None] | None = None
        self.focus_input: Callable[[], None] | None = None
        self._touched = 0
        self._cache: tuple[float, tuple, list] | None = None
        self._texts: dict[tuple, str] = {}
        self._wording: list[str] = []
        # Latest texts drawn, by (text, width): rendering Markdown is not free.
        self._drawn: dict[tuple[str, int], list[list[tuple[str, str]]]] = {}
        self._defaults: tuple[float, str] | None = None
        self._board = board.Recent()

    def _touch(self) -> None:
        self._touched += 1
        self.invalidate()

    def _rows_under(self, worker: Worker, depth: int, now: float, out: list[Row]) -> None:
        state, doing = task_tree.activity(worker, now)
        below = [child for job in list(worker.children) for child in list(job.workers)]
        opened = self.opened.get(worker.handle)
        show = opened if opened is not None else any(w.running() for w in worker.descendants())
        row = Row(worker, depth, state, doing,
                  folded=0 if show or not below else len(worker.descendants()),
                  detail=self._fields(worker) if opened else ())
        out.append(row)
        if show:
            for child in below:
                self._rows_under(child, depth + 1, now, out)

    def where(self, worker: Worker) -> tuple[str, int | None]:
        if self.window_of is None:
            return WINDOW_NONE, None
        return self.window_of(worker)

    def _fields(self, worker: Worker) -> tuple[tuple[str, str, bool], ...]:
        fields = [(msgs.AGENTS_FIELD_TASK.words(), _one_line(worker.prompt), False)]
        if names := worker.tool_names():
            fields.append((msgs.AGENTS_FIELD_TOOLS.words(),
                           msgs.AGENTS_TOOLS.words(calls=msgs.plural(len(names), "call"), names=", ".join(names[-5:])), False))
        text = worker.latest_text()
        if text:
            fields.append((msgs.AGENTS_FIELD_LATEST.words(), text, True))
        below = len(worker.descendants())
        if below:
            fields.append((msgs.AGENTS_FIELD_BELOW.words(),
                           msgs.AGENTS_BELOW.words(subagents=msgs.plural(below, "subagent")), False))
        if waiting := worker.waiting():
            fields.append((msgs.AGENTS_FIELD_INBOX.words(),
                           msgs.AGENTS_INBOX.words(messages=msgs.plural(waiting, "message")), False))
        posted = self._board.of(worker.seat)[-BOARD_ROWS:]
        if posted:
            fields.append((msgs.AGENTS_FIELD_BOARD.words(), "\n".join(board_line(m) for m in posted), False))
        if worker.session_file is not None:
            fields.append((msgs.AGENTS_FIELD_SESSION.words(), short_session(worker.session_file), False))
        where, number = self.where(worker)
        if where == WINDOW_OPEN:
            fields.append((msgs.AGENTS_FIELD_WINDOW.words(), msgs.AGENTS_WINDOW_OPEN.words(number=number), False))
        elif where == WINDOW_CLOSED:
            fields.append((msgs.AGENTS_FIELD_WINDOW.words(), msgs.AGENTS_WINDOW_CLOSED.words(handle=worker.handle), False))
        return tuple(fields)

    def _latest(self, text: str, width: int) -> list[list[tuple[str, str]]]:
        """At most LATEST_ROWS non-blank rows, then one saying how many lines are left."""
        key = (text, width)
        if key not in self._drawn:
            if display.markdown_enabled(None):
                drawn = display.unmark_code(rich_text.render_markdown(text, width)).rstrip("\n")
            else:
                drawn = text_layout.wrap_words(text, width)
            # Blank rows between its paragraphs would spend the few it has.
            rows = [row for row in drawn.split("\n") if fset.plain(row).strip()]
            more = len(rows) - LATEST_ROWS
            shown = [_fragments(row) for row in rows[:LATEST_ROWS]]
            if more > 0:
                shown.append([("", text_layout.elide(msgs.AGENTS_LATEST_MORE.words(lines=msgs.plural(more, "line")), width))])
            if len(self._drawn) > 64:
                self._drawn.clear()
            self._drawn[key] = shown
        return self._drawn[key]

    def _detail_lines(self, row: Row, width: int) -> list[list[tuple[str, str]]]:
        if not row.detail:
            return []
        indent = "  " * (row.depth + 2)
        label_cells = max(text_layout.cells(label) for label, _value, _md in row.detail) + 2
        lead = text_layout.cells(indent) + label_cells
        room = max(10, width - lead)
        lines: list[list[tuple[str, str]]] = []
        for label, value, markdown in row.detail:
            head = indent + (label + ":").ljust(label_cells)
            if markdown:
                rows = self._latest(value, room)
            elif label == msgs.AGENTS_FIELD_BOARD.words():
                # Board lines, the latest last, each cut to fit.
                rows = [[("", text_layout.elide(line, room))] for line in value.split("\n")]
            else:
                plain = text_layout.wrap_words(value, room).split("\n")
                limit = TASK_ROWS if label == msgs.AGENTS_FIELD_TASK.words() else len(plain)
                cut = plain[:limit]
                if len(plain) > limit:
                    cut[-1] = text_layout.elide(cut[-1] + " …", room)
                rows = [[("", piece)] for piece in cut]
            for n, pieces in enumerate(rows or [[("", "")]]):
                lines.append([("", head if n == 0 else " " * lead), *pieces])
        return lines

    def sections(self, now: float | None = None) -> list[tuple[str, list[Row]]]:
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
            tokens=task_tree.tokens(usage),
            defaults=self._defaults[1])

    def _row_text(self, row: Row, width: int, drawn: dict[tuple, str]) -> str:
        worker = row.worker
        says = (row.doing if row.state not in ("done", "error", "stopped") and row.doing
                else worker.latest_text() or worker.prompt)
        usage = worker.usage()
        key = (worker, worker.session_file, worker.agent, worker.model, usage, task_tree.age(worker.age()),
               row.depth, row.state, row.folded, says, width)
        text = self._texts[key] = drawn.get(key) or self._draw_row(row, width, says, usage)
        return text

    def _draw_row(self, row: Row, width: int, says: str, usage: task_jobs.Usage) -> str:
        worker = row.worker
        mark = _MARK.get(row.state, msgs.AGENTS_MARK_RUNNING).words()
        last = _one_line(says)
        folded = msgs.AGENTS_FOLDED.words(n=row.folded) if row.folded else ""
        model = worker.model or worker.agent
        tokens = task_tree.tokens(usage)
        left = "  " * row.depth + f"{mark} {worker.label}"
        want = min(text_layout.cells(left), LABEL_CELLS)
        for shown_model, shown_tokens in ((model, tokens), (model, ""), ("", "")):
            right = _ROW_GAPS.sub("  ", msgs.AGENTS_ROW_RIGHT.words(
                name=worker.name, model=shown_model, tokens=shown_tokens,
                age=task_tree.age(worker.age())).strip())
            room = width - text_layout.cells(right) - 2
            if room >= want:
                break
        left = text_layout.elide(left, room)
        rest = room - text_layout.cells(left)
        middle = text_layout.elide(f"  {folded}{'  ' if folded else ''}{last}", rest) if rest > 4 else ""
        pad = max(1, width - text_layout.cells(left) - text_layout.cells(middle) - text_layout.cells(right))
        return f"{left}{middle}{' ' * pad}{right}"

    def fragments(self, width: int, height: int | None = None, most: int | None = None) -> list[tuple[str, str]]:
        """Given most, grows to that many rows to fit help or an opened row."""
        key = (width, height, most, self._touched, self.selected, self.help, self.armed, self.note)
        now = time.monotonic()
        if self._cache is not None and self._cache[1] == key and now - self._cache[0] < RENDER_REUSE_S:
            return self._cache[2]
        fragments = self._render(width, height, most, now)
        self._cache = (now, key, fragments)
        return fragments

    def _render(self, width: int, height: int | None, most: int | None, now: float) -> list[tuple[str, str]]:
        width = max(20, width)
        head: list[list[tuple[str, str]]] = [[("bold", text_layout.elide(self.header(now), width))]]
        if self.note:
            head.append([("", text_layout.elide(self.note, width))])
        if self.help:
            head.extend([("", line)] for line in help_lines(width))
        # A row is made once it is known to be in view.
        body: list[Row | list[tuple[str, str]]] = []
        selected_at = selected_end = 0
        sections = self.sections(now)
        current = self.current([row for _name, rows in sections for row in rows])
        if not sections:
            body.append([("", msgs.AGENTS_EMPTY.words())])
        for name, rows in sections:
            body.append([("bold", _SECTION_TITLE[name].words(n=len([r for r in rows if r.depth == 0])))])
            for row in rows:
                chosen = current is not None and row.worker is current.worker
                if chosen:
                    selected_at = len(body)
                body.append(row)
                body.extend(self._detail_lines(row, width))
                if chosen:
                    selected_end = len(body)
        if height is not None:
            block = selected_end - selected_at
            if most is not None:
                want = len(head) + (2 if self.help else 0)
                if current is not None and current.detail:
                    want = max(want, len(head) + 1 + block)
                height = max(height, min(most, want))
            room = max(1, height - len(head))
            if len(body) > room:
                start = selected_at if block >= room else selected_at - (room - block) // 2
                start = min(max(0, start), len(body) - room)
                body = body[start:start + room]
        out: list[tuple[str, str]] = []
        wording = [message.format() for message in _ROW_MESSAGES]
        drawn = self._texts if wording == self._wording else {}
        self._texts, self._wording = {}, wording
        for line in head + body:
            if isinstance(line, Row):
                line = [("reverse" if line.worker is current.worker else "", self._row_text(line, width, drawn))]
            out.extend([("", "\n"), *line] if out else line)
        return out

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
        row = self.current()
        if row is None:
            return
        handle = row.worker.handle
        self.opened[handle] = not self.opened.get(handle, False)
        self.selected = handle
        self._touch()

    def stop(self) -> str:
        row = self.current()
        if row is None:
            return ""
        worker = row.worker
        if not any(each.running() for each in (worker, *worker.descendants())):
            self.armed = None
            self.note = msgs.AGENTS_NOTHING_TO_STOP.words(handle=worker.handle, state=worker.state)
        elif self.armed != worker.handle:
            self.armed = worker.handle
            below = len(worker.descendants())
            self.note = (msgs.AGENTS_STOP_ARMED_TREE.words(handle=worker.handle, subagents=msgs.plural(below, "subagent"))
                         if below else msgs.AGENTS_STOP_ARMED.words(handle=worker.handle))
        else:
            self.armed = None
            kill = task_jobs.kill_tree(worker)
            self.note = _lines_in_one(task_tree.kill_text(kill, 0))
        self._touch()
        return self.note

    def pause(self) -> str:
        row = self.current()
        if row is None:
            return ""
        worker = row.worker
        paused = not worker.paused
        self.note = _lines_in_one(task_tree.pause_text(worker, task_jobs.pause_tree(worker, paused), paused))
        self._touch()
        return self.note

    def window(self) -> str:
        row = self.current()
        if row is None:
            return ""
        worker = row.worker
        where = self.where(worker)[0] if self.window_of is not None else WINDOW_OPEN
        if where == WINDOW_OPEN and self.open_window is not None and self.open_window(worker):
            self.note = ""
        elif where == WINDOW_CLOSED:
            self.note = msgs.AGENTS_WINDOW_SHUT.words(handle=worker.handle)
        else:
            self.note = no_window(worker, windows=self.window_of is not None)
        self._touch()
        return self.note

    def message_line(self) -> str:
        row = self.current()
        return f"/agents send {row.worker.handle} " if row is not None else ""

    def disarm(self) -> None:
        """The pane's own keys except x call the armed stop off; Ctrl-W a does not."""
        if self.armed is not None:
            self.armed = None
            self.note = ""
            self._touch()

    def toggle_help(self) -> None:
        self.help = not self.help
        self._touch()

    def say(self, note: str) -> None:
        self.note = _one_line(note)
        self._touch()


def no_window(worker: Worker, *, windows: bool = True) -> str:
    """Why worker has no window: none was free at its start, or it was closed."""
    if not windows or worker.window is None:
        return msgs.AGENTS_NO_WINDOWS.words(handle=worker.handle)
    if worker.window == 0:
        return msgs.AGENTS_NO_WINDOW.words(handle=worker.handle)
    return msgs.AGENTS_WINDOW_GONE.words(handle=worker.handle)


def board_line(msg) -> str:
    kind = "" if msg.kind == "say" else f" {msg.kind}"
    first = next((line.strip() for line in msg.body.splitlines() if line.strip()), "")
    more = " …" if len(msg.body.strip().splitlines()) > 1 else ""
    return f"{time.strftime('%H:%M:%S', time.localtime(msg.ts))} {msg.sender} → {msg.to}{kind}: {first}{more}"


def short_session(path) -> str:
    path, home = Path(path), paths.home()
    return str(path.relative_to(home)) if path.is_relative_to(home) else settings_file.shown(path)


def _fragments(row: str) -> list[tuple[str, str]]:
    """Strips default backgrounds, which would show the terminal through the pane."""
    return [(" ".join(part for part in style.split() if part not in ("bg:ansidefault", "bg:default")), text)
            for style, text, *_ in to_formatted_text(ANSI(row))] or [("", "")]
