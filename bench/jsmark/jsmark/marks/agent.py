"""Agent Mark: subagents, with the scripted model, in the js under test's
process.

Each case is a turn of a main agent's conversation (`Conversation.turn`, as
`-p` runs it) whose scripted model calls the task tool with the arguments
the case gives; the workers it starts are scripted
by a ``jsmark:worker`` directive in their task. A case's time is the turn
(the action to its completion or acknowledgement) less the model's time in
it; Start and Nesting time each worker from the turn to its first request,
less the model's time before it.

The actions come from the task tool's schema (``action``'s enum); the
completeness test fails for an action no case fires. The bench raises SUBAGENT_WORKERS_MAX and
SUBAGENT_TREE_MAX to fit 32 workers in a call and the watched ones beside them; the depth cap is js's own, and
the refusal case hits it.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from .. import jsapi, model as model_mod
from ..cases import Case

# Room for the 32 workers one call starts, with the 34 kept running for the
# watching cases at the same time.
SETTINGS = {"SUBAGENT_WORKERS_MAX": "96", "SUBAGENT_TREE_MAX": "64"}
# A task call runs only the agents under subagents/ and must name one, and
# every stock one names a model of its own, which the scripted model is not.
# The bench's workers are these two, put under the home's subagents/: the
# worker answers on the run's model with the shell call each scripted round
# makes; no stock subagent starts subagents, so a nesting worker is the nester.
WORKER_AGENT = "jsmark-worker"
WORKER_MANIFEST = ("description: JS Mark's worker, a subagent on the run's model with a shell.\n"
                   "kind: subagent\ntools:\n  - shell:eager\n")
NESTING_AGENT = "jsmark-nester"
NESTING_MANIFEST = ("description: JS Mark's nesting worker, a subagent with the task tool.\n"
                    "kind: subagent\ntools:\n  - task:eager\n")

FIRST_REQUEST_TIMEOUT_S = 20.0

# Each action and the targets a case fires it at.
TARGETS = {"run": ("task",), "list": ("all",), "poll": ("worker", "task", "subtree"), "wait": ("worker", "task"),
           "send": ("worker", "task", "finished"), "pause": ("worker", "subtree"), "resume": ("worker", "subtree"),
           "kill": ("worker", "task", "subtree")}


def install_workers(agents_dir: Path) -> None:
    """The bench's worker agents under ``agents_dir`` (a home's etc/agents)."""
    for name, manifest, prompt in ((WORKER_AGENT, WORKER_MANIFEST, "You are a worker that does as told.\n"),
                                   (NESTING_AGENT, NESTING_MANIFEST, "You are a worker that delegates as told.\n")):
        directory = agents_dir / "subagents" / name
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "agent.yaml").write_text(manifest, encoding="utf-8")
        (directory / "01-prompt.md").write_text(prompt, encoding="utf-8")


class Agents:
    """The js under test's conversation machinery and the scripted model's log."""

    def __init__(self, work: Path) -> None:
        for name, value in SETTINGS.items():
            os.environ[f"JS_{name}"] = value
        from js import run_assembly, runtime, settings
        from js.config import InvocationSources
        from js.conversation import Conversation
        from js.toolkit import ToolContext, task_jobs

        self.R, self.runtime, self.settings = run_assembly, runtime, settings
        self.Conversation, self.ToolContext, self.jobs = Conversation, ToolContext, task_jobs
        self.work = work
        self.log = Path(os.environ["JSMARK_MODEL_LOG"])
        os.chdir(work)
        from js import paths

        install_workers(paths.global_agents_dir())
        cfg = run_assembly.from_env(None, save_session=True, sources=InvocationSources())
        self.settled = run_assembly.settle_for(run_assembly.PROMPT, cfg, resumed=run_assembly.resume(cfg, None, None))
        self.n = 0
        self.shared: dict = {}
        # One loop for every turn, as a REPL has: the subagents a turn leaves
        # running go on on it.
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, name="jsmark loop", daemon=True).start()

    def on_loop(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result()

    def close(self) -> None:
        if self.shared.get("chat") is not None:
            self.stop_all(self.shared["chat"])
        self.loop.call_soon_threadsafe(self.loop.stop)

    def depth_max(self) -> int:
        return int(self.settings.default_value("SUBAGENT_DEPTH_MAX"))

    def chat(self, registry=None):
        """A main agent's conversation; ``registry`` in place of its agent's
        surface."""
        from js import turn_settings

        ctx = self.ToolContext(cwd=self.work, config=self.settled.config)
        turn_settings.install(ctx, self.settled.config)
        ctx.delivers_task_results = True
        telemetry = jsapi.telemetry()
        chat = self.Conversation(self.settled.config, self.settled.system,
                                 registry=registry or self.settled.registry, context=ctx, telemetry=telemetry,
                                 messages=[])
        chat.jsmark_registry = registry
        return chat

    def turn(self, chat, calls: list[dict] | dict) -> tuple[int, int, str]:
        """A turn whose model makes ``calls``; (start, end, the last tool result)."""
        text = "jsmark:call b64=" + model_mod.encode(calls)
        started = time.monotonic_ns()
        extra = {"tool_registry": chat.jsmark_registry} if getattr(chat, "jsmark_registry", None) else {}
        self.on_loop(chat.turn({"role": "user", "content": text}, **self.settled.turn_kwargs(**extra)))
        ended = time.monotonic_ns()
        results = [m for m in chat.messages if m.get("role") == "tool"]
        return started, ended, str(results[-1].get("content") if results else "")

    def model_ns(self, since: int, until: int) -> int:
        return model_mod.union_ns(model_mod.model_intervals(self.log, since, until))

    def js_ms(self, since: int, until: int) -> float:
        return (until - since - self.model_ns(since, until)) / 1e6

    def first_requests(self, ids: list[str], since: int) -> dict[str, int]:
        """When each worker's first request arrived, waiting for all of them."""
        deadline = time.monotonic() + FIRST_REQUEST_TIMEOUT_S
        found: dict[str, int] = {}
        while time.monotonic() < deadline and len(found) < len(ids):
            for line in self.log.read_text().splitlines():
                row = json.loads(line)
                if row["agent"] in ids and row["agent"] not in found and row["t0"] >= since:
                    found[row["agent"]] = row["t0"]
            time.sleep(0.01)
        return found

    def stop_all(self, chat) -> None:
        owner = chat.context.task_owner

        async def kill() -> list:
            return [self.jobs.kill_tree(job) for job in self.jobs.jobs(owner) if job.running()]

        kills = self.on_loop(kill())
        self.until(lambda: not any(each.remaining() for each in kills), 10)
        self.jobs.forget(owner)

    def until(self, done: Callable[[], bool], timeout: float) -> None:
        """Wait up to ``timeout`` seconds for ``done``: by looking, which the
        js of every commit under test allows."""
        deadline = time.monotonic() + timeout
        while not done() and time.monotonic() < deadline:
            time.sleep(0.0005)

    def wait_all(self, chat, timeout: float = 30) -> None:
        jobs = self.jobs.jobs(chat.context.task_owner)
        self.until(lambda: not any(job.running() for job in jobs), timeout)

    def job_handles(self, chat) -> dict[str, str]:
        """task, worker, subtree and finished handles of the chat's jobs."""
        out: dict[str, str] = {}
        for job in self.jobs.jobs(chat.context.task_owner):
            out.setdefault("task", job.id)
            for worker in job.workers:
                if worker.children:
                    out.setdefault("subtree", worker.handle)
                elif worker.state in ("done", "error", "stopped"):
                    out.setdefault("finished", worker.handle)
                else:
                    out.setdefault("worker", worker.handle)
        return out

    def ids(self, count: int, prefix: str) -> list[str]:
        self.n += 1
        return [f"{prefix}{self.n}x{k}" for k in range(count)]


