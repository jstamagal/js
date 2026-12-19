"""The tree of subagent runs: every fan-out is a job, every subagent a worker.

Each `task` call, foreground or background, at any depth, is a
`TaskJob` with a handle ``tN``; its K-th subagent is the `Worker` ``tN.K``.
A job started from inside a subagent's turn hangs under that subagent
(``TaskJob.parent``, ``Worker.children``), so from any job the whole tree
beneath it is reachable, with each node's live state read from the runtime's
own objects: its queue place at the subagent gate, the ``TurnStatus`` of its
running turn (model call, tool, retry, compaction), its usage totals.

The main agent's `task` call starts its subagents in the background
(``background`` defaults on at depth 0) and returns the handle at once.
Through the same tool the model lists its jobs with the trees beneath them,
polls, waits on, kills, pauses and resumes any node of them, and sends any
worker a message: a running one reads it at its next tool boundary, a
finished one answers it in a new turn on its own session, started as a job
of its own. A kill stops the node and everything beneath it, background jobs
included, and reports what stopped.

When a background job finishes without the model having read its result, a
note carrying the result rides the main agent's next tool boundary, the next
user message, or a turn of its own (`listener`, SUBAGENT_WAKE).

Under the REPL supervisor a job's workers are "subagent" jobs on the REPL's
loop, so a background job outlives the turn that started it and shows in
/jobs and /agents. Without a supervisor (`-p`, tests) a background job runs
on a private loop in a daemon thread.

Each job belongs to the ToolContext that started it (``ToolContext.task_owner``):
a handle reaches a job when one of the jobs above it, or the job itself,
belongs to the caller. The main agent reaches its whole tree; a subagent
reaches what it started and what that started.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import os
import secrets
import threading
import time
import weakref
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import (
    board,
    board_watch,
    control_sequences,
    paths,
    session_store,
    settings as _settings,
    snippets,
    supervisor,
)
from ..text_bytes import byte_size, cap_text
from .presentation import BookkeepingText

if TYPE_CHECKING:
    from .core import ToolContext

# Settled trees kept per root owner for later polls.
KEEP_FINISHED_JOBS = 5

# How much of a subagent's latest text a detailed poll shows.
POLL_TEXT_CHARS = 600

# How often a paused subagent looks whether it was resumed.
PAUSE_POLL_S = 0.1


def _one_line(text: str, width: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


# The most columns a subagent's label takes on its lines.
LABEL_COLUMNS = 48


def task_label(text: str) -> str:
    """``text`` as a subagent's label: its first non-empty line, escapes
    removed and spaces collapsed, cut at a word to `LABEL_COLUMNS` with an
    ellipsis."""
    lines = (" ".join(line.split()) for line in control_sequences.clean(str(text)).splitlines())
    line = next((line for line in lines if line), "")
    if len(line) <= LABEL_COLUMNS:
        return line
    cut = line[:LABEL_COLUMNS - 1]
    if " " in cut and line[LABEL_COLUMNS - 1] != " ":
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:-") + "…"



def agent_name(handle: str, path: str) -> str:
    """How a subagent is named wherever it shows (its subagent lines, its
    window, the task tree, the agents pane): its handle in the task tree
    (``t1.2``), which the task tool and /agents take, then the run's path
    (``defaultagent-02/coder-01``, `session_store.run_path`), which says who
    started it and where its session is."""
    return " ".join(part for part in (handle, path) if part)


@dataclass
class Usage:
    """Model calls, tokens and dollars. A subagent's session is charged its
    own calls and those of every subagent beneath it (`usage_chain`)."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    unpriced_calls: int = 0

    @property
    def priced(self) -> bool:
        return self.calls > self.unpriced_calls

    def plus(self, other: Usage) -> Usage:
        return Usage(*(getattr(self, f.name) + getattr(other, f.name) for f in fields(Usage)))

    def minus(self, other: Usage) -> Usage:
        return Usage(*(max(0, getattr(self, f.name) - getattr(other, f.name)) for f in fields(Usage)))


def _usage_of(tally: Any) -> Usage:
    return Usage(int(tally.calls), int(tally.input_tokens), int(tally.output_tokens),
                 float(tally.cost), int(tally.unpriced_calls))


@dataclass(frozen=True)
class WorkerFailure:
    """A failed worker's display text, which may have been clipped."""

    text: str


