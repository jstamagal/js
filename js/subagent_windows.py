"""Subagent windows on the REPL screen.

Each subagent launched from the async REPL gets the next free window
(`screen.Windows`, up to `WINDOW_MAX` open). With that many open, the window
whose agent ended longest ago gives up its place, unless it is on screen or
named: a running agent's window is never taken.

A window whose agent has ended closes by itself as `WINDOW_CLOSE` says
(`settle`): ended, once it is off screen; seen, once its output has also
been on screen; never, only by hand. A named window stays. A closed window
with a conversation in it is kept, its scrollback and its session with it,
up to `WINDOW_MAX` of them, newest first: `/window reopen` opens it again
and a line typed there goes on with its agent. `/window new` opens one
with no subagent yet: the first line typed there launches its agent as a
subagent of the main conversation, in that window. A window shows everything
it streams: its launch and end lines, its answer, reasoning and tool
exchanges. A line typed in the window reaches the subagent: while it runs,
the line is queued and delivered as a user message at its next tool boundary
(the runtime's ``steer``); once it has finished, the line runs it again on
its own chat, with its own agent, model, effort and tools, as the task tool's
send does (`subagents.start_typed`): a run in the task tree, with a handle of
its own, that waits for a slot like any other. The result its task returned
to the parent stands, and the parent is not told.

One chat has one window: a run that goes on with a chat, whoever started it,
shows in the window the chat already has, a closed one opened again.

Each window knows what launched its agent: the main conversation, or the
subagent whose turn called the task tool, found through `_running_in`, which
a subagent's run sets in its own context. `rows` gives the windows as that
tree for `/window list`.

A subagent's run (`subagents._run_one_task_async`) calls `window_opener` (set here for the REPL's tasks) with the subagent_start
fields; the `SubagentWindow` it gets back supplies the child's telemetry, its
steer, and where its prints land.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import os
import threading
import time
import weakref
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from . import (
    agents_view,
    compaction,
    console,
    fset,
    login_defaults,
    messages as msgs,
    model_roles,
    network_display,
    output,
    providers,
    run_assembly,
    runtime,
    screen,
    screen_scrollback,
    status_bar,
)
from .config import Config, apply_route, route_of
from .conversation import Conversation, compact_and_say, rewind, say_rewound
from .routing import Ask, ModelRoute
from .session_catalog import record_model_switch
from .toolkit import subagents, task_jobs, task_tree

# What a window's run ended as: subagent_end's outcomes.
OK, ERROR, CANCELLED = "ok", "error", "cancelled"
_OUTCOMES = {"done": OK, "error": ERROR, "stopped": CANCELLED}


class _Launched:
    """A subagent launched from the REPL: what it is called and what launched
    it. Its parent is held weakly, so a closed window is let go."""

    def __init__(self, who: str, parent: _Launched | None) -> None:
        self._who = who
        self._parent = weakref.ref(parent) if parent is not None else None
        # What the parent was called, for once it has been let go.
        self.parent_who = parent.who() if parent is not None else ""

    def who(self) -> str:
        return self._who

    @property
    def parent(self) -> _Launched | None:
        return self._parent() if self._parent is not None else None


def _who(launch: dict, agent: str = "") -> str:
    """A launched subagent's name as its subagent lines give it: its handle
    in the task tree and the run's path (`task_jobs.agent_name`), and the
    ``agent`` it is now when that is another."""
    return task_jobs.agent_name(launch.get("handle", ""), launch.get("path") or launch["agent"],
                                agent if agent != launch["agent"] else "")


# The subagent whose run this context is: a window's, or one that ran
# without a window. None in the main conversation.
_running_in: ContextVar[_Launched | None] = ContextVar("js_subagent_window_running_in", default=None)


class SubagentWindow(_Launched):
    """One subagent's window and the conversation typed into it."""

    def __init__(self, owner: SubagentWindows, view: screen.View, launch: dict | None, agent: str = "",
                 parent: _Launched | None = None) -> None:
        self._owner = owner
        self.view = view
        # What its subagent_start said of it; None until a subagent runs here.
        self.launch = dict(launch) if launch is not None else None
        # The agent the next line is for, and starts when none ran here yet.
        self.agent = launch["agent"] if launch is not None else agent
        super().__init__("", parent)
        # Lines typed while a turn runs, delivered at its next tool boundary: each as typed and as sent.
        self.inbox: list[tuple[str, str]] = []
        # Those that waited when the owner stopped it: they go with the next line.
        self.held: list[tuple[str, str]] = []
        # The line a run was started for that has not got to it yet, as typed.
        self.starting = ""
        # Lines that will not run, for the input line once this window is the current one.
        self.unsent = ""
        # The child's ToolContext, for the status bar.
        self.context: Any = None
        # The run it shows, the newest of its chat.
        self.worker: task_jobs.Worker | None = None
        # What runs in the window now: that run, a compaction, a change of agent.
        self.task: asyncio.Task | None = None
        # The route the owner picked here (`/model`), None when he has not.
        self.picked_route: ModelRoute | None = None
        # The last /model here while its model list is read; None once a model was chosen.
        self.asking: Ask | None = None
        # The task it was given, and when what runs here started and ended
        # (`time.monotonic`); ``outcome`` is OK, ERROR or CANCELLED once it has.
        self.benchmark_dirs: tuple[Path, ...] = ()
        self.task_text = ""
        self.started: float | None = None
        self.ended: float | None = None
        self.outcome: str | None = None

    def who(self) -> str:
        """The window's agent as its subagent lines name it (`_who`), else
        its agent."""
        return _who(self.launch, self.agent) if self.launch is not None else self.agent

    def label(self) -> str:
        """What the window's agent is for, as its subagent lines say it
        (subagent_start's ``label``), else the first line of what was typed."""
        if self.launch is not None and self.launch.get("label"):
            return self.launch["label"]
        return task_jobs.task_label(self.task_text)

    @property
    def scrollback(self) -> screen_scrollback.Scrollback:
        return self.view.scrollback

    @property
    def pane(self) -> screen.Pane:
        return self.view.pane

    @property
    def number(self) -> int:
        return self.view.number

    @property
    def fresh(self) -> bool:
        """No conversation here yet: the next line starts one."""
        return self.worker is None and self.ended is None and not self.busy()

    @property
    def benchmark(self) -> bool:
        return bool(self.benchmark_dirs)

    def is_open(self) -> bool:
        return self.view.owner is self and self._owner.windows.view(self.number) is self.view

    def telemetry(self, session_file: Path) -> Any:
        """A Telemetry whose answer, reasoning and tool exchanges draw in this window."""
        return runtime.Telemetry(session_file=session_file, pane=self.pane, lock=threading.RLock())

    @contextlib.contextmanager
    def writing(self):
        """Send this context's prints to the window; a subagent launched in
        it is this window's agent's."""
        token = _running_in.set(self)
        try:
            with screen.writing(self.pane):
                yield
        finally:
            _running_in.reset(token)

    def notice(self, telemetry: Any, event: output.OutputEvent) -> None:
        """Draw a lifecycle notice here unless the caller already drew it here."""
        if screen.writing_to.get() is not self.pane:
            # A sink of its own: how the run ended is a row under it, not a change to its first.
            with self.writing():
                console.ConsoleSink(telemetry).emit(event)

    def follow(self, worker: task_jobs.Worker) -> None:
        """The window shows the run of ``worker`` from here on."""
        self.worker, self.task = worker, worker.task
        self.started, self.ended, self.outcome = time.monotonic(), None, None
        worker.task.add_done_callback(lambda _done: self._over(worker))

    def _over(self, worker: task_jobs.Worker) -> None:
        if worker.state == "error" and worker.chat is None:  # a run that had its chat has said it
            with self.writing():
                msgs.warn(msgs.FAILED, error=worker.answer().removeprefix("ERROR ").partition("\n\n")[0])
        if self.worker is not worker or self.task is not worker.task:
            return
        if self.starting or worker.state == "stopped" and self.outcome is None:
            self._give_back()
        if worker.chat is None:
            # It ended before it had its chat.
            self.worker = worker.resumes
            if self.worker is None:
                self.started = None
                self._go_on_or_settle()
                return
        self.finished(_OUTCOMES[worker.state])

    def running(self, context: Any, task: str = "") -> None:
        """The run has its chat and starts on ``task``."""
        self.task_text = self.task_text or self.starting or task
        self.context, self.starting = context, ""

    def steer(self) -> dict | None:
        """The lines typed since the last model call, as one user message in the turn that runs."""
        text = self._waited()[1]
        return {"role": "user", "content": text, "steered": True} if text else None

    def _waited(self) -> tuple[str, str]:
        """The lines that waited, as one text, as typed and as sent; none waits any more."""
        typed, sent = ("\n".join(lines) for lines in zip(*self.inbox)) if self.inbox else ("", "")
        self.inbox.clear()
        return typed, sent

    def finished(self, outcome: str = OK) -> None:
        """What ran here has ended as ``outcome``."""
        self.ended, self.outcome = time.monotonic(), outcome
        self._go_on_or_settle()

    def _go_on_or_settle(self) -> None:
        """Lines still queued run now, or go to the run that waits to go on here."""
        self.task = None
        if self.inbox and not self.busy():
            self._start(*self._waited())
        else:
            self._owner.settle(self)

    def busy(self) -> bool:
        """Something runs here. A run somebody else started on this chat holds
        the window from when it waits for its slot (`follow`)."""
        if self.task is not None and not self.task.done():
            return True
        run = self.worker.latest() if self.worker is not None else None
        if run is self.worker or not run.running():
            return False
        self.follow(run)
        return True

    @property
    def chat(self) -> Conversation | None:
        """The conversation here; the one a run goes on with while that waits to start."""
        run = self.worker
        if run is not None and run.chat is None:
            run = run.resumes
        return run.chat if run is not None else None

    @property
    def messages(self) -> list[dict]:
        return self.chat.messages if self.chat is not None else []

    @property
    def system(self) -> str:
        """The system prompt of the conversation here; "" before there is one."""
        return self.chat.system if self.chat is not None else ""

    @property
    def config(self) -> Config | None:
        """What the conversation here runs on; None before there is one."""
        return self.chat.cfg if self.chat is not None else None

    def initial_model_config(self, parent: Config) -> Config:
        """The route this window's first prompt would launch."""
        if self.picked_route is not None:
            return apply_route(parent, self.picked_route, asks=self.picked_route.asks)
        spec = run_assembly.load_spec(subagents.agent_prompt_config(parent, self.agent))
        if (role := subagents.role_of(self.agent, parent)) is not None:
            return apply_route(parent, role, asks=role.asks)
        model, source = subagents.choose_model(parent, spec)
        return parent if source == "parent" else run_assembly.route(parent, model, source)

    def set_model_config(self, cfg: Config) -> None:
        """Apply a selected route to an idle window without changing its chat."""
        self.picked_route = route_of(cfg)
        self._run_on(cfg)

    def set_effort(self, effort: str | None) -> None:
        """The conversation here has ``effort`` from its next turn on; one
        that has not begun takes it from the settings."""
        if self.chat is not None:
            cfg = self.chat.cfg
            cfg = cfg.changed(layer_asked={**(cfg.layer_asked or {}), "EFFORT": effort}, reasoning_effort=effort)
            self._run_on(login_defaults.for_turn(login_defaults.with_own_effort(cfg)))

    def _run_on(self, cfg: Config) -> None:
        chat = self.chat
        if chat is not None:
            before = chat.stamp
            chat.cfg = chat.context.config = cfg
            self.worker.model = providers.qualified_model_id(cfg.provider_id, cfg.model)
            self.worker.effort = cfg.reasoning_effort or ""
            record_model_switch(cfg.session_file, stamp=chat.stamp, previous=before)
        self._owner.windows.invalidate()

    def set_agent(self, agent: str) -> None:
        """The next line here is ``agent``'s, in the conversation there is.
        It holds the window from this call on, so a line typed next waits."""
        if self.chat is None:
            self.agent = agent
            msgs.say(msgs.WINDOW_AGENT_SET, number=self.number, agent=agent)
        elif agent == self.agent:
            msgs.say(msgs.AGENT_OF_WINDOW, number=self.number, agent=agent)
        else:
            self.task = self._owner.supervisor.spawn(self._go_on_as(self.chat, agent), kind="subagent",
                                                     label=f"window {self.number}").task

    async def _go_on_as(self, chat: Conversation, agent: str) -> None:
        with self.writing():
            try:
                with subagents.worker_session(chat.cfg.session_file):
                    chat.catch_up()
                    try:
                        await subagents.go_on_as(chat, self._starter(), agent)
                    finally:
                        chat.context.task_worker.rest()
                self.agent = agent
                msgs.say(msgs.CHAT_AGENT_SET, number=self.number, agent=agent, model=self.worker.model)
            except Exception as exc:  # noqa: BLE001 - shown in this window, like errors from its turns
                msgs.say(msgs.FAILED, error=exc)
            finally:
                self._go_on_or_settle()

    def rewind(self, back: int | None) -> msgs.Said | str | None:
        """Move the conversation here back; why not, or None."""
        if self.busy():
            return msgs.TURN_RUNNING.said(command="/rewind")
        chat = self.chat
        if chat is None:
            return msgs.REWIND_NO_CHAT.said()
        try:
            with subagents.worker_session(chat.cfg.session_file):
                chat.catch_up()
                try:
                    removed, line = rewind(chat.cfg, chat.messages, chat.context, back)
                finally:
                    chat.context.task_worker.rest()
        except (OSError, ValueError) as exc:
            return msgs.of_error(exc)
        say_rewound(back, removed, line)
        self._owner.rewound(line, self)
        return None

    def compact(self, model: str | None, focus: str, forced: bool) -> msgs.Said | None:
        """Start compacting the conversation here; why not, or None. It holds
        the window from this call on, so a line typed next waits for it."""
        if self.busy():
            return msgs.TURN_RUNNING.said(command="/compact")
        chat = self.chat
        if chat is None or chat.cfg.session_file == Path(os.devnull):
            return msgs.WINDOW_COMPACT_NO_CHAT.said()
        self.task = self._owner.supervisor.spawn(self._compact(chat, model, focus, forced),
                                                kind="subagent", label=f"compact window {self.number}").task
        return None

    async def _compact(self, chat: Conversation, model: str | None, focus: str, forced: bool) -> None:
        cfg = chat.cfg
        with self.writing():
            try:
                with subagents.worker_session(cfg.session_file):
                    chat.catch_up()
                    try:
                        await compact_and_say(
                            cfg, chat.system, chat.messages, model=model, focus=focus, forced=forced,
                            context=chat.context, emit=compaction.printing())
                    finally:
                        chat.context.task_worker.rest()
            except Exception as exc:  # noqa: BLE001 - shown in this window, like errors from its turns
                msgs.say(msgs.COMPACTION_FAILED, error=network_display.error_text(exc))
            finally:
                self._go_on_or_settle()

    def send(self, typed: str, sent: str) -> None:
        """A line typed in the window, which its agent gets as ``sent``
        (`skills.user_message`): queued while a turn runs, else a new turn, or
        the subagent it launches when none ran here yet."""
        if self.benchmark:
            with self.writing():
                msgs.say(msgs.WINDOW_BENCH_INPUT, agent=self.agent)
            return
        model_roles.limited.clear()
        if self.busy():
            self.inbox.append((typed, sent))
            if self.context is not None:
                self.context.stops.wake()
            with self.writing():
                msgs.say(msgs.WINDOW_QUEUED, agent=self.agent)
            return
        self._start(typed, sent)

    def _starter(self) -> Any:
        """The context the next run here starts from: the main conversation's,
        at the depth of the agent that started the one before."""
        context = self._owner.parent_context()
        if self.worker is not None:
            context.task_depth = self.worker.job.depth
        return context

    def _start(self, typed: str, sent: str) -> None:
        """Run a line here: the chat goes on, or this window's agent gets its
        first task. The subagents it launches open windows of their own."""
        typed, sent = ("\n".join(lines) for lines in zip(*self.held, (typed, sent)))
        self.held.clear()
        self.starting = typed
        with self.writing():
            try:
                self.follow(subagents.start_typed(sent, self._starter(), typed=typed, ran=self.worker, agent=self.agent,
                                                  model_route=self.picked_route))
            except Exception as exc:  # noqa: BLE001 - shown in its window like a REPL turn's
                msgs.warn(msgs.FAILED, error=msgs.of_error(exc).removeprefix("ERROR "))
                self._give_back()
                self._owner.settle(self)

    def cancel(self) -> bool:
        """Cancel what runs in the window, its queued lines to go with the
        next one; False when nothing runs or it is ending already."""
        if not self.busy() or self.task.cancelling():
            return False
        # One typed while it winds down runs.
        self.held += self.inbox
        self.inbox.clear()
        if self.worker is None or self.task is not self.worker.task:
            return self.task.cancel()
        if self.context is not None:
            self.context.stops.interrupted = bool(self.context.turn_status.tool)
        self.outcome = CANCELLED
        return self.worker.stop()

    def _give_back(self) -> None:
        """The lines that will not run go back to the input line, or wait here
        while it is another window's: there they would go to another agent."""
        self.inbox[:0] = self.held
        self.held.clear()
        self.unsent = "\n".join(filter(None, [self.unsent, self.starting, self._waited()[0]]))
        self.starting = ""
        if self._owner.on_screen() is self:
            self.entered()
        elif self.unsent:
            self.view.active = True

    def entered(self) -> bool:
        """The input line is this window's: it gets the lines that wait for it; whether any did."""
        typed, self.unsent = self.unsent, ""
        if typed:
            with self.writing():
                self._owner.give_back(typed)
        return bool(typed)

    def ended_here(self) -> bool:
        """What ran here has ended and nothing waits to run: the window may
        be closed for a new one."""
        return self.ended is not None and not self.busy() and not (self.inbox or self.held or self.unsent)


