"""The interactive REPL: startup, the loop that reads lines while a turn
runs, the turns it runs one at a time, steering, the status bar, and the
switch to another chat that replaces the process once the screen has closed.
Slash commands live in `js.repl_commands`, the live state in `js.repl_state`."""

from __future__ import annotations

import argparse
import asyncio
import atexit
import contextlib
import contextvars
import copy
import errno
import functools
import inspect
import itertools
import json
import os
import signal
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from prompt_toolkit.application import Application
from prompt_toolkit.enums import DEFAULT_BUFFER
from prompt_toolkit.key_binding import merge_key_bindings

from . import (
    agent_messages,
    agents_view,
    allocator,
    attach,
    board,
    board_panel,
    cache_keepalive,
    chat_title,
    cli_options,
    clipimage,
    command_line,
    console,
    context_window,
    conversation,
    debug_trace,
    display as display_mod,
    events,
    exline,
    fset,
    herdr,
    history_record,
    jail,
    jsrc_line,
    keys as keys_mod,
    loading,
    login_defaults,
    memory as M,
    messages as msgs,
    model_client,
    model_roles,
    motd,
    network_display,
    output,
    owning_loop,
    pastes,
    paths as _paths,
    persona as P,
    picker,
    prompt_commands,
    prompt_history,
    repl_agent_commands,
    repl_benchmark,
    repl_commands,
    repl_settings_commands,
    repl_state,
    replcomplete,
    resume_view,
    run_assembly,
    run_cap,
    run_opening,
    runtime,
    screen,
    session_catalog,
    session_picker,
    session_store,
    session_summary,
    session_text,
    setcmd,
    setting_values,
    settings,
    settings_file,
    settings_watch,
    skills,
    snippets,
    status_bar,
    subagent_windows,
    supervisor,
    swarm,
    terminal_background,
    turn_dispatch,
    turn_settings,
    usage as usage_mod,
    usage_display,
)
from .config import Config, InvocationSources, config_files
from .repl_state import ReplState
from .toolkit import shell, subagents, task_jobs, task_records


def print_resume_hint(cfg: Config, state: ReplState) -> None:
    """Print the command that reopens this session.

    Without it the name is only recoverable by hunting through the sessions
    directory, and the session is effectively lost the moment the screen scrolls."""
    if (command := resume_command(cfg, state)) is not None:
        msgs.say(msgs.RESUME_HINT, command=command)


def resume_command(cfg: Config, state: ReplState) -> str | None:
    """The command that reopens this session on the model in use, None when
    there is none to reopen. A read-only run is in no chat it could be resumed
    from."""
    if (cfg.session_file == Path(os.devnull) or not state.messages
            or session_catalog.read_only(cfg.session_file) is not None):
        return None
    return run_assembly.resume_command(state.config_for_turn(cfg), explicit_endpoint=state.explicit_endpoint)


def herdr_tokens(cfg: Config, state: ReplState) -> dict[str, str | None]:
    """What a Herdr agent row can show of this run as `$model` and `$agent`."""
    return {"model": state.route(cfg).model, "agent": cfg.agent_id}


def herdr_chat(cfg: Config) -> tuple[str, str] | None:
    """This run's chat as Herdr records an agent session: (name, session file)."""
    if cfg.session_file == Path(os.devnull):
        return None
    return cfg.session_file.parent.name, str(cfg.session_file)


def print_exit_summary(cfg: Config, state: ReplState) -> None:
    """What the REPL leaves in the scrollback when it ends: the session
    summary box, resume command included, when this run made a model or tool
    call; else, and when it ends to switch chats, just the resume command."""
    if state.events.keeps_back("exit_summary"):
        return
    if state.switch_session is None and session_summary.print_box(
            cfg.session_file, state.started, only_if_used=True,
            resume=resume_command(cfg, state)):
        return
    print_resume_hint(cfg, state)


# The session `/session` chose, run once the REPL has closed: {"target"}.
pending_switch: dict[str, object] = {}


def exec_session(target: session_picker.SessionTarget) -> None:
    """Replace this process with js resuming `target` in its own directory
    and agent, with the run options it carries. Resume with none puts it back
    on its last-stamped model."""
    session_picker.enter_session_dir(target)
    argv = [sys.executable, "-P", "-m", "js", *command_line.argv(
        ("--session", str(target.path)),
        ("-a", target.agent or None),
        ("-C", target.cwd if target.jailed and target.cwd else None),
        *command_line.isolate_argv(),
    ), *target.options, *(cap.argv() if (cap := run_cap.active()) is not None else ()),
        *(("--leg", str(run_cap.leg)) if run_cap.leg is not None else ())]
    if (left := jail.active()) is not None:
        left.cleanup()    # exec runs no exit handlers
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, argv)


def _command_completions(state: ReplState) -> dict[str, str | None]:
    """Verb -> argument completion source, for every command and alias."""
    table: dict[str, str | None] = {name: None for name in prompt_commands.discover(Path.cwd())}
    table.update({verb: command.complete for verb, command in repl_commands.COMMANDS.items()})
    table.update({name: None for name in state.aliases})
    return table


def _event_dispatcher(state: ReplState, cfg: Config):
    """Run `on` handler text through the command table, while what raised the
    event waits. On the REPL's loop only the quick part of a command is waited
    for: its slow part runs beside the turns, as that of a typed one does. A
    kernel cell's tool call raises its events on a thread of its own, where a
    command that reads or changes the live state is run on the loop."""

    async def on_loop(line: str) -> tuple[bool, str | None]:
        handled, outcome = repl_commands.run_command(line, state, state.config_now(cfg))
        return handled, await repl_commands.finished(outcome)

    def dispatch(hook: events.EventHook, emission: events.EventEmission) -> events.EventHandlerResult:
        line = setcmd.expand_line(hook.handler, state.settings)
        turns = state.turns
        here = turns is not None and threading.get_ident() == turns.thread
        if turns is None or here or repl_commands.standalone(line) is not None:
            handled, error = repl_commands.run_command(line, state, state.config_now(cfg))
            if here and inspect.iscoroutine(error):
                # A `/say` further down its block waits for it.
                turns.run_command(repl_commands.say_when_finished(error),
                                  main=events.current_call().hook.handler.startswith("{"))
                error = None
            error = repl_commands.finished_here(error)
        else:
            handled, error = asyncio.run_coroutine_threadsafe(on_loop(line), turns.sup.loop).result()
        if not handled:
            parsed = jsrc_line.split_command(hook.handler)
            error = msgs.EVENT_HANDLER_COMMAND_UNSUPPORTED.words(value=parsed[0] if parsed else '<blank>')
        return events.EventHandlerResult(hook=hook, error=error)

    return dispatch


def _session_mcp_host(cfg, telemetry):
    if getattr(cfg, "mcp", None) is None or not getattr(cfg.mcp, "servers", ()):
        return None
    from .mcp.host import MCPHost

    return MCPHost(cfg.mcp, telemetry=telemetry)


def _isolation_lines() -> list[str]:
    """The banner's line naming the isolation border this run is under, if any."""
    found = _paths.isolation()
    if found is None:
        return []
    return [msgs.STARTUP_ISOLATED.line(layer=found.layer, by=found.marker or "--isolate")]


def _startup_banner(cfg: Config, state: ReplState, notices: list[str], errors: list[str]) -> str:
    """What the REPL prints into its scrollback when it is up: the MOTD
    (`js.motd`) raw with its colours reset after, then the startup line,
    notices and errors. An `on ^session_start` handler leaves the last two,
    and one that fails gives back the rest."""
    said = [*notices, *(msgs.failure_line(error) for error in errors)]
    text = motd.pick(settings.knob(state.settings, "MOTD_FILE"), settings.knob(state.settings, "MOTD_DIR"))
    opening = "\n".join([
        *([motd.lines_for_scrollback(text.rstrip("\r\n")) + motd.RESET] if text else []),
        msgs.STARTUP_TITLE.line(model=state.route(cfg).model or msgs.NO_MODEL.words(), agent=cfg.agent_id),
        *_isolation_lines(),
        "",
    ])
    if state.events.keeps_back("banner", before="session_start"):
        state.events.hold("session_start", "banner", lambda: print(opening))
        return "\n".join(said)
    return "\n".join([opening, *said])


def _prompt_origin(cfg: Config, agent: str) -> prompt_history.Origin:
    """Where a prompt typed now is recorded as typed: the working directory,
    the session's `--session` name, the agent. A read-only run's is the held chat's."""
    read_only = session_catalog.read_only(cfg.session_file)
    session_file = read_only.held if read_only is not None else cfg.session_file
    session = "" if session_file == Path(os.devnull) else session_store.display_name(session_file)
    return prompt_history.Origin(cwd=os.getcwd(), session=session, agent=agent)