class Worker:
    """One subagent of a job: its place in the tree, what it is doing, its
    inbox, and how to pause and stop it."""

    @property
    def path(self) -> str:
        """The run's path from its chat; its agent while it has no saved session."""
        return session_store.run_path(self.session_file) if self.session_file is not None else self.agent

    @property
    def name(self) -> str:
        """Its handle and run's path, as every view names it (`agent_name`)."""
        return agent_name(self.handle, self.path)

    def __init__(self, job: TaskJob, index: int, prompt: str, label: str = "") -> None:
        self.job = job
        self.index = index
        self.prompt = prompt
        # What it is for, as its subagent lines say it (subagent_start's label).
        self.label = task_label(label.strip() or prompt)
        self.agent = job.agent_id
        self.model = ""
        self.effort = ""
        # The REPL window that shows it: None with no windows, 0 when none was free.
        self.window: int | None = None
        # queued, running, done, error, stopped; interrupted (left mid-turn by
        # a process that died, `adopt_interrupted`), restarted (run again since)
        self.state = "queued"
        # An interrupted one's record (`task_records.Interrupted`).
        self.interrupted: Any = None
        self.created = time.monotonic()
        self.started: float | None = None
        self.ended: float | None = None
        self.ended_event = threading.Event()
        self.future: concurrent.futures.Future[None] = concurrent.futures.Future()
        # The jobs its turns started, oldest first.
        self.children: list[TaskJob] = []
        # The ToolContext its turn runs on, while it runs: its turn_status is
        # what it is doing right now.
        self.context: Any = None
        # Set by the subagent's turn once it has them.
        self.session_file: Path | None = None
        self.messages: list[dict] | None = None
        # Its seat on the bus (`js.board`): what is sent to it lands in its
        # inbox there, read at its next tool boundary, or as a turn of its own
        # when it makes no more tool calls. Given when its job opens.
        self.seat: Any = None
        # The question it waits on an answer to (the ask tool), "" when none.
        self.asking = ""
        self._inbox_lock = threading.Lock()
        # False once its turn has found the inbox empty for the last time.
        self.reading = True
        # Asked to pause: it holds at its next tool boundary until resumed.
        self.paused = False
        # True while it is held there.
        self.held = False
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.stopping = False
        self._run_lock = threading.Lock()
        self._usage_live: Any = None
        self._usage_base = Usage()
        self._usage_final: Usage | None = None

    @property
    def handle(self) -> str:
        return f"{self.job.id}.{self.index}"

    @property
    def parent(self) -> Worker | None:
        """The subagent whose turn started this one; None under a caller
        that is no subagent (the main agent)."""
        return self.job.parent

    def running(self) -> bool:
        return self.state in ("queued", "running")

    def elapsed(self) -> float:
        if self.started is None:
            return 0.0
        return (self.ended or time.monotonic()) - self.started

    def age(self) -> float:
        """Seconds since it was asked for, queue time included."""
        return (self.ended or time.monotonic()) - self.created

    def descendants(self) -> list[Worker]:
        """Every worker beneath this one, depth first, in start order."""
        found: list[Worker] = []
        for job in list(self.children):
            for worker in list(job.workers):
                found.append(worker)
                found.extend(worker.descendants())
        return found

    def descendant_jobs(self) -> list[TaskJob]:
        found: list[TaskJob] = []
        for job in list(self.children):
            found.append(job)
            for worker in list(job.workers):
                found.extend(worker.descendant_jobs())
        return found

    # -- what it is told -------------------------------------------------------

    def waiting(self) -> int:
        """How many messages wait in its inbox for its next read."""
        seat = self.seat
        return 0 if seat is None or seat.retired else len(seat.inbox.peek())

    def send(self, text: str, sender: str = board.OWNER) -> bool:
        """Put ``text`` from ``sender`` in its inbox for its next read; False
        when it reads no more."""
        with self._inbox_lock:
            if not self.reading or self.seat is None:
                return False
            self.seat.room.send(sender, self.seat.name, text)
            return True

    def take_inbox(self, *, last: bool = False) -> dict | None:
        """What was sent to it since its last read, as one user message.
        ``last`` is its turn's read after its answer: with nothing there that
        wakes it, it reads no more and `send` refuses."""
        with self._inbox_lock:
            if last and not board.wake_due(self.seat):
                self.reading = False
                return None
            notes = board.notes(self.seat)
        if not notes:
            return None
        return {"role": "user", "content": "\n\n".join(notes)}

    def steer(self) -> dict | None | Coroutine[Any, Any, dict | None]:
        """Its tool-boundary read: its inbox, or, while it is paused, an
        awaitable that holds there and then reads it."""
        if not self.paused:
            return self.take_inbox()

        async def held() -> dict | None:
            await self.hold()
            return self.take_inbox()

        return held()

    async def hold(self) -> None:
        """Wait here while it is paused, lending its gate slot meanwhile."""
        if not self.paused:
            return
        from . import subagent_gate

        self.held = True
        try:
            async with subagent_gate.lend_slot():
                while self.paused:
                    await asyncio.sleep(PAUSE_POLL_S)
        finally:
            self.held = False

    # -- stopping --------------------------------------------------------------

    def stop(self) -> bool:
        """Cancel this subagent; its job's other subagents carry on. False
        when it is not running."""
        with self._run_lock:
            if not self.running():
                return False
            self.stopping = True
            if self._task is None:
                self.state = "stopped"
                self._finish()
                return True
            self.paused = False
            assert self._loop is not None
            try:
                self._loop.call_soon_threadsafe(self._task.cancel)
            except RuntimeError:
                return False
            return True

    def stop_unstarted(self) -> None:
        """Settle a worker whose job was cancelled before it could bind."""
        with self._run_lock:
            if self._task is None and self.running():
                self.state = "stopped"
                self._finish()

    # -- what it has done ------------------------------------------------------

    def track_usage(self, key: Any) -> None:
        """Count from now what the session ``key`` names is charged."""
        from .. import usage

        live = usage.totals(key)
        self._usage_base = _usage_of(live)
        self._usage_live = live

    def _below_usage(self) -> Usage:
        below = Usage()
        for job in list(self.children):
            for child in list(job.workers):
                below = below.plus(child.usage())
        return below

    def _own_usage(self, below: Usage) -> Usage:
        # _finish publishes the final value before clearing the live tally.
        live = self._usage_live
        final = self._usage_final
        if final is not None:
            return final
        if live is None:
            return Usage()
        return _usage_of(live).minus(self._usage_base).minus(below)

    def own_usage(self) -> Usage:
        """This worker's own model calls, excluding its subagents."""
        final = self._usage_final
        return final if final is not None else self._own_usage(self._below_usage())

    def usage_breakdown(self) -> tuple[Usage, Usage]:
        """Own and subtree usage from one walk of the descendants."""
        below = self._below_usage()
        own = self._own_usage(below)
        return own, own.plus(below)

    def usage(self) -> Usage:
        """What it and every subagent beneath it used, those still running included."""
        return self.usage_breakdown()[1]

    def tool_calls(self) -> list[dict]:
        return [call for message in list(self.messages or ()) if message.get("role") == "assistant"
                for call in (message.get("tool_calls") or ())]

    def latest_text(self) -> str:
        """The text it last wrote, stripped; "" before it wrote any."""
        return next((m["content"].strip() for m in reversed(list(self.messages or ()))
                     if m.get("role") == "assistant" and isinstance(m.get("content"), str)
                     and m["content"].strip()), "")

    def detail(self) -> list[str]:
        """What a detailed look shows beneath its line: its task, the tools
        it has called, the text it last wrote, its inbox and its session."""
        lines = [f"task: {_one_line(self.prompt, 200)}"]
        names = [call.get("function", {}).get("name") or call.get("name") or "?" for call in self.tool_calls()]
        if names:
            lines.append(f"tool calls: {len(names)} (latest: {', '.join(names[-5:])})")
        text = self.latest_text()
        if text:
            if len(text) > POLL_TEXT_CHARS:
                text = "..." + text[-POLL_TEXT_CHARS:]
            lines.append("latest text: " + text.replace("\n", "\n  "))
        below = len(self.descendants())
        if below:
            lines.append(f"started {below} subagent(s) of its own")
        if waiting := self.waiting():
            lines.append(f"{waiting} message(s) waiting for its next model call")
        if self.session_file is not None:
            lines.append(f"session: {self.session_file}")
        if self.window:
            lines.append(f"window: {self.window}")
        return lines

    # -- running ---------------------------------------------------------------

    async def run(self, coro_factory: Callable[[int, Any], Coroutine[Any, Any, str | WorkerFailure]],
                  idx: int, item: Any) -> str:
        """Run the coroutine made by ``coro_factory`` and return its result,
        and say on its board how it ended (`board.ended`). A stop of this one
        alone returns a STOPPED result; any other cancellation is raised, as
        is a snippet failure."""
        result = await self._run(coro_factory, idx, item)
        board.ended(self.seat, self.state, self.elapsed(), result)
        return result

    async def _run(self, coro_factory: Callable[[int, Any], Coroutine[Any, Any, str | WorkerFailure]],
                   idx: int, item: Any) -> str:
        stopped = f"STOPPED {self.handle} was stopped before it finished"
        with self._run_lock:
            if not self.running():
                return stopped
            if self.job.kill_requested:
                self.state = "stopped"
                self._finish()
                return stopped
            self._task = asyncio.current_task()
            self._loop = asyncio.get_running_loop()
            if self.state == "queued":
                self.begin()
        CURRENT_WORKER.set(self)
        try:
            result = await coro_factory(idx, item)
            if isinstance(result, WorkerFailure):
                self.state = "error"
                return result.text
            self.state = "done"
            return result
        except asyncio.CancelledError:
            self.state = "stopped"
            if not self.stopping:
                raise
            # Stopped on its own: its siblings carry on.
            asyncio.current_task().uncancel()
            return stopped
        except snippets.SnippetError:
            self.state = "error"
            raise
        except Exception as exc:  # noqa: BLE001 - one worker's failure is its result
            self.state = "error"
            return f"ERROR {type(exc).__name__}: {exc}"
        finally:
            self._finish()

    def _finish(self) -> None:
        board_watch.unwatch(self.seat)
        board.leave(self.seat)
        self.ended = time.monotonic()
        self.paused = False
        self._usage_final = self.own_usage()
        self._usage_live = None
        self.context = None
        with self.job._lock:
            self.job.workers_done += 1
        self.ended_event.set()
        self.future.set_result(None)

    def queue(self) -> None:
        """It waits for a slot at the subagent gate."""
        self.state = "queued"

    def begin(self) -> None:
        """It has its slot and starts."""
        self.state, self.started = "running", time.monotonic()


