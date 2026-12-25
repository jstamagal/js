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
(the runtime's ``steer``); once it has finished, the line runs a new turn on
the subagent's own session with its own agent, model, effort and tools. That
turn stays in the subagent's session; the result its task returned to the
parent stands, and the parent is not told.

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
    board,
    compaction,
    console,
    fset,
    memory,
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
from .toolkit import subagents, task_jobs

# What a window's run ended as: subagent_end's outcomes.
OK, ERROR, CANCELLED = "ok", "error", "cancelled"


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
        # Lines typed while a turn runs, delivered at its next tool boundary.
        self.inbox: list[str] = []
        # The child's ToolContext, for the status bar.
        self.context: Any = None
        # What runs in the window now: the subagent's task, or a turn typed after it.
        self.task: asyncio.Task | None = None
        # Runs one turn on the subagent's session; set once its task has ended.
        self._resume: Callable[[str], Awaitable[None]] | None = None
        self._chat: Conversation | None = None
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
        return self._resume is None and self.ended is None and not self.busy()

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

    def running(self, context: Any, task: str = "") -> None:
        """The subagent's task, the current one, has started in the window
        on ``task``."""
        self.task = asyncio.current_task()
        self.context = context
        self.task_text = task or self.task_text
        self.started, self.ended, self.outcome = time.monotonic(), None, None

    def steer(self) -> dict | None:
        """The lines typed since the last model call, as one user message in the turn that runs."""
        text = self._typed()
        return {"role": "user", "content": text, "steered": True} if text else None

    def _typed(self) -> str:
        """The lines that waited, as one text; none waits any more."""
        text = "\n".join(self.inbox)
        self.inbox.clear()
        return text

    def finished(self, resume: Callable[[str], Awaitable[None]], outcome: str = OK, *,
                 chat: Conversation | None = None) -> None:
        """The subagent's task has ended as ``outcome``; ``resume`` runs a
        turn on its session. Lines still queued run as that turn."""
        self.task = None
        self._resume, self._chat = resume, chat
        self.ended, self.outcome = time.monotonic(), outcome
        self._resume_or_settle()

    def _resume_or_settle(self) -> None:
        if self.inbox:
            self._start(self._typed())
        else:
            self._owner.settle(self)

    def busy(self) -> bool:
        return self.task is not None and not self.task.done()

    @property
    def messages(self) -> list[dict]:
        """The conversation here so far, also while its first turn runs."""
        held = self._chat or getattr(self.context, "task_worker", None)
        return held.messages or [] if held is not None else []

    @property
    def system(self) -> str:
        """The system prompt of the conversation here; "" before there is one."""
        held = self._chat or getattr(self.context, "task_worker", None)
        return held.system if held is not None else ""

    @property
    def config(self) -> Config | None:
        """What the conversation here runs on; None before there is one."""
        return self._chat.cfg if self._chat is not None else getattr(self.context, "config", None)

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
        chat = self._chat
        self.picked_route = route_of(cfg)
        if chat is not None:
            before = chat.stamp
            chat.cfg = chat.context.config = cfg
            if (worker := chat.context.task_worker) is not None:
                worker.model = providers.qualified_model_id(cfg.provider_id, cfg.model)
                worker.effort = cfg.reasoning_effort or ""
            record_model_switch(cfg.session_file, stamp=chat.stamp, previous=before)
        self._owner.windows.invalidate()

    def set_agent(self, agent: str) -> None:
        """The next line here is ``agent``'s, in the conversation there is.
        It holds the window from this call on, so a line typed next waits."""
        if self._chat is None:
            self.agent = agent
            msgs.say(msgs.WINDOW_AGENT_SET, number=self.number, agent=agent)
        elif agent == self.agent:
            msgs.say(msgs.AGENT_OF_WINDOW, number=self.number, agent=agent)
        else:
            self.task = self._owner.supervisor.spawn(self._go_on_as(self._chat, agent), kind="subagent",
                                                     label=f"window {self.number}").task

    async def _go_on_as(self, chat: Conversation, agent: str) -> None:
        worker = chat.context.task_worker
        starter = worker.parent.context if worker.parent is not None else self._owner.parent_context()
        with self.writing():
            try:
                with subagents.worker_session(chat.cfg.session_file):
                    chat.catch_up()
                    worker.messages = chat.messages
                    await subagents.go_on_as(chat, starter, agent)
                self.agent = agent
                msgs.say(msgs.CHAT_AGENT_SET, number=self.number, agent=agent, model=worker.model)
            except Exception as exc:  # noqa: BLE001 - shown in this window, like errors from its turns
                msgs.say(msgs.FAILED, error=exc)
            finally:
                self.task = None
                self._resume_or_settle()

    def rewind(self, back: int | None) -> msgs.Said | str | None:
        """Move the conversation here back; why not, or None."""
        if self.busy():
            return msgs.TURN_RUNNING.said(command="/rewind")
        chat = self._chat
        if chat is None:
            return msgs.REWIND_NO_CHAT.said()
        try:
            with subagents.worker_session(chat.cfg.session_file):
                chat.catch_up()
                removed, line = rewind(chat.cfg, chat.messages, chat.context, back)
        except (OSError, ValueError) as exc:
            return msgs.of_error(exc)
        finally:
            if (worker := chat.context.task_worker) is not None:
                worker.messages = chat.messages
        say_rewound(back, removed, line)
        self._owner.rewound(line, self)
        return None

    def compact(self, model: str | None, focus: str, forced: bool) -> msgs.Said | None:
        """Start compacting the conversation here; why not, or None. It holds
        the window from this call on, so a line typed next waits for it."""
        if self.busy():
            return msgs.TURN_RUNNING.said(command="/compact")
        chat = self._chat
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
                    # The journal may have advanced since this window's last turn.
                    chat.messages = memory.load_replay_messages(cfg.session_file)
                    if (worker := chat.context.task_worker) is not None:
                        worker.messages = chat.messages
                    await compact_and_say(
                        cfg, chat.system, chat.messages, model=model, focus=focus, forced=forced,
                        context=chat.context, emit=compaction.printing())
            except Exception as exc:  # noqa: BLE001 - shown in this window, like errors from its turns
                msgs.say(msgs.COMPACTION_FAILED, error=network_display.error_text(exc))
            finally:
                self.task = None
                self._resume_or_settle()

    def send(self, text: str) -> None:
        """A line typed in the window: queued while a turn runs, else a new
        turn, or the subagent it launches when none ran here yet."""
        if self.benchmark:
            with self.writing():
                msgs.say(msgs.WINDOW_BENCH_INPUT, agent=self.agent)
            return
        model_roles.limited.clear()
        if self.busy():
            self.inbox.append(text)
            if self.context is not None:
                self.context.stops.wake()
            with self.writing():
                msgs.say(msgs.WINDOW_QUEUED, agent=self.agent)
            return
        if self._resume is None:
            self.task_text = text
            self.task = self._owner.supervisor.spawn(
                self._launch(text), kind="subagent", label=f"window {self.number}").task
            return
        self._start(text)

    async def _launch(self, text: str) -> None:
        """Run ``text`` as a task for this window's agent, from the main
        conversation, its subagent drawing here. The subagents it launches
        in turn open windows of their own."""
        adopted: list[dict] = []

        def opener(launch: dict) -> SubagentWindow | None:
            if adopted:
                return self._owner.open(launch)
            adopted.append(launch)
            self.launch = dict(launch)
            return self

        token = subagents.window_opener.set(opener)
        try:
            with self.writing():
                # The operator picked this window's agent: any agent runs here.
                result = await subagents.task_async(tasks=[text], agent_id=self.agent, sender=board.OWNER,
                                                    context=self._owner.parent_context(), any_agent=True,
                                                    **({"model_route": self.picked_route} if self.picked_route else {}))
                if not adopted:
                    msgs.warn(msgs.FAILED, error=result)
        except Exception as exc:  # noqa: BLE001 - shown in its window like a REPL turn's
            with self.writing():
                msgs.warn(msgs.FAILED, error=network_display.error_text(exc))
        finally:
            subagents.window_opener.reset(token)

    def _start(self, text: str) -> None:
        self.task = self._owner.supervisor.spawn(
            self._turns(text), kind="subagent", label=f"window {self.number}").task

    async def _turns(self, text: str) -> None:
        self.started, self.ended, self.outcome = time.monotonic(), None, None
        outcome = CANCELLED
        try:
            while text:
                with self.writing():
                    try:
                        await self._resume(text)
                        outcome = OK
                    except Exception as exc:  # noqa: BLE001 - shown in its window like a REPL turn's
                        outcome = ERROR
                        msgs.warn(msgs.FAILED, error=network_display.error_text(exc))
                text = self._typed()
        finally:
            self.ended, self.outcome = time.monotonic(), outcome
            if self.task is asyncio.current_task():
                self.task = None
            self._resume_or_settle()

    def cancel(self) -> bool:
        """Cancel what runs in the window, its queued lines the next turn;
        False when nothing runs or it is ending already."""
        if not self.busy() or self.task.cancelling():
            return False
        if self.context is not None:
            self.context.stops.interrupted = bool(self.context.turn_status.tool)
        return self.task.cancel()

    def ended_here(self) -> bool:
        """What ran here has ended and nothing waits to run: the window may
        be closed for a new one."""
        return self.ended is not None and not self.busy() and not self.inbox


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
        """A hidden window for the subagent ``launch`` describes, the window
        of the subagent this context runs as its parent; None when every
        window is open and none can be closed for it (`reclaim`), or there is
        no screen. Called in the launched subagent's own context, which it
        marks as that subagent's either way."""
        parent = _running_in.get()
        view = self._view() if self.app is not None else None
        if view is None:
            _running_in.set(_Launched(_who(launch), parent))
            return None
        window = SubagentWindow(self, view, launch, parent=parent)
        view.owner = window
        _running_in.set(window)
        return window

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
        self.reclaim()
        if not self.windows.reopen(owner.view):
            return msgs.WINDOW_FULL.said(max=self.windows.limit())
        self.closed_windows.remove(owner)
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

    def going_on(self) -> list[SubagentWindow]:
        """The windows where something runs that is no subagent's task: a turn typed after it, or a suite."""
        owners = [self.windows.view(number).owner for number in self.windows.numbers()]
        return [owner for owner in owners if isinstance(owner, SubagentWindow) and owner.busy()
                and not owner.task.cancelling() and (owner._resume is not None or owner.benchmark)]

    def _open_window_of(self, worker: task_jobs.Worker | task_jobs.TaskJob) -> SubagentWindow | None:
        for number in self.windows.numbers():
            owner = self.windows.view(number).owner
            if owner is not None and getattr(owner.context, "task_worker", None) is worker:
                return owner
        return None

    def window_of(self, worker: task_jobs.Worker | task_jobs.TaskJob) -> tuple[str, int | None]:
        """Where ``worker``'s conversation is (`agents_view.WINDOW_*`): in an
        open window, with its number now; in a closed one kept for `reopen`;
        or in none. The number a worker was given at launch (``worker.window``)
        may since have closed, or gone to another window."""
        owner = self._open_window_of(worker)
        if owner is not None:
            return agents_view.WINDOW_OPEN, owner.number
        closed = any(getattr(owner.context, "task_worker", None) is worker for owner in self.closed_windows)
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
        if isinstance(view.owner, SubagentWindow) and (typed := view.owner._typed()):
            self.give_back(typed)
        if view.owner is not None:
            view.owner.cancel()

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
