"""Subagent runs the model starts, watches, stops and talks to by handle.

A `task` call of the main agent starts its subagents as a job and returns the
job's handle at once (``background`` defaults on at depth 0). The handle is
``tN`` for the job and ``tN.K`` for its K-th subagent. Through the same tool
the model lists its jobs, polls one (each subagent's state, the tools it has
called, the text it last wrote, its session file), waits on it, kills it or
one subagent, and sends a subagent a message: a running one reads it at its
next tool boundary, a finished one answers it in a new turn on its own
session, started as a job of its own.

When a job finishes without the model having read its result, a note carrying
the result rides the main agent's next tool boundary, the next user message,
or a turn of its own (`listener`, SUBAGENT_WAKE).

Under the REPL supervisor a job is one "subagent" job on the REPL's loop, so
it outlives the turn that started it and shows in /jobs. Without a supervisor
(`-p`, tests) it runs on a private loop in a daemon thread.

Each job belongs to the ToolContext that started it (``ToolContext.task_owner``):
the main agent and each subagent see only their own jobs.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import os
import secrets
import threading
import time
from collections.abc import Callable, Coroutine
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from .. import paths, snippets, supervisor
from ..text_bytes import byte_size, cap_text

# Finished jobs kept for a later poll once their result was delivered or noted.
KEEP_FINISHED_JOBS = 5

# How much of a subagent's latest text a poll shows.
POLL_TEXT_CHARS = 600


class Worker:
    """One subagent of a job: what a poll reports, its inbox, and how to stop it."""

    def __init__(self, job: TaskJob, index: int, prompt: str) -> None:
        self.job = job
        self.index = index
        self.prompt = prompt
        self.agent = job.agent_id
        self.state = "waiting"          # waiting, running, done, error, stopped
        self.started: float | None = None
        self.ended: float | None = None
        # Set by the subagent's turn once it has them.
        self.session_file: Path | None = None
        self.messages: list[dict] | None = None
        # Its place in its tree (subagent_budget.Place): what it has started.
        self.place: Any = None
        # Lines sent to it while it runs, read at its next tool boundary, or
        # as a turn of their own when it makes no more tool calls.
        self.inbox: list[str] = []
        self._inbox_lock = threading.Lock()
        # False once its turn has found the inbox empty for the last time.
        self.reading = True
        self._task: asyncio.Task | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.stopping = False

    @property
    def handle(self) -> str:
        return f"{self.job.id}.{self.index}"

    def running(self) -> bool:
        return self.state in ("waiting", "running")

    def send(self, text: str) -> bool:
        """Queue ``text`` for its next read; False when it reads no more."""
        with self._inbox_lock:
            if not self.reading:
                return False
            self.inbox.append(text)
            return True

    def take_inbox(self, *, last: bool = False) -> dict | None:
        """The lines sent since its last read, as one user message. ``last``
        is its turn's read after its answer: with nothing there, it reads no
        more and `send` refuses."""
        with self._inbox_lock:
            lines, self.inbox = self.inbox, []
            if last and not lines:
                self.reading = False
        if not lines:
            return None
        return {"role": "user", "content": "\n\n".join(lines)}

    def stop(self) -> bool:
        """Cancel this subagent alone; False when it is not running."""
        if not self.running() or self._task is None or self._loop is None:
            return False
        self.stopping = True
        try:
            self._loop.call_soon_threadsafe(self._task.cancel)
        except RuntimeError:
            return False
        return True

    def report(self) -> str:
        """Its state, what it has done so far and where its session is."""
        now = time.monotonic()
        seconds = ((self.ended or now) - self.started) if self.started is not None else 0.0
        lines = [f"{self.handle} [{self.state}] agent `{self.agent}`, {seconds:.0f}s: {_one_line(self.prompt, 100)}"]
        messages = list(self.messages or ())
        calls = [call.get("function", {}).get("name") or call.get("name") or "?"
                 for message in messages if message.get("role") == "assistant"
                 for call in (message.get("tool_calls") or ())]
        if calls:
            recent = ", ".join(calls[-5:])
            lines.append(f"  tool calls: {len(calls)} (latest: {recent})")
        text = next((m.get("content") for m in reversed(messages)
                     if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip()),
                    "")
        if text:
            tail = text.strip()
            if len(tail) > POLL_TEXT_CHARS:
                tail = "..." + tail[-POLL_TEXT_CHARS:]
            lines.append("  latest text: " + tail.replace("\n", "\n  "))
        below = getattr(self.place, "below", 0)
        if below:
            lines.append(f"  started {below} subagent(s) of its own")
        if self.inbox:
            lines.append(f"  {len(self.inbox)} message(s) waiting for its next model call")
        if self.session_file is not None:
            lines.append(f"  session: {self.session_file}")
        return "\n".join(lines)


def _one_line(text: str, width: int) -> str:
    flat = " ".join(str(text).split())
    return flat if len(flat) <= width else flat[: width - 3] + "..."


# The worker of the subagent the current coroutine runs, inside a job.
CURRENT_WORKER: ContextVar[Worker | None] = ContextVar("js_task_worker", default=None)


def claim_worker() -> Worker | None:
    """The job worker the calling subagent turn is, once: the subagents that
    turn starts are no worker of the job, and get None."""
    worker = CURRENT_WORKER.get()
    if worker is not None:
        CURRENT_WORKER.set(None)
    return worker


def fan_out_line(below: dict[str, int], tree: Any) -> str:
    """What a parent hears of the subagents its workers started: ``below``
    is how many each worker (by label) started under it, ``tree`` its
    `subagent_budget.Tree`. "" when none started any."""
    started = {label: n for label, n in below.items() if n}
    if not started:
        return ""
    each = ", ".join(f"{label} {n}" for label, n in started.items())
    held = ""
    if tree is not None:
        cap = f" of {tree.limit} (SUBAGENT_TREE_MAX)" if tree.limit > 0 else ""
        held = f"; the tree holds {tree.started}{cap}"
    return f"Its workers started {sum(started.values())} subagent(s) of their own ({each}){held}."


class TaskJob:
    def __init__(self, job_id: str, agent_id: str, count: int, depth: int, result_path: Path,
                 owner: str = "", places: dict[int, Any] | None = None) -> None:
        self.id = job_id
        # Each worker's subagent_budget.Place by index, when the fan-out has them.
        self.places = dict(places or {})
        self.owner = owner
        self.agent_id = agent_id
        self.count = count
        self.depth = depth
        self.result_path = result_path
        self.started = time.monotonic()
        self.finished_at: float | None = None
        self.future: concurrent.futures.Future[str] = concurrent.futures.Future()
        self.workers_done = 0
        self.workers: list[Worker] = []
        self.delivered = False   # the model has the result (poll, wait, kill)
        self.noted = False       # a completion note went out
        self.saved = False       # result_path holds the result
        self._cancel: Callable[[], None] | None = None
        self._kill_requested = False
        self._lock = threading.Lock()

    def running(self) -> bool:
        return not self.future.done()

    def elapsed(self) -> float:
        return (self.finished_at or time.monotonic()) - self.started

    def cancelled(self) -> bool:
        return self.future.cancelled()

    def fan_out(self) -> str:
        """`fan_out_line` for this job's workers."""
        if not self.places:
            return ""
        return fan_out_line({f"{self.id}.{idx}": place.below for idx, place in sorted(self.places.items())},
                            next(iter(self.places.values())).tree)

    def result(self) -> str:
        return self.future.result()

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
        if cancel is not None:
            cancel()