# The worker of the subagent the current coroutine runs, inside a job.
CURRENT_WORKER: ContextVar[Worker | None] = ContextVar("js_task_worker", default=None)


def claim_worker() -> Worker | None:
    """The job worker the calling subagent turn is, once: the subagents that
    turn starts are no worker of the job, and get None."""
    worker = CURRENT_WORKER.get()
    if worker is not None:
        CURRENT_WORKER.set(None)
    return worker


class TaskJob:
    def __init__(self, job_id: str, agent_id: str, count: int, depth: int, result_path: Path,
                 owner: str | ToolContext = "", *, parent: Worker | None = None, background: bool = True) -> None:
        self.id = job_id
        self.owner = owner if isinstance(owner, str) else owner.task_owner
        self._owner_context = None if isinstance(owner, str) else weakref.ref(owner)
        self._owner_lifetime = None if isinstance(owner, str) else weakref.ref(owner.task_owner_lifetime)
        self.agent_id = agent_id
        self.count = count
        self.depth = depth
        self.result_path = result_path
        # The subagent whose turn started it; None for a caller that is none.
        self.parent = parent
        # False for a call that waits for its subagents and returns their result.
        self.background = background
        # A call that stopped waiting to answer a message: its job runs on in
        # the background, and the subagent that started it waits for it.
        self.cut_short = False
        # SUBAGENT_TREE_MAX of the tree it is the root of, as the call that
        # opened it had it; 0 is none (`subagent_budget`).
        self.tree_max = 0
        self.started = time.monotonic()
        self.finished_at: float | None = None
        self.future: concurrent.futures.Future[str] = concurrent.futures.Future()
        self.workers_done = 0
        self.workers: list[Worker] = []
        self.delivered = False   # the model has the result (poll, wait, kill, or the call itself)
        self.noted = False       # a completion note went out
        self.saved = False       # result_path holds the result
        self.adopted = False     # a dead process's job (`adopt_interrupted`): no result comes
        self._cancel: Callable[[], None] | None = None
        self._kill_requested = False
        self._lock = threading.Lock()

    def running(self) -> bool:
        return not self.future.done()

    def owner_alive(self) -> bool:
        return self._owner_lifetime is None or self._owner_lifetime() is not None

    def mark_delivered(self) -> None:
        self.delivered = True
        _prune()

    def invalidate_owner_search_cache(self) -> None:
        context = self._owner_context() if self._owner_context is not None else None
        if context is not None:
            with contextlib.suppress(Exception):
                context.invalidate_search_cache()

    def elapsed(self) -> float:
        return (self.finished_at or time.monotonic()) - self.started

    def cancelled(self) -> bool:
        return self.future.cancelled()

    def result(self) -> str:
        return self.future.result()

    def root(self) -> TaskJob:
        """The job at the top of the tree this one is in."""
        job = self
        while job.parent is not None:
            job = job.parent.job
        return job

    def reachable_by(self, owner: str) -> bool:
        """Whether ``owner`` started this job or one of the jobs above it."""
        job: TaskJob | None = self
        while job is not None:
            if job.owner == owner:
                return True
            job = job.parent.job if job.parent is not None else None
        return False

    def nodes(self) -> list[Worker]:
        """Its workers and every worker beneath them, depth first."""
        found: list[Worker] = []
        for worker in list(self.workers):
            found.append(worker)
            found.extend(worker.descendants())
        return found

    def subtree_jobs(self) -> list[TaskJob]:
        """This job and every job beneath it."""
        found = [self]
        for worker in list(self.workers):
            found.extend(worker.descendant_jobs())
        return found

    def tree_running(self) -> bool:
        """Whether anything in its tree still runs."""
        return any(job.running() for job in self.subtree_jobs())

    def stop_unstarted_workers(self) -> None:
        for worker in self.workers:
            worker.stop_unstarted()

    @property
    def kill_requested(self) -> bool:
        with self._lock:
            return self._kill_requested

    def set_cancel(self, cancel: Callable[[], None]) -> None:
        with self._lock:
            self._cancel = cancel
            kill = self._kill_requested
        if kill and not self.future.done():
            cancel()

    def kill(self) -> None:
        with self._lock:
            if self.future.done():
                return
            self._kill_requested = True
            cancel = self._cancel
        self.stop_unstarted_workers()
        if cancel is not None:
            cancel()