def worker(wid: str, **opts) -> str:
    return f"jsmark:worker id={wid} " + " ".join(f"{k}={v}" for k, v in opts.items())


def task(tasks: list[str], **more) -> dict:
    """A task call running ``tasks``, on the bench's worker unless ``more`` names another agent."""
    return {"name": "task", "arguments": {"tasks": tasks, "labels": [t.split()[1] for t in tasks],
                                          "agent_id": WORKER_AGENT, **more}}


@dataclass
class AgentCase:
    test: str
    name: str
    sample: Callable[[Agents, dict], tuple[list[float], str]]     # (agents, state) -> (samples, wrong)
    setup: Callable[[Agents, dict], None] | None = None           # once, before the first sample
    samples: int = 5
    covers: dict = field(default_factory=dict)


def _start(count: int, **opts) -> Callable:
    def sample(ax: Agents, state: dict) -> tuple[list[float], str]:
        chat = ax.chat()
        ids = ax.ids(count, "s")
        started, _ended, result = ax.turn(chat, task([worker(i, **opts) for i in ids]))
        try:
            firsts = ax.first_requests(ids, started)
            if len(firsts) < count:
                return [], f"{count - len(firsts)} of {count} workers made no request: {result[:200]!r}"
            return [(t - started - ax.model_ns(started, t)) / 1e6 for t in firsts.values()], ""
        finally:
            ax.stop_all(chat)
    return sample