def live_state(cfg, prompt_spec, *, messages: list[dict] | None = None,
                system: str | None = None, live_settings: dict | None = None, tool_registry=None) -> ReplState:
    """The REPL's live state for one session.

    It runs on ``cfg``'s route. Unset arguments come from ``cfg`` and
    ``prompt_spec``: the session file's replayed messages, the agent's system prompt, a copy of the
    configured settings, and the configured registry narrowed to the agent's
    tool selectors. The state's event hooks dispatch into this state."""
    if messages is None:
        messages = M.load_replay_messages(cfg.session_file)
    if system is None:
        system = prompt_spec.system
    if live_settings is None:
        live_settings = copy.deepcopy(cfg.settings) if isinstance(cfg.settings, dict) else {}
    fset.bind_settings(live_settings)
    # The store /set changes is the operator's: every agent draws its display
    # settings from it (`settings.display_value`).
    settings.bind_screen_settings(live_settings)
    if tool_registry is None:
        tool_registry = run_assembly.registry_for(cfg).select(prompt_spec.tool_selectors, tool_aliases=prompt_spec.tool_aliases,
                                                              subagents=prompt_spec.subagents, read_only=prompt_spec.read_only)
    state = ReplState(
        messages=messages,
        system=system,
        settings=live_settings,
        prompt_spec=prompt_spec,
        tool_registry=tool_registry,
        tool_selectors=prompt_spec.tool_selectors,
    )
    state.events.set_dispatcher(_event_dispatcher(state, cfg))
    return state


def _repl_history(cfg: Config, agent: Callable[[], str]) -> prompt_history.PromptHistory:
    """The input history of the REPL, in the session of ``cfg``, its prompts
    typed for ``agent``."""
    return prompt_history.PromptHistory(
        cfg.history_file,
        lambda: _prompt_origin(cfg, agent()),
        cwd_first=settings.knob(cfg.settings, "HISTORY_ORDER") == "cwd",
        limit=settings.knob(cfg.settings, "HISTORY_SIZE"),
    )


def _turn_user_index(messages: list[dict], user_message: dict) -> int | None:
    return next((index for index in reversed(range(len(messages))) if messages[index] == user_message), None)


def _attachment_room(cfg: Config, state: ReplState, messages: list[dict]) -> context_window.AttachmentRoom:
    """The room a message after ``messages`` has in the main agent's next request."""
    return context_window.attachment_room(cfg, state.system, messages, context=runtime.T.STOCK_CONTEXT,
                                          registry=state.tool_registry)


def _finished_task_notes(cfg: Config, state: ReplState, message: dict | None = None) -> list[str]:
    """One note, with its result, for each background task of the main agent
    that finished unread, and one with what came for it on the board."""
    main = runtime.T.STOCK_CONTEXT
    return task_jobs.completion_notes(
        main.task_owner, int(main.max_tool_result_bytes or 0),
        room_bytes=lambda: _attachment_room(
            cfg, state, state.messages if message is None else [*state.messages, message]).bytes,
    ) + board.notes(main.seat)


def _take_pending_notes(cfg: Config, state: ReplState, message: dict) -> list[str]:
    """The reminders queued since the last user message, and one for each
    background task that finished unread since then, removed from the queue."""
    queued, state.pending_notes = state.pending_notes, []
    return [*queued, *_finished_task_notes(cfg, state, conversation.noted(message, queued))]


def _wake_due(state: ReplState, stopped: float | None = None) -> bool:
    """SUBAGENT_WAKE is on, and a background task of the main agent finished
    unread or something came for it on the board; after the owner stopped a
    turn at ``stopped``, only what came on the board since."""
    main = runtime.T.STOCK_CONTEXT
    return (state.running and settings.knob(state.settings, "SUBAGENT_WAKE")
            and (stopped is None and bool(task_jobs.unread(main.task_owner)) or board.wake_due(main.seat, stopped or 0.0)))


def _new_work(state: ReplState, cfg: Config) -> str:
    """What a new task runs on unless told otherwise, for the agents view:
    the main agent's agent, model, effort and directory."""
    live = state.config_for_turn(cfg)
    effort = live.reasoning_effort or ""
    return f"{live.agent_id} {live.model}{'/' + effort if effort else ''} · {settings_file.shown(Path.cwd())}"


def _steer_mode(state: ReplState) -> str:
    return setting_values.steer_mode(
        settings.knob(state.settings, "STEER_MODE")
    )


@dataclass(eq=False)
class _Prompt:
    """A line typed for the main agent, or a message for it (a channel's push)."""

    message: str | dict
    # Typed at STEER_MODE=now while a turn ran: that turn takes it at its next tool boundary.
    steers: bool = False
    # Sent by `/say` in the jsrc or an `on` handler: shown when a turn takes it,
    # and never put in the input line.
    said: bool = False


@dataclass(eq=False)
class _Work:
    """A turn that carries no message of its own: the agent's startup
    exchanges, or an idle compaction. ^C cancels it like any other turn."""

    run: Callable[[], Coroutine]
    label: str


@dataclass(eq=False)
class _Command:
    """The slow part of a sent command, waiting for the one before it, or
    running as ``task``. ``context`` is the one it was sent in: its output
    goes to that window."""

    slow: Coroutine
    # Typed in the main window: what is typed there after it waits for it.
    main: bool
    context: contextvars.Context
    # The command as it was typed; "" when an event ran it.
    line: str = ""
    task: asyncio.Task | None = None


def _typed(item: _Prompt | _Work | _Command) -> str:
    """The line ``item`` was typed as; "" when no one typed it."""
    if isinstance(item, _Prompt):
        return item.message if isinstance(item.message, str) and not item.said else ""
    return item.line if isinstance(item, _Command) else ""


