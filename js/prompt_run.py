"""A `-p` run: one prompt, or the agent's startup exchanges, run to an
answer with no REPL, printed on stdout or written as JSON events
(`js.headless`), and the Continue line that resumes its session."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import shlex
import signal
import sys
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import (
    agent_messages,
    attach,
    board,
    command_line,
    context_window,
    conversation,
    debug_trace,
    display as display_mod,
    events,
    headless,
    herdr,
    jail,
    login_defaults,
    loop_controller,
    mcp_config,
    memory as M,
    messages as msgs,
    network_display,
    observer,
    output,
    owning_loop,
    paths as _paths,
    providers,
    repl_state,
    routing,
    run_assembly,
    run_cap,
    run_opening,
    runtime,
    session_catalog,
    session_store,
    session_summary,
    settings,
    settings_file,
    snippets,
    standalone_hooks,
    stats,
    usage as usage_mod,
)
from .cli_options import current
from .config import Config, InvocationSources, config_files
from .conversation import Conversation
from .repl_state import ReplState
from .toolkit import ToolContext, task_jobs


def _raise_keyboard_interrupt(*_args) -> None:
    raise KeyboardInterrupt


@dataclass(frozen=True)
class PromptClient:
    """A protocol client supplies literal prompt text, session tools, approval
    and what its user says while the turn runs."""

    mcp_servers: dict
    approve: events.Approve | None
    # Called at each tool boundary with the turn's config and what gives the
    # room its message has (`context_window.attachment_room`).
    steer: Callable[[Config, Callable[[], context_window.AttachmentRoom]], dict | None] | None = None


prompt_client: ContextVar[PromptClient | None] = ContextVar("prompt_client", default=None)


@dataclass(frozen=True)
class PromptInputs:
    """What one `-p` run is asked to do: the keywords of `run`. A
    ``prompt`` of None runs the agent's startup exchanges as the whole run:
    the last one is the turn whose answer is printed."""

    # Text as given, @ words and all: ``files`` attaches.
    prompt: str | None
    model: str | None = None
    debug: bool = False
    debug_file: str | None = None
    agent: str | None = None
    session: str | None = None
    save: bool = True
    # The words the Continue line starts with in place of `js`.
    resume_prefix: str | None = None
    reasoning: str | None = None
    maxout: int | None = None
    show_continue: bool = True
    sources: InvocationSources = InvocationSources()
    tool_context: ToolContext = field(default_factory=lambda: runtime.T.STOCK_CONTEXT)
    files: list[str] = field(default_factory=list)
    stdin_attachment: bytes | None = None
    stats_json: str | None = None
    stats_csv: str | None = None
    # A plain `js -p`: under -d it ends with the session summary's lines. A
    # side mode that runs its turn through here (--commit) leaves it False.
    plain: bool = False
    caller_key: str | None = None
    events: headless.JsonEvents | None = None
    mode: str = run_assembly.PROMPT
    client: PromptClient | None = field(default_factory=prompt_client.get)


# What opening a run says in the REPL's banner alone.
_REPL_NOTICES = frozenset({msgs.RESUMED_MODEL, msgs.RESUMED, msgs.EMPTY_SESSION, msgs.PROMPT_CHANGED,
                           msgs.SUBAGENTS_INTERRUPTED_HINT})


@session_catalog.session_scope
def run(prompt: str | None, **kwargs) -> int:
    """One `-p` run (`_prompt_run`). Once its session is open, the Continue
    line prints on every exit: an answer, no answer, an error, ^C; once its
    turns start, session_end fires before it."""
    inputs = PromptInputs(prompt, **kwargs)
    with output.unbroken_stdio(), contextlib.ExitStack() as at_exit:
        code = _prompt_run(inputs, at_exit)
        events = inputs.events
        if events is not None and code not in (0, *loop_controller.CONTROL_EXITS) and not events.errored:
            headless.emit_failure(events, getattr(sys.stderr, "last_line", ""), code)
        return code


def _prompt_run(inputs: PromptInputs, at_exit: contextlib.ExitStack) -> int:
    """Open the run, then run its turns and print the answer. ``at_exit``
    gets what the run says as it ends, the last to say first."""
    if inputs.prompt is not None and not inputs.prompt.strip() and not inputs.files:
        msgs.warn(msgs.PROMPT_EMPTY)
        return 2
    try:
        opened = run_opening.open_run(
            inputs.session, inputs.sources, inputs.mode, save=inputs.save, agent_id=inputs.agent,
            model=inputs.model, reasoning=inputs.reasoning, caller_key=inputs.caller_key,
            task_owner=inputs.tool_context.task_owner)
    except run_assembly.RunNotSettled as exc:
        msgs.warn(msgs.FAILED, error=exc.shown)
        return 2
    if inputs.save and inputs.session is None and os.environ.get("JS_SESSION") is None:
        session_catalog.announce_generated_session(opened.config)
    for notice in opened.notices:
        if notice.message not in _REPL_NOTICES:
            msgs.say_said(notice, file=sys.stderr, flush=True)
    run = _Run(inputs, opened)
    # A read-only run is in no chat it could be resumed from.
    if opened.saved and inputs.show_continue:
        at_exit.callback(run.say_continue)
    try:
        run.add_client_servers()
    except ValueError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 2
    run.emit_start()
    code = run.turns(at_exit)
    return run.finish() if code is None else code


class _Run:
    """An open `-p` run: its chat, its live state, and the arguments its
    turns share."""

    def __init__(self, inputs: PromptInputs, opened: run_opening.OpenRun) -> None:
        cfg, settled = opened.config, opened.settled
        self.inputs, self.opened, self.cfg = inputs, opened, cfg
        self.effort = settled.effort if settled.effort is not None else cfg.reasoning_effort
        self.telemetry = runtime.Telemetry(session_file=cfg.session_file if inputs.save else None)
        self.chat = Conversation(cfg, settled.system, registry=settled.registry, context=inputs.tool_context,
                                 telemetry=self.telemetry, messages=opened.messages)
        context_window.install_context_window_overrides(cfg)
        # What its `on` handlers and its auto-compaction read.
        self.state = ReplState(
            system=settled.system,
            messages=opened.messages,
            model=cfg.model,
            provider_id=cfg.provider_id,
            provider_base_url=cfg.provider_base_url,
            provider_api_key=cfg.provider_api_key,
            provider_headers=dict(cfg.provider_headers),
            settings=cfg.settings,
            events=standalone_hooks.table(cfg, config_files(cfg.project_dir or Path.cwd(), inputs.sources)),
        )
        # -d shows the conversation as the REPL draws it: each user line, typed or
        # fired from the agent's files, ahead of the answer it got.
        self.echo_user = display_mod.echo_user if inputs.debug else None
        self.call_stats: list[dict] = []
        self.started_at = 0.0
        # LOOP or HALT when the agent's user files ended the run on that word.
        self.control: str | None = None
        self.wakes = bool(settings.live_bool_setting(cfg.settings, ("SUBAGENT_WAKE",), True))
        self.turn_kwargs = settled.turn_kwargs(
            call_stats=self.call_stats, event_hooks=self.state.events, steer=self._finished_tasks,
            trace_override=inputs.debug or bool(inputs.debug_file) or cfg.trace)
        if inputs.maxout is not None:
            self.turn_kwargs["max_output_override"] = inputs.maxout
        if inputs.events is not None:
            self.turn_kwargs["event_sink"] = inputs.events.runtime_event
            self.telemetry.sink = output.Fanout(output.sink_of(self.telemetry), headless.OutputEvents(inputs.events))
        if inputs.client is not None:
            self.turn_kwargs["approve"] = inputs.client.approve
            if inputs.client.steer is not None:
                self.turn_kwargs["steer"] = lambda: inputs.client.steer(cfg, self._room)

    def add_client_servers(self) -> None:
        """The MCP servers a protocol client's session names, beside the
        run's own. ValueError when one of them is malformed."""
        client = self.inputs.client
        if client is not None and client.mcp_servers and self.cfg.mcp is not None:
            servers = {**(self.cfg.settings.get("MCP_SERVERS") or {}), **client.mcp_servers}
            self.cfg = self.chat.cfg = replace(
                self.cfg, mcp=mcp_config.resolve({**self.cfg.settings, "MCP_SERVERS": servers}))

    def say_continue(self) -> None:
        inputs = self.inputs
        say_continue(self.telemetry, session_store.session_hint_arg(self.cfg), resume_prefix=inputs.resume_prefix,
                     agent=inputs.agent, model=None, cfg=self.cfg, reasoning=self.effort,
                     explicit_endpoint=inputs.sources.explicit_endpoint)

    def emit_start(self) -> None:
        """The `start` record of a --json run."""
        events, cfg = self.inputs.events, self.cfg
        if events is None:
            return
        saved = self.opened.saved
        events.emit(
            "start", version=headless.SCHEMA_VERSION,
            id=session_store.session_hint_arg(cfg) if saved else None,
            file=str(cfg.session_file) if saved else None,
            resumed=len(self.chat.messages) > 0, agent=cfg.agent_id, model=cfg.model, provider=cfg.provider_id,
            effort=self.effort, cwd=str(Path.cwd()), usage=usage_mod.totals(cfg.session_file).as_dict(),
        )

    def turns(self, at_exit: contextlib.ExitStack) -> int | None:
        """The turns, with the debug trace open and session_start fired first;
        SIGTERM (a runner, `timeout`) ends them like ^C. The session is saved and
        the handler SIGTERM had put back however they end. An exit code when they
        fail or are interrupted."""
        inputs, cfg, telemetry, state, context = self.inputs, self.cfg, self.telemetry, self.state, self.chat.context
        self.started_at = time.time()
        if inputs.plain and inputs.debug and inputs.save and inputs.events is None and inputs.client is None:
            # A plain -p -d run's end on stderr: never without -d, in a side mode,
            # under --json or for a protocol client.
            at_exit.callback(session_summary.print_run_lines, cfg.session_file, self.started_at)
        trace_sink = telemetry.trace_sink = debug_trace.open_trace(inputs.debug_file)

        # The main agent's seat on the board: its workers' posts and `js say`
        # reach it at its next tool call, or while it waits on its subagents.
        seat = None if context.seat is not None else board.open_main(context, cfg)
        if inputs.debug:
            board.announce = _say_board
        # The run hands back what its tasks return before it ends (`_background_turns`).
        delivered_before = context.delivers_task_results
        context.delivers_task_results = self.wakes
        previous_sigterm = None
        with contextlib.suppress(ValueError):  # not the main thread: no signal hook
            previous_sigterm = signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)
        # A one-shot holds its Herdr pane while it runs; it has no chat to reopen there.
        herdr.attach(state.events, tokens=lambda: {"model": cfg.model, "agent": cfg.agent_id})
        repl_state.emit_session_event(state, telemetry, cfg, "session_start")
        at_exit.callback(repl_state.emit_session_event, state, telemetry, cfg, "session_end")
        # A --cap that runs out stops the turns as ^C does; once they end it stops nothing.
        cap = run_cap.active()
        try:
            try:
                if cap is not None:
                    cap.arm(run_cap.interrupt_main, on_call=run_cap.meter_line)
                # Under -d the concise trace and the streamed answer are live on the terminal.
                with contextlib.nullcontext() if inputs.debug else self._captured(trace_sink):
                    self._exchanges_and_prompt()
                    if self.control is None:
                        self._background_turns()
                if cap is not None:
                    cap.disarm()
            except (KeyboardInterrupt, asyncio.CancelledError):
                repl_state.emit_repl_event(state, telemetry, "cancel", reason="cancelled")
                capped = cap is not None and cap.ran_out is not None
                if capped:
                    message, fields = cap.ran_out_line()
                    msgs.warn(message, **fields)
                else:
                    msgs.warn(msgs.TURN_INTERRUPTED)
                _stop_subagents(context.task_owner)
                return run_cap.EXIT if capped else 130
            except Exception as e:  # noqa: BLE001
                msgs.warn(msgs.FAILED, error=network_display.error_text(e))
                code = 2 if isinstance(e, (attach.AttachmentError, snippets.SnippetError)) else 1
                events = inputs.events
                if events is not None and not events.errored:
                    headless.emit_failure(events, network_display.error_text(e), code)
                return code
        finally:
            if cap is not None:
                cap.disarm()
            context.delivers_task_results = delivered_before
            board.announce = None
            if seat is not None:
                board.close(seat)
                context.seat = None
            try:
                if inputs.save:
                    self.chat.save()
            finally:
                if trace_sink is not None:
                    trace_sink.close()
                telemetry.trace_sink = None
                if previous_sigterm is not None:
                    signal.signal(signal.SIGTERM, previous_sigterm)
        return None

    @contextlib.contextmanager
    def _captured(self, trace_sink):
        """Plain and --debug-file: stdout carries only the final answer, which
        `finish` prints. The --debug-file captures the streamed answer, the
        concise trace lines and, via telemetry.trace_sink, the full request
        trace. With TRACE on, the concise trace also shows on stderr as the
        model runs."""
        telemetry = self.telemetry
        capture = trace_sink if trace_sink is not None else io.StringIO()
        visible_display = telemetry.display_factory
        if self.cfg.trace:
            answer_sink = capture
            telemetry.display_factory = (
                lambda markdown: display_mod.Display.for_stream(answer_sink, markdown=markdown))
            capture = debug_trace.StderrTee(trace_sink) if trace_sink is not None else sys.stderr
        try:
            with contextlib.redirect_stdout(capture):
                yield
        finally:
            telemetry.display_factory = visible_display

    def _exchanges_and_prompt(self) -> None:
        """The agent's startup exchanges when the session has no messages, then
        the prompt's turn. Exchanges that end on LOOP or HALT end the run: the
        prompt is not sent."""
        inputs, cfg, chat = self.inputs, self.cfg, self.chat
        prompt_spec = self.opened.settled.prompt_spec
        # A user file that names %%PROMPT%% carries the prompt to the model
        # itself; the prompt's own turn is not sent after the exchanges. A prompt
        # with attachments still sends its turn: the attachments ride on it.
        taken = False
        if prompt_spec.exchanges and not chat.messages:
            initialization = owning_loop.run_owning_loop(agent_messages.initialize(
                cfg, prompt_spec, chat.messages, self.telemetry,
                system=chat.system, save=inputs.save, tool_context=chat.context, echo_user=self.echo_user,
                prompt=inputs.prompt or "", **self.turn_kwargs,
            ))
            self.control = initialization.control
            taken = initialization.took_prompt and not inputs.files and inputs.stdin_attachment is None
        sent = self.control is None and not taken and inputs.prompt is not None
        message = self._user_message() if sent else None
        if inputs.save:
            M.record_turn_mode(cfg.session_file, "-p")
        if message is not None:
            repl_state.emit_repl_event(self.state, self.telemetry, "input", text=inputs.prompt,
                                       attachments=[each for each in inputs.files if isinstance(each, str)])
            self._turn(message, inputs.prompt)

    def _user_message(self) -> dict:
        """The message the prompt sends: its attachments, and the notes on a
        switch of mode or model and on what opening the run found."""
        inputs, cfg, chat, settled = self.inputs, self.cfg, self.chat, self.opened.settled
        # The settled config still names the session that a -n run reads.
        notes = [note for note in (conversation.mode_switch_note(cfg, "-p"),
                                   conversation.model_switch_note(settled.config),
                                   *self.opened.reminders) if note]
        # The notes follow the attachments, and take their room first.
        before = [*chat.messages, {"role": "user", "content": "\n\n".join(notes)}] if notes else chat.messages
        message = attach.build_user_message(
            inputs.prompt, inputs.files, cfg,
            stdin_attachment=inputs.stdin_attachment,
            # An editor's prompt (ACP) references a big file as the REPL does; a
            # one-shot run's -f files and stdin always go in.
            reference_over=cfg.attachment_inline_max if inputs.client is not None else None,
            room=context_window.attachment_room(cfg, chat.system, before, registry=settled.registry),
        )
        for note in notes:
            message = attach.with_note(message, note)
        return message

    def _turn(self, message: dict, echoed: str) -> None:
        def started() -> None:
            """The message is on disk and echoed before the model is called."""
            if self.inputs.save:
                conversation.append_turn(self.cfg, message)
                self.opened.told()
            if self.echo_user is not None:
                self.echo_user(echoed)

        owning_loop.run_owning_loop(self.chat.turn(message, started=started, **self.turn_kwargs))

    def _room(self) -> context_window.AttachmentRoom:
        return context_window.attachment_room(self.cfg, self.chat.system, self.chat.messages,
                                              context=self.chat.context)

    def _finished_tasks(self) -> dict | None:
        """A background task that finished since the last tool boundary hands
        the model its result there, as does what came on the board."""
        return board.handover(self._task_notes())

    def _task_notes(self) -> list[str]:
        context = self.chat.context
        return task_jobs.completion_notes(
            context.task_owner, int(context.max_tool_result_bytes or 0), room_bytes=lambda: self._room().bytes,
        ) + board.notes(context.seat)

    def _background_turns(self) -> None:
        """With SUBAGENT_WAKE on, the run waits for each background task the
        agent left running and gives it the result in a turn of its own, until
        none is left; the last of those turns' answers is the run's. What comes
        for it on the board meanwhile wakes it too, an observer's flag on a
        worker among it (`js.observer`). With it off, the run only waits for its
        observers, so their reports are saved."""
        owner, seat = self.chat.context.task_owner, self.chat.context.seat
        if not self.wakes:
            observer.wait(owner)
            return
        while task_jobs.outstanding(owner) or observer.pending(owner):
            if task_jobs.outstanding(owner):
                task_jobs.wait_any(owner, until=lambda: board.wake_due(seat))
            else:
                observer.wait(owner, until=lambda: board.wake_due(seat))
            finished = task_jobs.unread(owner)
            if not finished and not board.wake_due(seat):
                # An observer's quiet `flag: none` starts no turn.
                continue
            notes = self._task_notes()
            if not notes:
                continue
            message = {"role": "user",
                       "content": snippets.render("background-task-wake" if finished else "board-wake").strip()}
            for note in notes:
                message = attach.with_note(message, note)
            self._turn(message, message["content"])

    def finish(self) -> int:
        """The stats files and the JSON result, then the answer printed and the
        saved session compacted when it is due. 1 when there is no answer or a
        stats file was not written. A run its user files ended on a control word
        needs no answer and exits with that word's code; for a protocol client
        the word ends the turn, which exits 0."""
        inputs, cfg = self.inputs, self.cfg
        answer = _turn_answer(self.chat.messages)
        stats_ok = self._record_stats(answer)
        if not answer and self.control is None:
            if inputs.client and inputs.events and inputs.events.stop_reason and stats_ok:
                return 0
            msgs.warn(msgs.NO_ANSWER)
            return 1
        # In debug, run_turn already streamed the answer live to stdout — a
        # second print here is the double-print bug. Only print when the
        # stream was suppressed (non-debug one-shot/pipe).
        if answer and not inputs.debug and inputs.events is None:
            display_mod.blocking_stdio()
            display_mod.print_answer(answer, sys.stdout, markdown=display_mod.markdown_enabled(cfg.settings))
        if inputs.save:
            owning_loop.run_owning_loop(conversation.maybe_auto_compact_async(cfg, self.state))
        if not stats_ok:
            return 1
        if inputs.client is not None:
            return 0
        return {agent_messages.LOOP: loop_controller.LOOP_EXIT,
                agent_messages.HALT: loop_controller.HALT_EXIT}.get(self.control, 0)

    def _record_stats(self, answer: str) -> bool:
        """The --stats-json and --stats-csv files and the --json result of the
        run's turn; False when a stats file was not written."""
        inputs, cfg, events = self.inputs, self.cfg, self.inputs.events
        if not (inputs.stats_json or inputs.stats_csv or events is not None):
            return True
        ended = bool(answer) or self.control is not None
        error = None if ended else msgs.NO_ANSWER.words()
        row = {"name": "prompt", "prompt": inputs.prompt or "",
               "max_tokens": cfg.max_output_tokens if inputs.maxout is None else inputs.maxout,
               "ok": ended, "error": error,
               **stats.summarize_calls(self.call_stats, wall_s=time.time() - self.started_at)}
        payload = {"agent": cfg.agent_id, "model": cfg.model, "provider": cfg.provider_id, "turns": [row]}
        stats_ok = stats.write_requested(inputs.stats_json, inputs.stats_csv, payload, [row])
        if events is not None:
            events.result = {**payload, "answer": answer,
                             "session": session_store.session_hint_arg(cfg) if self.opened.saved else None,
                             "effort": self.effort,
                             "usage": (usage_mod.totals(cfg.session_file).as_dict() if inputs.save
                                       else events.usage.as_dict())}
        return stats_ok