def _ack(calls: Callable[[Agents, dict], dict], *, needle: str = "", refuse: bool = False,
         after: Callable[[Agents, dict], None] | None = None,
         prepare: Callable[[Agents, dict], None] | None = None) -> Callable:
    """A case timed from its turn's start to its end: one action call."""
    def sample(ax: Agents, state: dict) -> tuple[list[float], str]:
        if prepare is not None:
            prepare(ax, state)
        chat = state.get("chat") or state["shared_chat"]
        started, ended, result = ax.turn(chat, calls(ax, state))
        ms = ax.js_ms(started, ended)
        try:
            if refuse and not result.startswith("ERROR"):
                return [ms], f"not refused: {result[:200]!r}"
            if not refuse and result.startswith("ERROR"):
                tree = [(j.id, [(w.handle, w.state, len(w.children)) for w in j.workers])
                        for j in ax.jobs.jobs(chat.context.task_owner)]
                return [ms], f"refused: {result[:160]!r}; handles {state.get('handles')}, tree {tree}"[:400]
            if needle and needle not in result:
                return [ms], f"result lacks {needle!r}: {result[:200]!r}"
            return [ms], ""
        finally:
            if after is not None:
                after(ax, state)
    return sample


def _running(count: int = 32, nest: bool = True) -> Callable[[Agents, dict], None]:
    """``count`` workers that stay running (each in a minute-long answer),
    and with ``nest`` one more that starts a worker of its own."""
    def setup(ax: Agents, state: dict) -> None:
        chat = state["chat"] = ax.chat()
        tasks = [worker(i, sleep=60) for i in ax.ids(count, "r")]
        ax.turn(chat, task(tasks))
        if nest:
            ax.turn(chat, task([worker(ax.ids(1, "p")[0], nest=1, sleep=60, agent=NESTING_AGENT)],
                               agent_id=NESTING_AGENT))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            handles = ax.job_handles(chat)
            if "worker" in handles and (not nest or "subtree" in handles):
                break
            time.sleep(0.05)
        state["handles"] = ax.job_handles(chat)
    return setup


def _shared(ax: Agents, setup: Callable[[Agents, dict], None]) -> Callable[[Agents, dict], None]:
    """``setup`` made once for every case that names it; the chat it made is
    stopped by `Agents.close`."""
    def made(a: Agents, state: dict) -> None:
        if not a.shared:
            setup(a, a.shared)
        state["handles"] = a.shared["handles"]
        state["shared_chat"] = a.shared["chat"]
    return made


def _act(action: str, target: str, **more) -> Callable[[Agents, dict], dict]:
    def calls(ax: Agents, state: dict) -> dict:
        args = {"action": action, **more}
        if target != "all":
            args["handle"] = state["handles"].get(target, "t1")
        return {"name": "task", "arguments": args}
    return calls


