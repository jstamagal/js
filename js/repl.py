"""The interactive REPL: startup, the loop that reads lines while a turn
runs, the turns it runs one at a time, steering, the status bar, and the
`/session` switch that replaces the process once the screen has closed.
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
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from prompt_toolkit.application import Application
from prompt_toolkit.key_binding import merge_key_bindings

from . import (
    agent_messages,
    agents_view,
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
    jsrc_line,
    keys as keys_mod,
    login_defaults,
    memory as M,
    messages as msgs,
    model_client,
    motd,
    network_display,
    owning_loop,
    pastes,
    paths as _paths,
    persona as P,
    prompt_commands,
    prompt_history,
    repl_agent_commands,
    repl_benchmark,
    repl_commands,
    repl_session_commands,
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
    tool_display,
    turn_dispatch,
    turn_settings,
    usage as usage_mod,
    usage_display,
)
from .config import Config, InvocationSources, config_files
from .repl_state import ReplState
from .toolkit import subagents, task_jobs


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
    if state.switch_session is None and session_summary.print_box(
            cfg.session_file, state.started, only_if_used=True,
            resume=resume_command(cfg, state)):
        return
    print_resume_hint(cfg, state)


# The session `/session` chose, run once the REPL has closed: {"target"}.
pending_switch: dict[str, object] = {}


def _queue_switch(state: ReplState) -> None:
    target = state.switch_session
    if isinstance(target, session_picker.SessionTarget):
        pending_switch.update(target=target)


def exec_session(target: session_picker.SessionTarget) -> None:
    """Replace this process with js resuming `target` in its own directory
    and agent, with the run options it carries. Resume with none puts it back
    on its last-stamped model."""
    session_picker.enter_session_dir(target)
    argv = [sys.executable, "-m", "js", *command_line.argv(
        ("--session", str(target.path)),
        ("-a", target.agent or None),
        ("-C", target.cwd if target.jailed and target.cwd else None),
        *command_line.isolate_argv(),
    ), *target.options, *(cap.argv() if (cap := run_cap.active()) is not None else ())]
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
    kernel cell's tool call raises its events on the cell's thread, where a
    command that reads or changes the live state is run on the loop."""

    async def on_loop(line: str) -> tuple[bool, str | None]:
        handled, outcome = repl_commands.run_command(line, state, cfg)
        return handled, await repl_commands.finished(outcome)

    def dispatch(hook: events.EventHook, emission: events.EventEmission) -> events.EventHandlerResult:
        line = setcmd.expand_line(hook.handler, state.settings)
        turns = state.turns
        here = turns is not None and threading.get_ident() == turns.thread
        if turns is None or here or repl_commands.standalone(line) is not None:
            handled, error = repl_commands.run_command(line, state, cfg)
            if here and inspect.iscoroutine(error):
                turns.run_command(repl_commands.say_when_finished(error), main=False)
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
    notices and errors."""
    text = motd.pick(settings.knob(state.settings, "MOTD_FILE"), settings.knob(state.settings, "MOTD_DIR"))
    return "\n".join([
        *([motd.lines_for_scrollback(text.rstrip("\r\n")) + motd.RESET] if text else []),
        msgs.STARTUP_TITLE.line(),
        msgs.STARTUP_AGENT.line(agent=cfg.agent_id),
        msgs.STARTUP_MODEL.line(model=state.route(cfg).model),
        msgs.STARTUP_PROMPT.line(prompt=", ".join(map(str, cfg.prompts_dir)) if isinstance(cfg.prompts_dir, tuple) else cfg.prompts_dir),
        msgs.STARTUP_MEMORY.line(memory=cfg.session_file),
        *_isolation_lines(),
        "",
        msgs.STARTUP_HINT.line(),
        "",
        *notices,
        *(msgs.failure_line(error) for error in errors),
    ])


def _prompt_origin(cfg: Config) -> prompt_history.Origin:
    """Where a prompt typed now is recorded as typed: the working directory,
    the session's `--session` name, the agent. A read-only run's is the held chat's."""
    read_only = session_catalog.read_only(cfg.session_file)
    session_file = read_only.held if read_only is not None else cfg.session_file
    session = "" if session_file == Path(os.devnull) else session_store.display_name(session_file)
    return prompt_history.Origin(cwd=os.getcwd(), session=session, agent=cfg.agent_id)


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
                                                              subagents=prompt_spec.subagents)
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


def _repl_history(cfg: Config) -> prompt_history.PromptHistory:
    """The input history of the REPL."""
    return prompt_history.PromptHistory(
        cfg.history_file,
        lambda: _prompt_origin(cfg),
        cwd_first=settings.knob(cfg.settings, "HISTORY_ORDER") == "cwd",
        limit=settings.knob(cfg.settings, "HISTORY_SIZE"),
    )


def _turn_user_index(messages: list[dict], user_message: dict) -> int | None:
    for index in range(len(messages) - 1, -1, -1):
        if messages[index] is user_message or messages[index] == user_message:
            return index
    return None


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
    return [*queued, *_finished_task_notes(cfg, state, _with_notes(message, queued))]