_JOBS: dict[str, TaskJob] = {}
_JOBS_LOCK = threading.Lock()
_SEQ = 0

# Called with each job once it has settled, from whichever thread settled it.
# The REPL sets it to wake the main agent for a result nobody has read.
listener: Callable[[TaskJob], None] | None = None


def _next_id() -> str:
    global _SEQ
    with _JOBS_LOCK:
        _SEQ += 1
        return f"t{_SEQ}"


def _prune() -> None:
    """Drop all but the newest KEEP_FINISHED_JOBS finished jobs that need
    nothing more: read, noted, or started by a subagent (never noted)."""
    with _JOBS_LOCK:
        settled = [job for job in _JOBS.values()
                   if not job.running() and (job.delivered or job.noted or job.depth != 0)]
        for stale in settled[:-KEEP_FINISHED_JOBS] if len(settled) > KEEP_FINISHED_JOBS else []:
            _JOBS.pop(stale.id, None)


def find_worker(handle: str | None, owner: str) -> tuple[TaskJob | None, Worker | None]:
    """``owner``'s job and subagent a handle names: ``tN.K`` is the K-th
    subagent of job ``tN``; ``tN`` names the job, and its subagent too when it
    has one. Without a handle, the newest running job."""
    wanted = str(handle or "").strip()
    job_id, _dot, index = wanted.partition(".")
    job = find(job_id or None, owner)
    if job is None:
        return None, None
    if index:
        if not index.isdigit():
            return job, None
        return job, next((w for w in job.workers if w.index == int(index)), None)
    return job, job.workers[0] if len(job.workers) == 1 else None


