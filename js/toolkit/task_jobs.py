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

A job runs on the loop of the turn that started it: the REPL's, a `-p`
run's, a swarm's. That loop outlives the turn, so a background job does too.
Under the REPL its workers are "subagent" jobs of the supervisor, which
/jobs lists. Everything here is called on that loop.

Each job belongs to the ToolContext that started it (``ToolContext.task_owner``):
a handle reaches a job when one of the jobs above it, or the job itself,
belongs to the caller. The main agent reaches its whole tree; a subagent
reaches what it started and what that started.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
import weakref
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field
from operator import itemgetter
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from .. import (
    atomic,
    board,
    board_watch,
    control_sequences,
    history_record,
    paths,
    session_store,
    settings as _settings,
    snippets,
    supervisor,
    swarm,
    usage,
)
from ..text_bytes import byte_size, cap_text, elide, elide_words
from . import subagent_budget, subagent_gate

if TYPE_CHECKING:
    from .core import OwnedTasks, ToolContext

# Settled trees kept per root owner for later polls.
KEEP_FINISHED_JOBS = 5

# How much of a subagent's latest text a detailed poll shows.
POLL_TEXT_CHARS = 600


def _one_line(text: str, width: int) -> str:
    return elide(" ".join(str(text).split()), width)


# The most columns a subagent's label takes on its lines.
LABEL_COLUMNS = 48


def task_label(text: str) -> str:
    """``text`` as a subagent's label: its first non-empty line, escapes
    removed and spaces collapsed, cut at a word to `LABEL_COLUMNS` with an
    ellipsis."""
    lines = (" ".join(line.split()) for line in control_sequences.clean(str(text)).splitlines())
    line = next((line for line in lines if line), "")
    return elide_words(line, LABEL_COLUMNS)


def agent_name(handle: str, path: str, agent: str = "") -> str:
    """How a subagent is named wherever it shows (its subagent lines, its
    window, the task tree, the agents pane): its handle in the task tree
    (``t1.2``), which the task tool and /agents take, then the run's path
    (``defaultagent-02/do-01``, `session_store.run_path`), which says who
    started it and where its session is; and its ``agent`` when that is not
    the one the run's directory is named for."""
    named = path.rpartition("/")[2].rpartition("-")[0]
    return " ".join(part for part in (handle, path, agent if agent != path and paths.agent_slug(agent) != named else "")
                    if part)


class Usage(NamedTuple):
    """Model calls, tokens and dollars. A subagent's session is charged its
    own calls and those of every subagent beneath it (`usage_chain`)."""

    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0
    unpriced_calls: int = 0

    @property
    def priced(self) -> bool:
        return bool(self.cost) or self.calls > self.unpriced_calls

    def plus(self, other: Usage) -> Usage:
        return Usage(*map(sum, zip(self, other, strict=True)))

    def minus(self, other: Usage) -> Usage:
        # Rounded: what the float differences leave over would read as a price.
        return Usage(*(max(0, round(mine - its, 9)) for mine, its in zip(self, other, strict=True)))


def _usage_of(tally: Any) -> Usage:
    return Usage(int(tally.calls), int(tally.input_tokens or 0), int(tally.output_tokens or 0),
                 float(tally.cost), int(tally.unpriced_calls))


def total_usage(jobs: list[TaskJob]) -> Usage:
    total = Usage()
    for job in list(jobs):
        for worker in list(job.workers):
            total = total.plus(worker.usage())
    return total


@dataclass(frozen=True)
class WorkerFailure:
    """A failed worker's display text, which may have been clipped."""

    text: str