class Turns:
    """The session's main turns and what was sent and has not started.

    ``waiting`` holds that in the order it was sent: prompts, `_Work`, and
    commands, the one that runs included. It belongs to the loop: only its
    thread reads or changes it, and nothing that hands a line over waits.
    `advance` starts what can start. Turns run one at a time, which keeps
    ``state.messages`` single-writer while the input line stays live; the
    slow parts of commands run one at a time beside them. A prompt waits for
    the turn that runs and for the commands sent before it. With nothing
    waiting, what finished or came for the main agent starts a turn."""

    def __init__(self, cfg: Config, state: ReplState, telemetry: runtime.Telemetry,
                 sup: supervisor.Supervisor) -> None:
        self.cfg, self.state, self.telemetry, self.sup = cfg, state, telemetry, sup
        self.waiting: list[_Prompt | _Work | _Command] = []
        self.thread = threading.get_ident()
        # The session_start handlers, when a command of theirs has the first turn: that asks no model.
        self.opening: asyncio.Task | None = None
        # Whether the starting turn's `input` event is with its handlers.
        self._greeting = False
        # Called after each turn and command, with what it raised.
        self.on_end: Callable[[BaseException | None], None] = lambda error: None
        # Takes the message of a turn stopped before it showed anything, for the input line.
        self.take_back: Callable[[str], None] = lambda typed: None
        # What a turn runs in: `start`'s context, not that of what started it.
        self._context: contextvars.Context | None = None
        # Set while nothing runs and nothing waits.
        self._quiet = asyncio.Event()
        self._quiet.set()
        # When the owner stopped a turn or the background agents: what had come
        # for the agent by then starts no turn before his next line, or the
        # next task that ends by itself.
        self._stopped: float | None = None
        # Whether the message of a turn stopped before it has shown anything
        # goes back to the input.
        self._goes_back = True
        # Puts the message a typed /rewind took back in the input line, "" for
        # none, and shows how the chat ends now.
        self.rewound: Callable[[str], None] = lambda typed: None
        # The message js began the last turn with.
        self._own: dict | None = None
        # Messages of this run, each with the queued reminders in it.
        self._carried: list[tuple[dict, list[str]]] = []
        # The MCP servers whose channel instructions the model has been given.
        self._channel_instructed: set[str] = set()
        state.events.says_wait = lambda: any(isinstance(item, _Prompt) and item.said for item in self.waiting)

    def busy(self) -> bool:
        """Whether a turn or a command runs or waits."""
        return self.sup.turn_active() or bool(self.waiting)

    def holds_chat(self) -> bool:
        """Whether a turn has the message list: it has from the handlers of
        its `input` event on, which may still start a new chat. Those of
        session_start have it to themselves."""
        return self.sup.turn_active() and not (
            events.current_call() is not None and (self._greeting or self._opens()))

    async def quiet(self) -> None:
        """Return once nothing runs and nothing waits."""
        await self._quiet.wait()

    # What asks for a turn.

    def send(self, line: str) -> None:
        """A line typed for the main agent: it steers the running turn or
        waits for it, per STEER_MODE, or starts one."""
        self._stopped = None
        prompt = _Prompt(line, steers=self._steers())
        self._add(prompt)
        if not prompt.steers:
            self._say_queued(prompt)

    def _say_queued(self, item: _Prompt | _Work) -> None:
        if item in self.waiting and (ahead := self.waiting.index(item) + self.sup.turn_active()):
            msgs.say(msgs.QUEUED, ahead=ahead)

    def _steers(self) -> bool:
        """Whether the turn that runs takes a line sent now."""
        return self.sup.turn_active() and not self._opens() and _steer_mode(self.state) == "now"

    def _opens(self) -> bool:
        """Whether the session_start handlers still run."""
        return self.opening is not None and not self.opening.done()

    def say(self, text: str) -> None:
        """Send ``text`` for a `/say` nobody typed."""
        self._add(_Prompt(text, steers=self._steers(), said=True))

    def run_command(self, slow: Coroutine, *, main: bool, line: str = "") -> None:
        """Run the slow part of a command sent in the caller's context."""
        self._add(_Command(slow, main, contextvars.copy_context(), line))

    def channel_message(self, server: str, params: dict) -> None:
        """A push from an MCP server's channel, queued as a message."""
        content = params.get("content")
        if not isinstance(content, str) or not content.strip() or not self.state.running:
            return
        text = f"External MCP channel {json.dumps(server)}\n"
        if server not in self._channel_instructed:
            # The server's rules for its channel ride the first push from it.
            self._channel_instructed.add(server)
            instructions = self.state.mcp_host.server_instructions(server=server).get(server)
            if instructions:
                text += f"Server instructions: {instructions}\n"
        if isinstance(params.get("meta"), dict):
            text += f"Metadata: {json.dumps(params['meta'], ensure_ascii=False)}\n"
        self._add(_Prompt(history_record.js_message(text + "\n" + content)))

    def task_ended(self) -> None:
        """A background task of the main agent has ended."""
        self._stopped = None
        self.advance()

    def compact_when_idle(self) -> None:
        self._add(_Work(lambda: conversation.idle_compact_async(self.cfg, self.state), "idle compaction"))

    def rewind(self, back: int | None, *, typed: bool) -> None:
        """`conversation.rewind` of the main chat, once the turn that runs has
        ended. A ``typed`` one keeps its place among what was sent, a /compact
        that runs before it, and puts the message back in the input line. An
        `on` handler's goes before the lines that wait, which are no part of
        what it rewinds."""
        work = _Work(functools.partial(self._rewind, back, typed), "rewind")
        ahead = self.waiting if typed else itertools.takewhile(
            lambda item: isinstance(item, _Command) or isinstance(item, _Work) and item.label == "rewind", self.waiting)
        self.waiting.insert(sum(1 for _ in ahead), work)
        self.advance()
        if typed:
            self._say_queued(work)

    async def _rewind(self, back: int | None, typed: bool) -> None:
        """The last turn is the first message a handler goes back over, also
        one that js began or that the history holds nothing of."""
        state, left_out = self.state, self.state.left_out
        if typed and back is not None:
            left_out = left_out or None
        try:
            if left_out is None:
                removed, line = conversation.rewind(self.cfg, state.messages, runtime.T.STOCK_CONTEXT, back,
                                                    None if typed else self._own)
            elif back is None:
                raise ValueError(msgs.REWIND_NO_TOOL.said())
            elif back == 1:
                removed, line = [], left_out
            else:
                removed, line = conversation.rewind(self.cfg, state.messages, runtime.T.STOCK_CONTEXT, back - 1)
        except (OSError, ValueError) as exc:
            msgs.say(msgs.COMMAND_REFUSED, error=msgs.of_error(exc))
            if isinstance(exc, OSError) and exc.errno == errno.ESTALE:
                state.messages = M.load_replay_messages(self.cfg.session_file)
            return
        state.left_out = None
        if not removed and not line:
            return
        gone = {id(message) for message in removed}
        state.pending_notes[:0] = task_records.of_other_jobs(
            [note for message, notes in self._carried if id(message) in gone for note in notes], removed)
        conversation.say_rewound(back, removed, line)
        if typed:
            self.rewound(line)

    def _carry(self, message: dict, notes: list[str]) -> None:
        """Remember that ``message`` tells the model ``notes``, for a rewind."""
        if notes:
            held = {id(each) for each in self.state.messages}
            self._carried = [each for each in self._carried if id(each[0]) in held] + [(message, notes)]

    def greet(self) -> None:
        """Run the agent's startup exchanges first, in a chat with nothing in it."""
        if self.state.prompt_spec is not None and self.state.prompt_spec.exchanges and not self.state.messages:
            self.waiting.insert(0, _Work(self._startup_exchanges, "startup"))

    async def _startup_exchanges(self) -> None:
        """Run the agent's startup exchanges as the REPL draws a turn: each fired
        user line, then its reply as it streams."""
        state = self.state
        turn_cfg = state.config_for_turn(self.cfg)
        try:
            await agent_messages.initialize(
                turn_cfg, state.prompt_spec, state.messages, self.telemetry, system=state.system,
                tool_registry=state.tool_registry,
                sampling=login_defaults.sampling(turn_cfg),
                event_hooks=state.events, mcp_host=state.mcp_host,
                echo_user=display_mod.echo_user,
            )
        except (KeyboardInterrupt, asyncio.CancelledError):
            msgs.warn(msgs.TURN_INTERRUPTED)
        except snippets.SnippetError:
            raise
        except Exception as exc:  # noqa: BLE001
            await repl_state.say_failed(state, self.telemetry, exc)
        console.emit_event(self.telemetry, "turn_rule")

    def _add(self, item: _Prompt | _Work | _Command) -> None:
        self.waiting.append(item)
        self.advance()

    # What stops one.

    def interrupt(self, *, typing: bool = False) -> bool:
        """Stop the running turn, or with none the main window's command that
        runs; false when there is neither, or it has been told to stop already.
        What waits goes on after it. With nothing typed since, neither sent
        nor in the input line (``typing``), a turn that has shown nothing
        gives its message back. While a handler of session_start or `error`
        runs there is no more to a turn than that: only its command ends, and
        js's own error line shows. In a turn that is ending already it is the
        command of a handler the turn waits on."""
        if self.state.events.stop("session_start", "error"):
            return True
        if not self.sup.cancel_kind("turn"):
            return self.sup.turn_active() and self.state.events.stop() or self.stop_command(None, typing=typing)
        self._stopped = time.time()
        context = runtime.T.STOCK_CONTEXT
        context.stops.interrupted = bool(context.turn_status.tool)
        self._goes_back = not typing and not any(map(_typed, self.waiting))
        return True

    def running_command(self, pane: screen.Pane | None) -> _Command | None:
        """The command typed in ``pane``'s window, None for the main one, that runs."""
        return next((item for item in self.waiting if isinstance(item, _Command) and item.task is not None
                     and (item.main if pane is None else item.context.get(screen.writing_to) is pane)), None)

    def stop_command(self, pane: screen.Pane | None, *, typing: bool) -> bool:
        """Cancel `running_command`, its line back in the input when nothing was typed since."""
        command = self.running_command(pane)
        if command is None or command.task.cancelling():
            return False
        command.task.cancel()
        if command.line and not typing and not any(_typed(item) for item in self.waiting if item is not command):
            self.take_back(command.line)
        return True

    def stop_agents(self) -> bool:
        """Stop the main agent's background subagents; whether one ran. What
        they came to goes with the next message."""
        stopped = [job for job in task_jobs.jobs(runtime.T.STOCK_CONTEXT.task_owner)
                   if job.background and any([worker.stop() for worker in job.workers if not worker.stopped])]
        for job in stopped:
            job.quiet, self._stopped = True, time.time()
        return bool(stopped)

    def drop(self) -> list[_Prompt | _Work | _Command]:
        """Drop everything that waits, and return it. A command that runs goes on."""
        kept = [item for item in self.waiting if isinstance(item, _Command) and item.task is not None]
        dropped = [item for item in self.waiting if item not in kept]
        for item in dropped:
            if isinstance(item, _Command):
                item.slow.close()
        self.waiting = kept
        self._note_quiet()
        return dropped

    def stop_commands(self, pane: screen.Pane) -> None:
        """Cancel the command typed in ``pane``'s window that runs, and drop
        those that wait."""
        for item in [item for item in self.waiting if isinstance(item, _Command)
                     and item.context.get(screen.writing_to) is pane]:
            if item.task is not None:
                item.task.cancel()
            else:
                self.waiting.remove(item)
                item.slow.close()
        self._note_quiet()

    async def stop(self) -> None:
        """Drop what waits, cancel what runs and wait for it to end. Nothing
        starts after this."""
        self._context = None
        self.drop()
        self.sup.cancel_kind("turn")
        running = [job.task for job in self.sup.jobs("turn")]
        for command in self.waiting:
            command.task.cancel()
            running.append(command.task)
        if running:
            await asyncio.wait(running)

    # What starts one.

    def start(self) -> None:
        """Take up what waits, now and from here on, in the caller's context.
        What finished for the main agent before now goes with its first message."""
        self._context = contextvars.copy_context()
        self.waiting += [_Prompt(text, said=True) for text in self.state.to_say]
        self.state.to_say.clear()
        if self.waiting:
            self.advance()

    def advance(self) -> None:
        """Start what can start: a turn when none runs, a command when none
        runs. A line the running turn is to take ends what its tool waits on."""
        if self._context is not None:
            if not self.sup.turn_active() and (turn := self._next_turn()) is not None:
                run, label = ((turn.run(), turn.label) if isinstance(turn, _Work)
                              else (self._run_message(turn.message, said=turn.said), ""))
                job = self._context.copy().run(self.sup.spawn, run, kind="turn", label=label)
                job.task.add_done_callback(self._turn_ended)
            command = next((item for item in self.waiting if isinstance(item, _Command)), None)
            if command is not None and command.task is None:
                command.task = self.sup.loop.create_task(command.slow, context=command.context)
                command.task.add_done_callback(functools.partial(self._command_ended, command))
        if self.steering():
            runtime.T.STOCK_CONTEXT.stops.wake()
        self._note_quiet()

    def _note_quiet(self) -> None:
        if self.busy():
            self._quiet.clear()
        else:
            self._quiet.set()

    def _in_reach(self) -> list[_Prompt | _Work]:
        """What waits for a turn alone: nothing sent after a command that has
        not ended, except one of another window."""
        reach = itertools.takewhile(lambda item: not (isinstance(item, _Command) and item.main), self.waiting)
        return [item for item in reach if not isinstance(item, _Command)]

    def steering(self) -> list[_Prompt]:
        """The typed lines the running turn takes at its next tool boundary:
        none sent after a `_Work`, which has its place before them."""
        return [item for item in itertools.takewhile(lambda item: not isinstance(item, _Work), self._in_reach())
                if isinstance(item, _Prompt) and item.steers]

    def _next_turn(self) -> _Prompt | _Work | None:
        """Take what the next turn runs. Lines typed one after another become
        one message at STEER_MODE=batch, and so do those the last turn was
        steered with and never reached. With nothing waiting it is what
        finished or came for the main agent, when `_wake_due`."""
        found = self._in_reach()
        if not found:
            return _Work(self._wake, "wake") if not self.waiting and _wake_due(self.state, self._stopped) else None
        first, *rest = found
        self.waiting.remove(first)
        if isinstance(first, _Work) or not isinstance(first.message, str):
            return first
        batch = _steer_mode(self.state) == "batch"
        lines = [first.message]
        for item in rest:
            if not (isinstance(item, _Prompt) and isinstance(item.message, str) and item.said == first.said
                    and (batch or (first.steers and item.steers))):
                break
            self.waiting.remove(item)
            lines.append(item.message)
        return _Prompt("\n".join(lines), said=first.said)

    async def _wake(self) -> None:
        # What came is the board panel's and the agents pane's to show: the
        # chat gets only the agent's answer to it.
        finished = task_jobs.unread(runtime.T.STOCK_CONTEXT.task_owner)
        await self._run_message(history_record.js_message(snippets.render(
            "background-task-wake" if finished else "board-wake").strip()))

    def _turn_ended(self, task: asyncio.Task) -> None:
        self.on_end(None if task.cancelled() else task.exception())
        self.advance()
        if not self.busy():
            allocator.trim()

    def _command_ended(self, command: _Command, task: asyncio.Task) -> None:
        self.waiting.remove(command)
        self.on_end(None if task.cancelled() else task.exception())
        self.advance()

    async def _run_message(self, message: str | dict, *, said: bool = False) -> None:
        """Run a typed line, or a message, as one turn, then draw the turn
        rule under it. An error that escapes the turn is shown and ends it; a
        snippet failure ends the REPL."""
        try:
            await self._start(message, said)
        except snippets.SnippetError:
            raise
        except Exception as e:  # noqa: BLE001
            await repl_state.say_failed(self.state, self.telemetry, e)
        console.emit_event(self.telemetry, "turn_rule")

    def holds_echo(self, line: str) -> bool:
        """Whether an `on ^input` handler keeps back the echo of ``line``,
        which goes to the main agent: until the handler fails."""
        if not self.state.events.keeps_back("user_echo", before="input"):
            return False
        self.state.events.hold("input", "user_echo",
                               lambda: print(display_mod.user_line(pastes.shown(line)), end=""))
        return True

    def _show_said(self, text: str) -> None:
        """Show what `/say` sent, as the line of a user."""
        if not self.holds_echo(text):
            print(display_mod.user_line(text), end="")

    async def _start(self, message: str | dict, said: bool) -> None:
        """Build the user message of ``message``, put it in the history and
        run its turn. The files it names are read off the loop."""
        cfg, state = self.cfg, self.state
        typed = isinstance(message, str)
        state.left_out, self._own = "", None
        text, attachments = attach.split_repl_attachments(message) if typed else (message["content"], [])
        if said:
            self._show_said(message)
        try:
            self._greeting = True
            try:
                await repl_state.emit_repl_event(state, self.telemetry, "input",
                                                 text=text, attachments=attachments)
            finally:
                self._greeting = False
            if typed:
                if not said:
                    model_roles.limited.clear()
                text = skills.user_message(text, repl_state.disabled_skills(state))
            for job in self.sup.jobs("turn"):
                job.label = text[:40]
            turn_cfg = state.config_for_turn(cfg)
            user_message = message
            mode_note = conversation.mode_switch_note(cfg, "repl")
            if typed:
                # The notes that will follow the attachments take their room first.
                notes = [note for note in (mode_note, *conversation.switch_notes(turn_cfg, state.messages), *state.pending_notes) if note]
                before = [*state.messages, {"role": "user", "content": "\n\n".join(notes)}] if notes else state.messages
                user_message = await asyncio.to_thread(self._build, message, text, attachments, turn_cfg, before)
        except asyncio.CancelledError:
            await repl_state.emit_repl_event(state, self.telemetry, "cancel", reason="cancelled")
            if typed and not said:
                self.take_back(message)
            raise
        except snippets.SnippetError:
            raise
        except ValueError as e:
            # AttachmentError / SkillInvocationError (ValueErrors) or a login-gate
            # routing error from re-resolving the live model: degrade to one friendly
            # line, keep the REPL.
            msgs.say(msgs.FAILED, error=e)
            state.left_out = message if typed else ""
            return
        user_message = conversation.note_mode_switch(cfg, user_message, "repl")
        user_message = conversation.noted(user_message, conversation.switch_notes(turn_cfg, state.messages))
        notes = _take_pending_notes(turn_cfg, state, user_message)
        user_message = conversation.noted(user_message, notes)
        notes = [mode_note, *notes] if mode_note else notes
        self._carry(user_message, notes)
        state.left_out, self._own = None, None if typed else user_message
        state.messages[:] = M.balance_orphaned_tool_calls(state.messages)
        await self.run_turn(user_message, turn_cfg, notes, message if typed and not said else "")

    def _build(self, line: str, text: str, attachments: list, turn_cfg: Config, before: list[dict]) -> dict:
        """The user message of ``text`` and its attachments, after ``before``,
        with the ``line`` it was typed as where it says something else."""
        built = attach.build_user_message(
            text, attachments, turn_cfg, missing_ok=True, reference_over=turn_cfg.attachment_inline_max,
            room=lambda: _attachment_room(turn_cfg, self.state, before))
        line = pastes.shown(line)
        return built if built["content"] == line else {**built, "typed": line}

    async def _take_steer(self, turn_cfg: Config) -> dict | None:
        """What the running turn takes at a tool boundary: the lines typed
        since the last one, and the result of a background task that finished
        since. Skill expansion, attachment reads and encoding run in the
        executor. A setting an input hook changes applies from the next turn."""
        state, telemetry = self.state, self.telemetry
        typed = self.steering()
        if not typed:
            return self._handover(_finished_task_notes(turn_cfg, state))
        text = "\n".join(item.message for item in typed)
        for item in typed:
            if item.said:
                self._show_said(item.message)
        steer_text, attachments = attach.split_repl_attachments(text)
        await repl_state.emit_repl_event(state, telemetry, "input", text=steer_text, attachments=attachments)
        try:
            built = await asyncio.to_thread(lambda: self._build(
                text, skills.user_message(steer_text, repl_state.disabled_skills(state)),
                attachments, turn_cfg, state.messages))
        except snippets.SnippetError:
            raise
        except ValueError as e:
            msgs.say(msgs.FAILED, error=e)
            self._taken(typed)
            # A result that is due still goes to the model.
            return self._handover(_finished_task_notes(turn_cfg, state))
        # Lines and results are taken once the message is built: a turn
        # cancelled while it was being built has taken none.
        self._taken(typed)
        notes = _finished_task_notes(turn_cfg, state, built)
        steered = conversation.noted({**built, "steered": True}, notes)
        self._carry(steered, notes)
        return steered

    def _handover(self, notes: list[str]) -> dict | None:
        message = board.handover(notes)
        if message is not None:
            self._carry(message, notes)
        return message

    def _taken(self, lines: list[_Prompt]) -> None:
        self.waiting = [item for item in self.waiting if item not in lines]

    async def run_turn(self, user_message: dict, turn_cfg: Config, notes: list[str], typed: str = "") -> None:
        """One main turn on ``user_message``, then auto-compaction. The turn is
        `Conversation.turn`, which saves what it added however it ends; what the
        REPL adds is what it says of a turn that did not finish, and that one
        that added nothing leaves the history as it was (`_discard_unstarted`),
        unless the session ends with it.

        ``notes`` are the queued reminders ``user_message`` carries, ``typed``
        the line it was made of. A turn stopped with `interrupt` before it
        showed anything is as if never sent, its line back in the input; any
        other stopped one stays, with a note to the model that says so."""
        cfg, state, telemetry = self.cfg, self.state, self.telemetry
        context = runtime.T.STOCK_CONTEXT
        prior_request = context.cached_request
        self._goes_back, answered = True, False
        context.stops.interrupted = None
        chat = conversation.Conversation(turn_cfg, state.system, registry=state.tool_registry, context=context,
                                         telemetry=telemetry, messages=state.messages)
        try:
            await chat.turn(
                user_message,
                started=lambda: conversation.append_turn(cfg, user_message),
                reasoning_effort_override=turn_cfg.reasoning_effort,
                max_output_override=turn_cfg.max_output_tokens,
                sampling=login_defaults.sampling(turn_cfg),
                event_hooks=state.events,
                mcp_host=state.mcp_host,
                steer=lambda: self._take_steer(turn_cfg),
            )
            answered = True
            chat_title.after_turn(turn_cfg, state.messages)
            await conversation.maybe_auto_compact_async(turn_cfg, state)
        except asyncio.CancelledError:
            await repl_state.emit_repl_event(state, telemetry, "cancel", reason="cancelled")
            if answered:  # it was compacting
                console.emit_event(telemetry, "turn_rule")
                raise
            # With js ending there is no input line to give it back to: it stays in the chat.
            if (state.running and (self._goes_back or not typed)
                    and self._discard_unstarted(chat, user_message, notes, prior_request)):
                M.append_mark(cfg.session_file, "turn_aborted")
                if typed:
                    self.take_back(typed)
                raise
            M.append_mark(cfg.session_file, "turn_interrupted")
            if context.stops.interrupted is None:  # js quits
                state.messages[:] = M.balance_orphaned_tool_calls(state.messages)
                raise
            conversation.note_interrupted(chat, in_tool=context.stops.interrupted)
            console.emit_event(telemetry, "notice", fields={}, stderr=False, flush=False, message=msgs.TURN_INTERRUPTED_KEPT)
            console.emit_event(telemetry, "turn_rule")
            raise
        except snippets.SnippetError:
            self._discard_unstarted(chat, user_message, notes, prior_request)
            raise
        except Exception as e:  # noqa: BLE001
            await repl_state.say_failed(state, telemetry, e)
            if isinstance(e, OSError) and e.errno == errno.ESTALE:
                cache_keepalive.forget(context)
                state.messages = M.load_replay_messages(turn_cfg.session_file)
                return
            if self._discard_unstarted(chat, user_message, notes, prior_request):
                state.left_out = typed
            M.append_mark(cfg.session_file, f"error: {msgs.words_of(network_display.error_text(e))}")

    def _discard_unstarted(self, chat: conversation.Conversation, user_message: dict, notes: list[str],
                           prior_request: cache_keepalive.CachedRequest | None) -> bool:
        """Take the message of a turn that added nothing after it, or only
        reasoning, out of the history again, and queue its reminders for the
        next one. False when the turn did add something, which is kept."""
        messages = chat.messages
        index = _turn_user_index(messages, user_message)
        if messages and (index is None or any(message.get("tool_calls") or message.get("role") != "assistant"
                                              or history_record.said(message) for message in messages[index + 1:])):
            return False
        if chat.context.cached_request is not prior_request:
            cache_keepalive.forget(chat.context)
        if index is not None:
            del messages[index:]
        chat.save()
        self.state.pending_notes = [*notes, *self.state.pending_notes]
        self.state.left_out = ""
        return True


