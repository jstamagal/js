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
import json
import os
import shlex
import sys
import threading
import time
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app_session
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
    jsrc_line,
    keys as keys_mod,
    login_defaults,
    memory as M,
    messages as msgs,
    model_client,
    motd,
    network_display,
    output,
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
    repl_workspace_commands,
    replcomplete,
    resume_view,
    run_assembly,
    run_cap,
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
    transcript as transcript_mod,
    turn_dispatch,
    turn_settings,
    usage as usage_mod,
    usage_display,
)
from .config import Config, InvocationSources, config_files, events_log
from .repl_state import ReplState
from .toolkit import subagents, task_jobs, task_records


def print_resume_hint(cfg: Config, state: ReplState) -> None:
    """Print the command that reopens this session.

    Without it the name is only recoverable by hunting through the sessions
    directory, and the session is effectively lost the moment the screen scrolls."""
    if (command := resume_command(cfg, state)) is not None:
        msgs.say(msgs.RESUME_HINT, command=command)


def resume_command(cfg: Config, state: ReplState) -> str | None:
    """The command that reopens this session, None when there is none to
    reopen. The model is folded in so the resume comes back on the one in use.
    A read-only run is in no chat it could be resumed from."""
    if (cfg.session_file == Path(os.devnull) or not state.messages
            or session_catalog.read_only(cfg.session_file) is not None):
        return None
    # A bare `js --session` runs the `DEFAULT_AGENT` setting, so the hint names the
    # agent unless both this run and that setting are on the stock default.
    stock = settings.default_value("DEFAULT_AGENT")
    named = cfg.agent_id != stock or settings.knob(cfg.settings, "DEFAULT_AGENT") != stock
    model = state.model
    route = command_line.argv(("--model", model if isinstance(model, str) and model else None))
    if state.explicit_endpoint:
        turn_cfg = state.config_for_turn(cfg)
        if turn_cfg.provider_base_url:
            route = ["-u", run_assembly.endpoint_resume_url(turn_cfg)]
    elif getattr(cfg, "literal_model", False) and model == cfg.model and state.provider_id == cfg.provider_id:
        route = []
    resume = [*command_line.argv(("--agent", cfg.agent_id if named else None)), *route,
              *command_line.argv(("--home", str(_paths.home()) if _paths.custom_home() else None),
                                 *command_line.isolate_argv(),
                                 ("--session", session_store.session_hint_arg(cfg)))]
    return shlex.join(["js", *resume])


def herdr_tokens(cfg: Config, state: ReplState) -> dict[str, str | None]:
    """What a Herdr agent row can show of this run as `$model` and `$agent`."""
    return {"model": state.model if isinstance(state.model, str) else None, "agent": cfg.agent_id}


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


def _debug_log_from_live_settings(cfg: Config, live_settings: dict) -> Path | None:
    enabled = settings.live_bool_setting(live_settings, ("DEBUG_LOG",), cfg.debug_log is not None)
    if not enabled:
        return None
    return cfg.debug_log or events_log(cfg.session_file, cfg.agent_id)