def joined(parts: list[str], authors: set[str | None], **flags: bool) -> dict:
    """``parts`` as one user message, from ``authors`` (`history_record.author`):
    the user's when he wrote any of it, an agent's when it wrote all of it,
    else js's."""
    text = "\n\n".join(parts)
    if None in authors:
        return {"role": "user", "content": text, **flags}
    return history_record.js_message(text, author=authors.pop() if len(authors) == 1 else "js", **flags)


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
        return agent_name(self.handle, self.path, self.agent)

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
        # Its run; None before its job starts it, and for one a dead process ran.
        self.task: asyncio.Task[str | WorkerFailure] | None = None
        # What became of one a dead process left mid-turn (`adopt_interrupted`):
        # interrupted, restarted (run again since) or stopped (given up on).
        self.fate = ""
        # Stopped by `stop`, which its answer says; a cancelled turn it is not.
        self.stopped = False
        # An interrupted one's record (`task_records.Interrupted`).
        self.interrupted: Any = None
        self.created = time.monotonic()
        self.started: float | None = None
        self.ended: float | None = None
        # The jobs its turns started, oldest first.
        self.children: list[TaskJob] = []
        # The ToolContext its turn runs on, while it runs: its turn_status is
        # what it is doing right now.
        self.context: Any = None
        # Set by the subagent's turn once it has them. Its conversation is what
        # a later run of it goes on with when nothing of it is saved.
        self.chat: Any = None
        self.session_file: Path | None = None
        # What `rest` kept to show of it: the tools it called, its latest text.
        self._shown: tuple[list[str], str] = [], ""
        # The finished run whose chat this one goes on with, until it has that
        # chat; and the run that went on with this one's (`latest`).
        self.resumes: Worker | None = None
        self.again: Worker | None = None
        # Its seat on the bus (`js.board`): what is sent to it lands in its
        # inbox there, read at its next tool boundary, or as a turn of its own
        # when it makes no more tool calls. Given when its job opens.
        self.seat: Any = None
        # The question it waits on an answer to (the ask tool), "" when none.
        self.asking = ""
        # False once its turn has found the inbox empty for the last time.
        self.reading = True
        # Clear while it is asked to pause: it holds at its next tool boundary.
        self._going = asyncio.Event()
        self._going.set()
        # True while it is held there.
        self.held = False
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

    @property
    def state(self) -> str:
        """How its run stands: queued, running, done, error or stopped; or its `fate`."""
        if self.fate:
            return self.fate
        if self.task is None or not self.task.done():
            return "queued" if self.started is None else "running"
        if self.task.cancelled():
            return "stopped"
        failed = self.task.exception() is not None or isinstance(self.task.result(), WorkerFailure)
        return "error" if failed else "done"

    @property
    def paused(self) -> bool:
        return not self._going.is_set()

    def pause(self, paused: bool) -> None:
        """Ask it to hold at its next tool boundary, or to carry on."""
        self._going.clear() if paused else self._going.set()

    def running(self) -> bool:
        return self.state in ("queued", "running")

    def go_on_as(self, run: Worker) -> None:
        """``run``, not yet started, goes on with this finished one's chat."""
        self.again, run.resumes = run, self

    def latest(self) -> Worker:
        """The newest run of its chat: itself, or the one that went on with it.
        One that ended before it had the chat is none."""
        if self.again is None or not (self.again.running() or self.again.chat is not None):
            return self
        self.again = self.again.latest()
        return self.again

    def answer(self) -> str:
        """What its finished run came to, as its job's result says it."""
        assert self.task is not None
        if self.stopped and self.task.cancelled():
            return f"STOPPED {self.handle} was stopped before it finished"
        error = asyncio.CancelledError() if self.task.cancelled() else self.task.exception()
        if error is not None:
            return f"ERROR {type(error).__name__}: {error}"
        result = self.task.result()
        return result.text if isinstance(result, WorkerFailure) else result

    def elapsed(self) -> float:
        if self.started is None:
            return 0.0
        return (self.ended or time.monotonic()) - self.started

    def age(self) -> float:
        """Seconds since it was asked for, queue time included."""
        return (self.ended or time.monotonic()) - self.created

    def descendants(self) -> list[Worker]:
        """Every worker beneath this one, depth first, in start order."""
        return [worker for job in list(self.children) for worker in job.nodes()]

    def descendant_jobs(self) -> list[TaskJob]:
        return [each for job in list(self.children) for each in job.subtree_jobs()]

    # -- what it is told -------------------------------------------------------

    def waiting(self) -> int:
        """How many messages wait in its inbox for its next read."""
        seat = self.seat
        return 0 if seat is None or seat.retired else len(seat.inbox.peek())

    def send(self, text: str, sender: str = board.OWNER) -> bool:
        """Put ``text`` from ``sender`` in its inbox for its next read; False
        when it reads no more."""
        if not self.reading or self.seat is None:
            return False
        self.seat.room.send(sender, self.seat.name, text)
        if self.context is not None:
            self.context.stops.wake()
        return True

    def take_inbox(self, *, last: bool = False) -> dict | None:
        """What was sent to it since its last read, as one user message.
        ``last`` is its turn's read after its answer: with nothing there that
        wakes it, it reads no more and `send` refuses."""
        if last and not board.wake_due(self.seat):
            self.reading = False
            return None
        if self.seat is None or self.seat.retired:
            return None
        came = self.seat.inbox.drain(skip=swarm.RUNNER_KINDS)
        senders = {None if msg.sender == board.OWNER else msg.sender for msg in came}
        return joined([board.render(came, self.seat)], senders) if came else None

    async def hold(self) -> None:
        """Wait here while it is paused, lending its gate slot meanwhile."""
        if not self.paused:
            return
        self.held = True
        try:
            async with subagent_gate.lend_slot():
                await self._going.wait()
        finally:
            self.held = False

    # -- stopping --------------------------------------------------------------

    def stop(self) -> bool:
        """Cancel this subagent; its job's other subagents carry on. False
        when it is not running."""
        if self.task is None or not self.task.cancel():
            return False
        self.stopped = True
        return True

    # -- what it has done ------------------------------------------------------

    def track_usage(self, key: Any) -> None:
        """Count from now what the session ``key`` names is charged."""
        live = usage.totals(key)
        self._usage_base = _usage_of(live)
        self._usage_live = live

    def own_usage(self) -> Usage:
        """This worker's own model calls, excluding its subagents."""
        return self.usage_breakdown()[0]

    def usage_breakdown(self) -> tuple[Usage, Usage]:
        """Own and subtree usage from one walk of the descendants."""
        below = total_usage(self.children) if self.children else Usage()
        # _finish publishes the final value before clearing the live tally.
        live = self._usage_live
        own = self._usage_final
        if own is None:
            own = Usage() if live is None else _usage_of(live).minus(self._usage_base).minus(below)
        return own, own.plus(below) if self.children else own

    def usage(self) -> Usage:
        """What it and every subagent beneath it used, those still running included."""
        return self.usage_breakdown()[1]

    def rest(self) -> None:
        """It has no turn now: its chat rests, and what the tree shows of it stays."""
        self._shown = self.tool_names(), self.latest_text()
        self.chat.rest()

    @property
    def _messages(self) -> list[dict] | None:
        """Its chat's messages, None when `_shown` stands for them."""
        return None if self.chat is None or self.chat.resting else list(self.chat.messages)

    def tool_calls(self) -> list[dict]:
        return [call for message in self._messages or () if message.get("role") == "assistant"
                for call in (message.get("tool_calls") or ())]

    def tool_names(self) -> list[str]:
        """The tools it has called, in order."""
        return self._shown[0] if self._messages is None else [
            call.get("function", {}).get("name") or call.get("name") or "?" for call in self.tool_calls()]

    def latest_text(self) -> str:
        """The text it last wrote, stripped; "" before it wrote any."""
        messages = self._messages
        return self._shown[1] if messages is None else next(
            (text.strip() for m in reversed(messages) if m.get("role") == "assistant"
             and isinstance(text := history_record.said(m), str) and text.strip()), "")

    def detail(self) -> list[str]:
        """What a detailed look shows beneath its line: its task, the tools
        it has called, the text it last wrote, its inbox and its session."""
        lines = [f"task: {_one_line(self.prompt, 200)}"]
        if names := self.tool_names():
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
                  idx: int, item: Any) -> str | WorkerFailure:
        """What its task runs: the coroutine ``coro_factory`` makes."""
        # A job cancelled as it starts runs none of its workers.
        await asyncio.sleep(0)
        CURRENT_WORKER.set(self)
        self.begin()
        try:
            return await coro_factory(idx, item)
        except snippets.SnippetError:
            raise
        except Exception as exc:  # noqa: BLE001 - one worker's failure is its result
            return WorkerFailure(f"ERROR {type(exc).__name__}: {exc}")

    def started_as(self, task: asyncio.Task[str | WorkerFailure]) -> None:
        self.task = task
        task.add_done_callback(self._finish)

    def _finish(self, _task: asyncio.Task) -> None:
        """Its run is over, however it ended: it gives up its seat, and its
        board says how it ended."""
        board_watch.unwatch(self.seat)
        board.leave(self.seat)
        self.ended = time.monotonic()
        self.pause(False)
        self._usage_final = self.own_usage()
        self._usage_live = None
        self.context = None
        # The room goes before the subagents a js that ends takes with it.
        if self.seat is not None and self.seat.room.root.is_dir():
            board.ended(self.seat, self.state, self.elapsed(), self.answer())

    def queue(self) -> None:
        """It waits for a slot at the subagent gate."""
        self.started = None

    def begin(self) -> None:
        """It has its slot and starts."""
        self.started = time.monotonic()