_HANGUP_WAIT_S = 3


def _quit_without_waiting() -> None:
    """Quit without waiting for a cancelled turn's tool call to return
    (`turn_dispatch.abandon_stuck_calls`), saying so the first time."""
    if turn_dispatch.abandon_stuck_calls():
        tool = runtime.T.STOCK_CONTEXT.turn_status.tool
        if tool:
            msgs.say(msgs.QUIT_NOT_WAITING_ON_TOOL, tool=tool)
        else:
            msgs.say(msgs.QUIT_NOT_WAITING)


def _echoes(line: str, state: ReplState) -> bool:
    """Whether a typed line shows in the scrollback: not when dispatch
    (`repl_commands.handle_command`) takes it as a command, a command or alias from the
    table or an invalid one; yes for what goes to the model, `/skill`, a
    markdown command and a slash-led message (`/usr/bin/x is broken`)."""
    if not line.startswith("/") or repl_commands.is_skill_invocation(line):
        return True
    verb = line[1:].split(maxsplit=1)[0].lower() if line[1:].strip() else ""
    if verb in repl_commands.COMMANDS or verb in state.aliases:
        return False
    return not repl_commands.is_unknown_command(line)


def _quits(line: str, state: ReplState) -> bool:
    """Whether a typed line ends the session: a quit word, or /quit or an
    alias of it."""
    if line in repl_state.QUIT_WORDS:
        return True
    parsed = jsrc_line.split_command(line) if line.startswith("/") else None
    if parsed is not None and parsed[0] not in repl_commands.COMMANDS and parsed[0] in state.aliases:
        parsed = jsrc_line.split_command(state.aliases[parsed[0]])
    return parsed is not None and parsed[0] == "quit"