_JOBS: dict[str, TaskJob] = {}
_JOBS_LOCK = threading.Lock()
_SEQ = 0

# Called with each background job once it has settled, from whichever thread
# settled it. The REPL sets it to wake the main agent for a result nobody has read.
listener: Callable[[TaskJob], None] | None = None


def _prune() -> None:
    """Keep intact trees with running work or results due to a live owner.
    Rank the remaining trees by their last completion within each root owner."""
    with _JOBS_LOCK:
        trees: dict[TaskJob, list[TaskJob]] = {}
        for job in _JOBS.values():
            trees.setdefault(job.root(), []).append(job)
        settled: dict[str, list[tuple[float, list[TaskJob]]]] = {}
        for root, tree in trees.items():
            if any(job.running() for job in tree):
                continue
            # A failed fan-out can finish before its other workers unwind.
            if any(worker._task is not None and not worker.ended_event.is_set()
                   for job in tree for worker in job.workers):
                continue
            live_jobs = [job for job in tree if job.owner_alive()]
            # A surviving worker can attach new jobs to an expired root.
            # Its ancestry still gives the root owner access to those jobs.
            if not live_jobs and not root.owner_alive():
                for job in tree:
                    del _JOBS[job.id]
            elif not any(_unread(job, job.owner) or _waiting_restart(job) for job in live_jobs):
                completed = max(job.finished_at or 0.0 for job in tree)
                settled.setdefault(root.owner, []).append((completed, tree))
        for kept in settled.values():
            kept.sort(key=lambda entry: entry[0])
            for _, tree in kept[:-KEEP_FINISHED_JOBS]:
                for job in tree:
                    del _JOBS[job.id]


def _waiting_restart(job: TaskJob) -> bool:
    return any(worker.state == "interrupted" for worker in job.workers)