class _Asked:
    """Whether what lands in the main window now is what the owner asked for:
    what a line he sent prints (its command, the turn it starts or steers),
    the rest of a turn his ^C stops, and js's own startup. What lands while he
    asked for nothing (a board wake, a background task's result, a subagent's
    line while he is idle) is unasked: it leaves his view where it is
    (`Scrollback.unasked`), and the status bar says there is output below."""

    def __init__(self, sup: supervisor.Supervisor) -> None:
        self._sup = sup
        # Owner actions whose output may still be on its way to the screen.
        self._acting = 0
        # Whether the turn that runs now is the owner's; js's startup counts as one.
        self.turn = True
        # The main window's `Scrollback.release`: a view held while the
        # owner asked for nothing follows the tail again when his turn starts.
        self.release: Callable[[], None] = lambda: None

    def unasked(self) -> bool:
        return not (self._acting or self.turn)

    @contextlib.contextmanager
    def acting(self):
        """An owner action: what it prints is asked for, the writes it queued
        on the loop included, which land before the count goes down."""
        self._acting += 1
        try:
            yield
        finally:
            self._sup.loop.call_soon(self._done_acting)

    def _done_acting(self) -> None:
        self._acting -= 1

    def turn_starts(self, asked: bool) -> None:
        """A turn starts, the owner's or not."""
        self.turn = asked
        if asked:
            self.release()

    def turn_ended(self) -> None:
        """A turn, or js's startup, has ended: once the writes it queued on
        the loop have landed, what arrives with no turn running is unasked."""
        self._sup.loop.call_soon(self._none_runs)

    def _none_runs(self) -> None:
        self.turn = self.turn and self._sup.turn_active()


def _wake_due(state: ReplState) -> bool:
    """SUBAGENT_WAKE is on, and a background task of the main agent finished
    unread or something came for it on the board."""
    main = runtime.T.STOCK_CONTEXT
    return (state.running and bool(settings.live_bool_setting(state.settings, ("SUBAGENT_WAKE",), True))
            and (task_jobs.unread(main.task_owner) or board.wake_due(main.seat)))


def _new_work(state: ReplState, cfg: Config) -> str:
    """What a new task runs on unless told otherwise, for the agents view:
    the main agent's agent, model, effort and directory."""
    live = state.config_for_turn(cfg)
    effort = live.reasoning_effort or ""
    return f"{live.agent_id} {live.model}{'/' + effort if effort else ''} · {settings_file.shown(Path.cwd())}"


def _with_notes(message: dict, notes: list[str]) -> dict:
    for note in notes:
        message = attach.with_note(message, note)
    return message


def _steer_mode(state: ReplState) -> str:
    return setting_values.steer_mode(
        settings.knob(state.settings, "STEER_MODE")
    )


def _draw_turn_rule() -> None:
    """The TURN_RULE line under a finished turn, where the turn wrote."""
    if rule := display_mod.turn_rule():
        sys.stdout.write(rule)


def _expand_skill_line(prompt_text: str, state: ReplState) -> str:
    """Expand a `/skill NAME` line, or a discovered markdown command."""
    match = skills.match_user_invocation(prompt_text)
    if match is None:
        words = prompt_text.split(maxsplit=1)
        if not words or not words[0].startswith("/"):
            return prompt_text
        expanded = prompt_commands.expand(prompt_text, prompt_commands.discover(Path.cwd()))
        return prompt_text if expanded is None else expanded
    catalog = skills.discover_skills(Path.cwd(), disabled=repl_state.disabled_skills(state))
    expanded = skills.expand_user_invocation(catalog, prompt_text)
    return prompt_text if expanded is None else expanded


@dataclass(eq=False)
class _Prompt:
    """A line typed for the main agent, or a message for it (a channel's push)."""

    message: str | dict
    # Typed at STEER_MODE=now while a turn ran: that turn takes it at its next tool boundary.
    steers: bool = False
    asked: bool = True