# The worker of the subagent the current coroutine runs, inside a job.
CURRENT_WORKER: ContextVar[Worker | None] = ContextVar("js_task_worker", default=None)


class TaskJob:
    def __init__(self, job_id: str, agent_id: str, count: int, depth: int, result_path: Path,
                 owner: str = "", *, parent: Worker | None = None, background: bool = True) -> None:
        self.id = job_id
        self.owner = owner
        self.agent_id = agent_id
        self.count = count
        self.depth = depth
        self.result_path = result_path
        # The subagent whose turn started it; None for a caller that is none.
        self.parent = parent
        # False for a call that waits for its subagents and returns their result.
        self.background = background
        # Handed back (`hand_back`): the subagent that started it waits for it.
        self.cut_short = False
        # SUBAGENT_TREE_MAX of the tree it is the root of, as the call that
        # opened it had it; 0 is none (`subagent_budget`).
        self.tree_max = 0
        self.started = time.monotonic()
        self.finished_at: float | None = None
        # Gathers its workers' answers into its result (`gather`); None before it runs.
        self.task: asyncio.Task[str] | None = None
        self.workers: list[Worker] = []
        self.delivered = False   # the model has the result (poll, wait, kill, or the call itself)
        self.noted = False       # a completion note went out
        self.saved = False       # result_path holds the result
        self.adopted = False     # a dead process's job (`adopt_interrupted`): no result comes
        self.typed = False       # a line typed in a finished subagent's window started it
        self.quiet = False       # stopped with a key in the main window: its end starts no turn
        # The list the root of a tree is on (`_hold`). What still runs beneath
        # it keeps the tree there when the owner is gone.
        self.kept_on: OwnedTasks | None = None

    @property
    def workers_done(self) -> int:
        return sum(not worker.running() for worker in self.workers)

    def running(self) -> bool:
        return not self.adopted and (self.task is None or not self.task.done())

    def hand_back(self) -> None:
        """Nobody waits for it any more: it runs on in the background, and its
        result goes to its owner when it finishes, as a background task's does."""
        self.background = self.cut_short = True
        self.delivered = False

    def mark_delivered(self) -> None:
        self.delivered = True
        trim(self.root().owner)

    def elapsed(self) -> float:
        return (self.finished_at or time.monotonic()) - self.started

    def cancelled(self) -> bool:
        return self.task is not None and self.task.cancelled()

    def result(self) -> str:
        assert self.task is not None
        return self.task.result()

    def root(self) -> TaskJob:
        """The job at the top of the tree this one is in."""
        job = self
        while job.parent is not None:
            job = job.parent.job
        return job

    def nodes(self) -> list[Worker]:
        """Its workers and every worker beneath them, depth first."""
        found: list[Worker] = []
        for worker in list(self.workers):
            found.append(worker)
            for job in list(worker.children):
                found += job.nodes()
        return found

    def subtree_jobs(self) -> list[TaskJob]:
        """This job and every job beneath it."""
        found = [self]
        for worker in list(self.workers):
            for job in list(worker.children):
                found += job.subtree_jobs()
        return found

    def tree_running(self) -> bool:
        """Whether anything in its tree still runs."""
        return any(job.running() for job in self.subtree_jobs())

    async def gather(self, assemble: Callable[[list[str]], str]) -> str:
        """Its result: what ``assemble`` makes of its workers' answers once
        all have one, saved when nobody waits for it. A worker that fails on
        a missing snippet fails the job; then, as when the job is cancelled,
        the other workers are stopped and end first."""
        runs = [worker.task for worker in self.workers if worker.task is not None]
        try:
            await asyncio.wait(runs, return_when=asyncio.FIRST_EXCEPTION)
        finally:
            if left := self.cancel_workers():
                await asyncio.wait(left)
        for run in runs:
            if not run.cancelled() and (error := run.exception()) is not None:
                raise error
        text = assemble([worker.answer() for worker in self.workers])
        if self.background:
            _save(self, text)
        return text

    def cancel_workers(self) -> list[asyncio.Task]:
        """End the workers that still run with the job; their tasks. One
        already told to end is left to wind down."""
        left = [worker.task for worker in self.workers if worker.task is not None and not worker.task.done()]
        for run in left:
            if not run.cancelling():
                run.cancel()
        return left

    def kill(self) -> None:
        """Stop it: a job somebody waits for comes back with what its workers
        had finished, a background one has no result."""
        for worker in self.workers:
            worker.stop()
        if self.background and self.task is not None:
            self.task.cancel()


