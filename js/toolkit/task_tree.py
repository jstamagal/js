from __future__ import annotations

import json
import time
from collections import Counter
from typing import Any

from ..usage_display import format_dollars, format_tokens
from . import subagent_gate
from .task_jobs import TaskJob, Usage, Worker, _one_line, total_usage

RUNNING_PHASES = ("model", "tool", "waiting", "asking", "retrying", "compacting", "starting", "pausing")
STATES = ("running", "queued", "paused", "interrupted", "done", "error", "stopped", "restarted")

HANDLES_NAMED = 8

_ARGUMENT_KEYS = ("command", "path", "pattern", "query", "url", "code", "action", "agent_id", "question")


def age(seconds: float) -> str:
    seconds = int(max(0.0, seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def tokens(usage: Usage) -> str:
    """Its tokens and dollars; "" when no call said either."""
    if not (usage.input_tokens or usage.output_tokens or usage.cost):
        return ""
    text = f"{format_tokens(usage.input_tokens or None)} in {format_tokens(usage.output_tokens or None)} out"
    if usage.priced:
        text += " " + format_dollars(usage.cost) + ("+" if usage.unpriced_calls else "")
    return text


def _current_call(worker: Worker, tool: str) -> str:
    for call in reversed(worker.tool_calls()):
        function = call.get("function") or call
        if (function.get("name") or "") != tool:
            continue
        raw = function.get("arguments")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return _one_line(raw, 60)
        if not isinstance(raw, dict):
            return ""
        key = next((k for k in _ARGUMENT_KEYS if isinstance(raw.get(k), str) and raw[k].strip()),
                   next((k for k, v in raw.items() if isinstance(v, str) and v.strip()), None))
        return _one_line(raw[key], 60) if key is not None else ""
    return ""


def waiting_on(worker: Worker) -> list[Worker]:
    return [child for job in list(worker.children) if not job.background and job.running()
            for child in list(job.workers) if child.running()]


def activity(worker: Worker, now: float | None = None) -> tuple[str, str]:
    """State is a STATES entry, or a running phase; a held paused node reports paused."""
    now = time.monotonic() if now is None else now
    state = worker.state
    if state == "queued":
        gate = subagent_gate.GATE
        return "queued", f"waiting {age(now - worker.created)} for a slot: SUBAGENT_WORKERS_MAX, {gate.running} running, {gate.waiting} waiting"
    if state == "interrupted":
        if worker.session_file is None:
            return "interrupted", "it never started; a restart runs its task in a new chat"
        if not worker.interrupted.ran:
            return "interrupted", f"its chat kept none of its turn; a restart gives it its task again in its chat {worker.session_file.parent}"
        return "interrupted", f"a restart continues it in its chat {worker.session_file.parent}"
    if state != "running":
        return state, ""
    paused = worker.paused
    if paused and worker.held:
        return "paused", "held at its tool boundary; resume lets it carry on"
    if worker.asking:
        return "asking", f"asks: {_one_line(worker.asking, 160)}"
    phase, doing = _turn_phase(worker, now)
    if paused:
        return "pausing", f"pauses after this {phase}" + (f": {doing}" if doing else "")
    return phase, doing


def _turn_phase(worker: Worker, now: float) -> tuple[str, str]:
    context = worker.context
    status = getattr(context, "turn_status", None)
    if status is None:
        return "starting", ""
    if status.retry:
        return "retrying", f"retry {status.retry} of {status.retry_of} in {age(status.retry_at - now)}"
    if status.tool:
        below = waiting_on(worker)
        if below:
            return "waiting", f"on {len(below)} subagent{'s' if len(below) != 1 else ''} ({_named(below)})"
        extra = f" +{status.tool_extra}" if status.tool_extra else ""
        what = _current_call(worker, status.tool)
        return "tool", f"{status.tool}{extra}{' ' + what if what else ''}, {age(now - status.tool_started)}"
    if status.compacting:
        return "compacting", ""
    if status.waiting_since:
        return "model", f"waiting {age(now - status.waiting_since)} for the first byte"
    if status.output_tokens:
        return "model", f"writing, {format_tokens(status.output_tokens)} tokens this turn"
    return "model", ""


def bucket(state: str) -> str:
    return "running" if state in RUNNING_PHASES else state


def node_line(worker: Worker, now: float | None = None) -> str:
    state, doing = activity(worker, now)
    parts = [f"{worker.name} [{state}] {worker.label}" + (" (background)" if worker.job.background and worker.job.depth else "")]
    parts.append("/".join(filter(None, [worker.model, worker.effort])))
    if worker.started is not None:
        parts.append(age(worker.elapsed()))
    own, usage = worker.usage_breakdown()
    if said := tokens(usage):
        below = worker.descendants()
        parts.append(f"{tokens(own)}, with {len(below)} below {said}".removeprefix(", ") if below else said)
    if doing:
        parts.append(doing)
    return " · ".join(part for part in parts if part)


def job_line(job: TaskJob) -> str:
    if job.adopted:
        stuck = sum(worker.state == "interrupted" for worker in job.workers)
        return (f"{job.id} [interrupted] {job.count} × {job.agent_id}, left mid-turn when js was killed, "
                f"{stuck} of {job.count} not restarted")
    if job.running():
        state = "running"
    elif job.cancelled():
        state = "cancelled"
    else:
        state = "finished" + (", read" if job.delivered and job.background else "")
    kind = "background" if job.background else "waited on"
    return (f"{job.id} [{state}] {job.count} × {job.agent_id}, {kind}, {age(job.elapsed())}, "
            f"{job.workers_done} of {job.count} done")


def counts(workers: list[Worker], now: float | None = None) -> str:
    states = [activity(worker, now)[0] for worker in workers]
    by_bucket = Counter(bucket(state) for state in states)
    phases = Counter(state for state in states if state in RUNNING_PHASES)
    parts = []
    for name in STATES:
        if not by_bucket[name]:
            continue
        text = f"{by_bucket[name]} {name}"
        if name == "running" and phases:
            text += " (" + ", ".join(f"{phases[p]} {p}" for p in RUNNING_PHASES if phases[p]) + ")"
        parts.append(text)
    return ", ".join(parts)


def header(jobs: list[TaskJob], now: float | None = None) -> str:
    nodes = [worker for job in jobs for worker in job.nodes()]
    plural = "subagent" if len(nodes) == 1 else "subagents"
    line = f"{len(jobs)} task{'s' if len(jobs) != 1 else ''}, {len(nodes)} {plural}"
    if nodes:
        line += ": " + counts(nodes, now)
    usage = total_usage(jobs)
    if said := tokens(usage):
        line += " · " + said
    return line


def _settled(worker: Worker) -> bool:
    return not worker.running() and not any(w.running() for w in worker.descendants())


def _detail(worker: Worker, indent: str) -> list[str]:
    return [indent + line.replace("\n", "\n" + indent) for line in worker.detail()]


def _subtree(worker: Worker, prefix: str, last: bool, *, expand: bool, detail: bool,
             now: float, out: list[str]) -> None:
    branch, carry = ("└─ ", "   ") if last else ("├─ ", "│  ")
    below = [child for job in list(worker.children) for child in list(job.workers)]
    line = node_line(worker, now)
    if below and not expand and _settled(worker):
        everyone = worker.descendants()
        out.append(f"{prefix}{branch}{line} · {len(everyone)} below, all finished: {counts(everyone, now)}")
        if detail:
            out.extend(_detail(worker, prefix + carry + "   "))
        return
    out.append(f"{prefix}{branch}{line}")
    if detail:
        out.extend(_detail(worker, prefix + carry + ("│  " if below else "   ")))
    for n, child in enumerate(below):
        _subtree(child, prefix + carry, n == len(below) - 1, expand=expand, detail=detail, now=now, out=out)


def tree_lines(jobs: list[TaskJob], *, expand: bool, detail: bool = False,
               now: float | None = None) -> list[str]:
    now = time.monotonic() if now is None else now
    out: list[str] = []
    for job in jobs:
        if not expand and not job.tree_running() and job.workers and not job.adopted:
            nodes = job.nodes()
            out.append(" · ".join(filter(None, (job_line(job), f"{len(nodes)} subagents: {counts(nodes, now)}",
                                                tokens(total_usage([job]))))))
            continue
        out.append(job_line(job))
        workers = list(job.workers)
        for n, worker in enumerate(workers):
            _subtree(worker, "", n == len(workers) - 1, expand=expand, detail=detail, now=now, out=out)
    return out


def listing(jobs: list[TaskJob], *, detail: bool = False) -> str:
    now = time.monotonic()
    return "\n".join([header(jobs, now), *tree_lines(jobs, expand=False, detail=detail, now=now)])


def worker_text(worker: Worker) -> str:
    now = time.monotonic()
    out = [node_line(worker, now), *_detail(worker, "  ")]
    below = [child for job in list(worker.children) for child in list(job.workers)]
    for n, child in enumerate(below):
        _subtree(child, "", n == len(below) - 1, expand=True, detail=False, now=now, out=out)
    return "\n".join(out)


def _some(names: list[str]) -> str:
    more = f" and {len(names) - HANDLES_NAMED} more" if len(names) > HANDLES_NAMED else ""
    return ", ".join(names[:HANDLES_NAMED]) + more


def _named(workers: list[Worker], *, with_state: bool = False) -> str:
    return _some([f"{w.handle} ({w.state})" if with_state else w.handle for w in workers])


def tree_held_line(job: TaskJob) -> str:
    """How full the whole tree ``job`` is in is, under its SUBAGENT_TREE_MAX
    (`subagent_budget`); "" when nothing caps it."""
    root = job.root()
    if root.tree_max <= 0:
        return ""
    return f"the tree holds {len(root.nodes())} of {root.tree_max} subagents (SUBAGENT_TREE_MAX)"


def summary_line(job: TaskJob) -> str:
    nodes = job.nodes()
    below = len(nodes) - len(job.workers)
    line = f"tree: {len(nodes)} subagent{'s' if len(nodes) != 1 else ''}"
    if below:
        starters = _some([f"{w.handle} {len(w.descendants())}" for w in job.workers if w.children])
        line += f" ({below} started by its own: {starters})"
    held = tree_held_line(job)
    if held:
        line += f", {held}"
    line += ": " + counts(nodes)
    off = [w for w in nodes if w.state in ("error", "stopped", "interrupted")]
    if off:
        line += f"; not done: {_named(off, with_state=True)}"
    running = [w for w in nodes if w.running()]
    if running:
        line += f"; still running: {_named(running)}"
    usage = total_usage([job])
    if said := tokens(usage):
        line += " · " + said
    return line


def kill_text(kill: Any, grace: float) -> str:
    target = kill.target
    is_job = isinstance(target, TaskJob)
    name = f"task {target.id}" if is_job else target.handle
    if not kill.stopping:
        if is_job:
            return f"{name} had already finished after {age(target.elapsed())}; nothing to stop. {summary_line(target)}"
        return f"{name} is not running ({target.state}); nothing to stop."
    ended = [w for w in kill.stopping if not w.running()]
    left = kill.remaining()
    lines = [f"killed {name}" + (f" after {age(target.elapsed())}" if is_job else "")
             + (": 1 subagent was running" if len(kill.stopping) == 1
                else f": {len(kill.stopping)} subagents were running")]
    if ended:
        lines.append(f"stopped: {_named(ended)}")
    if left:
        lines.append(f"still ending after {grace:.0f}s: {_named(left)}" if grace else f"still ending: {_named(left)}")
    if kill.finished:
        lines.append(f"already finished: {_named(kill.finished, with_state=True)}")
    if not is_job:
        siblings = [w for w in target.job.workers if w is not target and w.running()]
        if siblings:
            lines.append(f"the rest of task {target.job.id} carries on: {_named(siblings)}")
    return "\n".join(lines)


def pause_text(target: TaskJob | Worker, changed: list[Worker], paused: bool) -> str:
    name = f"task {target.id}" if isinstance(target, TaskJob) else target.handle
    if not changed:
        return f"{name}: nothing running to {'pause' if paused else 'resume'}"
    one = len(changed) == 1
    who = f"{len(changed)} subagent{'' if one else 's'} ({_named(changed)})"
    if paused:
        holds = "it holds at its next tool boundary, giving up its slot" if one else \
            "they hold at their next tool boundary, giving up their slots"
        return f"pausing {name}: {who}; {holds}, until resumed"
    return f"resumed {name}: {who} {'carries' if one else 'carry'} on"