def _sync_telemetry_from_live_settings(cfg: Config, state: ReplState, telemetry: runtime.Telemetry) -> None:
    debug_log = _debug_log_from_live_settings(cfg, state.settings)
    if debug_log is not None:
        try:
            debug_log.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    telemetry.debug_log = debug_log
    transcript_mod.sync_log_sink(telemetry, "trace_sink", debug_trace.DebugTraceSink,
                                 debug_trace.trace_paths(cfg, state.settings, state.debug_file))
    transcript_mod.sync_transcript_sink(cfg, state.settings, telemetry)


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
    """Run `on` handler text through the command table."""

    def dispatch(hook: events.EventHook, emission: events.EventEmission) -> events.EventHandlerResult:
        handled, error = repl_commands.run_command(setcmd.expand_line(hook.handler, state.settings), state, cfg)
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
        msgs.STARTUP_MODEL.line(model=state.model),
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
                system: str | None = None, model: str | None = None,
                live_settings: dict | None = None, tool_registry=None) -> ReplState:
    """The REPL's live state for one session.

    ``model`` is a --model flag value; without one the session runs on
    ``cfg.model``. Unset arguments come from ``cfg`` and ``prompt_spec``: the
    session file's replayed messages, the agent's system prompt, a copy of the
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
    event_hooks = events.EventHooks()
    state = ReplState(
        messages=messages,
        system=system,
        model=model if model is not None else cfg.model,
        # A --model flag never lands in the settings store, so /set annotates
        # `MODEL = ... (live: --model flag)` from here; agent.yaml's `model:`
        # is recorded the same way.
        model_source="--model flag" if model is not None else (
            f"agent {cfg.agent_id}" if P.agent_model_applies(cfg, prompt_spec, None) else None),
        provider_id=cfg.provider_id,
        provider_base_url=cfg.provider_base_url,
        provider_api_key=cfg.provider_api_key,
        has_unscoped_api_key=getattr(cfg, "has_unscoped_api_key", False),
        provider_headers=dict(getattr(cfg, "provider_headers", {}) or {}),
        settings=live_settings,
        prompt_spec=prompt_spec,
        events=event_hooks,
        tool_registry=tool_registry,
        tool_selectors=prompt_spec.tool_selectors,
    )
    event_hooks.set_dispatcher(_event_dispatcher(state, cfg))
    return state


def _repl_history(cfg: Config) -> prompt_history.PromptHistory:
    """The input history of the REPL."""
    return prompt_history.PromptHistory(
        cfg.history_file,
        lambda: _prompt_origin(cfg),
        cwd_first=settings.knob(cfg.settings, "HISTORY_ORDER") == "cwd",
        limit=settings.knob(cfg.settings, "HISTORY_SIZE"),
    )


def _persist_turn_messages(cfg: Config, messages: list[dict]) -> None:
    """Persist the turn; `cfg` is the one the turn ran on, so its stamp is the turn's model."""
    M.persist_messages(cfg.session_file, messages, stamp=M.config_stamp(cfg))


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

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop
        # Owner actions whose output may still be on its way to the screen.
        self._acting = 0
        # Whether the item the turn consumer runs now is the owner's, and
        # which item that is.
        self.turn = True
        self._item = 0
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
            self._loop.call_soon(self._done_acting)

    def _done_acting(self) -> None:
        self._acting -= 1

    def item(self, asked: bool) -> int:
        """The consumer takes an item, the owner's or not; its number."""
        self._item += 1
        self.turn = asked
        if asked:
            self.release()
        return self._item

    def started(self) -> None:
        """js's startup output (banner, resume) has been written: from when it
        lands, what arrives with no item running is unasked."""
        self.item_done(0)

    def item_done(self, item: int) -> None:
        """Item ``item`` has ended; the writes it queued on the loop land first."""
        self._loop.call_soon(self._end_item, item)

    def _end_item(self, item: int) -> None:
        if item == self._item:
            self.turn = False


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


def _reload_changed_settings(state: ReplState, cfg: Config) -> bool:
    """Apply an edit of a settings file to the session (one poll of the
    watcher); False when it did not look. It runs on the event loop, so it
    never waits for LIVE_STATE_LOCK: a command holds that lock on its
    executor thread while it waits for the loop (a picker: /session,
    /skill, /model), and waiting for it here would stop the loop for
    good. A held lock is left for the next poll."""
    watch = state.settings_watch
    if watch is None or not repl_state.LIVE_STATE_LOCK.acquire(blocking=False):
        return False
    try:
        reload = watch.check()
        if reload is not None:
            repl_settings_commands.apply_reload(reload, state, cfg)
    finally:
        repl_state.LIVE_STATE_LOCK.release()
    return True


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


# Queued when a background task of the main agent finished while nothing
# else would hand it the result: the consumer runs a turn that does.
_WAKE = object()


@dataclass(frozen=True)
class _Work:
    """A queued turn that carries no message of its own: the agent's startup
    exchanges, or an idle compaction. ^C cancels it like any other turn."""

    run: Callable[[], Coroutine]
    label: str
    # Whether the owner asked for it, as he does for what js starts with.
    asked: bool = False