def _stop_subagents(owner: str) -> None:
    """The subagents a stopped run leaves running stopped too: each running
    job's tree is killed, and they get KILL_GRACE_S in all to wind down. A
    second ^C stops the wait."""
    kills = [task_jobs.kill_tree(job) for job in task_jobs.jobs(owner) if job.tree_running()]
    deadline = time.monotonic() + task_jobs.KILL_GRACE_S
    with contextlib.suppress(KeyboardInterrupt):
        for kill in kills:
            task_jobs.wait_killed(kill, max(0.0, deadline - time.monotonic()))


def _say_board(root: Path) -> None:
    """A `-d` run's line, at its first subagent: how to follow the board."""
    msgs.say(msgs.BOARD_FOLLOW, room=root.name, log=settings_file.shown(board.log_file()))


def _turn_answer(messages: list[dict]) -> str:
    """The answer of the turn that ended ``messages``: the text of its last
    assistant message, "" when that message has none."""
    for message in reversed(messages):
        role = message.get("role")
        if role == "user":
            break
        if role == "assistant":
            content = message.get("content")
            return content.strip() if isinstance(content, str) else ""
    return ""


def say_continue(telemetry: runtime.Telemetry, hint: str, *, resume_prefix: str | None,
                  agent: str | None, model: str | None, cfg: Config | None = None,
                  reasoning: str | None = None, explicit_endpoint: bool = False) -> None:
    words = shlex.split(resume_prefix) if resume_prefix else ["js"]
    selected_agent = cfg.agent_id if cfg is not None else agent
    if resume_prefix is None and selected_agent and selected_agent != settings.default_value("DEFAULT_AGENT"):
        words += ["--agent", selected_agent]
    if cfg is not None:
        saved_login = login_defaults.login_for(cfg.provider_id, cfg.provider_base_url)
        provider = providers.get_provider(cfg.provider_id)
        if explicit_endpoint and cfg.provider_base_url:
            words += ["-u", run_assembly.endpoint_resume_url(cfg)]
        elif model:
            words += ["--model", model]
        elif (routing.has_prefix_env_key(provider, os.environ)
                and providers.provider_base_url(provider, None, os.environ) == cfg.provider_base_url):
            # The session stamp retains this provider's identity and dedicated key route.
            pass
        elif cfg.provider_base_url and (saved_login is None or saved_login.provider_id != cfg.provider_id):
            words += ["-u", run_assembly.endpoint_resume_url(cfg)]
        elif cfg.provider_id is None and getattr(cfg, "literal_model", False):
            # The session stamp retains the downstream id for a providerless route.
            pass
        else:
            route = f"{cfg.provider_id}/{cfg.model}" if cfg.provider_id else cfg.model
            words += ["--model", route]
        effort = reasoning if reasoning is not None else cfg.reasoning_effort
        words += ["-r", effort or "off"]
        for setting, value in login_defaults.sampling(cfg).as_dict_nonnull().items():
            words += [command_line.flag(setting),
                      json.dumps(list(value)) if isinstance(value, tuple) else str(value)]
    elif model:
        words += ["--model", model]
    words += command_line.options_argv(current())
    if (active_jail := jail.active()) is not None:
        words += ["-C", str(active_jail.root)]
    if _paths.custom_home():
        words += ["--home", str(_paths.home())]
    words += command_line.argv(*command_line.isolate_argv())
    words += ["--session", hint]
    msgs.warn(msgs.CONTINUE_HINT, command=shlex.join(words))