def _fresh_job(count: int = 1, **opts) -> Callable[[Agents, dict], None]:
    """A new job of ``count`` long-running workers for each sample."""
    def prepare(ax: Agents, state: dict) -> None:
        if state.get("chat") is not None:
            ax.stop_all(state["chat"])
        chat = state["chat"] = ax.chat()
        tasks = [worker(i, sleep=60, **opts) for i in ax.ids(count, "k")]
        ax.turn(chat, task(tasks, **({"agent_id": opts["agent"]} if "agent" in opts else {})))
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and "worker" not in ax.job_handles(chat) and "subtree" not in ax.job_handles(chat):
            time.sleep(0.05)
        if "nest" in str(tasks):
            while time.monotonic() < deadline and "subtree" not in ax.job_handles(chat):
                time.sleep(0.05)
        state["handles"] = ax.job_handles(chat)
    return prepare


def _finished(ax: Agents, state: dict) -> None:
    """A chat whose one worker has finished; its handle taken while it ran."""
    chat = state["chat"] = ax.chat()
    ax.turn(chat, task([worker(ax.ids(1, "f")[0])]))
    jobs = ax.jobs.jobs(chat.context.task_owner)
    workers = [w for job in jobs for w in job.workers]
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline and any(w.state not in ("done", "error", "stopped") for w in workers):
        time.sleep(0.02)
    state["handles"] = {"finished": workers[0].handle if workers else "t1"}