def find(handle: str | None, owner: str) -> TaskJob | None:
    """The job ``handle`` names when ``owner`` can reach it (`TaskJob.reachable_by`);
    without a handle, ``owner``'s newest running job, else its newest job."""
    if handle:
        wanted = str(handle).strip().partition(".")[0]
        with _JOBS_LOCK:
            job = _JOBS.get(wanted)
        return job if job is not None and job.reachable_by(owner) else None
    mine = jobs(owner)
    running = [job for job in mine if job.running()]
    if running:
        return running[-1]
    return mine[-1] if mine else None


def find_worker(handle: str | None, owner: str) -> tuple[TaskJob | None, Worker | None]:
    """The job and subagent a handle names: ``tN.K`` is the K-th subagent of
    job ``tN``; ``tN`` names the job, and its subagent too when it has one.
    Without a handle, ``owner``'s newest running job."""
    wanted = str(handle or "").strip()
    job_id, _dot, index = wanted.partition(".")
    job = find(job_id or None, owner)
    if job is None:
        return None, None
    if index:
        index = index.lstrip("0")
        return job, next((w for w in job.workers if str(w.index) == index), None)
    return job, job.workers[0] if len(job.workers) == 1 else None


def adopt_interrupted(found: list, owner: str) -> list[Worker]:
    """Jobs for the subagents a dead process of this chat left mid-turn
    (`task_records.interrupted`), owned by ``owner``, so the task tree lists
    them and `task` resume restarts them. Each keeps the handle it had when
    no job here has it; its result is nobody's to wait for."""
    global _SEQ
    groups: dict[tuple[int, str], list] = {}
    for item in found:
        groups.setdefault((item.run, item.job_id), []).append(item)
    adopted: list[Worker] = []
    with _JOBS_LOCK:
        _SEQ = max([_SEQ, *(int(job_id[1:]) for _, job_id in groups)])
        for (_, job_id), items in groups.items():
            if job_id in _JOBS:
                _SEQ += 1
                job_id = f"t{_SEQ}"
            job = TaskJob(job_id, items[0].agent, len(items), 0, Path(os.devnull), owner)
            job.finished_at = job.started
            job.adopted = job.delivered = job.noted = True
            job.future.set_result("")
            for item in items:
                worker = Worker(job, int(item.handle.partition(".")[2]), item.task, item.label)
                worker.agent, worker.state, worker.interrupted = item.agent, "interrupted", item
                worker.model, worker.effort = item.model, item.reasoning
                worker.session_file = item.folder / paths.SESSION_FILE if item.folder is not None else None
                worker.reading = False
                worker.ended = time.monotonic()
                worker.ended_event.set()
                worker.future.set_result(None)
                job.workers.append(worker)
                job.workers_done += 1
                adopted.append(worker)
            _JOBS[job.id] = job
    return adopted


def interrupted_workers(owner: str, target: TaskJob | Worker | None = None) -> list[Worker]:
    """``owner``'s interrupted subagents not yet restarted: all of them, or
    those ``target`` covers."""
    nodes = subtree(target) if target is not None else [w for job in jobs(owner) for w in job.workers]
    return [worker for worker in nodes if worker.state == "interrupted"]


def forget(owner: str) -> None:
    """Send no completion note for ``owner``'s jobs: the conversation that
    started them is gone."""
    with _JOBS_LOCK:
        for job in _JOBS.values():
            if job.owner == owner:
                job.noted = True


def _save(job: TaskJob, text: str) -> None:
    try:
        job.result_path.parent.mkdir(parents=True, exist_ok=True)
        partial = job.result_path.with_name(f".{job.result_path.name}.tmp")
        partial.write_text(text, encoding="utf-8")
        os.replace(partial, job.result_path)
        job.saved = True
    except OSError:
        job.saved = False


def _settle(job: TaskJob, outcome: concurrent.futures.Future | asyncio.Future,
            on_done: Callable[[], None] | None) -> None:
    """Copy a finished run's outcome onto ``job.future``, saving a result."""
    if job.future.done():
        return
    job.finished_at = time.monotonic()
    if outcome.cancelled():
        job.stop_unstarted_workers()
        job.future.cancel()
    else:
        error = outcome.exception()
        if isinstance(error, snippets.SnippetError):
            job.future.set_exception(error)
        else:
            text = f"ERROR {type(error).__name__}: {error}" if error is not None else str(outcome.result())
            _save(job, text)
            job.future.set_result(text)
    # A worker can change any file the owner has searched.
    owner_context = job._owner_context() if job._owner_context is not None else None
    if owner_context is not None:
        with contextlib.suppress(Exception):
            owner_context.invalidate_search_cache()
    if on_done is not None:
        with contextlib.suppress(Exception):
            on_done()
    job.invalidate_owner_search_cache()
    if listener is not None:
        with contextlib.suppress(Exception):
            listener(job)
    _prune()