# The jobs each owner started, oldest first, by its `ToolContext.task_owner`.
# Its context holds them, so they go with it, or with the last of their trees
# that still runs.
_OWNERS: weakref.WeakValueDictionary[str, OwnedTasks] = weakref.WeakValueDictionary()
_SEQ = 0

# Called with each background job once it has settled. The REPL sets it to wake
# the main agent for a result nobody has read.
listener: Callable[[TaskJob], None] | None = None


def _hold(context: ToolContext, job: TaskJob) -> None:
    """Keep ``job`` with ``context``, its owner. The tree it hangs in is
    listed again when its own owner had let it go."""
    _OWNERS[context.task_owner] = context.tasks
    context.tasks.jobs.append(job)
    root = job.root()
    if root is job:
        job.kept_on = context.tasks
    elif root.kept_on is not None and root not in root.kept_on.jobs:
        root.kept_on.jobs.append(root)


def trim(owner: str) -> None:
    """Drop the trees ``owner`` is done with but the KEEP_FINISHED_JOBS that
    ended last. One that runs, or has a result an owner has not had, stays.
    A tree goes whole: from its owner and from each subagent in it. A typed
    line's goes as soon as another run has gone on with its chat: a long talk in
    a window leaves the main agent the handles it knows."""
    held = _OWNERS.get(owner)
    if held is None:
        return
    done: list[tuple[float, TaskJob]] = []
    for root in held.jobs:
        tree = root.subtree_jobs()
        if root.parent is None and not any(
                job.running() or _waiting_restart(job) or (result_due(job) and job.owner in _OWNERS) for job in tree):
            done.append((max(job.finished_at or 0.0 for job in tree), root))
    done.sort(key=itemgetter(0))
    passed = [each for each in done if each[1].typed and all(w.latest() is not w for w in each[1].workers)]
    done = [each for each in done if each not in passed]
    for _, root in [*passed, *done[:-KEEP_FINISHED_JOBS]]:
        for job in root.subtree_jobs():
            mine = _OWNERS.get(job.owner)
            if mine is not None and job in mine.jobs:
                mine.jobs.remove(job)