def _bar_turning(sup: supervisor.Supervisor, windows: subagent_windows.SubagentWindows) -> bool:
    """Whether the status bar's throbber turns: the window on screen runs a
    turn (`Repl.status`). Subagents streaming in hidden windows change
    only the activity mark, which their windows redraw for themselves."""
    shown = windows.on_screen()
    return shown.busy() if shown is not None else sup.turn_active()


_status_line = fset.kept(status_bar.status_line)


def _top_title(session_file: Path) -> str | None:
    """What the top bar shows as the chat's title: without one, why js could write none."""
    title = session_text.title_shown(session_file)
    if title is None and (reason := chat_title.failure(session_file)):
        return msgs.TOPBAR_NO_TITLE.line(reason=reason)
    return title


async def _stop_tasks(tasks: list[asyncio.Task]) -> None:
    """Cancel ``tasks`` and wait for them to end. What one failed with is raised."""
    for task in tasks:
        task.cancel()
    for ended in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(ended, Exception):
            raise ended


@dataclass(eq=False)
class Repl:
    """One REPL session as `start_repl` settles it: the Config it starts on
    (`Turns.cfg` is the one it is on, which `/agent` changes), the live
    state, the input history and the startup banner.
    It builds the telemetry its turns report to and the completer; `run` runs
    the session over a screen, and sets what lives as long as that screen."""

    cfg: Config
    state: ReplState
    history: prompt_history.PromptHistory | None = None
    banner: str = ""
    save_session: bool = True
    telemetry: runtime.Telemetry = field(init=False)
    completer: replcomplete.JsCompleter = field(init=False)
    turns: Turns = field(init=False)
    windows: subagent_windows.SubagentWindows = field(init=False)
    app: Application = field(init=False)
    _seat: swarm.Agent = field(init=False)
    _keepalive: cache_keepalive.CacheKeepalive = field(init=False)
    # The closing of the screen, once `exit` or EOF has asked for it.
    _closing: asyncio.Future | None = field(init=False, default=None)
    # The terminal has closed, or a SIGTERM came.
    _hung_up: bool = field(init=False, default=False)
    # The signal that ended the session, 0 when none did.
    stopped_by: int = field(init=False, default=0)
    # The snippet failure that ends the session.
    _failure: snippets.SnippetError | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.telemetry = self.state.telemetry = runtime.Telemetry(
            session_file=self.cfg.session_file, trace_sink=debug_trace.open_trace(self.state.debug_file),
            hooks=self.state.events)
        self.completer = replcomplete.JsCompleter(
            commands=lambda: _command_completions(self.state),
            setting_keys=[spec.key for spec in settings.REGISTRY],
            fset_names=fset.names(),
            spell=replcomplete.hunspell_suggest,
            bare_words=repl_state.QUIT_WORDS,
        )

    async def run(self, build_screen=None) -> ReplState:
        """Run the session on the running event loop until its screen
        closes, and return its state. ``build_screen`` takes the keyword
        arguments of `screen.build_app`, which it defaults to, and returns
        the app that reads the input and the scrollback it shows. A snippet
        failure ends the session and is raised from here.

        Input, the active turn, and subagents all share the one event loop.
        Turn output lands in a window's scrollback and never touches the input
        line. ^C cancels the active turn instead of killing the process; a line
        typed during a turn steers it or queues behind it, per STEER_MODE."""
        async with contextlib.AsyncExitStack() as ending:
            self._start(ending, build_screen or screen.build_app)
            try:
                await self.app.run_async()
                if self._hung_up and os.isatty(0):
                    # The session picker, and some editors, leave the terminal as it is when told to end.
                    self.windows.windows.mouse.give_back()
            except (EOFError, OSError, KeyError):
                # A closed terminal can fail a read or a write before its SIGHUP is here; KeyError is
                # prompt_toolkit's, which cannot read it again after a picker.
                if not self._hung_up and not console.closed_terminals():
                    raise
                self._on_hangup()
        if self._failure is not None:
            raise self._failure
        return self.state

    def _start(self, ending: contextlib.AsyncExitStack, build_screen: Callable) -> None:
        """Build the session's parts and set them going. What undoes each goes
        on ``ending``, which runs it last first, however the session ends."""
        cfg, state, telemetry = self.cfg, self.state, self.telemetry
        loop, main = asyncio.get_running_loop(), runtime.T.STOCK_CONTEXT
        loop.set_default_executor(ThreadPoolExecutor(max_workers=32, thread_name_prefix="js-dispatch"))
        sup = supervisor.Supervisor(loop)
        turns = self.turns = Turns(cfg, state, telemetry, sup)
        turns.on_end = self._after
        turns.take_back = self._take_back
        turns.rewound = self._rewound

        def stop(number: int, _frame: object) -> None:
            # Not the loop's own handler: a loop that is stuck would never run it.
            console.end_within_limit(lambda: self.windows.windows.mouse.give_back())
            self.stopped_by = self.stopped_by or number
            loop.call_soon_threadsafe(self._on_hangup)

        for number in (signal.SIGTERM, signal.SIGHUP):
            # Python sets signal handlers on its main thread alone; `nohup` has SIGHUP ignored.
            if threading.current_thread() is threading.main_thread() and signal.getsignal(number) is signal.SIG_DFL:
                ending.callback(signal.signal, number, signal.signal(number, stop))
        if state.mcp_host is not None:
            ending.push_async_callback(state.mcp_host.close)

        async def ended() -> None:
            with contextlib.suppress(asyncio.CancelledError):  # a ^C, which ended the command of a handler
                await repl_state.emit_repl_event(state, telemetry, "session_end",
                                                 **repl_state.session_payload(state, turns.cfg))

        ending.push_async_callback(ended)
        # The main agent's seat on the board: its workers' posts and `js say`
        # reach it there, at its next tool call or as a wake when it is idle.
        self._seat = board.open_main(main, cfg)
        ending.callback(board.close, self._seat)
        # What that seat receives, on the screen's board panel: read from the
        # board's log, so the agent's inbox is left as it is.
        panel = board_panel.BoardPanel(self._seat, lambda: task_jobs.jobs(main.task_owner))
        # Each subagent a turn launches gets a window.
        windows = self.windows = subagent_windows.SubagentWindows(
            screen.Windows(), sup, run_benchmark=self._benchmark_runner(cli_options.current()))
        windows.parent_context = self._window_parent_context
        windows.give_back = self._give_back
        windows.rewound = self._rewound
        windows.stop_commands = turns.stop_commands
        # The operator's agents view of the main agent's task tree.
        agents = agents_view.AgentsView(
            lambda: task_jobs.jobs(main.task_owner),
            defaults=lambda: _new_work(state, turns.cfg),
            open_window=windows.show_worker,
            window_of=windows.window_of,
        )
        self._keepalive = cache_keepalive.CacheKeepalive(
            context=main,
            live=lambda: state.settings,
            busy=lambda: turns.busy() or main.turn_status.compacting,
            route=self._cache_route,
            compact=turns.compact_when_idle,
            telemetry=telemetry,
        )
        telemetry.pane = pane = self._build_screen(build_screen, agents, panel)
        ending.callback(setattr, telemetry, "pane", None)
        ending.enter_context(self._registered(agents))
        if windows.windows.mouse is not None:
            ending.enter_context(windows.windows.mouse.given_back())
        ending.enter_context(screen.capture_stdio(pane))
        ending.callback(network_display.install_sink, None)
        self._print_startup()
        background = [status_bar.tick(windows.windows.refresh, lambda: _bar_turning(sup, windows)),
                      agents_view.tick(agents), self._board_looks(panel),
                      self._settings_changes(), self._keepalive.run(), self._grok_lookup()]
        if state.mcp_host is not None:
            state.mcp_eager_ready = threading.Event()
            background.append(repl_agent_commands.connect_eager_mcp(state, cfg))
        ending.push_async_callback(_stop_tasks, [loop.create_task(work) for work in background])
        if (cap := run_cap.active()) is not None:
            # A --cap that runs out ends the session as ^D does: the
            # turn and its subagents stop, the chat is saved.
            cap.arm(lambda: loop.call_soon_threadsafe(self._on_eof))
            ending.callback(cap.disarm)
        if (opening := owning_loop.at_once(self._greet())) is not None:
            async def opened() -> None:
                await opening

            # A handler's command still runs: that is the first turn, and what is typed waits for it.
            turns.opening = opening
            turns.waiting.insert(0, _Work(opened, "session_start"))
        # From inside `_registered`, so every turn has its window opener.
        turns.start()
        # The first to run: stdout is still the scrollback while the turn ends,
        # so nothing it prints reaches the terminal after the screen has closed.
        ending.push_async_callback(self._stop_work)

    def _build_screen(self, build_screen: Callable, agents: agents_view.AgentsView,
                      panel: board_panel.BoardPanel) -> screen.Pane:
        """Build the app, with the main chat in its first window, whose pane
        this returns."""
        state, windows = self.state, self.windows
        app, scrollback = build_screen(
            prompt=fset.kept(display_mod.prompt),
            history=self.history,
            completer=self.completer,
            on_line=self._on_line,
            on_interrupt=self._on_interrupt,
            on_eof=self._on_quit,
            on_idle_interrupt=self._on_idle_interrupt,
            on_rewind=self._on_rewind,
            turn_active=self._running,
            status=self.status,
            topbar=self.topbar,
            editing_mode=lambda: settings.knob(state.settings, "EDITING_MODE"),
            echo=lambda line: self._takes(line) and _echoes(line, state) and not (
                windows.on_screen() is None and self.turns.holds_echo(line)),
            on_ex=self._on_ex,
            key_bindings=merge_key_bindings([clipimage.key_bindings(lambda: state.settings),
                                             pastes.key_bindings(lambda: state.settings)]),
            keymap=state.keymap,
            windows=windows.windows,
            agents=agents,
            board=panel,
        )
        self.app = app
        windows.windows.set_main(scrollback)
        windows.attach(app)
        agents.invalidate = panel.invalidate = windows.windows.invalidate
        if build_screen is screen.build_app and sys.stdin.isatty() and sys.stdout.isatty():
            app.output.write_raw(terminal_background.ASK)  # goes out with the first frame
        return windows.windows.main.pane

    @contextlib.contextmanager
    def _registered(self, agents: agents_view.AgentsView):
        """What the session registers in js's globals and in the live state
        while it runs, undone when it ends."""
        state, turns = self.state, self.turns
        loop, main = turns.sup.loop, runtime.T.STOCK_CONTEXT

        def task_settled(job: task_jobs.TaskJob) -> None:
            if job.depth == 0 and job.owner == main.task_owner and not job.quiet:
                with contextlib.suppress(RuntimeError):  # the loop has closed
                    loop.call_soon_threadsafe(turns.task_ended)

        supervisor.set_current(turns.sup)
        task_jobs.listener = task_settled
        main.delivers_task_results = True
        main.stops.message_waits = lambda: bool(turns.steering())
        opener = subagents.window_opener.set(self.windows.open)
        state.turns, state.windows, state.agents_view = turns, self.windows, agents
        if state.mcp_host is not None:
            state.mcp_host.channel_sink = turns.channel_message
        try:
            yield
        finally:
            if state.mcp_host is not None:
                state.mcp_host.channel_sink = None
            state.turns = state.windows = state.agents_view = None
            subagents.window_opener.reset(opener)
            main.delivers_task_results = False
            main.stops.message_waits = lambda: False
            task_jobs.listener = None
            supervisor.set_current(None)

    def _print_startup(self) -> None:
        """Print what js starts with, and start what loads while it is read."""
        cfg, state, turns = self.cfg, self.state, self.turns
        network_display.install_sink(lambda line: print(line, flush=True))
        if self.banner:
            print(self.banner)
        loading.first_turn(cfg.provider_id, cfg.provider_base_url)
        herdr.attach(state.events, tokens=lambda: herdr_tokens(turns.cfg, state),
                     chat=lambda: herdr_chat(cfg), resume=lambda: resume_command(turns.cfg, state))

    async def _greet(self) -> None:
        """Raise session_start, then queue the agent's startup exchanges."""
        state = self.state
        await repl_state.emit_repl_event(state, self.telemetry, "session_start",
                                         **repl_state.session_payload(state, self.cfg))
        if not state.running:
            return
        self._show_resume(state.messages, self.telemetry.pane)
        # The first turn, so its output streams into the scrollback instead of
        # being drawn after the fact.
        self.turns.greet()

    async def _stop_work(self) -> None:
        """End what still runs once the screen has closed: the turn, the
        windows' benchmarks and any other job."""
        sup = self.turns.sup
        await self.turns.stop()
        benchmarks = [job.task for job in sup.jobs("benchmark")]
        for task in benchmarks:
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*benchmarks, return_exceptions=True)
        if self._closing is not None:
            with contextlib.suppress(Exception):
                await self._closing
        for job in sup.jobs():
            job.task.cancel()

    # What runs beside the screen.

    async def _settings_changes(self) -> None:
        # An edit of a settings file reaches the session as a /set of what it changed.
        while True:
            await swarm.next_look(settings_watch.POLL_S)
            if self.state.settings_watch is not None and (reload := self.state.settings_watch.check()) is not None:
                repl_settings_commands.apply_reload(reload, self.state, self.turns.cfg)
                if self.state.route(self.turns.cfg).unread:
                    await self.state.read_lists(self.turns.cfg)

    async def _grok_lookup(self) -> None:
        cfg = self.state.config_for_turn(self.cfg)
        lookup = self.state.tool_registry.grok_lookup(cfg, cfg.model)
        # With no model at all the first screen has its line already.
        if lookup is not None and cfg.model and await asyncio.to_thread(lookup.heard.wait) and not lookup.places():
            msgs.say_said(await asyncio.to_thread(lookup.why_not))

    async def _board_looks(self, panel: board_panel.BoardPanel) -> None:
        # The panel shows a message that came, and the main agent wakes to one.
        while True:
            await swarm.next_look()
            if panel.poll():
                panel.invalidate()
            if board.wake_due(self._seat):
                self.turns.advance()

    # What the input line and the keys do.

    def _takes(self, line: str) -> bool:
        """Whether a sent line is read: once the session ends only another
        `exit` is, which stops the wait on a tool call nothing can interrupt."""
        return self.state.running or _quits(line, self.state)

    def _on_line(self, line: str) -> None:
        """A line sent from the input line, taken as Enter is read: a command,
        or text for the agent of the window on screen."""
        if not line or not self._takes(line):
            return
        shown = self.windows.on_screen()
        # A command and a subagent get the line as text; a turn attaches its images.
        text = pastes.shown(line)
        try:
            if shown is None:
                if not self._command(text, None):
                    self.turns.send(line)
            else:
                sent = None
                with screen.writing(shown.pane):
                    try:
                        if not self._command(text, shown):
                            sent = skills.user_message(text, repl_state.disabled_skills(self.state))
                    except skills.SkillInvocationError as error:
                        msgs.say(msgs.FAILED, error=error)
                if sent is not None:
                    shown.send(text, sent)
        except snippets.SnippetError as error:
            self._fail(error)
        if not self.state.running and self._failure is None:
            self._close()

    def _command(self, line: str, shown: subagent_windows.SubagentWindow | None) -> bool:
        """Run ``line`` when it is a command, its output going to the window it
        was typed in. False when it is none."""
        outcome = repl_commands.handle_command(line, self.state, self.turns.cfg, window=shown)
        if inspect.iscoroutine(outcome):
            self.turns.run_command(outcome, main=shown is None, line=line)
        return bool(outcome)

    async def _on_ex(self, line: str, editor: screen.InputEditor) -> None:
        await exline.run_ex(
            line,
            editor,
            is_command=lambda verb: verb in repl_commands.COMMANDS or verb in self.state.aliases,
            dispatch=self._on_line,
        )

    def _running(self) -> bool:
        """Whether the window on screen runs something Esc stops."""
        shown = self.windows.on_screen()
        return (_bar_turning(self.turns.sup, self.windows)
                or self.turns.running_command(None if shown is None else shown.pane) is not None)

    def _on_interrupt(self) -> bool:
        """^C and Esc: stop what runs in the window on screen. A js that ends
        cuts a subagent off (`_stop_work`), and says so when the chat is resumed."""
        shown, typing = self.windows.on_screen(), bool(self.app.layout.get_buffer_by_name(DEFAULT_BUFFER).text)
        stopped = (self.turns.interrupt(typing=typing) if shown is None or self._closing is not None
                   else shown.cancel() or self.turns.stop_command(shown.pane, typing=typing))
        if not stopped and (tool := self._context_on_screen().turn_status.tool):
            self.windows.windows.hint(msgs.TURN_STILL_STOPPING.body(tool=tool))
        return stopped

    def _on_idle_interrupt(self) -> None:
        if self.windows.on_screen() is None and self.turns.stop_agents():
            msgs.say(msgs.AGENTS_STOPPED)

    async def _on_rewind(self) -> None:
        """Esc twice on an empty line: take the chat back to before the message
        the owner picks, its text in the input line."""
        turns = self.turns
        if turns.busy():
            return
        if turns.cfg.session_file == Path(os.devnull):  # the history is all there is of the chat
            wrote = [message for message in self.state.messages if M.user_wrote(message) is not None]
            typed = list(range(-len(wrote), 0))
            pick = functools.partial(session_picker.pick_unsaved, wrote)
        else:
            typed = (await asyncio.to_thread(session_text.current, turns.cfg.session_file)).replayed()
            pick = functools.partial(session_picker.pick_message, turns.cfg.session_file, typed)
        if self.windows.on_screen() is not None or not typed:
            return
        chosen = await asyncio.to_thread(pick)
        if chosen is None:
            return
        if turns.busy():
            msgs.say(msgs.TURN_RUNNING, command="rewind")
            return
        self.windows.windows.main.scrollback.clear()
        # A line of which the history holds nothing is the first that /rewind goes back over.
        turns.rewind(sum(number >= chosen for number in typed) + bool(self.state.left_out), typed=True)

    def _context_on_screen(self) -> runtime.ToolContext:
        """The context of the agent whose window is on screen."""
        shown = self.windows.on_screen()
        return getattr(shown, "context", None) or runtime.T.STOCK_CONTEXT

    async def _on_quit(self) -> None:
        """A quit key: with work beside the main agent's turn, which ends with
        js, the owner is asked first."""
        main = runtime.T.STOCK_CONTEXT
        agents = [(worker.handle, worker.label) for job in task_jobs.jobs(main.task_owner)
                  for worker in job.nodes() if worker.running() and not worker.stopped]
        agents += [(window.agent, window.label()) for window in self.windows.suites()]
        work = [msgs.QUIT_WORK_AGENT.words(handle=handle, label=label) for handle, label in agents]
        work += [msgs.QUIT_WORK_SHELL.words(command=" ".join(command.split())) for command in shell.left_running()]
        if main.kernel is not None and (cell := main.kernel.running) is not None and cell.left:
            work.append(msgs.QUIT_WORK_CELL.words(code=" ".join(cell.code.split())))
        work += [msgs.QUIT_WORK_TERMINAL.words(name=name) for name in main.terminal_sessions]
        if work and await asyncio.to_thread(picker.ask, msgs.QUIT_WORK.words(), [msgs.QUIT_WORK_STOPS.words(), *work],
                                            [msgs.QUIT_WORK_EXIT.words(), msgs.QUIT_WORK_STAY.words()]) != 0:
            return
        await self._on_eof()

    def _on_eof(self) -> asyncio.Future:
        self.state.running = False
        return self._close()

    def _on_hangup(self) -> None:
        """The terminal closes, or a SIGTERM came: the session ends as ^D ends
        it, and what it started with it. Nobody is there to press ^D again, so a
        tool call nothing can interrupt is waited for no longer than
        _HANGUP_WAIT_S."""
        if self._hung_up:  # a shell passes the SIGHUP on that js gets from the terminal too
            return
        self._hung_up = True
        console.leave_closed_terminals()
        # What js runs without the terminal has a group of its own; an editor or
        # the session picker, which the screen waits for, is in js's.
        console.signal_children(signal.SIGTERM, os.getpgrp())
        self._on_eof()
        self.turns.sup.loop.call_later(_HANGUP_WAIT_S, self._on_eof)

    def _after(self, error: BaseException | None) -> None:
        """A turn or a command's slow part has ended, with ``error`` when it
        failed: a snippet failure ends the session, any other is shown. One
        that ended the session (`on turn_end quit`) closes the screen."""
        if isinstance(error, snippets.SnippetError):
            self._fail(error)
        elif error is not None:
            msgs.say(msgs.FAILED, error=network_display.error_text(error))
        if not self.state.running and self._failure is None and self._closing is None:
            self._close()

    def _close(self) -> asyncio.Future:
        """End the session. exit and EOF cancel a running turn as ^C does. The
        screen closes once it has ended, so everything the turn prints lands in
        the scrollback. A turn already told to stop that still runs waits on a
        tool call nothing can interrupt: quitting stops waiting for it, and the
        process exit ends the call."""
        if any(job.task.cancelling() for job in self.turns.sup.jobs("turn") if not job.task.done()):
            _quit_without_waiting()
            self.state.events.stop(quitting=True)
        if self._closing is None:
            self._closing = asyncio.ensure_future(self._close_screen())
        return self._closing

    def _give_back(self, typed: str) -> None:
        """Lines that no turn took go back to the input line, unless it closes."""
        if self._closing is None:
            screen.give_back(self.app, typed)

    def _take_back(self, message: str) -> None:
        """A message goes back to the input line as if it had never been sent."""
        self.windows.windows.main.scrollback.take_back(message)
        self._give_back(message)

    def _rewound(self, line: str, window: subagent_windows.SubagentWindow | None = None) -> None:
        """A chat was moved back: show its end, and give the input line the
        ``line`` it was taken back to."""
        if self._closing is None:
            chat = (self.state.messages, self.telemetry.pane) if window is None else (window.messages, window.pane)
            self._show_resume(*chat)
            screen.give_back(self.app, line)

    async def _close_screen(self) -> None:
        if dropped := self.turns.drop():
            msgs.say(msgs.DROPPED_QUEUED, prompts=msgs.plural(len(dropped), "queued prompt"))
        await self.turns.stop()
        self.app.exit()

    def _fail(self, error: snippets.SnippetError) -> None:
        """End the session on a snippet failure, which `run` raises."""
        self._failure = error
        self.state.running = False
        with contextlib.suppress(Exception):  # the screen has closed already
            self.app.exit()

    # What the screen shows.

    async def idle(self) -> None:
        """Return once every line the running session has taken has had its
        turn end."""
        await self.turns.quiet()

    def topbar(self, width: int) -> str | None:
        """The top bar, `width` columns wide; None when TOPBAR_FORMAT is none."""
        fmt = status_bar.topbar_format()
        return None if fmt is None else self.status(width, fmt=fmt, top=True)

    def status(self, width: int, *, fmt: str | None = None, top: bool = False) -> str:
        """The status bar, `width` columns wide, from live state: what is
        running, on what, how full. In a subagent's window it is that
        subagent's: its model, agent, session and turn."""
        cfg, state, windows = self.turns.cfg, self.state, self.windows.windows
        main = context = runtime.T.STOCK_CONTEXT
        agent_id, session_file = cfg.agent_id, cfg.session_file
        fmt = status_bar.status_format() if fmt is None else fmt
        provider = model = None
        if status_bar.codes(fmt) & {"r", "p", "m"}:
            route = state.route(cfg)
            provider, model = route.provider_id, route.model
        effort = repl_state.live_reasoning_effort(state.settings, cfg.reasoning_effort)
        shown = self.windows.on_screen()
        benchmark = shown is not None and shown.benchmark
        if shown is not None:
            agent_id, session_file = shown.agent, None
            if benchmark:
                provider = model = context = effort = None
            elif isinstance(shown, subagent_windows.SubagentWindow):
                launch, route, context = shown.launch or {}, shown.config or shown.picked_route, shown.context
                provider, model, effort = launch.get("provider"), launch.get("model"), launch.get("effort") or None
                session_file = Path(launch["session_file"]) if launch.get("session_file") else None
                if route is not None:
                    provider, model = route.provider_id, route.model
                    effort = getattr(route, "reasoning_effort", None) or effort
        if provider and isinstance(model, str) and model.startswith(f"{provider}/"):
            model = model[len(provider) + 1:]
        prompt_tokens = int(getattr(context, "last_prompt_tokens", 0) or 0)
        cached_tokens = int(getattr(context, "last_cached_tokens", 0) or 0)
        phase, output_tokens, throbber, keepalive = "", None, "", None
        if _bar_turning(self.turns.sup, self.windows):
            now = time.monotonic()
            throbber = status_bar.throbber_frame(now)
            if benchmark:
                phase = msgs.WINDOW_BENCH_LABEL.words()
            elif context is not None:
                phase, output_tokens = status_bar.turn_centre(context.turn_status, now=now)
        elif context is main and self._keepalive.next_at is not None:
            keepalive = cache_keepalive.clock_text(self._keepalive.next_at)
        below = None
        if windows.below():
            default = keys_mod.default_keymap()
            below = msgs.STATUS_BELOW.with_keymap(state.keymap or default, default).line()
        return _status_line(
            width,
            clock=time.strftime("%H:%M"),
            provider=provider,
            model=model,
            context_tokens=int(getattr(context, "context_tokens", 0) or 0),
            phase=phase,
            output_tokens=output_tokens,
            throbber=throbber,
            agent_id=agent_id,
            session_short=status_bar.session_short(session_file) if session_file is not None else None,
            cache_pct=usage_display.cache_percent(cached_tokens, prompt_tokens),
            cost=usage_display.status_text(usage_mod.totals(session_file)) if session_file is not None else None,
            cap=run_cap.status_text(),
            window=windows.current if len(windows.numbers()) > 1 else None,
            activity=tuple(windows.activity()),
            keepalive=keepalive,
            below=below,
            effort=effort,
            editing=settings.knob(state.settings, "EDITING_MODE"),
            fmt=fmt,
            title=_top_title(session_file) if top and session_file is not None else None,
            directory=settings_file.shown(Path.cwd()) if top else None,
        )

    def _show_resume(self, messages: list[dict], pane: screen.Pane) -> None:
        """Draw the last RESUME_EXCHANGES exchanges of ``messages`` in ``pane``
        through what draws a turn, so what is folded unfolds as in a live one."""
        live = self.state.settings
        count = settings.knob(live, "RESUME_EXCHANGES")
        replay = runtime.Telemetry(None)
        replay.pane = pane
        context = SimpleNamespace(config=SimpleNamespace(settings=live))
        emit = functools.partial(console.emit_event, replay)
        stream = output.Key()
        emit("stream_open", stream=stream)
        for kind, part in resume_view.resume_parts(messages, count if isinstance(count, int) else 0):
            if kind == "user":
                console.settle_tool_trace(replay)
                emit("user_echo", text=part)
                emit("stream_open", stream=stream)
            elif kind == "reasoning":
                emit("reasoning", stream=stream, text=part, debug=display_mod.debugging(live), suppressed=False)
                emit("reasoning_end", stream=stream, tokens=None)
            elif kind == "answer":
                emit("answer", stream=stream, text=part, markdown=display_mod.markdown_enabled(live), suppressed=False)
                emit("answer_end", stream=stream, suppressed=False)
            else:
                name, args, result = part
                opened = console.trace_call(replay, context, name, args)
                console.trace_result(replay, context, name, M.NOT_RECORDED if result is None else result,
                                     args=args, exchange=opened)
        console.settle_tool_trace(replay)

    # What its windows and the cache keepalive ask it for.

    def _benchmark_runner(self, options: cli_options.RunOptions):
        async def run_benchmark(owner):
            cfg = self.turns.cfg
            suite = repl_benchmark.Suite(owner.agent, owner.benchmark_dirs, tuple(P.config_roots(cfg)), cfg.project_dir,
                                     options, self.save_session)
            code = await repl_benchmark.run(suite, self.state.config_for_turn(cfg), cwd=Path.cwd(),
                                        write=owner.scrollback.append)
            owner.scrollback.flush()
            return code

        return run_benchmark

    def _window_parent_context(self):
        """A window's subagent launches from the main conversation, on its live settings."""
        context = copy.copy(runtime.T.STOCK_CONTEXT)
        context.config = self.state.config_for_turn(self.turns.cfg)
        turn_settings.install(context, context.config)
        context.tool_call_hooks = self.state.events
        context.delivers_task_results = False
        # Its agents report to the owner, who launched them, not to the main agent.
        context.seat = board.OwnerSeat(self._seat.room)
        return context

    def _cache_route(self):
        active = self.state.config_for_turn(self.turns.cfg)
        return (active.model, active.provider_id, active.provider_base_url, active.provider_api_key,
                model_client.turn_headers(active.provider_headers, active))