def find(handle: str | None, owner: str) -> TaskJob | None:
    """``owner``'s job named ``handle``; without one, its newest running job,
    else its newest job."""
    with _JOBS_LOCK:
        mine = [job for job in _JOBS.values() if job.owner == owner]
    if handle:
        wanted = str(handle).strip()
        return next((job for job in mine if job.id == wanted), None)
    running = [job for job in mine if job.running()]
    if running:
        return running[-1]
    return mine[-1] if mine else None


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
        job.future.cancel()
    else:
        error = outcome.exception()
        if isinstance(error, snippets.SnippetError):
            job.future.set_exception(error)
        else:
            text = f"ERROR {type(error).__name__}: {error}" if error is not None else str(outcome.result())
            _save(job, text)
            job.future.set_result(text)
    if on_done is not None:
        with contextlib.suppress(Exception):
            on_done()
    if listener is not None:
        with contextlib.suppress(Exception):
            listener(job)
    _prune()


def start(
    indexed_items: list[tuple[int, Any]],
    coro_factory: Callable[[int, Any], Coroutine[Any, Any, str]],
    assemble: Callable[[list[str | None]], str],
    *,
    agent_id: str,
    depth: int,
    owner: str,
    results_dir: Path | None = None,
    on_done: Callable[[], None] | None = None,
    on_loop: bool = False,
    schedule: Callable | None = None,
    label: str = "",
    places: dict[int, Any] | None = None,
) -> TaskJob:
    """Start the fan-out in the background and return its job at once.

    ``on_loop`` means the caller is a coroutine on the supervisor's loop;
    otherwise the caller is a thread off any loop. ``label`` names its
    supervisor job; "task tN (background)" by default. ``results_dir`` is
    where the job's result is kept, the chat's `tool-results/`.
    """
    job_id = _next_id()
    result_path = (paths.tool_results_dir() if results_dir is None else results_dir) / f"task-{job_id}-{secrets.token_hex(4)}.txt"
    job = TaskJob(job_id, agent_id, len(indexed_items), depth, result_path, owner, places)
    job.workers = [Worker(job, idx, str(item)) for idx, item in indexed_items]
    for worker in job.workers:
        worker.place = job.places.get(worker.index)

    async def run_all() -> str:
        results: list[str | None] = [None] * len(indexed_items)

        async def one(worker: Worker, item: Any) -> None:
            idx = worker.index
            CURRENT_WORKER.set(worker)
            worker._task = asyncio.current_task()
            worker._loop = asyncio.get_running_loop()
            worker.state, worker.started = "running", time.monotonic()
            try:
                results[idx - 1] = await coro_factory(idx, item)
                worker.state = "error" if str(results[idx - 1]).startswith("ERROR") else "done"
            except asyncio.CancelledError:
                if not worker.stopping:
                    worker.state = "stopped"
                    raise
                # Stopped on its own: its siblings carry on.
                asyncio.current_task().uncancel()
                results[idx - 1] = f"STOPPED {worker.handle} was stopped before it finished"
                worker.state = "stopped"
            except snippets.SnippetError:
                worker.state = "error"
                raise
            except Exception as exc:  # noqa: BLE001 - one worker's failure is its result
                results[idx - 1] = f"ERROR {type(exc).__name__}: {exc}"
                worker.state = "error"
            finally:
                worker.ended = time.monotonic()
            job.workers_done += 1

        await asyncio.gather(*(one(worker, item) for worker, (_idx, item) in zip(job.workers, indexed_items)))
        return assemble(results)

    with _JOBS_LOCK:
        _JOBS[job.id] = job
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
        lines.append(f'With the task tool: action="poll", handle="{job.id}" shows how each is doing; action="send", handle="{job.workers[0].handle}", message="..." talks to one; action="kill" stops the task, or one subagent by its handle{wait}.')
    if comes_back is not None:
        lines.append(f'When it finishes its result comes to you in a <js-reminder>: it reaches you at your next tool call, or {comes_back}. Do not wait for it; if you have nothing else to do, end your turn. It is also written to {job.result_path}.')
    else:
        lines.append(f'When it finishes its result is written to {job.result_path}; poll or wait on it to read it.')
    if left is not None:
        lines.append(f'You may start {left} more subagent(s).')
    lines.append(f'HANDLE {job.id} RUNNING')
    return "\n".join(lines)