def _waiting_restart(job: TaskJob) -> bool:
    return any(worker.state == "interrupted" for worker in job.workers)


def find(handle: str | None, owner: str) -> TaskJob | None:
    """The job ``handle`` names among those ``owner`` started and the ones
    beneath them; without a handle, ``owner``'s newest running job, else its
    newest job."""
    mine = jobs(owner)
    if handle:
        wanted = str(handle).strip().partition(".")[0]
        return next((each for job in mine for each in job.subtree_jobs() if each.id == wanted), None)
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


def adopt_interrupted(found: list, context: ToolContext) -> list[Worker]:
    """Jobs for the subagents a dead process of this chat left mid-turn
    (`task_records.interrupted`), owned by ``context``, so the task tree lists
    them and `task` resume restarts them. Each keeps the handle it had when
    no job of its owner has it; its result is nobody's to wait for."""
    global _SEQ
    groups: dict[tuple[int, str], list] = {}
    for item in found:
        groups.setdefault((item.run, item.job_id), []).append(item)
    adopted: list[Worker] = []
    _SEQ = max([_SEQ, *(int(job_id[1:]) for _, job_id in groups)])
    for (_, job_id), items in groups.items():
        if find(job_id, context.task_owner) is not None:
            _SEQ += 1
            job_id = f"t{_SEQ}"
        job = TaskJob(job_id, items[0].agent, len(items), 0, Path(os.devnull), context.task_owner)
        job.finished_at = job.started
        job.adopted = job.delivered = job.noted = True
        for item in items:
            worker = Worker(job, int(item.handle.partition(".")[2]), item.task, item.label)
            worker.agent, worker.fate, worker.interrupted = item.agent, "interrupted", item
            worker.model, worker.effort = item.model, item.reasoning
            worker.session_file = item.folder / paths.SESSION_FILE if item.folder is not None else None
            worker.reading = False
            worker.ended = time.monotonic()
            job.workers.append(worker)
            adopted.append(worker)
        _hold(context, job)
    return adopted