def start_repl(args: argparse.Namespace, sources: InvocationSources, agent: str | None) -> int:
    """The REPL: resume the session on its stamped model and its recorded
    system prompt, seed the live settings from the flags, run the jsrc, then
    the loop. Its exit code."""
    os.environ["JS_MODE"] = "repl"
    session_catalog.session_leases.start["mode"] = "repl"
    # The screen, which opens later, covers what is printed now.
    held: list[output.OutputEvent] = []
    try:
        with output.using_sink(SimpleNamespace(emit=held.append)):
            opened = run_opening.open_run(args.session, sources, run_assembly.REPL, save=not args.no_save, agent_id=agent,
                                          model=args.model, reasoning=args.reasoning, caller_key=args.session_key)
    except run_assembly.RunNotSettled as e:
        for event in held:
            output.emit(event)
        msgs.warn(msgs.FAILED, error=e.shown)
        return 2
    cfg, settled, resumed, prompt_spec = opened.config, opened.settled, opened.settled.resume, opened.settled.prompt_spec
    M.append_mark(cfg.session_file, "session_start")
    # They go out with the banner, which the screen shows before its prompt.
    said = [event.fields["message"].said(**event.fields["fields"]) for event in held if event.name == "notice"]
    notices = [msgs.line_for(notice.message, **notice.fields) for notice in (*said, *opened.notices)]
    if resumed.from_stamp:
        args.model = resumed.model
    # The live state resolves the agent and login layers every turn. Compared
    # with what the resumed model and agent resolve to, not the startup model.
    resumed_reasoning = resumed.layer.get("EFFORT")
    if resumed_reasoning is not None and resumed_reasoning == login_defaults.for_turn(
            login_defaults.with_agent(cfg, prompt_spec)).reasoning_effort:
        resumed_reasoning = None
    keymap, key_errors = keys_mod.load(keys_mod.keys_file(cfg.settings))
    live_settings = copy.deepcopy(cfg.settings) if isinstance(cfg.settings, dict) else {}
    reasoning = args.reasoning if args.reasoning is not None else resumed_reasoning
    if reasoning is not None:
        settings.set_dotted(live_settings, ("EFFORT",), reasoning)
    if args.max_out is not None:
        settings.set_dotted(live_settings, ("OUTPUT_TOKENS_MAX",), args.max_out)
    state = live_state(
        cfg, prompt_spec,
        messages=opened.messages,
        system=settled.system,
        live_settings=live_settings,
        tool_registry=settled.registry,
    )
    state.keymap = keymap
    state.explicit_endpoint = sources.explicit_endpoint
    state.debug_file = Path(args.debug_file).expanduser() if args.debug_file else None
    # A resumed session's reasoning is this session's own choice.
    state.live_resume = resumed.layer
    state.pending_notes += opened.reminders
    files = config_files(Path(getattr(cfg, "project_dir", None) or Path.cwd()), sources)
    rc_errors = repl_commands.run_rc_commands(state, cfg, files)
    pick = state.route(cfg).pick
    no_model = [pick.refusal()] if pick is not None and not pick.entry else []
    repl_settings_commands.mark_saved(state, cfg)
    state.settings_watch = settings_watch.SettingsWatch(files)
    # The settled config still names the session that a -n run reads.
    history = _repl_history(settled.config, lambda: state.config_now(cfg).agent_id)
    session = Repl(cfg, state, history,
                   _startup_banner(cfg, state, [*notices, *state.to_show], [*rc_errors, *key_errors, *no_model]),
                   save_session=not args.no_save)
    state.mcp_host = _session_mcp_host(cfg, session.telemetry)
    # How long a busy worker thread may keep the loop from the interpreter. A
    # key and its frame let go of it some fifteen times (each read, write and
    # stat), so Python's 5 ms made a letter wait 80 ms beside one.
    sys.setswitchinterval(0.0005)
    try:
        owning_loop.run_owning_loop(session.run())
    finally:
        if session.telemetry.trace_sink is not None:
            session.telemetry.trace_sink.close()
        if not any(reminder in state.pending_notes for reminder in opened.reminders):
            opened.told()
    try:
        session_text.refresh(session.turns.cfg.session_file)
    except Exception as exc:  # noqa: BLE001 - it is derived: the summary and a switch to another chat go on
        msgs.warn(msgs.ERROR_OF_KIND, kind=type(exc).__name__, error=exc)
    code = 128 + signal.SIGTERM if session.stopped_by == signal.SIGTERM else 0
    if (cap := run_cap.active()) is not None and cap.ran_out is not None:
        message, fields = cap.ran_out_line()
        msgs.warn(message, **fields)
        code = run_cap.EXIT
    print_exit_summary(session.turns.cfg, state)
    if code == 0 and state.switch_session is not None:
        # A run its cap ended starts no other in its place.
        pending_switch.update(target=state.switch_session)
    if turn_dispatch.stranded_calls() and not pending_switch:
        _exit_leaving_stranded_calls(code)
    return code


def _exit_leaving_stranded_calls(code: int) -> None:
    """End the process now with ``code``. A tool call the operator quit on
    still runs on its worker thread, and a normal exit joins that thread: it
    would wait for the call forever. The exit handlers run first, as on a
    normal exit."""
    atexit._run_exitfuncs()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