@dataclass(eq=False)
class _Work:
    """A turn that carries no message of its own: the agent's startup
    exchanges, or an idle compaction. ^C cancels it like any other turn."""

    run: Callable[[], Coroutine]
    label: str
    # Whether the owner asked for it, as he does for what js starts with.
    asked: bool = False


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
        return item.message if isinstance(item.message, str) else ""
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
        self.asked = _Asked(sup)
        # Whether the starting turn's `input` event is with its handlers.
        self._greeting = False
        # Called after each turn and command, with what it raised.
        self.on_end: Callable[[BaseException | None], None] = lambda error: None
        # Takes the typed lines that will not run, for the input line.
        self.give_back: Callable[[str], None] = lambda typed: None
        # What a turn runs in: `start`'s context, not that of what started it.
        self._context: contextvars.Context | None = None
        # Set while nothing runs and nothing waits.
        self._quiet = asyncio.Event()
        self._quiet.set()
        # Set once the owner has stopped a turn: what had come for the agent by
        # then starts no turn before his next line, or the next task that ends.
        self._stopped = False
        # What the running turn was steered with last: the message's content,
        # the lines it was typed as and the reminders it carries.
        self._steered: tuple[str | list, str, list[str]] | None = None
        # The MCP servers whose channel instructions the model has been given.
        self._channel_instructed: set[str] = set()

    def busy(self) -> bool:
        """Whether a turn or a command runs or waits."""
        return self.sup.turn_active() or bool(self.waiting)

    def holds_chat(self) -> bool:
        """Whether a turn has the message list: it has from the handlers of
        its `input` event on, which may still start a new chat."""
        return self.sup.turn_active() and not self._greeting

    async def quiet(self) -> None:
        """Return once nothing runs and nothing waits."""
        await self._quiet.wait()

    # What asks for a turn.

    def send(self, line: str) -> None:
        """A line typed for the main agent: it steers the running turn or
        waits for it, per STEER_MODE, or starts one."""
        self._stopped = False
        prompt = _Prompt(line, steers=self.sup.turn_active() and _steer_mode(self.state) == "now")
        if prompt.steers:
            # The rest of the turn answers it: the owner asked for it.
            self.asked.turn = True
        self._add(prompt)
        if prompt in self.waiting and not prompt.steers:
            msgs.say(msgs.QUEUED, ahead=self.waiting.index(prompt) + self.sup.turn_active())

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
        self._add(_Prompt(history_record.js_message(text + "\n" + content), asked=False))

    def task_ended(self) -> None:
        """A background task of the main agent has ended."""
        self._stopped = False
        self.advance()

    def compact_when_idle(self) -> None:
        self._add(_Work(lambda: conversation.idle_compact_async(self.cfg, self.state), "idle compaction"))

    def _add(self, item: _Prompt | _Work | _Command) -> None:
        self.waiting.append(item)
        self.advance()

    # What stops one.

    def interrupt(self) -> bool:
        """Cancel the running turn and drop what waits, its typed lines given
        back; true when it did either. A turn already cancelling cannot be
        cancelled again: a press that finds it so says what it is still
        waiting on, and counts toward exit as at an idle prompt."""
        running = next((job.task for job in self.sup.jobs("turn") if not job.task.done()), None)
        if running is not None:
            # What the stopped turn says as it ends is the owner's to see.
            self.asked.turn = True
        with self.asked.acting():
            cancelled = self.sup.cancel_kind("turn")
            if cancelled:
                self._stopped = True
                msgs.say(msgs.TURN_STOPPING)
            elif running is not None:
                if tool := runtime.T.STOCK_CONTEXT.turn_status.tool:
                    msgs.say(msgs.TURN_STILL_STOPPING_TOOL, tool=tool)
                else:
                    msgs.say(msgs.TURN_STILL_STOPPING)
            dropped = self.drop()
            typed = [line for item in dropped if (line := _typed(item))]
            if typed:
                self.give_back("\n".join(typed))
            if len(dropped) > len(typed):
                msgs.say(msgs.DROPPED_QUEUED, prompts=msgs.plural(len(dropped) - len(typed), "queued prompt"))
        return bool(cancelled or dropped)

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
        if self.waiting:
            self.advance()

    def advance(self) -> None:
        """Start what can start: a turn when none runs, a command when none
        runs. A line the running turn is to take ends what its tool waits on."""
        if self._context is not None:
            if not self.sup.turn_active() and (turn := self._next_turn()) is not None:
                self.asked.turn_starts(turn.asked)
                run, label = ((turn.run(), turn.label) if isinstance(turn, _Work)
                              else (self._run_message(turn.message), ""))
                job = self._context.copy().run(self.sup.spawn, run, kind="turn", label=label)
                job.task.add_done_callback(self._turn_ended)
            command = next((item for item in self.waiting if isinstance(item, _Command)), None)
            if command is not None and command.task is None:
                command.task = self.sup.loop.create_task(self._run_command(command), context=command.context)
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
        """The typed lines the running turn takes at its next tool boundary."""
        return [item for item in self._in_reach() if isinstance(item, _Prompt) and item.steers]

    def _next_turn(self) -> _Prompt | _Work | None:
        """Take what the next turn runs. Lines typed one after another become
        one message at STEER_MODE=batch, and so do those the last turn was
        steered with and never reached. With nothing waiting it is what
        finished or came for the main agent, when `_wake_due`, unless the
        owner has just stopped a turn."""
        found = self._in_reach()
        if not found:
            wakes = not self.waiting and not self._stopped and _wake_due(self.state)
            return _Work(self._wake, "wake") if wakes else None
        first, *rest = found
        self.waiting.remove(first)
        if isinstance(first, _Work) or not isinstance(first.message, str):
            return first
        batch = _steer_mode(self.state) == "batch"
        lines = [first.message]
        for item in rest:
            if not (isinstance(item, _Prompt) and isinstance(item.message, str)
                    and (batch or (first.steers and item.steers))):
                break
            self.waiting.remove(item)
            lines.append(item.message)
        return _Prompt("\n".join(lines))

    async def _wake(self) -> None:
        finished = task_jobs.unread(runtime.T.STOCK_CONTEXT.task_owner)
        # What came on the board is the agents pane's and `js board`'s
        # to show: the chat gets only the agent's answer to it.
        if finished:
            msgs.say(msgs.TASK_WAKE)
        await self._run_message(history_record.js_message(snippets.render(
            "background-task-wake" if finished else "board-wake").strip()))

    def _turn_ended(self, task: asyncio.Task) -> None:
        self.asked.turn_ended()
        self.on_end(None if task.cancelled() else task.exception())
        self.advance()

    async def _run_command(self, command: _Command) -> None:
        with self.asked.acting() if command.main else contextlib.nullcontext():
            await command.slow

    def _command_ended(self, command: _Command, task: asyncio.Task) -> None:
        self.waiting.remove(command)
        command.slow.close()  # cancelled before it started, it never ran
        self.on_end(None if task.cancelled() else task.exception())
        self.advance()

    async def _run_message(self, message: str | dict) -> None:
        """Run a typed line, or a message, as one turn, then draw the turn
        rule under it. An error that escapes the turn is shown and ends it; a
        snippet failure ends the REPL."""
        try:
            await self._start(message)
        except asyncio.CancelledError:
            _draw_turn_rule()
            raise
        except snippets.SnippetError:
            raise
        except Exception as e:  # noqa: BLE001
            msgs.say(msgs.FAILED, error=network_display.error_text(e))
        _draw_turn_rule()

    async def _start(self, message: str | dict) -> None:
        """Build the user message of ``message``, put it in the history and
        run its turn. The files it names are read off the loop."""
        cfg, state = self.cfg, self.state
        typed = isinstance(message, str)
        text, attachments = attach.split_repl_attachments(message) if typed else (message["content"], [])
        self._greeting = True
        try:
            repl_state.emit_repl_event(state, self.telemetry, "input", text=text, attachments=attachments)
        finally:
            self._greeting = False
        try:
            if typed:
                text = _expand_skill_line(text, state)
            for job in self.sup.jobs("turn"):
                job.label = text[:40]
            turn_cfg = state.config_for_turn(cfg)
            user_message = message
            if typed:
                # The notes that will follow the attachments take their room first.
                notes = [note for note in (conversation.mode_switch_note(cfg, "repl"),
                                           conversation.model_switch_note(turn_cfg), *state.pending_notes) if note]
                before = [*state.messages, {"role": "user", "content": "\n\n".join(notes)}] if notes else state.messages
                user_message = await asyncio.to_thread(self._build, text, attachments, turn_cfg, before)
        except asyncio.CancelledError:
            repl_state.emit_repl_event(state, self.telemetry, "cancel", reason="cancelled")
            print()
            msgs.say(msgs.TURN_ABORTED)
            if typed:
                self.give_back(message)
            raise
        except snippets.SnippetError:
            raise
        except ValueError as e:
            # AttachmentError / SkillInvocationError (ValueErrors) or a login-gate
            # routing error from re-resolving the live model: degrade to one friendly
            # line, keep the REPL.
            msgs.say(msgs.FAILED, error=e)
            return
        user_message = conversation.note_mode_switch(cfg, user_message, "repl")
        user_message = conversation.note_model_switch(turn_cfg, user_message)
        notes = _take_pending_notes(turn_cfg, state, user_message)
        user_message = _with_notes(user_message, notes)
        state.messages[:] = M.balance_orphaned_tool_calls(state.messages)
        await self.run_turn(user_message, turn_cfg, notes, message if typed else "")

    def _build(self, text: str, attachments: list, turn_cfg: Config, before: list[dict]) -> dict:
        """The user message of ``text`` and its attachments, after ``before``."""
        return attach.build_user_message(
            text, attachments, turn_cfg, missing_ok=True, reference_over=turn_cfg.attachment_inline_max,
            room=_attachment_room(turn_cfg, self.state, before))

    async def _take_steer(self, turn_cfg: Config) -> dict | None:
        """What the running turn takes at a tool boundary: the lines typed
        since the last one, and the result of a background task that finished
        since. Skill expansion, attachment reads and encoding run in the
        executor. A setting an input hook changes applies from the next turn."""
        state, telemetry = self.state, self.telemetry
        typed = self.steering()
        if not typed:
            return board.handover(_finished_task_notes(turn_cfg, state))
        text = "\n".join(item.message for item in typed)
        steer_text, attachments = attach.split_repl_attachments(text)
        repl_state.emit_repl_event(state, telemetry, "input", text=steer_text, attachments=attachments)
        try:
            built = await asyncio.to_thread(lambda: self._build(
                _expand_skill_line(steer_text, state), attachments, turn_cfg, state.messages))
        except snippets.SnippetError:
            raise
        except ValueError as e:
            msgs.say(msgs.FAILED, error=e)
            self._taken(typed)
            # A result that is due still goes to the model.
            return board.handover(_finished_task_notes(turn_cfg, state))
        # Lines and results are taken once the message is built: a turn
        # cancelled while it was being built has taken none.
        self._taken(typed)
        notes = _finished_task_notes(turn_cfg, state, built)
        steered = _with_notes({**built, "steered": True}, notes)
        self._steered = steered["content"], text, notes
        return steered

    def _taken(self, lines: list[_Prompt]) -> None:
        self.waiting = [item for item in self.waiting if item not in lines]

    async def run_turn(self, user_message: dict, turn_cfg: Config, notes: list[str], typed: str = "") -> None:
        """One main turn on ``user_message``, then auto-compaction. The turn is
        `Conversation.turn`, which saves what it added however it ends; what the
        REPL adds is what it says of a turn that did not finish, and that one
        that added nothing leaves the history as it was (`_discard_unstarted`).

        ``notes`` are the queued reminders ``user_message`` carries, ``typed``
        the line it was made of, given back when the turn is cancelled before
        it added anything."""
        cfg, state, telemetry = self.cfg, self.state, self.telemetry
        context = runtime.T.STOCK_CONTEXT
        prior_request = context.cached_request
        self._steered = None
        chat = conversation.Conversation(turn_cfg, state.system, registry=state.tool_registry, context=context,
                                         telemetry=telemetry, messages=state.messages)
        try:
            await chat.turn(
                user_message,
                started=lambda: conversation.append_turn(cfg, user_message),
                trace_override=bool(
                    settings.get_dotted(state.settings, ("TRACE",), cfg.trace)
                ),
                reasoning_effort_override=turn_cfg.reasoning_effort,
                max_output_override=turn_cfg.max_output_tokens,
                sampling=login_defaults.sampling(turn_cfg),
                event_hooks=state.events,
                mcp_host=state.mcp_host,
                steer=lambda: self._take_steer(turn_cfg),
            )
            chat_title.after_turn(turn_cfg, state.messages)
            await conversation.maybe_auto_compact_async(turn_cfg, state)
        except asyncio.CancelledError:
            repl_state.emit_repl_event(state, telemetry, "cancel", reason="cancelled")
            discarded = self._discard_unstarted(chat, user_message, notes, prior_request)
            print()
            msgs.say(msgs.TURN_ABORTED if discarded else msgs.TURN_INTERRUPTED_KEPT)
            if unsent := typed if discarded else self._untake(chat):
                self.give_back(unsent)
            M.append_mark(cfg.session_file, "turn_aborted" if discarded else "turn_interrupted")
            state.messages[:] = M.balance_orphaned_tool_calls(state.messages)
            raise
        except snippets.SnippetError:
            self._discard_unstarted(chat, user_message, notes, prior_request)
            raise
        except Exception as e:  # noqa: BLE001
            msgs.say(msgs.FAILED, error=network_display.error_text(e))
            if isinstance(e, OSError) and e.errno == errno.ESTALE:
                cache_keepalive.forget(context)
                state.messages = M.load_replay_messages(turn_cfg.session_file)
                return
            self._discard_unstarted(chat, user_message, notes, prior_request)
            M.append_mark(cfg.session_file, f"error: {msgs.words_of(network_display.error_text(e))}")

    def _untake(self, chat: conversation.Conversation) -> str:
        """Take the message the turn was steered with out of the history again
        when the model has added nothing after it, and queue its reminders for
        the next one; the lines it was typed as."""
        content, typed, notes = self._steered or (None, "", [])
        if not typed or chat.messages[-1].get("content") != content:
            return ""
        del chat.messages[-1]
        chat.save()
        self.state.pending_notes = [*notes, *self.state.pending_notes]
        return typed

    def _discard_unstarted(self, chat: conversation.Conversation, user_message: dict, notes: list[str],
                           prior_request: cache_keepalive.CachedRequest | None) -> bool:
        """Take the message of a turn that added nothing after it out of the
        history again, and queue its reminders for the next one. False when
        the turn did add something, which is kept."""
        messages = chat.messages
        index = _turn_user_index(messages, user_message)
        if messages and (index is None or index < len(messages) - 1):
            return False
        if chat.context.cached_request is not prior_request:
            cache_keepalive.forget(chat.context)
        if index is not None:
            del messages[index:]
        chat.save()
        self.state.pending_notes = [*notes, *self.state.pending_notes]
        return True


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
    table = repl_commands.COMMANDS
    if parsed is not None and parsed[0] not in table and parsed[0] in state.aliases:
        parsed = jsrc_line.split_command(state.aliases[parsed[0]])
    return parsed is not None and table.get(parsed[0]) is repl_session_commands.COMMANDS["quit"]