def list_text(owner: str) -> str:
    """Every job ``owner`` has, with each subagent's state."""
    mine = jobs(owner)
    if not mine:
        return "no tasks"
    rows = []
    for job in mine:
        state = "running" if job.running() else "cancelled" if job.cancelled() else "finished"
        rows.append(f"{job.id} [{state}] agent `{job.agent_id}`, {job.workers_done} of {job.count} done, {job.elapsed():.0f}s")
        rows += [f"  {w.handle} [{w.state}] {_one_line(w.prompt, 80)}" for w in job.workers]
    return "\n".join(rows)


# How long a kill waits for the cancelled workers to wind down.
KILL_GRACE_S = 5.0


def report(job: TaskJob, action: str, *, was_running: bool = False) -> str:
    """The answer to poll, wait or kill once any waiting is over.
    ``was_running`` says whether a killed job was still running when the kill
    was asked for."""
    if action == "kill" and was_running and (job.running() or job.cancelled()):
        job.delivered = True
        return f'killed task {job.id} after {job.elapsed():.0f}s'
    if job.running():
        return "\n".join([
            f'task {job.id} still running after {job.elapsed():.0f}s ({job.workers_done} of {job.count} done).',
            *(w.report() for w in job.workers),
            *([job.fan_out()] if job.fan_out() else []),
            f'HANDLE {job.id} RUNNING',
        ])
    job.delivered = True
    if job.cancelled():
        return f'task {job.id} was cancelled after {job.elapsed():.0f}s; it has no result'
    where = f'; the result is also at {job.result_path}' if job.saved else ""
    prefix = f'task {job.id} had already finished' if action == 'kill' else f'task {job.id} finished'
    fan_out = f'\n{job.fan_out()}' if job.fan_out() else ''
    return f'{prefix} after {job.elapsed():.0f}s{where}{fan_out}\n{job.result()}'


def wait(job: TaskJob, timeout: float | None) -> None:
    """Block up to ``timeout`` seconds for ``job`` to end. For a caller off
    the job's loop."""
    with contextlib.suppress(TimeoutError, concurrent.futures.CancelledError):
        job.future.result(timeout=timeout)


async def wait_async(job: TaskJob, timeout: float | None) -> None:
    """Await up to ``timeout`` seconds for ``job`` to end without blocking
    the loop. Cancelling the caller cancels the wait, not the job."""
    try:
        await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(job.future)), timeout)
    except TimeoutError:
        pass
    except asyncio.CancelledError:
        if not job.future.cancelled():
            raise


def jobs(owner: str) -> list[TaskJob]:
    """``owner``'s jobs that are still kept, oldest first."""
    with _JOBS_LOCK:
        return [job for job in _JOBS.values() if job.owner == owner]


def _unread(job: TaskJob, owner: str) -> bool:
    return job.owner == owner and job.depth == 0 and not job.delivered and not job.noted


def outstanding(owner: str) -> list[TaskJob]:
    """``owner``'s depth-0 jobs whose result the model has not had: running,
    or finished with no note sent yet."""
    with _JOBS_LOCK:
        return [job for job in _JOBS.values() if _unread(job, owner)]


def unread(owner: str) -> bool:
    """True when a depth-0 job of ``owner`` has finished and its note is due."""
    return any(not job.running() for job in outstanding(owner))


def wait_any(owner: str, poll_s: float = 0.5) -> None:
    """Block until one of ``owner``'s outstanding jobs has finished, or none
    is left running. Waits in short steps so ^C reaches the caller."""
    while True:
        jobs = outstanding(owner)
        if not jobs or any(not job.running() for job in jobs):
            return
        concurrent.futures.wait([job.future for job in jobs], timeout=poll_s,
                                return_when=concurrent.futures.FIRST_COMPLETED)


def completion_notes(
    owner: str, result_max: int = 0, *, room_bytes: Callable[[], int] | None = None,
) -> list[str]:
    """One reminder per job ``owner`` started at depth 0 that has finished
    since the last call and whose result the model has not read. Result text
    shares one context budget across the batch, with a per-result cap when
    ``result_max`` is positive. The result files hold the full results."""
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
            notes.append(f'<js-reminder>Background task {job.id} (agent `{job.agent_id}`) was cancelled after {job.elapsed():.0f}s and has no result.</js-reminder>')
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
            snippets.render('background-task-finished', ID=job.id, AGENT=job.agent_id, COUNT=job.count, TASK_LABEL='task' if job.count == 1 else 'tasks', SECONDS=format(job.elapsed(), '.0f'), LOCATION=where, HANDLE=job.id, RESULT=result,
                            FAN_OUT=f' {job.fan_out()}' if job.fan_out() else '')
        )
    _prune()
    return notes