def cases_of(ax: Agents) -> list[AgentCase]:
    depth = ax.depth_max()
    out = [
        AgentCase("start", "workers-1", _start(1), covers={"action": "run", "target": "task", "width": 1}),
        AgentCase("start", "workers-8", _start(8), covers={"action": "run", "target": "task", "width": 8}),
        AgentCase("start", "workers-32", _start(32), samples=3, covers={"action": "run", "target": "task", "width": 32}),
        AgentCase("start", "streaming-workers-8", _start(8, chunks=40, rate=200), covers={"width": 8}),
        AgentCase("start", "worker-fails", lambda ax, st: _failing(ax), covers={"worker": "fails"}),
        AgentCase("start", "refused-not-a-list", lambda ax, st: _ack(
            lambda a, s: {"name": "task", "arguments": {"tasks": "jsmark not a list"}}, refuse=True)(
                ax, {"chat": ax.chat()}), covers={"worker": "refused"}),
        AgentCase("start", "unknown-agent-refused", lambda ax, st: _ack(
            lambda a, s: task([worker("x")], agent_id="zz-no-such-agent"), refuse=True)(ax, {"chat": ax.chat()}),
            covers={"worker": "unknown-agent"}),
        AgentCase("start", "agent-outside-subagents-refused", lambda ax, st: _ack(
            lambda a, s: task([worker("x")], agent_id="defaultagent"), refuse=True)(ax, {"chat": ax.chat()}),
            covers={"worker": "outside-subagents"}),
    ]
    # Nesting: to the depth limit, and past it
    out += [
        AgentCase("nesting", f"depth-{depth}", lambda ax, st: _nested(ax, depth - 1), samples=3,
                  covers={"nest": depth}),
        AgentCase("nesting", "past-depth", lambda ax, st: _past_depth(ax, depth), samples=3, covers={"nest": "past"}),
    ]
    # Background: results delivered
    out += [
        AgentCase("background", "result-1", lambda ax, st: _delivered(ax, 1), covers={"action": "wait", "target": "task"}),
        AgentCase("background", "result-8", lambda ax, st: _delivered(ax, 8), samples=3,
                  covers={"action": "wait", "target": "task"}),
        AgentCase("background", "explicit-background", lambda ax, st: _delivered(ax, 2, background=True),
                  covers={"background": True}),
        AgentCase("background", "wait-worker", lambda ax, st: _delivered(ax, 2, on="worker"),
                  covers={"action": "wait", "target": "worker"}),
    ]
    # Watching, with 32 running and a subtree: one set for every case that only looks or steers
    watch = _shared(ax, _running(32))
    out += [
        AgentCase("watching", "list", _ack(_act("list", "all"), needle="t"), setup=watch,
                  covers={"action": "list", "target": "all"}),
        AgentCase("watching", "list-detail", _ack(_act("list", "all", detail=True), needle="t"), setup=watch,
                  covers={"action": "list", "target": "all", "detail": True}),
        AgentCase("watching", "poll-worker", _ack(_act("poll", "worker")), setup=watch,
                  covers={"action": "poll", "target": "worker"}),
        AgentCase("watching", "poll-task", _ack(_act("poll", "task")), setup=watch,
                  covers={"action": "poll", "target": "task"}),
        AgentCase("watching", "poll-subtree", _ack(_act("poll", "subtree")), setup=watch,
                  covers={"action": "poll", "target": "subtree"}),
        # An unknown or expired handle is an unavailable status, not an error:
        # finished trees expire as a matter of course (js.toolkit.subagents).
        AgentCase("watching", "poll-unknown", _ack(lambda a, s: {"name": "task", "arguments": {
            "action": "poll", "handle": "t999"}}, needle="no task status available for t999"), setup=watch,
                  covers={"action": "poll", "target": "none"}),
    ]
    # Steering
    out += [
        AgentCase("steering", "send-worker", _ack(_act("send", "worker", message="jsmark steer")), setup=watch,
                  covers={"action": "send", "target": "worker"}),
        AgentCase("steering", "send-task", _ack(_act("send", "task", message="jsmark steer")), setup=watch,
                  covers={"action": "send", "target": "task"}),
        AgentCase("steering", "send-finished", _ack(_act("send", "finished", message="jsmark again")), setup=_finished,
                  samples=3, covers={"action": "send", "target": "finished"}),
    ]
    # Pausing
    out += [
        AgentCase("pausing", "pause-worker", _ack(_act("pause", "worker"),
                                                  after=lambda a, s: a.turn(s.get("chat") or s["shared_chat"], _act("resume", "worker")(a, s))),
                  setup=watch, covers={"action": "pause", "target": "worker"}),
        AgentCase("pausing", "resume-worker", _ack(_act("resume", "worker"),
                                                   prepare=lambda a, s: a.turn(s.get("chat") or s["shared_chat"], _act("pause", "worker")(a, s))),
                  setup=watch, covers={"action": "resume", "target": "worker"}),
        AgentCase("pausing", "pause-subtree", _ack(_act("pause", "subtree"),
                                                   after=lambda a, s: a.turn(s.get("chat") or s["shared_chat"], _act("resume", "subtree")(a, s))),
                  setup=watch, covers={"action": "pause", "target": "subtree"}),
        AgentCase("pausing", "resume-subtree", _ack(_act("resume", "subtree"),
                                                    prepare=lambda a, s: a.turn(s.get("chat") or s["shared_chat"], _act("pause", "subtree")(a, s))),
                  setup=watch, covers={"action": "resume", "target": "subtree"}),
    ]
    # Stopping: a new job each sample
    out += [
        AgentCase("stopping", "kill-worker", _ack(_act("kill", "worker"), prepare=_fresh_job(2)), samples=3,
                  covers={"action": "kill", "target": "worker"}),
        AgentCase("stopping", "kill-task", _ack(_act("kill", "task"), prepare=_fresh_job(4)), samples=3,
                  covers={"action": "kill", "target": "task"}),
        AgentCase("stopping", "kill-subtree", _ack(_act("kill", "subtree"), prepare=_fresh_job(1, nest=1,
                                                                                           agent=NESTING_AGENT)), samples=3,
                  covers={"action": "kill", "target": "subtree"}),
    ]
    return out


def _failing(ax: Agents) -> tuple[list[float], str]:
    chat = ax.chat()
    ids = ax.ids(1, "e")
    started, _ended, _result = ax.turn(chat, task([worker(ids[0], fail=1)]))
    jobs = ax.jobs.jobs(chat.context.task_owner)
    try:
        ax.until(lambda: not any(job.running() for job in jobs), 30)
        ended = time.monotonic_ns()
        states = [w.state for job in jobs for w in job.workers]
        if "error" not in states:
            return [], f"the failing worker ended {states}"
        return [ax.js_ms(started, ended)], ""
    finally:
        ax.stop_all(chat)