def open_job(
    indexed_items: list[tuple[int, Any]],
    *,
    agent_id: str,
    depth: int,
    owner: str | ToolContext,
    parent: Worker | None = None,
    background: bool = True,
    results_dir: Path | None = None,
    labels: list[str] | tuple[str, ...] = (),
    admit: Callable[[], str | None] | None = None,
    tree_max: int = 0,
) -> TaskJob:
    """A new job for ``indexed_items``, in the tree under ``parent``.
    ``labels`` say what the items are for, in order; an item without one is
    labelled from its prompt (`task_label`). ``results_dir`` is where a
    background job's result is kept, the chat's `tool-results/`.
    An owner context lets pruning reclaim the jobs when the owner is gone.

    ``admit`` (`subagent_budget.admit`) runs under the jobs' lock with the
    tree as it stands; its refusal is raised as `Refused` and opens nothing.
    Once admitted the new workers are nodes of the tree, so a sibling's
    check sees them. ``tree_max`` is the cap of a job that is a tree's root."""
    global _SEQ
    with _JOBS_LOCK:
        refused = admit() if admit is not None else None
        if refused is not None:
            raise Refused(refused)
        _SEQ += 1
        job_id = f"t{_SEQ}"
        result_path = (paths.tool_results_dir() if results_dir is None else results_dir) / f"task-{job_id}-{secrets.token_hex(4)}.txt"
        job = TaskJob(job_id, agent_id, len(indexed_items), depth, result_path, owner,
                      parent=parent, background=background)
        job.workers = [Worker(job, idx, str(item), labels[n] if n < len(labels) else "")
                       for n, (idx, item) in enumerate(indexed_items)]
        if not isinstance(owner, str):
            # Each sits on the bus from the start, beside the agent that
            # started it, so a message reaches it even while it is queued.
            up = board.seat_of(owner)
            live = _settings.live_bool_setting(
                getattr(getattr(owner, "config", None), "settings", None) or {}, ("SUBAGENT_BOARD_LIVE",), False)
            for worker in job.workers:
                worker.seat = board.join(up, worker.handle, live=live)
        if parent is None:
            job.tree_max = tree_max
        _JOBS[job.id] = job
        if parent is not None:
            parent.children.append(job)
    if not background:
        # The call that starts it returns its result.
        job.delivered = True
        job.set_cancel(lambda: [worker.stop() for worker in list(job.workers)])
    return job


class Refused(Exception):
    """A job the subagent budget did not admit; its text is the call's answer."""


def settle(job: TaskJob, outcome: asyncio.Future, assemble: Callable[[list[str | None]], str]) -> None:
    """Settle a job its caller stopped waiting on from what its workers
    returned (``outcome``), as a background job is: saved, and noted to its
    owner."""
    assembled: concurrent.futures.Future[str] = concurrent.futures.Future()
    if outcome.cancelled():
        assembled.cancel()
    elif outcome.exception() is not None:
        assembled.set_exception(outcome.exception())
    else:
        assembled.set_result(assemble(outcome.result()))
    _settle(job, assembled, None)


def finish(job: TaskJob, text: str | None) -> None:
    """A foreground job's call has its result, or None when the call ended
    without one."""
    if not job.future.done():
        job.stop_unstarted_workers()
        job.finished_at = time.monotonic()
        if text is None:
            job.future.cancel()
        else:
            job.future.set_result(text)
    _prune()


def start(
    indexed_items: list[tuple[int, Any]],
    coro_factory: Callable[[int, Any], Coroutine[Any, Any, str | WorkerFailure]],
    assemble: Callable[[list[str | None]], str],
    *,
    agent_id: str,
    depth: int,
    owner: str | ToolContext,
    results_dir: Path | None = None,
    on_done: Callable[[], None] | None = None,
    on_loop: bool = False,
    schedule: Callable | None = None,
    label: str = "",
    parent: Worker | None = None,
    labels: list[str] | tuple[str, ...] = (),
    admit: Callable[[], str | None] | None = None,
    tree_max: int = 0,
) -> TaskJob:
    """Start the fan-out in the background and return its job at once.

    ``on_loop`` means the caller is a coroutine on the supervisor's loop;
    otherwise the caller is a thread off any loop. ``label`` names its
    supervisor job; "task tN (background)" by default.
    Passing an owner context lets pruning reclaim its settled trees once
    that context is gone.
    """
    job = open_job(indexed_items, agent_id=agent_id, depth=depth, owner=owner, parent=parent,
                   results_dir=results_dir, labels=labels, admit=admit, tree_max=tree_max)

    async def run_all() -> str:
        results = await asyncio.gather(*(worker.run(coro_factory, idx, item)
                                         for worker, (idx, item) in zip(job.workers, indexed_items)))
        if job.kill_requested:
            raise asyncio.CancelledError
        return assemble(list(results))

    label = label.replace("{id}", job.id) if label else f"task {job.id} (background)"
    if schedule is not None:
        cancel = schedule(run_all(), label, lambda done: _settle(job, done, on_done))
        job.set_cancel(cancel)
        return job
    sup = supervisor.get_current()
    if sup is not None and on_loop:
        tracked = sup.spawn(run_all(), kind="subagent", label=label)
        tracked.task.add_done_callback(lambda done: _settle(job, done, on_done))
        job.set_cancel(lambda: sup.loop.call_soon_threadsafe(tracked.task.cancel))
    elif sup is not None:
        outer = sup.spawn_from_thread(run_all(), kind="subagent", label=label)
        outer.add_done_callback(lambda done: _settle(job, done, on_done))
        job.set_cancel(outer.cancel)
    else:
        def runner() -> None:
            loop = asyncio.new_event_loop()
            try:
                task = loop.create_task(run_all())
                task.add_done_callback(lambda done: _settle(job, done, on_done))
                def cancel() -> None:
                    try:
                        loop.call_soon_threadsafe(task.cancel)
                    except RuntimeError:
                        if not (loop.is_closed() and job.future.done()):
                            raise

                job.set_cancel(cancel)
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(task)
            finally:
                # A worker that failed the gather leaves its siblings running;
                # they end here, so each lets go of what it holds.
                left = asyncio.all_tasks(loop)
                for pending in left:
                    pending.cancel()
                with contextlib.suppress(BaseException):
                    loop.run_until_complete(asyncio.gather(*left, return_exceptions=True))
                loop.close()

        threading.Thread(target=runner, daemon=True, name=f"js-task-{job.id}").start()
    return job