class Turns:
    """The session's main turns and what waits for one. `consume` runs them
    one at a time, which is what keeps ``state.messages`` single-writer while
    the input line stays live: nothing that hands a line over waits on a turn.

    ``queue`` holds, in order, typed lines, messages (a channel's push),
    `_Work` and `_WAKE`. ``steer_inbox`` holds the lines typed during a turn
    at STEER_MODE=now: the running turn takes them at its next tool boundary,
    and what it never reached runs as one message right after it. Both belong
    to the loop: only its thread reads or changes them."""

    def __init__(self, cfg: Config, state: ReplState, telemetry: runtime.Telemetry,
                 sup: supervisor.Supervisor) -> None:
        self.cfg, self.state, self.telemetry, self.sup = cfg, state, telemetry, sup
        self.queue: asyncio.Queue = asyncio.Queue()
        self.steer_inbox: list[str] = []
        self.asked = _Asked(sup.loop)
        # The cancelling turn a press of ^C has said is still being waited on.
        self._told_cancelling: asyncio.Task | None = None
        # The MCP servers whose channel instructions the model has been given.
        self._channel_instructed: set[str] = set()

    def busy(self) -> bool:
        """Whether a turn runs or waits."""
        return self.sup.turn_active() or not self.queue.empty() or bool(self.steer_inbox)

    def config(self) -> Config:
        """The turn cfg from live state, never from a half-applied command."""
        with repl_state.LIVE_STATE_LOCK:
            return self.state.config_for_turn(self.cfg)

    # What asks for a turn.

    def take(self, line: str) -> None:
        """A line typed for the model: it steers the running turn or queues
        behind it, per STEER_MODE, or starts one."""
        if self.sup.turn_active() and _steer_mode(self.state) == "now":
            # The turn writes it to the transcript where the model receives it.
            self.steer_inbox.append(line)
            # The rest of the turn answers it: the owner asked for it.
            self.asked.turn = True
            return
        self.queue.put_nowait(line)
        if self.sup.turn_active() or self.queue.qsize() > 1:
            msgs.say(msgs.QUEUED, ahead=self.queue.qsize())

    def wake(self) -> None:
        """Hand the idle main agent what finished or came for it, in a turn of its own."""
        if not self.busy() and _wake_due(self.state):
            self.queue.put_nowait(_WAKE)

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
        self.queue.put_nowait({"role": "user", "content": text + "\n" + content})

    def compact_when_idle(self) -> None:
        self.queue.put_nowait(_Work(lambda: conversation.idle_compact_async(self.cfg, self.state), "idle compaction"))

    # What stops one.

    def interrupt(self) -> bool:
        """Cancel the running turn and drop the queued prompts; true when it did
        either. A turn already cancelling cannot be cancelled again: the first
        press that finds it so says what it is still waiting on, and the press
        counts toward exit as at an idle prompt."""
        running = next((job.task for job in self.sup.jobs("turn") if not job.task.done()), None)
        if running is not None:
            # What the stopped turn says as it ends is the owner's to see.
            self.asked.turn = True
        with self.asked.acting():
            cancelled = self.sup.cancel_kind("turn")
            if cancelled:
                msgs.say(msgs.CANCELLING, jobs=msgs.plural(cancelled, "turn"))
            elif running is not None and running is not self._told_cancelling:
                self._told_cancelling = running
                if tool := runtime.T.STOCK_CONTEXT.turn_status.tool:
                    msgs.say(msgs.CANCEL_WAITING_ON_TOOL, tool=tool)
                else:
                    msgs.say(msgs.CANCEL_WAITING)
            flushed = self.drop_pending()
            if flushed:
                msgs.say(msgs.DROPPED_QUEUED, prompts=msgs.plural(flushed, "queued prompt"))
        return bool(cancelled or flushed)

    def drop_pending(self) -> int:
        """Drop every line waiting for a turn or typed to steer one; how many."""
        dropped = len(self._take_queued()) + len(self.steer_inbox)
        self.steer_inbox.clear()
        return dropped

    def _take_queued(self) -> list:
        """Everything waiting in the queue, in order, each marked done so
        `asyncio.Queue.join` still completes."""
        items = []
        while not self.queue.empty():
            items.append(self.queue.get_nowait())
            self.queue.task_done()
        return items

    async def wind_down(self) -> None:
        """Cancel the running turn, and any the consumer starts from a line it
        took before the queue emptied, and wait for them to end."""
        joined = asyncio.ensure_future(self.queue.join())
        while not joined.done():
            self.drop_pending()
            self.sup.cancel_kind("turn")
            await asyncio.wait({joined}, timeout=0.05)

    # What runs them.

    async def consume(self) -> None:
        """Run what is queued, first in first out, until cancelled."""
        while True:
            item = await self.queue.get()
            number = self.asked.item(isinstance(item, str) or (isinstance(item, _Work) and item.asked))
            try:
                await self._run_item(item)
                # The startup exchanges take no steered lines: what was typed
                # while they ran is the next message, like a turn's leftovers.
                while self.steer_inbox:
                    leftover = "\n".join(self.steer_inbox)
                    self.steer_inbox.clear()
                    await self._run_message(leftover)
                # A task that finished after the turn's last tool boundary.
                if self.queue.empty() and _wake_due(self.state):
                    self.queue.put_nowait(_WAKE)
            finally:
                self.asked.item_done(number)
                self.queue.task_done()

    async def _run_item(self, item) -> None:
        if item is _WAKE:
            if not _wake_due(self.state):
                return
            finished = task_jobs.unread(runtime.T.STOCK_CONTEXT.task_owner)
            # What came on the board is the agents pane's and `js board`'s
            # to show: the chat gets only the agent's answer to it.
            if finished:
                msgs.say(msgs.TASK_WAKE)
            await self._run_message({"role": "user", "content": snippets.render(
                "background-task-wake" if finished else "board-wake").strip()})
        elif isinstance(item, _Work):
            await self._run_job(item.run(), item.label)
        elif _steer_mode(self.state) == "batch":
            for message in self._with_queued(item):
                await self._run_message(message)
        else:
            await self._run_message(item)

    def _with_queued(self, first: str | dict) -> list[str | dict]:
        """``first`` and what is queued behind it, lines typed one after
        another joined into one message."""
        messages: list[str | dict] = []
        for item in [first, *self._take_queued()]:
            if item is _WAKE:
                continue  # it has nothing to add: these messages carry the notes
            if isinstance(item, str) and messages and isinstance(messages[-1], str):
                messages[-1] += "\n" + item
            else:
                messages.append(item)
        return messages

    async def _run_job(self, turn: Coroutine, label: str) -> None:
        """Run ``turn`` as a supervised job and wait for it to end. A turn
        cancelled has kept its partial work itself: the consumer goes on."""
        job = self.sup.spawn(turn, kind="turn", label=label)
        with contextlib.suppress(asyncio.CancelledError):
            await job.task

    async def _run_message(self, message: str | dict) -> None:
        """Run a typed line, or a message, as one turn, then draw the turn
        rule under it. An error that escapes the turn is shown and ends it,
        and the consumer takes the next item; a snippet failure ends the REPL."""
        try:
            await self._start(message)
        except snippets.SnippetError:
            raise
        except Exception as e:  # noqa: BLE001
            msgs.say(msgs.FAILED, error=network_display.error_text(e))
        _draw_turn_rule()

    async def _start(self, message: str | dict) -> None:
        """Build the user message of ``message``, put it in the history and
        run its turn."""
        cfg, state, telemetry = self.cfg, self.state, self.telemetry
        typed = isinstance(message, str)
        text, attachments = attach.split_repl_attachments(message) if typed else (message["content"], [])
        repl_state.emit_repl_event(state, telemetry, "input", text=text, attachments=attachments)
        _sync_telemetry_from_live_settings(cfg, state, telemetry)
        try:
            if typed:
                text = _expand_skill_line(text, state)
            turn_cfg = await asyncio.to_thread(self.config)
            user_message = message
            if typed:
                # The notes that will follow the attachments take their room first.
                notes = [note for note in (conversation.mode_switch_note(cfg, "repl"),
                                           conversation.model_switch_note(turn_cfg), *state.pending_notes) if note]
                before = [*state.messages, {"role": "user", "content": "\n\n".join(notes)}] if notes else state.messages
                user_message = self._build(text, attachments, turn_cfg, before)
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
        state.messages.append(user_message)
        conversation.append_turn(cfg, user_message)
        # Logged as the turn starts, not as the line was typed: a line queued
        # behind a running turn joins the transcript where the model sees it.
        if (sink := transcript_mod.transcript_sink(telemetry)) is not None:
            sink.emit(output.event("transcript_user", text=message if typed else text))
        await self._run_job(self.run_turn(user_message, turn_cfg, notes), text[:40])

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
        if not self.steer_inbox:
            return board.handover(_finished_task_notes(turn_cfg, state))
        text = "\n".join(self.steer_inbox)
        self.steer_inbox.clear()
        steer_text, attachments = attach.split_repl_attachments(text)
        repl_state.emit_repl_event(state, telemetry, "input", text=steer_text, attachments=attachments)
        try:
            built = await asyncio.to_thread(lambda: self._build(
                _expand_skill_line(steer_text, state), attachments, turn_cfg, state.messages))
        except snippets.SnippetError:
            raise
        except ValueError as e:
            msgs.say(msgs.FAILED, error=e)
            # A result that is due still goes to the model.
            return board.handover(_finished_task_notes(turn_cfg, state))
        if (sink := transcript_mod.transcript_sink(telemetry)) is not None:
            sink.emit(output.event("transcript_user", text=text))
        # Results are taken once the line is built: a turn cancelled while it
        # was being built has taken none.
        return _with_notes({**built, "steered": True}, _finished_task_notes(turn_cfg, state, built))

    async def run_turn(self, user_message: dict, turn_cfg: Config, notes: list[str]) -> None:
        """One main turn: it persists the new messages, then awaits
        auto-compaction. It owns cancellation ENTIRELY: on ^C its Task is
        cancelled, and this handler — never the caller — persists partial work
        and heals orphaned tool_calls, then re-raises so the job ends cancelled.

        ``notes`` are the queued reminders ``user_message`` carries; a
        discarded turn puts them back in the queue."""
        cfg, state, telemetry = self.cfg, self.state, self.telemetry
        prior_request = runtime.T.STOCK_CONTEXT.cached_request
        try:
            await runtime.run_turn_async(
                turn_cfg,
                state.system,
                state.messages,
                telemetry,
                trace_override=bool(
                    settings.get_dotted(state.settings, ("TRACE",), cfg.trace)
                ),
                reasoning_effort_override=turn_cfg.reasoning_effort,
                max_output_override=turn_cfg.max_output_tokens,
                tool_registry=state.tool_registry,
                sampling=login_defaults.sampling(turn_cfg),
                event_hooks=state.events,
                mcp_host=state.mcp_host,
                steer=lambda: self._take_steer(turn_cfg),
                checkpoint=lambda: _persist_turn_messages(turn_cfg, state.messages),
            )
            _sync_telemetry_from_live_settings(cfg, state, telemetry)
            _persist_turn_messages(turn_cfg, state.messages)
            chat_title.after_turn(turn_cfg, state.messages)
            await conversation.maybe_auto_compact_async(turn_cfg, state)
        except asyncio.CancelledError:
            repl_state.emit_repl_event(state, telemetry, "cancel", reason="cancelled")
            _sync_telemetry_from_live_settings(cfg, state, telemetry)
            kept = self._keep_or_discard(user_message, turn_cfg, notes, prior_request)
            print()
            msgs.say(msgs.TURN_INTERRUPTED_KEPT if kept else msgs.TURN_ABORTED)
            M.append_mark(cfg.session_file, "turn_interrupted" if kept else "turn_aborted")
            if kept:
                state.messages[:] = M.balance_orphaned_tool_calls(state.messages)
            raise
        except snippets.SnippetError:
            self._keep_or_discard(user_message, turn_cfg, notes, prior_request)
            raise
        except Exception as e:  # noqa: BLE001
            msgs.say(msgs.FAILED, error=network_display.error_text(e))
            if isinstance(e, OSError) and e.errno == errno.ESTALE:
                cache_keepalive.forget(runtime.T.STOCK_CONTEXT)
                state.messages = M.load_replay_messages(turn_cfg.session_file)
                return
            self._keep_or_discard(user_message, turn_cfg, notes, prior_request)
            M.append_mark(cfg.session_file, f"error: {msgs.words_of(network_display.error_text(e))}")

    def _keep_or_discard(self, user_message: dict, turn_cfg: Config, notes: list[str],
                         prior_request: cache_keepalive.CachedRequest | None) -> bool:
        """Persist what a turn that did not finish added to the history; one
        that added nothing is taken out of it again. Whether it was kept."""
        state = self.state
        index = _turn_user_index(state.messages, user_message)
        if state.messages and (index is None or index < len(state.messages) - 1):
            _persist_turn_messages(turn_cfg, state.messages)
            return True
        context = runtime.T.STOCK_CONTEXT
        if context.cached_request is not prior_request:
            cache_keepalive.forget(context)
        if index is not None:
            del state.messages[index:]
        _persist_turn_messages(self.cfg, state.messages)
        state.pending_notes = [*notes, *state.pending_notes]
        return False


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
    alias of it. The screen hands it over without waiting for the lines sent
    before it: a second `exit` is what stops the first one's wait on a tool
    call nothing can interrupt."""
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


_TITLE_CACHE: dict[Path, tuple[tuple[int, int], str | None]] = {}


def _chat_title(session_file: Path) -> str | None:
    """The chat's /name title, read again only when its file changed: the
    top bar asks for it on every repaint."""
    try:
        info = session_file.stat()
    except OSError:
        return None
    key = (info.st_mtime_ns, info.st_size)
    cached = _TITLE_CACHE.get(session_file)
    if cached is not None and cached[0] == key:
        return cached[1]
    title = session_catalog.session_title(session_file)
    _TITLE_CACHE[session_file] = (key, title)
    return title


@contextlib.asynccontextmanager
async def _background(*work: Coroutine):
    """Run each of ``work`` as a task of its own while the block runs, then
    cancel them and wait for them to end. What one failed with is raised."""
    tasks = [asyncio.create_task(each) for each in work]
    try:
        yield
    finally:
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
        self.telemetry = runtime.Telemetry(debug_log=self.cfg.debug_log)
        # Attach the debug autolog sink before the first turn.
        _sync_telemetry_from_live_settings(self.cfg, self.state, self.telemetry)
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
        cfg, state, telemetry = self.cfg, self.state, self.telemetry
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=32, thread_name_prefix="js-dispatch"))
        main = runtime.T.STOCK_CONTEXT
        turns = self.turns = Turns(cfg, state, telemetry, supervisor.Supervisor(loop))
        # The main agent's seat on the board: its workers' posts and `js say`
        # reach it there, at its next tool call or as a wake when it is idle.
        self._seat = board.open_main(main, cfg)
        # What that seat receives, on the screen's board panel: read from the
        # board's log, so the agent's inbox is left as it is.
        panel = board_panel.BoardPanel(self._seat)
        # Each subagent a turn launches gets a window.
        windows = self.windows = subagent_windows.SubagentWindows(
            screen.Windows(), turns.sup, run_benchmark=self._benchmark_runner(cli_options.current()))
        windows.parent_context = self._window_parent_context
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
        if build_screen is None and sys.stdin.isatty() and sys.stdout.isatty():
            # A band of the screen is drawn a hair off the terminal's own
            # background: ask it for that once, before the screen reads the keys.
            terminal_background.query()
        app, scrollback = (build_screen or screen.build_app)(
            prompt=display_mod.prompt,
            history=self.history,
            completer=self.completer,
            on_line=self._on_line,
            on_interrupt=self._on_interrupt,
            on_eof=self._on_eof,
            turn_active=lambda: _bar_turning(turns.sup, windows),
            status=self.status,
            topbar=self.topbar,
            editing_mode=lambda: settings.knob(state.settings, "EDITING_MODE"),
            echo=lambda line: _echoes(line, state),
            quits=lambda line: _quits(line, state),
            running=lambda: state.running,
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
        telemetry.reasoning_factory = lambda level: screen.ScreenReasoningDisplay(loop, scrollback, level)
        telemetry.display_factory = lambda markdown: screen.reply_display(
            loop, scrollback, app, markdown, getattr(sys.stdout, "write_unlogged", sys.stdout.write), sys.stdout.flush)
        telemetry.exchange_factory = lambda: screen.ScreenExchange(loop, scrollback)
        background = [self._consume_turns(), status_bar.tick(app, lambda: _bar_turning(turns.sup, windows)),
                      agents_view.tick(agents), self._board_wakes(), board_panel.tick(panel), self._settings_changes()]
        if state.mcp_host is not None:
            state.mcp_eager_ready = threading.Event()
            background.insert(0, repl_agent_commands.connect_eager_mcp(state, cfg))
        if self.prompt_spec.exchanges and not state.messages:
            # Runs inside the screen, as the first turn, so its output streams into
            # the scrollback instead of being drawn after the fact.
            turns.queue.put_nowait(_Work(self._startup_exchanges, "startup", asked=True))
        try:
            # The tasks start inside `_registered`, so every turn the consumer
            # runs inherits its window opener.
            with self._registered(agents):
                async with _background(*background):
                    # The original chat's screen.log follows its own scrollback.
                    with screen.capture_stdio(loop, scrollback), transcript_mod.transcript_stdio(
                            telemetry, logged=lambda: screen.writing_to.get() is None):
                        await self._run_screen(screen.ScreenLive(loop, scrollback, app).width())
        finally:
            board.close(self._seat)
            for job in turns.sup.jobs():  # backstop: cancel any straggler
                job.task.cancel()
            repl_state.emit_session_event(state, telemetry, cfg, "session_end")
            if state.mcp_host is not None:
                await state.mcp_host.close()
        if self._failure is not None:
            raise self._failure
        return state

    @contextlib.contextmanager
    def _registered(self, agents: agents_view.AgentsView):
        """What the session registers in js's globals and in the live state
        while it runs, undone when it ends."""
        state, turns = self.state, self.turns
        loop, main = turns.sup.loop, runtime.T.STOCK_CONTEXT

        def task_settled(job: task_jobs.TaskJob) -> None:
            if job.depth == 0 and job.owner == main.task_owner:
                with contextlib.suppress(RuntimeError):  # the loop has closed
                    loop.call_soon_threadsafe(turns.wake)

        supervisor.set_current(turns.sup)
        task_jobs.listener = task_settled
        main.delivers_task_results = True
        opener = subagents.window_opener.set(self.windows.open)
        state.windows, state.agents_view = self.windows, agents
        state.drop_pending = turns.drop_pending
        if state.mcp_host is not None:
            state.mcp_host.channel_sink = turns.channel_message
        try:
            yield
        finally:
            if state.mcp_host is not None:
                state.mcp_host.channel_sink = None
            state.windows = state.agents_view = None
            subagents.window_opener.reset(opener)
            main.delivers_task_results = False
            task_jobs.listener = None
            supervisor.set_current(None)

    async def _run_screen(self, width: int) -> None:
        """Print what js starts with, run the app until it exits, then end
        whatever still runs: stdout is the scrollback throughout, so nothing
        reaches the terminal after the screen has closed."""
        cfg, state, turns = self.cfg, self.state, self.turns
        loop, cap = turns.sup.loop, run_cap.active()
        try:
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
            turns.asked.started()
            async with _background(self._keepalive.run()):
                state.schedule_on_screen = lambda action: asyncio.run_coroutine_threadsafe(action, loop)
                if cap is not None:
                    # A --cap that runs out ends the session as ^D does: the
                    # turn and its subagents stop, the chat is saved.
                    cap.arm(lambda: loop.call_soon_threadsafe(self._on_eof))
                try:
                    await self.app.run_async()
                finally:
                    state.schedule_on_screen = None
        finally:
            await turns.wind_down()
            benchmarks = [job.task for job in turns.sup.jobs("benchmark")]
            for task in benchmarks:
                if not task.cancelling():
                    task.cancel()
            await asyncio.gather(*benchmarks, return_exceptions=True)
            if self._closing is not None:
                with contextlib.suppress(Exception):
                    await self._closing
            network_display.install_sink(None)
            if cap is not None:
                cap.disarm()

    # What runs beside the screen.

    async def _consume_turns(self) -> None:
        try:
            await self.turns.consume()
        except snippets.SnippetError as error:
            self._fail(error)

    async def _settings_changes(self) -> None:
        # An edit of a settings file reaches the session as a /set of what it changed.
        while True:
            await asyncio.sleep(settings_watch.POLL_S)
            _reload_changed_settings(self.state, self.cfg)

    async def _board_wakes(self) -> None:
        while True:
            await asyncio.sleep(swarm.POLL_S)
            if board.wake_due(self._seat):
                self.turns.wake()

    # What the input line and the keys do.

    async def _on_line(self, line: str) -> None:
        """A line sent from the input line: a command, or text for the agent
        of the window on screen."""
        shown = self.windows.on_screen()
        try:
            if shown is not None:
                if line and not await self._run_command(line, shown):
                    shown.send(line)
            elif line:
                with self.turns.asked.acting():
                    if not await self._run_command(line, None):
                        self.turns.take(line)
        except snippets.SnippetError as error:
            self._fail(error)

    async def _run_command(self, line: str, shown: subagent_windows.SubagentWindow | None) -> bool:
        """Run ``line`` when it is a command, its output going to the window it
        was typed in: ``shown``, or None for the main one. False when it is
        none. A command that ends the session closes the screen."""
        # In this task's context, so a command that takes the terminal (/view) finds the screen.
        context = contextvars.copy_context()
        if shown is not None:
            context.run(screen.writing_to.set, shown.scrollback)
        parsed = jsrc_line.split_command(line) if line.startswith("/") else None
        command = repl_commands.COMMANDS.get(parsed[0]) if parsed is not None else None
        if command is not None and repl_commands.waits_for_turn(command, parsed[1]):
            if shown is not None and command is repl_session_commands.COMMANDS["compact"]:
                # Reserve the focused chat before yielding to another input.
                if error := context.run(repl_session_commands.compact_window, parsed[1], self.state, shown):
                    context.run(msgs.say_said, error)
                return True
            if self.turns.sup.turn_active():
                # These rotate or compact the live message list. Running one while
                # a turn appends to it races the single-writer discipline the turn
                # queue enforces (empty the list mid-turn -> IndexError, dropped
                # output, spurious rollback marks): refused until the turn ends.
                context.run(functools.partial(msgs.say, msgs.TURN_RUNNING, command=line.split()[0]))
                return True
        handled = await self.turns.sup.loop.run_in_executor(None, context.run, functools.partial(
            repl_commands.handle_command, line, self.state, self.cfg, window=shown))
        if handled:
            _sync_telemetry_from_live_settings(self.cfg, self.state, self.telemetry)
            if not self.state.running:
                await self._close()
        return handled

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

    def _on_eof(self) -> asyncio.Future:
        self.state.running = False
        return self._close()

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

    async def _close_screen(self) -> None:
        self._on_interrupt()
        await self.turns.wind_down()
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
        await self.turns.queue.join()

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
        provider, model = state.provider_id or cfg.provider_id, state.model or cfg.model
        effort = repl_state.live_reasoning_effort(state.settings, cfg.reasoning_effort)
        shown = self.windows.on_screen()
        benchmark = shown is not None and shown.benchmark
        if shown is not None:
            agent_id, session_file = shown.agent, None
            if benchmark:
                provider = model = context = effort = None
            elif isinstance(shown, subagent_windows.SubagentWindow):
                launch, route, context = shown.launch or {}, shown.chat_config or shown.first_route, shown.context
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
            title=_chat_title(session_file) if top and session_file is not None else None,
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
        replay.exchange_factory = self.telemetry.exchange_factory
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
        active = self.turns.config()
        return (active.model, active.provider_id, active.provider_base_url, active.provider_api_key,
                model_client.turn_headers(active.provider_headers, active))


def start_repl(args: argparse.Namespace, sources: InvocationSources, agent: str | None) -> int:
    """The REPL: resume the session on its stamped model and its recorded
    system prompt, seed the live settings from the flags, run the jsrc, then
    the loop. Its exit code."""
    os.environ["JS_MODE"] = "repl"
    session_catalog.session_leases.start["mode"] = "repl"
    try:
        cfg = run_assembly.from_env(args.session, save_session=not args.no_save, sources=sources,
                        agent_id=agent)
    except ValueError as e:
        msgs.warn(msgs.FAILED, error=e)
        return 2

    # Startup notices go out with the banner, which the screen shows before
    # its prompt.
    notices: list[str] = []
    read_only = session_catalog.read_only(cfg.session_file)
    if read_only is not None:
        notices.append(msgs.line_for(msgs.CHAT_READ_ONLY, pid=read_only.pid,
                                     path=session_store.chat_of(read_only.held)))
    # Resuming with no --model comes back on the model of the session's last
    # stamp, not the config default; with no --reasoning, on its reasoning
    # level. An explicit flag still wins. A stamp that matches what config
    # already resolved is left alone: applying it as an explicit override would
    # put an otherwise fine launch through the login gate for a model it was
    # going to use anyway.
    resumed = run_assembly.resume(cfg, args.model, args.reasoning, explicit_endpoint=sources.explicit_endpoint)
    if resumed.from_stamp:
        args.model = resumed.model
        notices.append(msgs.line_for(msgs.RESUMED_MODEL, model=resumed.model))
    # A session sends the system prompt it was born with, byte for byte, for its
    # whole life. Rebuilding it per launch puts a fresh clock and load average in
    # front of an append-only history and breaks the shared prefix at byte zero.
    # A change to the prompt files on disk is reported to the model as a message
    # at the end instead. The change is judged on the files before directive
    # expansion, since expanded output such as a clock differs on every launch.
    # The live state resolves the agent and login layers every turn.
    try:
        settled = run_assembly.settle_for(run_assembly.REPL, cfg, resumed=resumed)
    except run_assembly.RunNotSettled as e:
        msgs.warn(msgs.FAILED, error=P.format_prompt_load_error(cfg, e.cause) if e.loading else e.cause)
        return 2
    cfg, prompt_spec, system = settled.config, settled.prompt_spec, settled.system
    recorded_system = settled.recorded_system
    # Compared with what the resumed model and agent resolve to, not the
    # startup model.
    resumed_reasoning = resumed.layer.get("EFFORT")
    if resumed_reasoning is not None and resumed_reasoning == login_defaults.for_turn(
            login_defaults.with_agent(cfg, prompt_spec)).reasoning_effort:
        resumed_reasoning = None
    if resumed.unreachable is not None:
        msgs.say(msgs.RESUME_MODEL_FALLBACK, stamped=resumed.unreachable,
                 model=conversation.stamp_label(cfg.model, cfg.provider_id))

    keymap, key_errors = keys_mod.load(keys_mod.keys_file(cfg.settings))
    history = _repl_history(cfg)

    messages = M.load_replay_messages(cfg.session_file)
    cut_off = M.turn_cut_off(messages)
    repl_workspace_commands.restore_workspace(cfg)
    if messages:
        notices.append(msgs.line_for(msgs.RESUMED, messages=msgs.plural(len(messages), "prior message")))
    elif args.session is not None:
        # Asked for a specific session and got nothing. Silence here reads as a
        # successful resume, so an empty one has to say so.
        notices.append(msgs.line_for(msgs.EMPTY_SESSION, path=cfg.session_file))
    if args.no_save:
        # -n with --session reads the named session and writes nothing back.
        cfg = replace(cfg, session_file=Path(os.devnull))
    session_catalog.activate_saved_session(cfg, caller_key=args.session_key, model=args.model)
    # Held alone now: subagents its records leave unfinished were cut off. The
    # subagents of a chat another process holds may still be running there.
    interrupted = (task_records.adopt(cfg.session_file, runtime.T.STOCK_CONTEXT.task_owner)
                   if messages and read_only is None else [])
    if interrupted:
        notices.extend(task_records.owner_lines(interrupted))
        notices.append(msgs.line_for(msgs.SUBAGENTS_INTERRUPTED_HINT))
    M.append_mark(cfg.session_file, "session_start")
    prompt_changed = M.record_prompt_seen(cfg.session_file, prompt_spec.source)
    if recorded_system is None:
        M.append_system_prompt(cfg.session_file, system)
    elif prompt_changed:
        # The prompt on disk differs from the one the previous launch saw. The
        # recorded one is still what gets sent; the model is told once, at the
        # launch that first sees the change.
        notice = {"role": "user", "content": snippets.render('prompt-changed')}
        messages.append(notice)
        conversation.append_turn(cfg, notice)
        notices.append(msgs.line_for(msgs.PROMPT_CHANGED))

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
        messages=messages,
        system=system,
        model=None if cfg.literal_model and resumed.from_stamp else args.model,
        live_settings=live_settings,
        tool_registry=settled.registry,
    )
    state.keymap = keymap
    state.explicit_endpoint = sources.explicit_endpoint
    state.debug_file = Path(args.debug_file).expanduser() if args.debug_file else None
    # A resumed session's reasoning is this session's own choice.
    state.live_resume = resumed.layer
    if cut_off:
        repl_state.queue_note(state, snippets.render('turn-cut-off'))
    if interrupted:
        repl_state.queue_note(state, task_records.reminder(interrupted))
    files = config_files(Path(getattr(cfg, "project_dir", None) or Path.cwd()), sources)
    rc_errors = repl_commands.run_rc_commands(state, cfg, files)
    repl_settings_commands.mark_saved(state)
    state.settings_watch = settings_watch.SettingsWatch(files)
    session = Repl(cfg, state, prompt_spec, history,
                   _startup_banner(cfg, state, notices, [*rc_errors, *key_errors]), sources=sources,
                   benchmark_overrides=repl_benchmark.Overrides(args.model, args.reasoning, args.max_out),
                   save_session=not args.no_save)
    state.mcp_host = _session_mcp_host(cfg, session.telemetry)
    transcript_stack = contextlib.ExitStack()
    # prompt_toolkit creates its output from sys.stdout on first use. The
    # screen and the pickers draw on the terminal, so that first use is here,
    # before stdout becomes the transcript tee.
    get_app_session().output
    transcript_mod.enter_transcript_stdio(transcript_stack, session.telemetry)
    try:
        owning_loop.run_owning_loop(session.run())
    finally:
        transcript_stack.close()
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
