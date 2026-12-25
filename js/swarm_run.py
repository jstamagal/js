"""The agents of a swarm on one loop per runner process: ``python -m js.swarm run SPEC.json``.

SPEC = {"root": ROOT, "slots": 0, "processes": 0,
        "agents": [{"name": "kivu", "agent": "troop", "model": "cpa/deepseek-v4.1-flash",
                    "effort": "low", "opener": "You are kivu ...", "session": "troop-1-kivu",
                    "cwd": "/path", "seat_file": "/path/kivu.seat.md", "opts": {"limits.x": "1"},
                    "tools": ["read:eager", "fs_search:eager"]}]}

Each agent is the task tool's child turn made long-lived: its own config, prompt,
session and tool context, the bus tools on its surface, its inbox drained at
every tool boundary, the turn persisted and the compaction trigger run before
every sleep, and the sleep an await on the inbox. ``slots`` caps how many agents
are mid-turn at once; 0 is no cap. ``recruit`` adds an agent to this loop.
An agent's ``tools``, entries as in agent.yaml ``tools:``, is its whole tool
surface with the bus tools added (``[]``: the bus tools alone): no ``models:``
profile, TOOL_PROFILES entry or core entry changes it, it has no MCP servers,
and its subagents run within it. An entry, other than a tag, that matches no
tool ends that agent at start. A recruit and a ``restart`` keep it; absent or
null, the agent's chain is its surface.
An agent's claims, the tasks it took included, are released when its run
ends, however it ends, and when it starts: a task opens again when its holder
is gone, and a revived agent takes its task again.
``processes`` (else SWARM_PROCESSES) spreads the agents over that many runner
processes (`run_sharded`); 0 is one per AGENTS_PER_PROCESS, up to the CPUs.
``jail``, a directory, puts every runner's tools in the jail `js -C` makes
there, and makes it the working directory.
``control``, which `run_sharded` writes into each runner's share, is the file
descriptor of the pipe that runner reads its launcher's lines from.

Two message kinds are the runner's, not the agent's (``swarm.RUNNER_KINDS``):
``cancel`` sent to an agent cancels its current turn, saved as it stands, and
the agent goes on as after any turn (it ends there when it has seen a
``stop``); ``restart`` sent to an agent that has ended starts it again from its
spec, continuing its session, with the message's body as its first message (its
opener when the body is empty). Sent to an agent that is not in that state,
either is dropped.

Events go to stdout as JSON lines, every one carrying ``agent``; ``agent_start``,
``agent_end``, ``turn_cancelled``, ``restart``, ``dropped`` and ``run_end`` are
the runner's own; a runner with ``control`` also writes ``runner_idle``,
``runner_busy`` and ``runner_ready``, which its launcher reads and does not
pass on. What an agent writes to stderr goes to stderr as
``[name] line`` and to ROOT/<name>/stderr (`AgentStderr`). A runner ends
when every agent has stopped or retired; one runner of a sharded run, when
every agent of the swarm, in every runner, has (`run_sharded`). SIGTERM and
SIGINT end it like ^C: every session is persisted and the exit code is 130.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import re
import select
import selectors
import signal
import subprocess
import sys
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TextIO

from . import (
    agent_messages,
    board,
    compaction,
    headless,
    memory,
    messages as msgs,
    model_roles,
    network_display,
    owning_loop,
    paths,
    run_assembly,
    runtime,
    session_store,
    settings as _settings,
    standalone_hooks,
    swarm,
)
from .config import InvocationSources, config_files, from_env
from .conversation import Conversation
from .session_catalog import agent_left, record_session_start
from .toolkit import bus_tools, subagents, task_jobs
from .toolkit.core import ToolContext


@dataclass
class AgentSpec:
    name: str
    opener: str
    agent: str | None = None      # None: the configured default agent, as plain `js -p` resolves it
    model: str | None = None
    effort: str | None = None
    session: str | None = None
    cwd: str = ""
    seat_file: str = ""
    opts: dict[str, Any] = field(default_factory=dict)
    # The agent's whole tool surface, as agent.yaml `tools:` entries; None is
    # its agent's chain.
    tools: tuple[str, ...] | None = None
    # The lock of its seat on the bus, taken before it runs (`Room.take_seat`).
    seat: int | None = None

    @classmethod
    def from_dict(cls, d: dict) -> AgentSpec:
        return cls(
            name=swarm.check_name(str(d.get("name") or "")),
            opener=str(d.get("opener") or ""),
            agent=str(d.get("agent") or "").strip() or None,
            model=str(d["model"]).strip() or None if d.get("model") else None,
            effort=str(d["effort"]).strip() or None if d.get("effort") else None,
            session=str(d["session"]).strip() or None if d.get("session") else None,
            cwd=str(d.get("cwd") or ""),
            seat_file=str(d.get("seat_file") or ""),
            opts={str(k): v for k, v in (d.get("opts") or {}).items()},
            tools=None if d.get("tools") is None else (
                tuple(d["tools"]) if isinstance(d["tools"], list) else d["tools"]),
            seat=d.get("seat"),
        )


# The agent whose task is running: what it writes to stderr is tagged with it.
_AGENT: ContextVar[str | None] = ContextVar("js_swarm_agent", default=None)


class AgentStderr:
    """``sys.stderr`` while the runner runs. A line an agent's task writes
    (a warning, an `on` handler's output, a traceback) goes to the process's
    stderr as ``[name] line`` and is appended to ROOT/<name>/stderr; what no
    agent writes passes through as it is."""

    def __init__(self, real: TextIO, root: Path) -> None:
        self._real, self._root = real, root
        self._partial: dict[str, str] = {}
        self._lock = threading.Lock()
        self.encoding = getattr(real, "encoding", "utf-8")

    def write(self, text: str) -> int:
        name = _AGENT.get()
        if name is None:
            return self._real.write(text)
        with self._lock:
            *lines, self._partial[name] = (self._partial.get(name, "") + text).split("\n")
            self._emit(name, lines)
        return len(text)

    def finish(self, name: str) -> None:
        """Write out a line the agent left unended."""
        with self._lock:
            rest = self._partial.pop(name, "")
            if rest:
                self._emit(name, [rest])

    def _emit(self, name: str, lines: list[str]) -> None:
        if not lines:
            return
        for line in lines:
            self._real.write(f"[{name}] {line}\n")
        with contextlib.suppress(OSError):
            path = self._root / name / "stderr"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", errors="backslashreplace") as f:
                f.write("".join(f"{line}\n" for line in lines))

    def flush(self) -> None:
        self._real.flush()

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        return self._real.fileno()


DELTA_FLUSH_S = 0.05


def _end_signals() -> list[signal.Signals]:
    """The signals that end a runner. A shell's `jswarm … &` has SIGINT
    ignored, and jswarm still ends its runner with it; `nohup` has SIGHUP
    ignored, and means it."""
    nohup = signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    return [signal.SIGINT, signal.SIGTERM] if nohup else [signal.SIGINT, signal.SIGTERM, signal.SIGHUP]


def _hangup(out: TextIO) -> select.epoll | None:
    """What turns readable when the reader of ``out`` goes away; None when
    ``out`` is no pipe, socket or terminal."""
    with contextlib.suppress(AttributeError, OSError, ValueError):
        gone = select.epoll()
        # Error and hangup are reported even with an empty event mask.
        gone.register(out.fileno(), 0)
        return gone
    return None


class AgentEvents(headless.JsonEvents):
    """One agent's events, stamped with its name and sent to the runner."""

    def __init__(self, runner: Runner, agent: str) -> None:
        super().__init__(runner.out)
        self.runner = runner
        self.agent = agent
        self.last_error = ""

    def emit(self, kind: str, **fields: Any) -> None:
        if kind == "error":
            self.last_error = fields["message"]
        super().emit(kind, agent=self.agent, **fields)

    def _write_event(self, kind: str, line: str) -> None:
        self.runner.write_event(kind, line)


def _slots(cfg: Any, spec_slots: Any) -> int:
    if spec_slots is not None:
        return max(0, int(spec_slots))
    settings = getattr(cfg, "settings", {}) or {}
    raw = settings.get("SWARM_ACTIVE_MAX")
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _member_session(spec: AgentSpec, swarm_chat: Path) -> str:
    """The session file of member ``spec``: the chat named by its spec's
    `session`, as given, else by its name, in the swarm run's directory
    ``swarm_chat``; an absolute session path as it is."""
    if spec.session and Path(spec.session).is_absolute():
        return spec.session
    return str(session_store.named(swarm_chat, spec.session or spec.name))


def _agent_config(spec: AgentSpec, *, save_session: bool = True, swarm_chat: Path | None = None) -> Any:
    """The config one agent's run starts from: its opts, its agent, its
    directory and its session, a chat in the swarm run's directory
    ``swarm_chat``. ``save_session`` off makes no session file."""
    extras = tuple(f"{k}={v}" for k, v in spec.opts.items())
    cwd = Path(spec.cwd).expanduser() if spec.cwd else Path.cwd()
    session = _member_session(spec, swarm_chat) if save_session and swarm_chat is not None else spec.session
    return from_env(save_session=save_session, sources=InvocationSources(extras=extras), agent_id=spec.agent,
                    session=session, cwd=cwd, sessions_dir=swarm_chat)


def _configure(spec: AgentSpec, swarm_chat: Path | None = None) -> run_assembly.SettledRun:
    """The settled run of one agent: the bus tools on its surface and its
    seat file after its system prompt."""
    cfg = _agent_config(spec, swarm_chat=swarm_chat)
    if spec.effort is not None:
        # The spec's own effort is set for this run like a flag; agent.yaml's
        # effort is then left out of the agent layer.
        effort, error = run_assembly.check_effort(spec.effort)
        if error:
            raise ValueError(error)
        cfg = replace(cfg, layer_flag={**(cfg.layer_flag or {}), "EFFORT": effort})
    try:
        settled = run_assembly.settle(cfg, model=spec.model, source="swarm", agent_reasoning=spec.effort is None, tools=spec.tools)
    except run_assembly.RunNotSettled as exc:
        raise exc.cause from None
    system = settled.system
    if spec.seat_file:
        system = system.rstrip() + "\n\n" + Path(spec.seat_file).expanduser().read_text(encoding="utf-8")
    return replace(settled, system=system, registry=bus_tools.with_bus_tools(settled.registry).with_public_aliases(
        settled.prompt_spec.tool_aliases, strict=True,
    ))


# The file in a bus's ROOT naming the swarm run's directory in the sessions.
SWARM_CHAT_FILE = ".swarm-chat"


def swarm_chat(root: Path) -> Path:
    """The directory of the swarm run on the bus ``root``: the one its
    `SWARM_CHAT_FILE` names, else a new one of kind `swarm` in the project's
    directory, recorded there. Every runner of the bus takes the same one."""
    with _recruiting(root):
        pointer = root / SWARM_CHAT_FILE
        with contextlib.suppress(OSError):
            named = Path(pointer.read_text(encoding="utf-8").strip())
            if named.is_absolute() and named.is_dir():
                return named
        chat = session_store.claim_dir(session_store.project_folder(Path.cwd()), "swarm")
        pointer.write_text(f"{chat}\n", encoding="utf-8")
        return chat


@contextlib.contextmanager
def _recruiting(root: Path):
    """Hold the bus's recruit lock: one recruit at a time over every runner
    process and tool thread on ``root``."""
    root.mkdir(parents=True, exist_ok=True)
    with open(root / ".recruit.lock", "a", encoding="utf-8") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        yield


class Runner:
    """``control``, the read end of a pipe from `run_sharded`, makes this one
    runner of several: with no agent left it reports ``runner_idle`` and
    waits, still taking ``restart``, until told to finish (`heard`), its
    launcher is gone (end of file) or it is signalled."""

    def __init__(self, root: Path, specs: list[AgentSpec], slots: int | None, out: TextIO, *, configure=None,
                 control: int | None = None) -> None:
        self.configure = configure
        # The swarm run's directory in the sessions, taken at the first start.
        self.chat: Path | None = None
        self.control = control
        self.unread = ""
        self.orphaned = False
        # Set when the idle runner has something to look at: an agent added,
        # a finish, its launcher gone, a signal.
        self.wake = asyncio.Event()
        self.root = root
        self.room = swarm.Room(root)
        self.specs = specs
        self.spec_slots = slots
        self.out = out
        self.delta_flush: asyncio.TimerHandle | None = None
        self.output_closed = False
        self.tasks: dict[str, asyncio.Task] = {}
        # Each agent's turn in flight, which `cancel` cancels.
        self.turns: dict[str, asyncio.Task] = {}
        # The turns a `cancel` ended: only those end alone.
        self.cancelled: set[asyncio.Task] = set()
        # Each agent's spec as first given, and, once it has ended, the spec a
        # `restart` runs: the same, on the session it used.
        self.originals: dict[str, AgentSpec] = {}
        self.ended: dict[str, AgentSpec] = {}
        self.inboxes: dict[str, swarm.Inbox] = {}
        # The jsrc lines whose `on` handler could not register, reported once
        # for the run however many agents read them.
        self.reported_hooks: set = set()
        self.gate: Any = None
        self.code = 0

    def write_event(self, kind: str, line: str) -> None:
        if self.output_closed:
            return
        try:
            self.out.write(line)
        except (BrokenPipeError, ValueError):
            self.disconnect_output()
            return
        if kind not in {"text", "reasoning"}:
            self.flush_events()
        elif self.delta_flush is None:
            self.delta_flush = asyncio.get_running_loop().call_later(DELTA_FLUSH_S, self.flush_events)

    def flush_events(self) -> None:
        if self.delta_flush is not None:
            self.delta_flush.cancel()
            self.delta_flush = None
        if not self.output_closed:
            try:
                self.out.flush()
            except (BrokenPipeError, ValueError):
                self.disconnect_output()

    def disconnect_output(self) -> None:
        self.output_closed = True
        self.cancel_all()

    async def run(self) -> int:
        loop = asyncio.get_running_loop()
        for sig in _end_signals():
            with contextlib.suppress(NotImplementedError, RuntimeError):
                loop.add_signal_handler(sig, self.cancel_all)
        if self.control is not None:
            os.set_inheritable(self.control, False)
            loop.add_reader(self.control, self.heard)
        hangup = _hangup(self.out) if self.control is None else None
        if hangup is not None:
            def gone() -> None:
                loop.remove_reader(hangup)
                self.disconnect_output()

            loop.add_reader(hangup, gone)
        for spec in self.specs:
            if spec.seat is not None:
                os.set_inheritable(spec.seat, False)
            self.add(spec)
        watcher = loop.create_task(self.watch(), name="swarm:runner")
        stderr, sys.stderr = sys.stderr, AgentStderr(sys.stderr, self.root)
        runner_events = AgentEvents(self, "")
        try:
            while True:
                while self.tasks:
                    await asyncio.gather(*list(self.tasks.values()), return_exceptions=True)
                    for name in [n for n, t in self.tasks.items() if t.done()]:
                        self.tasks.pop(name, None)
                if self.control is None or self.orphaned or self.code == 130:
                    break
                self.wake = asyncio.Event()
                runner_events.emit("runner_idle")
                await self.wake.wait()
                if not self.tasks:
                    break
                runner_events.emit("runner_busy")
        finally:
            watcher.cancel()
            if self.control is not None:
                loop.remove_reader(self.control)
                with contextlib.suppress(OSError):
                    os.close(self.control)
            if hangup is not None:
                loop.remove_reader(hangup)
                hangup.close()
            sys.stderr = stderr
        runner_events.emit("run_end", agents=[s.name for s in self.specs], exit_code=self.code)
        return self.code

    def add(self, spec: AgentSpec) -> asyncio.Task:
        self.originals.setdefault(spec.name, spec)
        self.ended.pop(spec.name, None)
        self.inboxes.setdefault(spec.name, swarm.Inbox(self.room, spec.name))
        task = asyncio.get_running_loop().create_task(self.run_agent(spec), name=f"swarm:{spec.name}")
        self.tasks[spec.name] = task
        self.wake.set()
        return task

    async def watch(self) -> None:
        while True:
            self.sweep()
            await swarm.next_look()

    def sweep(self) -> None:
        """Act on the runner's message kinds waiting for its agents."""
        for name, inbox in list(self.inboxes.items()):
            for msg in inbox.take(swarm.RUNNER_KINDS):
                try:
                    self.act(name, msg)
                except Exception as exc:  # noqa: BLE001 - one bad message does not stop the watch
                    AgentEvents(self, name).emit(
                        "error", message=f"{type(exc).__name__}: {exc}", retryable=False)

    def heard(self) -> None:
        """Read the launcher's control lines. ``query N`` sweeps the inboxes
        and, when that leaves the runner with no agent, answers
        ``runner_ready`` for round N; ``finish`` ends a runner with no agent
        and is ignored by one that has any. End of file is the launcher gone."""
        try:
            data = os.read(self.control, 4096)
        except OSError:
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(self.control)
            self.orphaned = True
            self.wake.set()
            return
        *lines, self.unread = (self.unread + data.decode("utf-8", "replace")).split("\n")
        for line in lines:
            word, _, arg = line.partition(" ")
            if word == "query":
                self.sweep()
                if not self.tasks:
                    AgentEvents(self, "").emit("runner_ready", round=arg)
            elif word == "finish" and not self.tasks:
                self.wake.set()

    def act(self, name: str, msg: swarm.Msg) -> None:
        events = AgentEvents(self, name)
        turn = self.turns.get(name)
        if msg.kind == swarm.CANCEL and turn is not None and not turn.done():
            self.cancelled.add(turn)
            turn.cancel()
            return
        if msg.kind == swarm.RESTART and name in self.ended:
            spec = self.ended[name]
            events.emit("restart", seq=msg.seq, sender=msg.sender)
            if self.room.by_hand(msg):
                model_roles.limited.clear()
            self.add(replace(spec, opener=msg.body or spec.opener))
            return
        events.emit("dropped", seq=msg.seq, message_kind=msg.kind, sender=msg.sender)

    async def turn(self, name: str, events: AgentEvents, turn: Any) -> None:
        """Run one turn as a task of its own, which `cancel` can end alone."""
        task = asyncio.ensure_future(turn)
        self.turns[name] = task
        try:
            await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if task not in self.cancelled or (current is not None and current.cancelling()):
                raise
            events.emit("turn_cancelled")
        finally:
            self.turns.pop(name, None)
            self.cancelled.discard(task)

    def cancel_all(self) -> None:
        self.code = 130
        for task in self.tasks.values():
            # A second ^C would break off how the first one ends its turn.
            if not task.cancelling():
                task.cancel()
        self.wake.set()

    def recruiter(self, parent: AgentSpec, agent: swarm.Agent):
        """What `recruit` calls on this runner, from a tool thread: a sibling
        coroutine with the parent's shape, scheduled onto the loop."""
        loop = asyncio.get_running_loop()

        def recruit(name: str, opener: str) -> None:
            swarm.check_name(name)
            room = self.room
            # The cap is checked, the seat taken and the marker written under
            # the bus's recruit lock, which every runner on the bus takes.
            with _recruiting(self.root):
                # A marker with no agent behind it is a runner killed as it recruited.
                recruited = [p.name for p in self.root.iterdir()
                             if (p / "spawned").is_file() and (room.had_agent(p.name) or room.present(p.name))]
                if name in recruited:
                    raise ValueError(f"{name} is already on the bus")
                maximum = int(_settings.live_value("SWARM_SPAWN_MAX"))
                if len(recruited) >= maximum:
                    raise ValueError(f"this bus already has {len(recruited)} recruited agents; the cap is {maximum}")
                # The seat file says who its parent is.
                child = replace(parent, name=name, opener=opener, seat_file="", seat=room.take_seat(name),
                                session=f"{parent.session}-{name}" if parent.session else None)
                (self.root / name / "spawned").write_text(
                    json.dumps({"by": agent.name, "pid": os.getpid(), "inproc": True}), encoding="utf-8")
            self.specs.append(child)
            loop.call_soon_threadsafe(self.add, child)
        return recruit

    async def run_agent(self, spec: AgentSpec) -> None:
        _AGENT.set(spec.name)
        events = AgentEvents(self, spec.name)
        reason = "stopped"
        chat = agent = None
        context = ToolContext(cwd=Path(spec.cwd).expanduser() if spec.cwd else Path.cwd())
        context.net_label = spec.name
        # The agent's session is its own while it runs a turn or sleeps on it,
        # as a subagent's is: a second runner on it fails instead of writing.
        held = contextlib.ExitStack()
        try:
            agent = swarm.Agent(self.root / spec.name, spec.seat)
            # The subagents it starts sit on this bus too, as <name>.t1.2, and
            # the bus is echoed to the board log with every other board.
            agent.prefix = f"{spec.name}."
            log = board.log_file()
            log.parent.mkdir(parents=True, exist_ok=True)
            agent.room.set_echo(log)
            # What a holder of this name left held when its runner was killed.
            agent.room.release_all(spec.name)
            agent.recruiter = self.recruiter(spec, agent)
            context.seat = agent
            # A question from a subagent it waits on ends the wait, as in a subagent.
            context.stops.message_waits = lambda: board.urgent(agent)
            if self.configure is None:
                if self.chat is None:
                    self.chat = swarm_chat(self.root)
                settled = _configure(spec, self.chat)
            else:
                settled = self.configure(spec)
            cfg, system = settled.config, settled.system
            if spec.tools is not None:
                # Every turn on this context, and every subagent it starts,
                # runs within this surface.
                context.tool_ceiling = frozenset(settled.registry.by_name)
            held.enter_context(subagents.worker_session(Path(cfg.session_file)))
            if self.gate is None:
                slots = _slots(cfg, self.spec_slots)
                self.gate = asyncio.Semaphore(slots) if slots > 0 else contextlib.nullcontext()
            telemetry = runtime.Telemetry(session_file=cfg.session_file)

            async def gated(*args: Any, **kwargs: Any) -> None:
                async with self.gate:
                    await runtime.run_turn_async(*args, **kwargs)

            if Path(cfg.session_file) != Path(os.devnull):
                # A runner that resumes the agent's chat sends the prompt it started with.
                file, source = Path(cfg.session_file), settled.prompt_spec.source
                if (left := agent_left(file, cfg.agent_id)) is not None:
                    memory.hand_over(file, [], left, memory.agent_marks(
                        cfg.agent_id, memory.config_stamp(cfg), system, source))
                system = subagents.kept_system_prompt(file, system, source)
            chat = Conversation(cfg, system, registry=settled.registry, context=context, telemetry=telemetry,
                                on_notice=lambda _notice: None, run_turn=gated)
            if not chat.messages and Path(cfg.session_file) != Path(os.devnull):
                record_session_start(cfg.session_file, cwd=context.cwd, agent=cfg.agent_id, model=cfg.model,
                                     provider=cfg.provider_id, mode="swarm")
            # The jsrc `on` handlers whose command stands alone, as `-p` runs
            # them: an `on tool_call` guard vets this agent's calls, and what
            # a handler prints goes to stderr, never to the event stream.
            hooks = standalone_hooks.table(
                cfg, config_files(Path(getattr(cfg, "project_dir", None) or context.cwd)),
                reported=self.reported_hooks)

            def steer() -> dict | None:
                return subagents.came([agent.steer()], subagents.task_notes(context), steered=True)

            turn_kwargs = settled.turn_kwargs(suppress_output=True, trace=False, steer=steer,
                                              event_sink=events.runtime_event, event_hooks=hooks)
            events.emit("agent_start", model=cfg.model, provider=cfg.provider_id, session=str(cfg.session_file),
                        cwd=str(context.cwd))
            await agent_messages.initialize(cfg, settled.prompt_spec, chat.messages, telemetry, system=system,
                                            tool_context=context, checkpoint=chat.save, run_turn=gated, **turn_kwargs)
            await self.turn(spec.name, events, chat.turn({"role": "user", "content": spec.opener}, **turn_kwargs))
            while not agent.stop_seen:
                with contextlib.suppress(Exception):
                    await chat.maybe_compact(emit=compaction.printing())
                events.emit("sleep")
                landed = await agent.sleep_async(
                    lambda: [not job.running() for job in task_jobs.outstanding(context.task_owner)])
                results = subagents.task_notes(context)
                events.emit("wake", count=len(landed), seqs=[m.seq for m in landed if m.seq],
                            kinds=sorted({m.kind for m in landed}))
                if landed and all(m.kind == swarm.STOP for m in landed):
                    break
                woken = subagents.came([agent.wake_message(landed) if landed else None], results)
                await self.turn(spec.name, events, chat.turn(woken, **turn_kwargs))
            reason = "retired" if agent.retired else "stopped"
        except asyncio.CancelledError:
            reason = "cancelled"
        except Exception as exc:  # noqa: BLE001 - one agent's failure ends that agent, not the swarm
            reason = "error"
            if self.code == 0:
                self.code = 1
            said = msgs.words_of(network_display.error_text(exc))
            if said != events.last_error:  # a turn that failed on its model said so
                events.emit("error", message=said, retryable=False)
        finally:
            if agent is not None:
                with contextlib.suppress(OSError):
                    self.room.release_all(spec.name)
                agent.vacate()
            original = replace(self.originals[spec.name], seat=None)
            session = chat.cfg.session_file if chat is not None else None
            self.ended[spec.name] = replace(original, session=str(session)) if (
                session is not None and Path(session) != Path(os.devnull)) else original
            if chat is not None:
                with contextlib.suppress(Exception):
                    chat.save()
            held.close()
            subagents.close_child_tools(context)
            with contextlib.suppress(asyncio.CancelledError):
                # Nobody is left to read what its subagents would answer.
                await task_jobs.stop_all(context.task_owner)
            if isinstance(sys.stderr, AgentStderr):
                sys.stderr.finish(spec.name)
            events.emit("agent_end", reason=reason)


def _read_spec(path: str | os.PathLike[str]) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _bus_and_agents(raw: dict) -> tuple[Path, list[AgentSpec]]:
    """The bus directory and the agents a spec names; a ValueError for a spec
    that cannot run."""
    root = Path(str(raw.get("root") or "")).expanduser()
    if not str(raw.get("root") or ""):
        raise ValueError(msgs.SWARM_RUN_THE_SPEC_NEEDS_A_ROOT_THE_BUS.format())
    agents = [AgentSpec.from_dict(d) for d in raw.get("agents") or []]
    if not agents:
        raise ValueError(msgs.SWARM_RUN_THE_SPEC_NAMES_NO_AGENTS.format())
    names = [a.name for a in agents]
    if len(set(names)) != len(names):
        raise ValueError(msgs.SWARM_RUN_AGENT_NAMES_REPEAT.format(value=', '.join(n for n in names if names.count(n) > 1)))
    return root, agents


def run(path: str | os.PathLike[str], out: TextIO | None = None, *, configure=None, slots: int | None = None) -> int:
    raw = _read_spec(path)
    root, agents = _bus_and_agents(raw)
    control, spec_slots = raw.get("control"), raw.get("slots")
    if slots is None and spec_slots is not None:
        slots = int(spec_slots)
    runner = Runner(root, agents, slots, out or sys.stdout, configure=configure,
                    control=None if control is None else int(control))
    return owning_loop.run_owning_loop(runner.run())


# Agents per runner process when SWARM_PROCESSES is 0.
AGENTS_PER_PROCESS = 16


def processes_for(agents: int, setting: Any, slots: int = 0) -> int:
    """How many runner processes a swarm of ``agents`` is spread over:
    SWARM_PROCESSES, or with 0 one per AGENTS_PER_PROCESS agents up to a
    process per CPU; never more than one per agent, nor than ``slots`` when
    the swarm has a cap, so each process holds a slot of it."""
    try:
        wanted = max(0, int(setting))
    except (TypeError, ValueError):
        wanted = 0
    if wanted == 0:
        wanted = min(os.cpu_count() or 1, -(-agents // AGENTS_PER_PROCESS))
    if slots > 0:
        wanted = min(wanted, slots)
    return max(1, min(agents, wanted))


# Seconds a runner whose launch is abandoned has to end before it is killed.
RUNNER_END_WAIT = 5.0


def _first_agent_slots(raw: dict) -> int:
    """The cap a spec with no ``slots`` runs under: SWARM_ACTIVE_MAX in its
    first agent's config, which is the cap one runner takes; the live
    setting when that config cannot be read. Settling a run leaves that
    setting as the config has it, so the agent's prompt is not loaded here."""
    try:
        # Without its session: one the run has yet to make is not there to read.
        first = replace(AgentSpec.from_dict((raw.get("agents") or [{}])[0]), session=None)
        return _slots(_agent_config(first, save_session=False), None)
    except Exception:  # noqa: BLE001 - the agent's own runner reports what is wrong with it
        return _slots(None, _settings.live_value("SWARM_ACTIVE_MAX") or 0)


def _shard_specs(raw: dict, count: int) -> list[dict]:
    """The spec split into ``count`` specs that each run in one process:
    the agents dealt out in turn, and a ``slots`` cap dealt out the same way."""
    agents = list(raw.get("agents") or [])
    slots = int(raw.get("slots") or 0)
    specs = []
    for i in range(count):
        spec = {**raw, "agents": agents[i::count], "processes": 1}
        if slots > 0:
            spec["slots"] = slots // count + (1 if i < slots % count else 0)
        specs.append(spec)
    return specs


# The events of a runner started by `run_sharded` that its launcher reads.
# The rest pass through unread.
_READ = re.compile(rb'"(?:run_end|agent_start|runner_idle|runner_busy|runner_ready)"')


@dataclass(eq=False)
class _Share:
    """One runner of a sharded run, as its launcher sees it."""

    process: subprocess.Popen
    control: int                  # the write end of its control pipe
    spec: Path
    unread: bytes = b""           # a line it is still writing
    started: list[str] = field(default_factory=list)
    # busy; idle: it has no agent left; asked: to sweep its inboxes; ready: still none.
    state: str = "busy"


class _Launcher:
    """The runners of one sharded run, read on one loop until each has closed its stdout."""

    def __init__(self, room: swarm.Room, out: TextIO) -> None:
        self.room, self.out = room, out
        self.shares: list[_Share] = []
        self.live: list[_Share] = []
        self.round = 0
        # Set once the runners are being ended: when those still up are killed.
        self.kill_at: float | None = None

    def start(self, spec: dict, path: Path) -> None:
        read, write = os.pipe()
        try:
            path.write_text(json.dumps({**spec, "control": read}), encoding="utf-8")
            process = subprocess.Popen([sys.executable, "-P", "-m", "js.swarm", "run", str(path)], stdout=subprocess.PIPE,
                                       pass_fds=(read, *(agent["seat"] for agent in spec["agents"])))
        except BaseException:
            os.close(write)
            path.unlink(missing_ok=True)
            raise
        finally:
            os.close(read)
        share = _Share(process, write, path)
        self.shares.append(share)
        self.live.append(share)

    def signal(self, signum: int, _frame: Any = None) -> None:
        for share in self.live:
            with contextlib.suppress(OSError):
                share.process.send_signal(signum)

    def end(self) -> None:
        """Terminate the runners; one still running RUNNER_END_WAIT later is killed."""
        if self.kill_at is None:
            self.kill_at = time.monotonic() + RUNNER_END_WAIT
            self.signal(signal.SIGTERM)

    def relay(self) -> list[int]:
        """Pass the runners' events on until all have ended. Returns their exit codes."""
        with selectors.DefaultSelector() as watched:
            for share in self.live:
                watched.register(share.process.stdout, selectors.EVENT_READ, share)
            hangup = _hangup(self.out)
            if hangup is not None:
                watched.register(hangup, selectors.EVENT_READ)
            while self.live:
                for key, _ in watched.select(None if self.kill_at is None else self.kill_at - time.monotonic()):
                    share = key.data
                    if share is None:
                        watched.unregister(hangup)
                        self.end()
                        continue
                    data = os.read(key.fd, 1 << 16)
                    whole, newline, rest = (share.unread + data).rpartition(b"\n")
                    share.unread = rest
                    self.passed_on(share, whole + newline)
                    if not data:
                        watched.unregister(key.fileobj)
                        self.passed_on(share, rest)
                        self.over(share)
                if self.kill_at is not None and time.monotonic() >= self.kill_at:
                    self.signal(signal.SIGKILL)
                    for share in list(self.live):
                        self.over(share)
            if hangup is not None:
                hangup.close()
        return [share.process.wait() for share in self.shares]

    def passed_on(self, share: _Share, lines: bytes) -> None:
        if _READ.search(lines):
            lines = b"".join(line for line in lines.splitlines(keepends=True) if not self.read(share, line))
        if lines and self.kill_at is None:
            try:
                self.out.write(lines.decode("utf-8", "replace"))
                self.out.flush()
            except (OSError, ValueError):
                self.end()

    def read(self, share: _Share, line: bytes) -> bool:
        """Take in what a runner says about itself; whether the line is for its launcher alone."""
        event = None
        with contextlib.suppress(ValueError):
            event = json.loads(line)
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "agent_start":
            share.started.append(str(event.get("agent")))
        elif kind == "runner_busy":
            # The round is off: once this runner is idle again there is a new one.
            for other in self.live:
                other.state = "busy" if other is share or other.state == "busy" else "idle"
        elif kind == "runner_idle":
            share.state = "idle"
            self.settle()
        elif kind == "runner_ready" and share.state == "asked" and str(event.get("round")) == str(self.round):
            share.state = "ready"
            self.settle()
        return kind == "run_end" or str(kind).startswith("runner_")

    def settle(self) -> None:
        """Once every runner still up has no agent, ask each to sweep; once
        each has answered ready, tell them all to finish."""
        states = {share.state for share in self.live}
        if states == {"idle"}:
            self.round += 1
            line = f"query {self.round}\n"
        elif states == {"ready"}:
            line = "finish\n"
        else:
            return
        for share in self.live:
            if states == {"idle"}:
                share.state = "asked"
            with contextlib.suppress(OSError):
                os.write(share.control, line.encode())

    def over(self, share: _Share) -> None:
        self.live.remove(share)
        share.process.stdout.close()
        os.close(share.control)
        share.spec.unlink(missing_ok=True)
        # A runner that was killed left its agents' claims held.
        for name in dict.fromkeys(share.started):
            with contextlib.suppress(OSError, ValueError):
                self.room.release_all(name)
        self.settle()


def run_sharded(path: str | os.PathLike[str], count: int, out: TextIO | None = None, *,
                raw: dict | None = None) -> int:
    """Run the spec's agents over ``count`` runner processes, each one
    ``python -m js.swarm run`` on its share. Their events come out on this
    process's stdout as they are written, and one ``run_end`` for the whole
    swarm; their stderr is this process's. SIGINT, SIGTERM and SIGHUP go to
    every runner. The exit code is 130 when any runner was interrupted, else the
    highest a runner returned. ``raw`` is the spec to split; None reads it
    from ``path``.

    Every spec agent has its seat on the bus before any runner starts: the
    launcher takes each one's lock and the runner inherits it. Each runner
    reads a control pipe (`Runner.heard`): a runner with no agent left
    stays up, so another runner's agent can restart one of its agents, and
    once every runner has none, a round asks each to sweep its inboxes and
    the runners are told to finish when every one answers ready. When
    stdout can no longer be written, the runners are ended and the run ends
    with no ``run_end``."""
    out = out or sys.stdout
    if raw is None:
        raw = _read_spec(path)
    root, agents = _bus_and_agents(raw)
    shards = root / ".runners"
    shards.mkdir(parents=True, exist_ok=True)
    launcher = _Launcher(swarm.Room(root), out)
    seats: list[int] = []
    try:
        for agent in agents:
            seats.append(launcher.room.take_seat(agent.name))
        seated = [{**agent, "seat": seat} for agent, seat in zip(raw["agents"], seats, strict=True)]
        for i, spec in enumerate(_shard_specs({**raw, "agents": seated}, count)):
            launcher.start(spec, shards / f"{os.getpid()}-{i}.json")
    except BaseException:
        # A runner that could not start ends the ones already started.
        launcher.end()
        launcher.relay()
        raise
    finally:
        for seat in seats:
            os.close(seat)
    previous = {sig: signal.signal(sig, launcher.signal) for sig in _end_signals()}
    try:
        codes = launcher.relay()
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    code = 130 if 130 in codes or any(c < 0 for c in codes) else max(codes)
    if launcher.kill_at is None:
        # The spec's agents and every one a runner started besides (a recruit).
        names = [agent.name for agent in agents] + [name for share in launcher.shares for name in share.started]
        with contextlib.suppress(OSError, ValueError):
            headless.JsonEvents(out).emit("run_end", agent="", agents=list(dict.fromkeys(names)), exit_code=code)
    return code


def main(path: str) -> int:
    try:
        paths.configure_home()
        raw = _read_spec(path)
        if raw.get("jail"):
            # The jail is process-wide: each runner of a sharded run enters
            # it here, from the share it is given.
            from .cli import enter_run_directory

            path = os.path.abspath(path)
            code = enter_run_directory(str(raw["jail"]))
            if code is not None:
                return code
        agents = len(raw.get("agents") or [])
        processes = raw["processes"] if "processes" in raw else _settings.live_value("SWARM_PROCESSES")
        slots = raw.get("slots")
        # Resolve the cap before any runner tries to start its agents.
        slots = _first_agent_slots(raw) if slots is None else int(slots)
        count = processes_for(agents, processes, slots)
        if count > 1:
            return run_sharded(path, count, raw={**raw, "slots": slots})
        return run(path, slots=slots)
    except (OSError, ValueError) as exc:
        print(msgs.SWARM_RUN_FAILED.format(exc=exc), file=sys.stderr)
        return 2