def _bar_turning(sup: supervisor.Supervisor, windows: subagent_windows.SubagentWindows) -> bool:
    """Whether the status bar's throbber turns: the window on screen runs a
    turn (`Repl.status`). Subagents streaming in hidden windows change
    only the activity mark, which their windows redraw for themselves."""
    shown = windows.on_screen()
    return shown.busy() if shown is not None else sup.turn_active()


def _net_level(state: ReplState) -> int:
    """The live NET_DISPLAY level, 0-3; its stock value when bad."""
    value = settings.knob(state.settings, "NET_DISPLAY")
    return value if isinstance(value, int) and value in range(4) else settings.default_value("NET_DISPLAY")


@functools.lru_cache(maxsize=16)
def _title_at(session_file: Path, stamp: tuple[int, int] | None) -> str | None:
    """The chat's /name title in its file as it is at ``stamp``: the top bar
    asks for it on every repaint."""
    return None if stamp is None else session_catalog.session_title(session_file)


async def _stop_tasks(tasks: list[asyncio.Task]) -> None:
    """Cancel ``tasks`` and wait for them to end. What one failed with is raised."""
    for task in tasks:
        task.cancel()
    for ended in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(ended, Exception):
            raise ended


@dataclass(eq=False)
class Repl:
    """One REPL session as `start_repl` settles it: the Config, the live
    state, the agent's prompt spec, the input history and the startup banner.
    It builds the telemetry its turns report to and the completer; `run` runs
    the session over a screen, and sets what lives as long as that screen."""

    cfg: Config
    state: ReplState
    prompt_spec: P.PromptSpec
    history: prompt_history.PromptHistory | None = None
    banner: str = ""
    sources: InvocationSources = field(default_factory=InvocationSources)
    benchmark_overrides: repl_benchmark.Overrides = field(default_factory=repl_benchmark.Overrides)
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
    # The snippet failure that ends the session.
    _failure: snippets.SnippetError | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.telemetry = runtime.Telemetry(session_file=self.cfg.session_file,
                                           trace_sink=debug_trace.open_trace(self.state.debug_file))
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
        The screen has three regions (scrollback, status, input); turn output
        lands in the scrollback and never touches the input line. ^C cancels
        the active turn instead of killing the process; a line typed during a
        turn steers it or queues behind it, per STEER_MODE."""
        async with contextlib.AsyncExitStack() as ending:
            self._start(ending, build_screen or screen.build_app)
            await self.app.run_async()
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
        turns.give_back = self._give_back
        if state.mcp_host is not None:
            ending.push_async_callback(state.mcp_host.close)
        ending.callback(repl_state.emit_session_event, state, telemetry, cfg, "session_end")
        # The main agent's seat on the board: its workers' posts and `js say`
        # reach it there, at its next tool call or as a wake when it is idle.
        self._seat = board.open_main(main, cfg)
        ending.callback(board.close, self._seat)
        # What that seat receives, on the screen's board panel: read from the
        # board's log, so the agent's inbox is left as it is.
        panel = board_panel.BoardPanel(self._seat)
        # Each subagent a turn launches gets a window.
        windows = self.windows = subagent_windows.SubagentWindows(
            screen.Windows(), sup, run_benchmark=self._benchmark_runner(cli_options.current()))
        windows.parent_context = self._window_parent_context
        windows.give_back = self._give_back
        # The operator's agents view of the main agent's task tree.
        agents = agents_view.AgentsView(
            lambda: task_jobs.jobs(main.task_owner),
            defaults=lambda: _new_work(state, cfg),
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
        ending.enter_context(screen.capture_stdio(pane))
        ending.callback(network_display.install_sink, None)
        self._print_startup(pane.width())
        turns.asked.turn_ended()
        background = [status_bar.tick(windows.windows.refresh, lambda: _bar_turning(sup, windows)),
                      agents_view.tick(agents), self._board_wakes(), board_panel.tick(panel),
                      self._settings_changes(), self._keepalive.run()]
        if state.mcp_host is not None:
            state.mcp_eager_ready = threading.Event()
            background.append(repl_agent_commands.connect_eager_mcp(state, cfg))
        ending.push_async_callback(_stop_tasks, [loop.create_task(work) for work in background])
        if (cap := run_cap.active()) is not None:
            # A --cap that runs out ends the session as ^D does: the
            # turn and its subagents stop, the chat is saved.
            cap.arm(lambda: loop.call_soon_threadsafe(self._on_eof))
            ending.callback(cap.disarm)
        # The first to run: stdout is still the scrollback while the turn ends,
        # so nothing it prints reaches the terminal after the screen has closed.
        ending.push_async_callback(self._stop_work)
        if self.prompt_spec.exchanges and not state.messages:
            # The first turn, so its output streams into the scrollback
            # instead of being drawn after the fact.
            turns.waiting.append(_Work(self._startup_exchanges, "startup", asked=True))
        # From inside `_registered`, so every turn has its window opener.
        turns.start()

    def _build_screen(self, build_screen: Callable, agents: agents_view.AgentsView,
                      panel: board_panel.BoardPanel) -> screen.Pane:
        """Build the app, with the main chat in its first window, whose pane
        this returns."""
        state, turns, windows = self.state, self.turns, self.windows
        if build_screen is screen.build_app and sys.stdin.isatty() and sys.stdout.isatty():
            # A band of the screen is drawn a hair off the terminal's own
            # background: ask it for that once, before the screen reads the keys.
            terminal_background.query()
        app, scrollback = build_screen(
            prompt=display_mod.prompt,
            history=self.history,
            completer=self.completer,
            on_line=self._on_line,
            on_interrupt=self._on_interrupt,
            on_eof=self._on_eof,
            on_escape=self._on_escape,
            turn_active=lambda: _bar_turning(turns.sup, windows),
            status=self.status,
            topbar=self.topbar,
            editing_mode=lambda: settings.knob(state.settings, "EDITING_MODE"),
            echo=lambda line: self._takes(line) and _echoes(line, state),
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
        scrollback.unasked = turns.asked.unasked
        turns.asked.release = scrollback.release
        windows.attach(app)
        agents.invalidate = panel.invalidate = app.invalidate
        if typed := terminal_background.typed():
            # Keys typed while the terminal answered: the screen reads them first.
            app.pre_run_callables.append(lambda: screen.type_keys(app, typed))
        return windows.windows.main.pane

    @contextlib.contextmanager
    def _registered(self, agents: agents_view.AgentsView):
        """What the session registers in js's globals and in the live state
        while it runs, undone when it ends."""
        state, turns = self.state, self.turns
        loop, main = turns.sup.loop, runtime.T.STOCK_CONTEXT

        def task_settled(job: task_jobs.TaskJob) -> None:
            if job.depth == 0 and job.owner == main.task_owner:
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

    def _print_startup(self, width: int) -> None:
        """Print what js starts with, and start what loads while it is read."""
        cfg, state = self.cfg, self.state
        network_display.install_sink(network_display.NetSink(
            level=lambda: _net_level(state),
            emit=lambda line: print(line, flush=True),
        ))
        if self.banner:
            print(self.banner)
        model_client.load_sdk_in_background(cfg.provider_id, cfg.provider_base_url)
        threading.Thread(target=tool_display.warm_highlighter, daemon=True, name="warm-highlighter").start()
        herdr.attach(state.events, tokens=lambda: herdr_tokens(cfg, state),
                     chat=lambda: herdr_chat(cfg), resume=lambda: resume_command(cfg, state))
        repl_state.emit_session_event(state, self.telemetry, cfg, "session_start")
        self._show_resume(width)

    async def _stop_work(self) -> None:
        """End what still runs once the screen has closed: the turn, the
        commands, the windows' benchmarks and any other job."""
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
            await asyncio.sleep(settings_watch.POLL_S)
            if self.state.settings_watch is not None and (reload := self.state.settings_watch.check()) is not None:
                repl_settings_commands.apply_reload(reload, self.state, self.cfg)

    async def _board_wakes(self) -> None:
        while True:
            await swarm.next_look()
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
                with self.turns.asked.acting():
                    if not self._command(text, None):
                        self.turns.send(line)
            else:
                with screen.writing(shown.pane):
                    handled = self._command(text, shown)
                if not handled:
                    shown.send(text)
        except snippets.SnippetError as error:
            self._fail(error)
        if not self.state.running and self._failure is None:
            self._close()

    def _command(self, line: str, shown: subagent_windows.SubagentWindow | None) -> bool:
        """Run ``line`` when it is a command, its output going to the window it
        was typed in. False when it is none."""
        outcome = repl_commands.handle_command(line, self.state, self.cfg, window=shown)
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

    def _on_interrupt(self) -> bool:
        """^C: in a subagent's window it stops what runs there."""
        shown = self.windows.on_screen()
        return shown.cancel() if shown is not None else self.turns.interrupt()

    def _on_escape(self) -> bool:
        """Esc: stop the tool the window on screen runs; its turn goes on. With
        no tool running, or pressed again within EXIT_ARM_TIMEOUT, it is ^C."""
        shown = self.windows.on_screen()
        context = runtime.T.STOCK_CONTEXT if shown is None else shown.context
        if context is None or not context.stop_tools(settings.knob(self.state.settings, "EXIT_ARM_TIMEOUT")):
            return self._on_interrupt()
        keymap = self.state.keymap or keys_mod.default_keymap()
        with self.turns.asked.acting() if shown is None else shown.writing():
            msgs.say(msgs.TOOL_STOPPING, tool=context.turn_status.tool,
                     key=msgs.describe_keys(keymap["cancel_turn"][0]))
        return True

    def _on_eof(self) -> asyncio.Future:
        self.state.running = False
        return self._close()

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
        if self._closing is None:
            self._closing = asyncio.ensure_future(self._close_screen())
        return self._closing

    def _give_back(self, typed: str) -> None:
        """Lines that no turn took go back to the input line, unless it closes."""
        if self._closing is None:
            screen.give_back(self.app, typed)
            msgs.say(msgs.LINES_BACK)

    async def _close_screen(self) -> None:
        if dropped := self.turns.drop():
            msgs.say(msgs.DROPPED_QUEUED, prompts=msgs.plural(len(dropped), "queued prompt"))
        self._on_interrupt()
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
        cfg, state, windows = self.cfg, self.state, self.windows.windows
        main = context = runtime.T.STOCK_CONTEXT
        agent_id, session_file = cfg.agent_id, cfg.session_file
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
                launch, route, context = shown.launch or {}, shown.config or shown.first_route, shown.context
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
        return status_bar.status_line(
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
            cache_pct=int(100 * cached_tokens / prompt_tokens) if prompt_tokens else None,
            cost=usage_display.status_text(usage_mod.totals(session_file)) if session_file is not None else None,
            cap=run_cap.status_text(),
            window=windows.current if len(windows.numbers()) > 1 else None,
            activity=windows.activity(),
            keepalive=keepalive,
            below=below,
            effort=effort,
            editing=settings.knob(state.settings, "EDITING_MODE"),
            fmt=fmt,
            title=_title_at(session_file, _paths.file_stamp(session_file)) if top and session_file is not None else None,
            directory=settings_file.shown(Path.cwd()) if top else None,
        )

    def _show_resume(self, width: int) -> None:
        """Draw the last RESUME_EXCHANGES exchanges of the session the way a turn
        draws them: its text printed, its tool calls through the turn's tool trace,
        so a resumed row folds, carries its whole form and unfolds as a live one
        does."""
        live = self.state.settings
        count = settings.knob(live, "RESUME_EXCHANGES")
        replay = runtime.Telemetry(None)
        replay.pane = self.telemetry.pane
        context = SimpleNamespace(config=SimpleNamespace(settings=live))
        for kind, part in resume_view.resume_parts(self.state.messages, count if isinstance(count, int) else 0,
                                                   width=width, markdown=display_mod.markdown_enabled(live)):
            if kind == "text":
                console.settle_tool_trace(replay)
                print(msgs.for_stream(part), end="", flush=True)
                continue
            name, args, result = part
            if result is None:
                # A call the session holds no result for is drawn as it was left, running.
                console.settle_tool_trace(replay)
                print(msgs.for_stream(tool_display.render_exchange(
                    name, args, None, level=tool_display.tools_level(live), preview=tool_display.preview_lines(live),
                    settings=live)), end="")
                continue
            opened = console.trace_call(replay, context, name, args)
            console.trace_result(replay, context, name, result, args=args, exchange=opened)
        console.settle_tool_trace(replay)

    async def _startup_exchanges(self) -> None:
        """Run the agent's startup exchanges as the REPL draws a turn: each fired
        user line, then its reply as it streams."""
        state = self.state
        turn_cfg = state.config_for_turn(self.cfg)
        try:
            await agent_messages.initialize(
                turn_cfg, self.prompt_spec, state.messages, self.telemetry, system=state.system,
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
            msgs.warn(msgs.FAILED, error=network_display.error_text(exc))
        _draw_turn_rule()

    # What its windows and the cache keepalive ask it for.

    def _benchmark_runner(self, options: cli_options.RunOptions):
        def run_benchmark(owner):
            return repl_benchmark.run(
                owner.agent, self.cfg, owner.benchmark_dirs, self.sources, options, self.benchmark_overrides,
                self.state.settings, Path.cwd(), owner.scrollback, save_session=self.save_session,
            )

        return run_benchmark

    def _window_parent_context(self):
        """A window's subagent launches from the main conversation, on its live settings."""
        context = copy.copy(runtime.T.STOCK_CONTEXT)
        context.config = self.state.config_for_turn(self.cfg)
        turn_settings.install(context, context.config)
        context.tool_call_hooks = self.state.events
        context.delivers_task_results = False
        # Its agents report to the owner, who launched them, not to the main agent.
        context.seat = board.OwnerSeat(self._seat.room)
        return context

    def _cache_route(self):
        active = self.state.config_for_turn(self.cfg)
        return (active.model, active.provider_id, active.provider_base_url, active.provider_api_key,
                model_client.turn_headers(active.provider_headers, active))


def start_repl(args: argparse.Namespace, sources: InvocationSources, agent: str | None) -> int:
    """The REPL: resume the session on its stamped model and its recorded
    system prompt, seed the live settings from the flags, run the jsrc, then
    the loop. Its exit code."""
    os.environ["JS_MODE"] = "repl"
    session_catalog.session_leases.start["mode"] = "repl"
    try:
        opened = run_opening.open_run(args.session, sources, run_assembly.REPL, save=not args.no_save, agent_id=agent,
                                      model=args.model, reasoning=args.reasoning, caller_key=args.session_key)
    except run_assembly.RunNotSettled as e:
        msgs.warn(msgs.FAILED, error=e.shown)
        return 2
    cfg, settled, resumed, prompt_spec = opened.config, opened.settled, opened.settled.resume, opened.settled.prompt_spec
    M.append_mark(cfg.session_file, "session_start")
    # They go out with the banner, which the screen shows before its prompt.
    notices = [msgs.line_for(notice.message, **notice.fields) for notice in opened.notices]
    if resumed.from_stamp:
        args.model = resumed.model
    # The live state resolves the agent and login layers every turn. Compared
    # with what the resumed model and agent resolve to, not the startup model.
    resumed_reasoning = resumed.layer.get("EFFORT")
    if resumed_reasoning is not None and resumed_reasoning == login_defaults.for_turn(
            login_defaults.with_agent(cfg, prompt_spec)).reasoning_effort:
        resumed_reasoning = None
    keymap, key_errors = keys_mod.load(keys_mod.keys_file(cfg.settings))
    # The settled config still names the session that a -n run reads.
    history = _repl_history(settled.config)

    live_settings = copy.deepcopy(cfg.settings) if isinstance(cfg.settings, dict) else {}
    if args.reasoning is not None:
        settings.set_dotted(live_settings, ("EFFORT",), args.reasoning)
    elif resumed_reasoning is not None:
        settings.set_dotted(live_settings, ("EFFORT",), resumed_reasoning)
    if args.max_out is not None:
        settings.set_dotted(live_settings, ("OUTPUT_TOKENS_MAX",), args.max_out)
    elif (prompt_spec.max_output_tokens is not None
          and settings.get_dotted(live_settings, ("OUTPUT_TOKENS_MAX",), None) is None):
        # Agent default from agent.yaml — seed the per-turn source of truth so
        # it survives the per-turn rebuild (ReplState.config_for_turn). Config/env/--max-out win.
        settings.set_dotted(live_settings, ("OUTPUT_TOKENS_MAX",), prompt_spec.max_output_tokens)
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
    repl_settings_commands.mark_saved(state, cfg)
    state.settings_watch = settings_watch.SettingsWatch(files)
    session = Repl(cfg, state, prompt_spec, history,
                   _startup_banner(cfg, state, notices, [*rc_errors, *key_errors]), sources=sources,
                   benchmark_overrides=repl_benchmark.Overrides(args.model, args.reasoning, args.max_out),
                   save_session=not args.no_save)
    state.mcp_host = _session_mcp_host(cfg, session.telemetry)
    try:
        owning_loop.run_owning_loop(session.run())
    finally:
        if session.telemetry.trace_sink is not None:
            session.telemetry.trace_sink.close()
        if not any(reminder in state.pending_notes for reminder in opened.reminders):
            opened.told()
    code = 0
    if (cap := run_cap.active()) is not None and cap.ran_out is not None:
        message, fields = cap.ran_out_line()
        msgs.warn(message, **fields)
        code = run_cap.EXIT
    print_exit_summary(cfg, state)
    if code == 0:
        # A run its cap ended starts no other in its place.
        _queue_switch(state)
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