def interrupted_workers(owner: str, target: TaskJob | Worker | None = None) -> list[Worker]:
    """``owner``'s interrupted subagents not yet restarted: all of them, or
    those ``target`` covers."""
    nodes = subtree(target) if target is not None else [w for job in jobs(owner) for w in job.workers]
    return [worker for worker in nodes if worker.state == "interrupted"]


def forget(owner: str, ids: set[str] | None = None) -> None:
    """Send no completion note for ``owner``'s jobs, those named in ``ids``
    when given: the conversation that started them is gone."""
    for job in jobs(owner):
        if ids is None or job.id in ids:
            job.noted = True


def _save(job: TaskJob, text: str) -> None:
    try:
        atomic.write(job.result_path, text.encode("utf-8"))
        job.saved = True
    except OSError:
        job.saved = False


def _settled(job: TaskJob, context: ToolContext) -> None:
    """``job``'s task is over: its call has its result, or, when nobody
    waits for it, its owner is told."""
    job.finished_at = time.monotonic()
    # Cancelled before it ran, it has ended none of them.
    job.cancel_workers()
    # A worker can change any file the owner has searched.
    context.invalidate_search_cache()
    if job.background and listener is not None:
        listener(job)
    trim(job.root().owner)


def open_job(context: ToolContext, indexed_items: list[tuple[int, Any]], *, agent_id: str, background: bool = True,
             labels: list[str] | tuple[str, ...] = ()) -> TaskJob:
    """A new job for ``indexed_items``, started from ``context``: in the tree
    under the subagent whose turn that is (``context.task_worker``), or the
    root of a tree of its own. ``labels`` say what the items are for, in
    order; an item without one is labelled from its prompt (`task_label`).
    ``context`` holds it (`_hold`).

    The budget (`subagent_budget.refusal`) is read with the tree as it
    stands; its refusal is raised as `Refused` and opens nothing. Once
    admitted the new workers are nodes of the tree, so a sibling's check
    sees them."""
    global _SEQ
    parent = context.task_worker
    refused = subagent_budget.refusal(context, len(indexed_items))
    if refused is not None:
        raise Refused(refused)
    _SEQ += 1
    job_id = f"t{_SEQ}"
    results_dir = paths.tool_results_dir() if context.tool_results_dir is None else context.tool_results_dir
    job = TaskJob(job_id, agent_id, len(indexed_items), context.task_depth,
                  results_dir / f"task-{job_id}-{secrets.token_hex(4)}.txt", context.task_owner,
                  parent=parent, background=background)
    job.workers = [Worker(job, idx, str(item), labels[n] if n < len(labels) else "")
                   for n, (idx, item) in enumerate(indexed_items)]
    # Each sits on the bus from the start, beside the agent that
    # started it, so a message reaches it even while it is queued.
    up = board.seat_of(context)
    live = _settings.knob(getattr(context.config, "settings", None), "SUBAGENT_BOARD_LIVE")
    for worker in job.workers:
        worker.seat = board.join(up, worker.handle, live=live)
    if parent is None:
        job.tree_max = subagent_budget.tree_cap(context)
    else:
        parent.children.append(job)
    _hold(context, job)
    if not background:
        # The call that starts it returns its result.
        job.delivered = True
    return job


class Refused(Exception):
    """A job the subagent budget did not admit; its text is the call's answer."""


def start(
    context: ToolContext,
    indexed_items: list[tuple[int, Any]],
    coro_factory: Callable[[int, Any], Coroutine[Any, Any, str | WorkerFailure]],
    assemble: Callable[[list[str]], str],
    *,
    agent_id: str,
    background: bool = True,
    labels: list[str] | tuple[str, ...] = (),
) -> TaskJob:
    """Start a fan-out on the caller's loop and return its job (`open_job`)
    at once. A call that waits for it (``background`` off) awaits its task."""
    job = open_job(context, indexed_items, agent_id=agent_id, background=background, labels=labels)
    sup = supervisor.get_current()

    def listed(coro: Coroutine, label: str) -> asyncio.Task:
        """A task /jobs shows and /cancel reaches, under a REPL."""
        return asyncio.create_task(coro) if sup is None else sup.spawn(coro, kind="subagent", label=label).task

    gathered = job.gather(assemble)
    job.task = listed(gathered, f"task {job.id} (background)") if background else asyncio.create_task(gathered)
    job.task.add_done_callback(lambda _done: _settled(job, context))
    for worker, (idx, item) in zip(job.workers, indexed_items):
        run = worker.run(coro_factory, idx, item)
        worker.started_as(asyncio.create_task(run) if background else listed(run, f"{worker.handle} {job.agent_id}"))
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

    def remaining(self) -> list[Worker]:
        return [worker for worker in self.stopping if worker.running()]

    def awaited(self) -> list[asyncio.Task]:
        """What has to end before the kill is done."""
        ending = [*self.stopping, *([self.target] if isinstance(self.target, TaskJob) else [])]
        return [each.task for each in ending if each.task is not None]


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
        worker.pause(False)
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