class SubagentWindows:
    """The REPL screen's subagent windows: `open` is `subagents.window_opener`."""

    def __init__(self, windows: screen.Windows, supervisor: Any, *,
                 run_benchmark: Callable[[SubagentWindow], Awaitable[int]] | None = None) -> None:
        self.windows = windows
        self.supervisor = supervisor
        self.loop: asyncio.AbstractEventLoop = supervisor.loop
        self.app: Any = None
        windows.stop = self._stop
        windows.label = self._label
        windows.parent_of = self._parent_number
        windows.left = self._left
        windows.entered = self._entered
        windows.closed = self._closed
        # The closed windows that had a conversation, newest first.
        self.closed_windows: list[SubagentWindow] = []
        # The context a window's subagent is launched from: the main
        # conversation's, on its live settings.
        self.parent_context: Callable[[], Any] = lambda: copy.copy(runtime.T.STOCK_CONTEXT)
        self.run_benchmark = run_benchmark
        # Takes the typed lines that will not run, for the input line.
        self.give_back: Callable[[str], None] = lambda typed: None
        # Shows the end of a window's chat that was moved back, and gives the
        # input line the message it was moved back to.
        self.rewound: Callable[[str, SubagentWindow], None] = lambda line, window: None
        # Stops the commands typed in a pane's window.
        self.stop_commands: Callable[[screen.Pane], None] = lambda pane: None

    def attach(self, app: Any) -> None:
        self.app = app
        self.windows.attach(self.loop, app)

    def open(self, launch: dict) -> SubagentWindow | None:
        """The window for the subagent ``launch`` describes: the one its chat
        has (`_window_of_chat`), else a hidden one, with the window of the
        subagent this context runs as its parent; None when every window is
        open and none can be closed for it (`reclaim`), or there is no
        screen. Called in the launched subagent's own context, which it
        marks as that subagent's either way."""
        parent, worker = _running_in.get(), task_jobs.CURRENT_WORKER.get()
        window = self._window_of_chat(worker) if worker is not None else None
        if window is not None:
            window.launch, window.agent = dict(launch), launch["agent"]
        elif self.app is not None and (view := self._view()) is not None:
            window = view.owner = SubagentWindow(self, view, launch, parent=parent)
        _running_in.set(window or _Launched(_who(launch), parent))
        if window is not None and worker not in (None, window.worker):
            window.follow(worker)
        return window

    def _window_of_chat(self, worker: task_jobs.Worker) -> SubagentWindow | None:
        """The window that shows the chat the run of ``worker`` goes on with,
        a closed one opened again; None when it has none."""
        return self._open_window_of(worker) or next(
            (owner for owner in self.closed_windows if self._shows(owner, worker) and self._reopened(owner)), None)

    def _reopened(self, owner: SubagentWindow) -> bool:
        """Open the closed window of ``owner`` again; False when there is no place for it."""
        self.reclaim()
        if not self.windows.reopen(owner.view):
            return False
        # `reclaim` may have pushed it off the end of the list.
        self.closed_windows = [closed for closed in self.closed_windows if closed is not owner]
        return True

    def _view(self) -> screen.View | None:
        """A new window, closing one for it when `WINDOW_MAX` are open."""
        self.reclaim()
        return self.windows.open()

    def closable(self) -> list[SubagentWindow]:
        """The windows that may be closed for a new one, the first to go
        first: those whose agent has ended, that are not on screen and that
        are not named; the ones with nothing unseen before the rest, each
        group by how long ago it ended."""
        owners = [view.owner for view in map(self.windows.view, self.windows.numbers())
                  if isinstance(view.owner, SubagentWindow) and view.owner.ended_here()
                  and not view.name and view.number not in self.windows.visible]
        return sorted(owners, key=lambda owner: (owner.view.active, owner.ended))

    def reclaim(self) -> None:
        """With `WINDOW_MAX` open, close the first window `closable` gives, if any."""
        if len(self.windows.numbers()) >= self.windows.limit() and (closable := self.closable()):
            self.windows.close(closable[0].number)

    def close_ended(self) -> int:
        """Close every window whose agent has ended, on screen and named
        ones too; how many it closed."""
        ended = [view.owner for view in map(self.windows.view, self.windows.numbers())
                 if isinstance(view.owner, SubagentWindow) and view.owner.ended_here()]
        for owner in ended:
            self.windows.close(owner.number)
        return len(ended)

    def closes_by_itself(self, owner: SubagentWindow) -> bool:
        """Whether ``owner``'s window closes now, as `WINDOW_CLOSE` says: its
        agent has ended, the window is open, off screen and not named, and in
        seen mode it has no output not yet seen."""
        mode = str(fset.setting_value("WINDOW_CLOSE") or "").lower()
        view = owner.view
        if mode == "never" or not owner.ended_here() or not owner.is_open():
            return False
        if view.name or view.number in self.windows.visible:
            return False
        return mode != "seen" or not view.active

    def settle(self, owner: SubagentWindow) -> None:
        """Close ``owner``'s window when it closes by itself now."""
        if self.closes_by_itself(owner):
            self.windows.close(owner.number)

    def _entered(self, view: screen.View) -> None:
        if isinstance(view.owner, SubagentWindow):
            view.owner.entered()

    def _left(self, view: screen.View) -> None:
        if isinstance(view.owner, SubagentWindow):
            self.settle(view.owner)

    def _closed(self, view: screen.View) -> None:
        owner = view.owner
        if not isinstance(owner, SubagentWindow) or (owner.launch is None and owner.ended is None):
            return
        keep = max(1, self.windows.limit())
        self.closed_windows = [owner, *(kept for kept in self.closed_windows if kept is not owner)][:keep]

    def find_closed(self, word: str) -> SubagentWindow | None:
        """The closed window ``word`` names: its place in `/window closed`,
        counting from 1, else the newest whose name, handle, run path or session it is."""
        if word.isdigit():
            index = int(word) - 1
            return self.closed_windows[index] if 0 <= index < len(self.closed_windows) else None
        return next((owner for owner in self.closed_windows
                     if word in (owner.view.name, owner.who(),
                                 *((owner.launch or {}).get(key) for key in ("handle", "path", "session")))), None)

    def reopen(self, word: str) -> str | None:
        """Open the closed window ``word`` names again and make it current;
        why not, or None once it is."""
        owner = self.find_closed(word)
        if owner is None:
            return msgs.WINDOW_NOT_CLOSED.said(window=word)
        if not self._reopened(owner):
            return msgs.WINDOW_FULL.said(max=self.windows.limit())
        self.windows.switch(owner.number)
        return None

    def closed_rows(self) -> list[dict]:
        """One row per closed window kept, newest first, for /window closed."""
        rows = []
        for place, owner in enumerate(self.closed_windows, 1):
            row = self._row(owner.view)
            row.update(number=place, parent=None, current=False, active=False, visible=False,
                       started_by=owner.parent.who() if owner.parent is not None else owner.parent_who,
                       session=(owner.launch or {}).get("session_file", ""))
            rows.append(row)
        return rows

    def new(self, agent: str) -> str | None:
        """Open a window on screen, under the current one, whose first line
        launches ``agent``; why not, or None once it is open."""
        view = self._view()
        if view is None:
            return msgs.WINDOW_FULL.said(max=self.windows.limit())
        view.owner = SubagentWindow(self, view, None, agent=agent)
        self.windows.show(view.number)
        return None

    def set_agent(self, number: int, agent: str, *, benchmark_dirs: tuple[Path, ...] = ()) -> msgs.Said | None:
        """Window ``number`` of a subagent, or of none yet, is ``agent``'s from
        the next line on. An agent with ``benchmark_dirs`` runs its suite: in
        a window of its own where the one named holds a conversation."""
        view = self.windows.view(number)
        if view is None:
            return msgs.NO_SUCH_WINDOW.said(number=number)
        owner = view.owner
        if owner is not None and not isinstance(owner, SubagentWindow):
            return msgs.WINDOW_RUNS_NO_AGENT.said(number=number, what=owner.who())
        if benchmark_dirs and (owner is None or not owner.benchmark and not owner.fresh):
            view = self._view()
            if view is None:
                return msgs.WINDOW_FULL.said(max=self.windows.limit())
            self.windows.switch(view.number)
        elif owner.busy():
            return msgs.WINDOW_AGENT_BUSY.said(number=number, agent=owner.agent)
        if benchmark_dirs:
            self._start_benchmark(view, agent, benchmark_dirs)
        else:
            if owner.benchmark:
                owner = view.owner = SubagentWindow(self, view, None)
            with owner.writing():
                owner.set_agent(agent)
        self.windows.invalidate()
        return None

    def _start_benchmark(self, view: screen.View, agent: str, directories: tuple[Path, ...]) -> None:
        """Run ``agent``'s suite in the window of ``view``."""
        owner = view.owner = SubagentWindow(self, view, None, agent=agent)
        owner.benchmark_dirs = directories
        with owner.writing():
            msgs.say(msgs.WINDOW_BENCH_START, number=view.number, agent=agent)
        owner.started = time.monotonic()
        owner.task_text = msgs.WINDOW_BENCH_LABEL.words()
        owner.task = self.supervisor.spawn(
            self._benchmark(owner), kind="benchmark", label=f"window {view.number}").task

    async def _benchmark(self, owner: SubagentWindow) -> None:
        outcome = CANCELLED
        with owner.writing():
            try:
                code = await self.run_benchmark(owner)
                outcome = OK if code == 0 else ERROR
                msgs.say(msgs.WINDOW_BENCH_EXIT, agent=owner.agent, code=code)
            except OSError as exc:
                outcome = ERROR
                msgs.warn(msgs.FAILED, error=exc)
            except asyncio.CancelledError:
                msgs.say(msgs.WINDOW_BENCH_CANCELLED, agent=owner.agent)
                raise
            finally:
                owner.ended, owner.outcome = time.monotonic(), outcome
                owner.task = None
                self.settle(owner)
                self.windows.invalidate()

    def suites(self) -> list[SubagentWindow]:
        """The windows that run a benchmark suite."""
        owners = [self.windows.view(number).owner for number in self.windows.numbers()]
        return [owner for owner in owners if isinstance(owner, SubagentWindow) and owner.benchmark
                and owner.busy() and not owner.task.cancelling()]

    @staticmethod
    def _shows(owner: Any, worker: task_jobs.Worker | task_jobs.TaskJob) -> bool:
        """``owner``'s window has the chat of ``worker``'s run, or of a later one of it."""
        shown = getattr(owner, "worker", None)
        return shown is not None and isinstance(worker, task_jobs.Worker) and (
            shown.latest() is worker.latest()
            or shown.session_file is not None and shown.session_file == worker.session_file)

    def _open_window_of(self, worker: task_jobs.Worker | task_jobs.TaskJob) -> SubagentWindow | None:
        owners = (self.windows.view(number).owner for number in self.windows.numbers())
        return next((owner for owner in owners if self._shows(owner, worker)), None)

    def window_of(self, worker: task_jobs.Worker | task_jobs.TaskJob) -> tuple[str, int | None]:
        """Where ``worker``'s conversation is (`agents_view.WINDOW_*`): in an
        open window, with its number now; in a closed one kept for `reopen`;
        or in none. The number a worker was given at launch (``worker.window``)
        may since have closed, or gone to another window."""
        owner = self._open_window_of(worker)
        if owner is not None:
            return agents_view.WINDOW_OPEN, owner.number
        closed = any(self._shows(owner, worker) for owner in self.closed_windows)
        return (agents_view.WINDOW_CLOSED if closed else agents_view.WINDOW_NONE), None

    def show_worker(self, worker: task_jobs.Worker | task_jobs.TaskJob) -> bool:
        """Show this worker's open window; False when it has none open."""
        owner = self._open_window_of(worker)
        return owner is not None and self.windows.switch(owner.number)

    def on_screen(self) -> SubagentWindow | None:
        """The current window's owner, if it has one."""
        view = self.windows.view()
        return view.owner if view is not None else None

    def _stop(self, view: screen.View) -> None:
        self.stop_commands(view.pane)
        if view.owner is not None:
            view.owner.cancel()
        if isinstance(view.owner, SubagentWindow):
            view.owner._give_back()

    @staticmethod
    def _shown_parent(owner: SubagentWindow) -> SubagentWindow | None:
        """The nearest open window above ``owner``'s: its launcher's, else
        that one's launcher's; None for the main conversation."""
        parent = owner.parent
        while parent is not None:
            if isinstance(parent, SubagentWindow) and parent.is_open():
                return parent
            parent = parent.parent
        return None

    def _parent_number(self, view: screen.View) -> int | None:
        if view.owner is None:
            return None
        if not isinstance(view.owner, SubagentWindow):
            return self.windows.main.number
        parent = self._shown_parent(view.owner)
        return parent.number if parent is not None else self.windows.main.number

    def _label(self, view: screen.View) -> str:
        row = self._row(view)
        mark = msgs.WINDOW_MARK_CURRENT.words() if row["current"] else ""
        parent = msgs.WINDOW_LABEL_PARENT.words(number=row["parent"]) if row["parent"] not in (None, self.windows.main.number) else ""
        doing = row["doing"] + "  " if row["doing"] else ""
        return msgs.WINDOW_LABEL.words(number=row["number"], mark=mark, who=row["who"], parent=parent,
                                       state=row["state"], doing=doing, task=row["task"])

    def _row(self, view: screen.View, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        owner = view.owner
        doing, task, started_by, kind = "", "", "", ""
        if owner is None:
            busy = bool(getattr(self.supervisor, "turn_active", lambda: False)())
            state = msgs.WINDOW_STATE_RUNNING.words(elapsed="").strip() if busy else msgs.WINDOW_STATE_IDLE.words()
            who = msgs.WINDOW_MAIN.words()
        elif not isinstance(owner, SubagentWindow):
            # A window that runs no agent names itself and what it shows.
            who, state = owner.who(), owner.state()
        else:
            who = owner.who()
            task = owner.label()
            parent = owner.parent
            started_by = (owner.parent_who if parent is None
                          else "" if parent is self._shown_parent(owner) else parent.who())
            if owner.busy():
                kind = "running"
                state = msgs.WINDOW_STATE_RUNNING.words(elapsed=msgs.duration(now - (owner.started or now)))
                doing = self._doing(owner, now)
            elif owner.fresh:
                kind = "new"
                state = msgs.WINDOW_STATE_NEW.words()
            else:
                kind = "ended"
                ended = {OK: msgs.WINDOW_STATE_FINISHED, ERROR: msgs.WINDOW_STATE_FAILED,
                         CANCELLED: msgs.WINDOW_STATE_CANCELLED}[owner.outcome or OK]
                state = ended.words(elapsed=msgs.duration((owner.ended or now) - (owner.started or now)))
        parent_number = self.windows.parent_of(view)
        return {
            "number": view.number,
            "name": view.name,
            "who": who,
            "started_by": started_by,
            "parent": parent_number,
            "current": view.number == self.windows.current,
            "active": view.active,
            "visible": view.number in self.windows.visible,
            "kind": kind,
            "state": state,
            "doing": doing,
            "task": task,
        }

    @staticmethod
    def _doing(owner: SubagentWindow, now: float) -> str:
        """What a running window's agent is at: its tool, its wait, or the
        tokens it has written; and the lines queued for it."""
        parts = []
        status = getattr(owner.context, "turn_status", None)
        if status is not None:
            phase, tokens = status_bar.turn_centre(status, now=now)
            if phase:
                parts.append(phase)
            elif tokens:
                parts.append(msgs.WINDOW_DOING_TOKENS.words(tokens=status_bar.format_count(tokens)))
        if owner.worker is not None and owner.worker.state == "queued":
            parts.append(task_tree.activity(owner.worker)[1])
        if owner.inbox:
            parts.append(msgs.WINDOW_DOING_QUEUED.words(lines=msgs.plural(len(owner.inbox), "line")))
        return "  ".join(parts)

    def rows(self) -> list[dict]:
        """One row per open window, for /window list, as the tree of who
        started whom: the original chat, then under each window the windows of the
        agents it started, in number order. ``last`` holds, for the row and
        each window above it but the original chat, whether it is the last under its
        parent, outermost first."""
        now = time.monotonic()
        views = [self.windows.view(number) for number in self.windows.numbers()]
        under: dict[int | None, list[screen.View]] = {}
        for view in views:
            under.setdefault(self.windows.parent_of(view), []).append(view)
        rows: list[dict] = []

        def walk(view: screen.View, last: tuple[bool, ...]) -> None:
            rows.append({**self._row(view, now), "last": last})
            children = under.get(view.number, [])
            for index, child in enumerate(children):
                walk(child, (*last, index == len(children) - 1))

        for view in under.get(None, []):
            walk(view, ())
        return rows