# -- control of a subtree ----------------------------------------------------------

# How long a kill waits for the stopped subagents to wind down.
KILL_GRACE_S = 5.0


@dataclass
class Kill:
    """What a kill of one node asked to stop, and what had already finished."""

    target: TaskJob | Worker
    stopping: list[Worker] = field(default_factory=list)
    finished: list[Worker] = field(default_factory=list)

    def ended(self) -> bool:
        return all(not worker.running() for worker in self.stopping)

    def remaining(self) -> list[Worker]:
        return [worker for worker in self.stopping if worker.running()]


def subtree(target: TaskJob | Worker) -> list[Worker]:
    """The workers a node covers: a job's workers and all beneath them; a
    worker and all beneath it."""
    if isinstance(target, TaskJob):
        return target.nodes()
    return [target, *target.descendants()]


def kill_tree(target: TaskJob | Worker) -> Kill:
    """Stop ``target`` and everything beneath it: the subagents its turns
    wait on end with it, and every background job beneath it is killed."""
    nodes = subtree(target)
    kill = Kill(target, [w for w in nodes if w.running()], [w for w in nodes if not w.running()])
    for worker in kill.stopping:
        worker.paused = False
    if isinstance(target, TaskJob):
        target.kill()
        below = [job for job in target.subtree_jobs() if job is not target]
    else:
        target.stop()
        below = target.descendant_jobs()
    for job in below:
        if job.background and job.running():
            job.kill()
    return kill


def wait_killed(kill: Kill, timeout: float) -> None:
    """Block up to ``timeout`` seconds for what ``kill`` stopped to end."""
    deadline = time.monotonic() + timeout
    for worker in kill.stopping:
        worker.ended_event.wait(max(0.0, deadline - time.monotonic()))
    if isinstance(kill.target, TaskJob):
        wait(kill.target, max(0.0, deadline - time.monotonic()))


async def wait_killed_async(kill: Kill, timeout: float) -> None:
    """`wait_killed` without blocking the loop."""
    deadline = time.monotonic() + timeout
    while (not kill.ended() or (isinstance(kill.target, TaskJob) and kill.target.running())) \
            and time.monotonic() < deadline:
        await asyncio.sleep(0.02)


def pause_tree(target: TaskJob | Worker, paused: bool) -> list[Worker]:
    """Pause or resume every running worker ``target`` covers; the ones changed."""
    changed = [worker for worker in subtree(target) if worker.running() and worker.paused != paused]
    for worker in changed:
        worker.paused = paused
    return changed


# -- what the caller reads ----------------------------------------------------------

def started_text(job: TaskJob, *, pollable: bool = True, comes_back: str | None = None,
                 left: int | None = None, resuming: str = "") -> str:
    """What a call that starts ``job`` returns. ``pollable`` says the caller
    has the `task` tool to watch and talk to it with. ``comes_back``, when
    the result is handed to the caller on its own so it does not wait on it,
    says how it reaches an idle caller ("starts a new turn when you are idle").
    ``left`` is how many more subagents the caller may start, when capped."""
    plural = 'subagent' if job.count == 1 else 'subagents'
    handles = ", ".join(w.handle for w in job.workers)
    lines = [f'task {job.id} started: {job.count} {plural} of agent `{job.agent_id}` ({handles}), running while you work.']
    if pollable:
        wait = "" if comes_back is not None else f'; action="wait", handle="{job.id}" blocks for it'
        lines.append(f'With the task tool: action="list" shows all your tasks with every subagent beneath them; action="poll", handle="{job.id}" shows this one\'s tree; action="send", handle="{job.workers[0].handle}", message="..." talks to one; action="kill" stops a task or any subagent by its handle, with everything beneath it; action="pause" holds one at its next tool call until action="resume"{wait}.')
    if comes_back is not None:
        lines.append(f'When it finishes its result comes to you in a <js-reminder>: it reaches you at your next tool call, or {comes_back}. Do not wait for it; if you have nothing else to do, end your turn. It is also written to {job.result_path}.')
    else:
        lines.append(f'When it finishes its result is written to {job.result_path}; poll or wait on it to read it.')
    if left is not None:
        lines.append(f'You may start {left} more subagent(s).')
    lines.append(f'HANDLE {job.id} RUNNING')
    summary = f"{job.count} × {job.agent_id}: {handles}"
    row = (f"send {resuming}", f"started {job.id}: {summary}") if resuming else (f"run {job.id}", summary)
    return BookkeepingText("\n".join(lines), row=row)


def list_text(owner: str, *, detail: bool = False) -> str:
    """Every job ``owner`` has, each with its tree."""
    from . import task_tree

    mine = jobs(owner)
    if not mine:
        return "no tasks"
    return task_tree.listing(mine, detail=detail)