def _nested(ax: Agents, nest: int) -> tuple[list[float], str]:
    """A worker that starts one, ``nest`` deep: the deepest one's first request."""
    chat = ax.chat()
    top = ax.ids(1, "d")[0]
    started, _ended, result = ax.turn(chat, task([worker(top, nest=nest, agent=NESTING_AGENT)],
                                                 agent_id=NESTING_AGENT))
    deepest = top + "".join(f".n{k}" for k in range(nest - 1, -1, -1))
    try:
        found = ax.first_requests([deepest], started)
        if not found:
            return [], f"the worker {nest} deep made no request: {result[:160]!r}"
        t = found[deepest]
        return [(t - started - ax.model_ns(started, t)) / 1e6], ""
    finally:
        ax.stop_all(chat)


def _past_depth(ax: Agents, depth: int) -> tuple[list[float], str]:
    """A chain one deeper than SUBAGENT_DEPTH_MAX: the deepest call is refused
    and the chain still finishes."""
    chat = ax.chat()
    top = ax.ids(1, "q")[0]
    started, _ended, _result = ax.turn(chat, task([worker(top, nest=depth, agent=NESTING_AGENT)],
                                                  agent_id=NESTING_AGENT))
    try:
        ax.wait_all(chat)
        ended = time.monotonic_ns()
        too_deep = top + "".join(f".n{k}" for k in range(depth - 1, -1, -1))
        if _requested(ax, too_deep, started):
            return [], f"a worker {depth + 1} deep ran"
        return [ax.js_ms(started, ended)], ""
    finally:
        ax.stop_all(chat)


def _requested(ax: Agents, wid: str, since: int) -> bool:
    return any(json.loads(line)["agent"] == wid and json.loads(line)["t0"] >= since
               for line in ax.log.read_text().splitlines())


def _delivered(ax: Agents, count: int, *, background: bool | None = None, on: str = "task") -> tuple[list[float], str]:
    """Workers started, then a wait on the task (or a worker) until their
    result is delivered."""
    chat = ax.chat()
    extra = {"background": background} if background is not None else {}
    ax.turn(chat, task([worker(i, rounds=2) for i in ax.ids(count, "b")], **extra))
    handles = ax.job_handles(chat)
    target = handles.get(on) or handles.get("finished") or handles.get("task", "t1")
    try:
        started, ended, result = ax.turn(chat, {"name": "task", "arguments": {"action": "wait", "handle": target,
                                                                            "timeout": 60}})
        if "finished" not in result and "done" not in result and "ok" not in result:
            return [], f"wait gave no result: {result[:200]!r}"
        return [ax.js_ms(started, ended)], ""
    finally:
        ax.stop_all(chat)


def to_case(ax: Agents, case: AgentCase) -> Case:
    state: dict = {}

    def sample() -> tuple[list[float], str]:
        if case.setup is not None and not state.get("ready"):
            case.setup(ax, state)
            state["ready"] = True
        return case.sample(ax, state)

    def finish() -> None:
        if state.get("chat") is not None:
            ax.stop_all(state["chat"])

    # A start's first sample is the first subagent the process ever starts: untimed.
    return Case(f"agent.{case.test}/{case.name}", sample, samples_min=case.samples, samples_max=case.samples,
                warm=case.test == "start", covers=case.covers, finish=finish)


def cases(work: Path) -> list[Case]:
    work.mkdir(parents=True, exist_ok=True)
    ax = Agents(work)
    built = [to_case(ax, case) for case in cases_of(ax)]
    last = built[-1].finish

    def finish_all() -> None:
        if last is not None:
            last()
        ax.close()

    built[-1].finish = finish_all
    return built


def enumerate_surface(built: list[Case]) -> dict:
    from js import paths
    from js.toolkit import registry as R

    reg = R.build_default_registry(paths.agent_roots())
    task_tool = reg.resolve("task")
    actions = task_tool.openai_spec()["function"]["parameters"]["properties"]["action"]["enum"]
    return {"actions": list(actions), "targets": {a: list(TARGETS.get(a, ("task",))) for a in actions}}


def gaps(listing: dict) -> list[str]:
    covers = [c["covers"] for c in listing["cases"]]
    out = []
    for action in listing["actions"]:
        for target in listing["targets"][action]:
            if not any(c.get("action") == action and c.get("target") == target for c in covers):
                out.append(f"task action {action} on a {target}: no case")
    for width in (1, 8, 32):
        if not any(c.get("width") == width for c in covers):
            out.append(f"start {width} workers: no case")
    return out