async def stop_all(owner: str) -> None:
    """Kill the tree of every job of ``owner`` that still runs, its run over;
    they get KILL_GRACE_S in all to wind down."""
    kills = [kill_tree(job) for job in jobs(owner) if job.tree_running()]
    deadline = time.monotonic() + KILL_GRACE_S
    for kill in kills:
        await wait_killed(kill, max(0.0, deadline - time.monotonic()))


async def wait_killed(kill: Kill, timeout: float) -> None:
    """Wait up to ``timeout`` seconds for what ``kill`` stopped to end."""
    if awaited := kill.awaited():
        await asyncio.wait(awaited, timeout=timeout)


def pause_tree(target: TaskJob | Worker, paused: bool) -> list[Worker]:
    """Pause or resume every running worker ``target`` covers; the ones changed."""
    changed = [worker for worker in subtree(target) if worker.running() and worker.paused != paused]
    for worker in changed:
        worker.pause(paused)
    return changed


# -- what the caller reads ----------------------------------------------------------

def started_text(job: TaskJob, *, pollable: bool = True, comes_back: str | None = None,
                 left: int | None = None) -> str:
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
    return "\n".join(lines)


def list_text(owner: str, *, detail: bool = False) -> str:
    """Every job ``owner`` has, each with its tree."""
    from . import task_tree

    mine = jobs(owner)
    if not mine:
        return "no tasks"
    return task_tree.listing(mine, detail=detail)


def report(job: TaskJob, action: str, *, detail: bool = False) -> str:
    """The answer to poll or wait once any waiting is over, or to a kill of a
    task that had already ended."""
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
    prefix = f'task {job.id} had already finished' if action == 'kill' else f'task {job.id} finished'
    return f'{prefix} after {job.elapsed():.0f}s{where}\n{task_tree.summary_line(job)}\n{job.result()}'


async def wait_async(target: TaskJob | Worker, timeout: float | None) -> None:
    """Wait up to ``timeout`` seconds for the target to end. Cancellation of
    the caller leaves the target running and propagates to the caller."""
    if target.task is not None:
        await asyncio.wait([target.task], timeout=timeout)


def jobs(owner: str) -> list[TaskJob]:
    """``owner``'s jobs that are still kept, oldest first."""
    held = _OWNERS.get(owner)
    return [] if held is None else list(held.jobs)


def result_due(job: TaskJob) -> bool:
    """Whether ``job``'s result comes back on its own and the model has not had it."""
    return (job.depth == 0 or job.cut_short) and not job.delivered and not job.noted


def outstanding(owner: str) -> list[TaskJob]:
    """``owner``'s jobs whose result comes back to it on its own, which the
    model has not had: running, or finished with no note sent yet. Those are
    the main agent's and a swarm agent's (depth 0), and a subagent's foreground jobs it stopped
    waiting on to answer a message (``cut_short``)."""
    return [job for job in jobs(owner) if result_due(job)]


def unread(owner: str) -> bool:
    """True when a job of ``owner`` whose result comes back on its own
    (`outstanding`) has finished and its note is due."""
    return any(not job.running() for job in outstanding(owner))


async def wait_any(jobs: list[TaskJob], timeout: float) -> None:
    """Wait for the first of ``jobs`` to finish, up to ``timeout`` seconds."""
    if not jobs:
        await asyncio.sleep(timeout)
        return
    await asyncio.wait([job.task for job in jobs if job.task is not None], timeout=timeout,
                       return_when=asyncio.FIRST_COMPLETED)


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
        job.noted = True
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
    trim(owner)
    return notes
