"""The subagents a chat's last process left mid-turn, read back from the
chat's own records.

Background subagents run inside the process of the chat that started them,
so a killed process stops them mid-turn and its task list (`task_jobs`) goes
with it. What they were is still on disk: the chat's `session.jsonl` holds
each `task` call (its agent, labels, task text, model, effort and
`session_id`), the line that started it (``task tN started ... (tN.1, ...)``)
and whatever said it ended (the result's reminder, a poll or wait that
returned it, a kill). Each subagent's own chat, `agents/<name>-NN/`, records
at every start the handle it ran as (``job_id``) and when.

Handles count from t1 in each process, so the records are read per start of
the chat (one ``session_metadata`` record each): an end names a job of the
start it was written under. A subagent whose start has no end in its own
start's records was interrupted, unless its chat was run again later (a
restart by `task` resume, or a run with its ``session_id``).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import messages as msgs, paths, session_store, snippets
from .task_jobs import task_label

if TYPE_CHECKING:
    from .core import ToolContext

# The line a task call's result starts a job with.
_STARTED = re.compile(r"task (t\d+) started: \d+ subagents? of agent `([^`]+)` \(([^)]*)\)")
# A restart of an interrupted subagent, ahead of its started line.
_RESTARTED = re.compile(r"^restarted (t\d+\.\d+) as (t\d+)\b", re.M)
# The first line of a task result that says a job ended.
_JOB_ENDED = re.compile(r"(?:task (t\d+) (?:finished|had already finished|was cancelled)|killed task (t\d+))\b")
# The first line of a task result that says one subagent ended.
_WORKER_ENDED = re.compile(r"(?:killed (t\d+\.\d+)\b|(t\d+\.\d+) \S+ \[(?:done|error|stopped)\])")
# The reminder that hands back a background job's result.
_NOTE_ENDED = re.compile(r"<js-reminder>Background task (t\d+) \(agent `[^`]*`[^)]*\) (?:finished|was cancelled)")


@dataclass
class Interrupted:
    """One subagent a dead process left mid-turn."""

    handle: str                 # tN.K, as that process named it
    agent: str                  # its full agent id (subagents/coder)
    label: str
    task: str                   # what it was asked
    started: float              # when the call that started it was made
    run: int = 0                # which start of the chat it ran under
    model: str = ""
    reasoning: str = ""
    session_id: str = ""        # the chat the call named, when it named one
    folder: Path | None = None  # its own chat; None when it has none
    began: bool = False         # it started in that chat
    ran: bool = False           # its chat holds messages of that run

    @property
    def job_id(self) -> str:
        return self.handle.partition(".")[0]


@dataclass
class _Job:
    run: int
    workers: dict[str, Interrupted] = field(default_factory=dict)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content if isinstance(part, dict))
    return ""


def _arguments(call: dict) -> dict:
    raw = (call.get("function") or {}).get("arguments")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _records(session_file: Path):
    try:
        with open(session_file, encoding="utf-8") as stream:
            for line in stream:
                # Only starts, task calls, their results and the reminders matter.
                if '"task' not in line and "Background task" not in line and '"session_metadata"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        return


class _Reader:
    def __init__(self) -> None:
        self.run = 0
        self.jobs: list[tuple[str, _Job]] = []   # (job id, job), oldest first
        self.calls: dict[str, tuple[dict, float]] = {}   # tool call id -> its arguments, when

    def _open(self, job_id: str, *, older: bool = False) -> _Job | None:
        """The newest job ``job_id`` names with a subagent still open: in
        this start of the chat, or with ``older`` in an earlier one too."""
        for name, job in reversed(self.jobs):
            if name == job_id and job.workers and (job.run == self.run or older):
                return job
        return None

    def end_job(self, job_id: str, *, older: bool = False) -> None:
        job = self._open(job_id, older=older)
        if job is not None:
            job.workers.clear()

    def end_worker(self, handle: str, *, older: bool = False) -> Interrupted | None:
        job = self._open(handle.partition(".")[0], older=older)
        if job is None or handle not in job.workers:
            return None
        return job.workers.pop(handle)

    def started(self, text: str, args: dict, ts: float) -> None:
        restarts = {new: old for old, new in _RESTARTED.findall(text)}
        tasks = args.get("tasks")
        tasks = [str(t) for t in tasks if str(t).strip()] if isinstance(tasks, list) else []
        if not tasks and args.get("message"):
            tasks = [str(args["message"])]
        labels = args.get("labels") if isinstance(args.get("labels"), list) else []
        for job_id, agent, handles in _STARTED.findall(text):
            job = _Job(self.run)
            before = self.end_worker(restarts[job_id], older=True) if job_id in restarts else None
            for n, handle in enumerate(h.strip() for h in handles.split(",") if h.strip()):
                task = tasks[n] if n < len(tasks) else ""
                label = str(labels[n]) if n < len(labels) else ""
                worker = Interrupted(handle, agent, task_label(label.strip() or task), task, ts, self.run,
                                     str(args.get("model") or ""), str(args.get("reasoning") or ""),
                                     str(args.get("session_id") or ""))
                if before is not None:
                    # A restart carries on what the interrupted one was for.
                    worker.label, worker.task = before.label, before.task
                    worker.model, worker.reasoning = before.model, before.reasoning
                job.workers[handle] = worker
            self.jobs.append((job_id, job))

    def result(self, text: str, args: dict, ts: float) -> None:
        first = text.split("\n", 1)[0]
        if (ended := _JOB_ENDED.match(first)) is not None:
            self.end_job(ended[1] or ended[2], older=True)
        elif (ended := _WORKER_ENDED.match(first)) is not None:
            self.end_worker(ended[1] or ended[2], older=True)
        if "started:" in text:
            self.started(text, args, ts)

    def message(self, message: dict, ts: float) -> None:
        role = message.get("role")
        if role == "assistant":
            for call in message.get("tool_calls") or ():
                if (call.get("function") or {}).get("name") == "task" and call.get("id"):
                    self.calls[call["id"]] = (_arguments(call), ts)
        elif role == "tool":
            call = self.calls.pop(message.get("tool_call_id") or "", None)
            if call is not None:
                # A subagent the call starts starts after the call was made.
                self.result(_text(message.get("content")), *call)
        elif role == "user":
            for job_id in _NOTE_ENDED.findall(_text(message.get("content"))):
                self.end_job(job_id, older=True)


_MESSAGE_TS = re.compile(r'"kind":\s*"message".*?"ts":\s*([0-9.]+)|"ts":\s*([0-9.]+).*?"kind":\s*"message"')


def _starts(chat: Path, since: float) -> tuple[dict[Path, list[dict]], dict[Path, list[float]]]:
    """Each subagent chat of ``chat`` written since ``since``, with its start
    records (their ``ts``, ``job_id`` and ``agent``), oldest first; and when
    each wrote its messages."""
    found: dict[Path, list[dict]] = {}
    written: dict[Path, list[float]] = {}
    try:
        folders = sorted((chat / paths.AGENTS_DIR).iterdir())
    except OSError:
        return found, written
    for folder in folders:
        record = folder / session_store.SESSION_FILE
        try:
            if record.stat().st_mtime < since:
                continue
        except OSError:
            continue
        starts = []
        written[folder] = []
        with open(record, encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if (message := _MESSAGE_TS.search(line)) is not None:
                    written[folder].append(float(message[1] or message[2]))
                    continue
                if '"session_metadata"' not in line:
                    continue
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("kind") == session_store.START_KIND:
                    starts.append(data)
        found[folder] = sorted(starts, key=lambda start: float(start.get("ts") or 0))
    return found, written


def _named_folder(chat: Path, session_id: str) -> Path:
    raw = Path(session_id).expanduser()
    if raw.name == session_store.SESSION_FILE:
        raw = raw.parent
    return raw if raw.is_absolute() else chat / paths.AGENTS_DIR / raw


def _first_after(starts: list[dict], ts: float) -> float | None:
    return next((float(s.get("ts") or 0) for s in starts if float(s.get("ts") or 0) >= ts), None)


def interrupted(session_file: Path) -> list[Interrupted]:
    """The subagents ``session_file``'s chat started whose result never came
    back and that were not run again since, oldest first; each with its own
    chat when it got one."""
    reader = _Reader()
    for record in _records(session_file):
        kind = record.get("kind")
        if kind == session_store.START_KIND:
            reader.run += 1
        elif kind == "message" and isinstance(record.get("message"), dict):
            reader.message(record["message"], float(record.get("ts") or 0))
    found = sorted((w for _, job in reader.jobs for w in job.workers.values()), key=lambda w: w.started)
    if not found:
        return []
    chat = session_store.chat_of(Path(session_file))
    starts, written = _starts(chat, min(w.started for w in found))
    claimed: set[tuple[Path, float]] = set()
    kept = []
    for worker in found:
        own: float | None = None
        folder: Path | None = None
        if worker.session_id:
            folder = _named_folder(chat, worker.session_id)
            own = _first_after(starts.get(folder, []), worker.started)
        else:
            # Its chat records the handle it ran as; a chat from before that
            # was recorded is the first of its agent to start after the call.
            for by_handle in (True, False):
                picks = [(ts, f) for f, ss in starts.items() for s in ss
                         if (ts := float(s.get("ts") or 0)) >= worker.started and (f, ts) not in claimed
                         and (s.get("job_id") == worker.handle if by_handle
                              else s.get("job_id") is None and s.get("agent") == worker.agent)]
                if picks:
                    own, folder = min(picks)
                    break
        if own is not None:
            claimed.add((folder, own))
            if any(float(s.get("ts") or 0) > own for s in starts.get(folder, [])):
                continue   # its chat was run again since
        worker.folder, worker.began = folder, own is not None
        # A turn is saved as it goes only in part; its task may not be there.
        worker.ran = own is not None and any(ts >= own for ts in written.get(folder, ()))
        kept.append(worker)
    return kept


def adopt(session_file: Path, context: ToolContext) -> list:
    """The subagents ``session_file``'s chat left mid-turn, as interrupted
    workers of ``context``'s task tree (`task_jobs.adopt_interrupted`)."""
    from . import task_jobs

    if Path(session_file) == Path(os.devnull):
        return []
    return task_jobs.adopt_interrupted(interrupted(Path(session_file)), context)


def _folder(worker: Any) -> str:
    folder = worker.interrupted.folder
    return str(folder) if folder is not None else msgs.SUBAGENT_INTERRUPTED_NO_CHAT


def owner_lines(workers: list, *, file: Any = None) -> list[str]:
    """One line for the owner per interrupted worker: handle, label, agent, its chat."""
    return [msgs.line_for(msgs.SUBAGENT_INTERRUPTED, file=file, handle=w.handle, label=w.label,
                          agent=w.agent, folder=_folder(w)) for w in workers]


def reminder(workers: list) -> str:
    """The note that tells the resumed agent about them."""
    listed = "\n".join(f"- {w.handle} ({w.agent}) {w.label} · chat {_folder(w)}" for w in workers)
    return snippets.render("subagents-interrupted", WORKERS=listed)