def report(job: TaskJob, action: str, *, was_running: bool = False, detail: bool = False) -> str:
    """The answer to poll or wait once any waiting is over. ``was_running``
    is kept for a kill's report, which `task_tree.kill_text` writes."""
    from . import task_tree

    if job.running():
        return "\n".join([
            f'task {job.id} still running after {job.elapsed():.0f}s ({job.workers_done} of {job.count} done).',
            *task_tree.tree_lines([job], expand=True, detail=detail),
            *([held] if (held := task_tree.tree_held_line(job)) else []),
            f'HANDLE {job.id} RUNNING',
        ])
    job.mark_delivered()
    if job.adopted:
        return "\n".join(task_tree.tree_lines([job], expand=True, detail=detail))
    if job.cancelled():
        return "\n".join([f'task {job.id} was cancelled after {job.elapsed():.0f}s; it has no result',
                          task_tree.summary_line(job)])
    where = f'; the result is also at {job.result_path}' if job.saved else ""
    prefix = f'task {job.id} had already finished' if action == 'kill' and not was_running else f'task {job.id} finished'
    return BookkeepingText(
        f'{prefix} after {job.elapsed():.0f}s{where}\n{task_tree.summary_line(job)}\n{job.result()}',
        show_details=True,
    )


def wait(target: TaskJob | Worker, timeout: float | None) -> None:
    """Block up to ``timeout`` seconds for the target to end, off its loop."""
    with contextlib.suppress(TimeoutError, concurrent.futures.CancelledError):
        target.future.result(timeout=timeout)


async def wait_async(target: TaskJob | Worker, timeout: float | None) -> None:
    """Await target completion without blocking its loop. Cancellation of
    the caller leaves the target running and propagates to the caller."""
    try:
        await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(target.future)), timeout)
    except TimeoutError:
        pass
    except asyncio.CancelledError:
        # The job's own end, unless it was not cancelled or the caller has a
        # cancel asked of it too.
        caller = asyncio.current_task()
        if not target.future.cancelled() or (caller is not None and caller.cancelling()):
            raise


def jobs(owner: str) -> list[TaskJob]:
    """``owner``'s jobs that are still kept, oldest first."""
    with _JOBS_LOCK:
        return [job for job in _JOBS.values() if job.owner == owner]


def _unread(job: TaskJob, owner: str) -> bool:
    return job.owner == owner and (job.depth == 0 or job.cut_short) and not job.delivered and not job.noted


def outstanding(owner: str) -> list[TaskJob]:
    """``owner``'s jobs whose result comes back to it on its own, which the
    model has not had: running, or finished with no note sent yet. Those are
    the main agent's (depth 0), and a subagent's foreground jobs it stopped
    waiting on to answer a message (``cut_short``)."""
    with _JOBS_LOCK:
        return [job for job in _JOBS.values() if _unread(job, owner)]


def unread(owner: str) -> bool:
    """True when a job of ``owner`` whose result comes back on its own
    (`outstanding`) has finished and its note is due."""
    return any(not job.running() for job in outstanding(owner))


def wait_any(owner: str, poll_s: float = 0.5, until: Callable[[], bool] | None = None) -> None:
    """Block until one of ``owner``'s outstanding jobs has finished, none is
    left running, or ``until`` says so. Waits in short steps so ^C reaches
    the caller."""
    while True:
        jobs = outstanding(owner)
        if not jobs or any(not job.running() for job in jobs) or (until is not None and until()):
            return
        concurrent.futures.wait([job.future for job in jobs], timeout=poll_s,
                                return_when=concurrent.futures.FIRST_COMPLETED)


def completion_notes(
    owner: str, result_max: int = 0, *, room_bytes: Callable[[], int] | None = None,
) -> list[str]:
    """One reminder per job of ``owner`` whose result comes back on its own
    (`outstanding`) that has finished since the last call and whose result
    the model has not read. Result text
    shares one context budget across the batch, with a per-result cap when
    ``result_max`` is positive. The result files hold the full results."""
    from . import task_tree

    jobs = [job for job in outstanding(owner) if not job.running()]
    results_left = sum(not job.cancelled() for job in jobs)
    room = room_bytes() if room_bytes is not None and results_left else None
    notes: list[str] = []
    for job in jobs:
        if job.delivered or job.noted:
            continue
        job.noted = True
        if not job.cancelled() and isinstance(job.future.exception(), snippets.SnippetError):
            raise job.future.exception()
        if job.cancelled():
            notes.append(f'<js-reminder>Background task {job.id} (agent `{job.agent_id}`) was cancelled after {job.elapsed():.0f}s and has no result. {task_tree.summary_line(job)}</js-reminder>')
            continue
        where = (f'Its result is also at {job.result_path}' if job.saved
                 else 'Its result could not be saved to a file')
        result = job.result()
        cap = result_max if result_max > 0 else None
        if room is not None:
            share = room // results_left
            cap = share if cap is None else min(cap, share)
        if cap is not None:
            result = cap_text(result, cap, "\n[truncated]")
        if room is not None:
            room -= byte_size(result)
            results_left -= 1
        job.delivered = True
        notes.append(
            snippets.render('background-task-finished', ID=job.id, AGENT=job.agent_id, COUNT=job.count, TASK_LABEL='task' if job.count == 1 else 'tasks', SECONDS=format(job.elapsed(), '.0f'), LOCATION=where, HANDLE=job.id, SUBTREE=task_tree.summary_line(job), RESULT=result)
        )
    _prune()
    return notes
