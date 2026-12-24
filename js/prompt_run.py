"""A `-p` run: one prompt, or the agent's startup exchanges, run to an
answer with no REPL, printed on stdout or written as JSON events
(`js.headless`), and the Continue line that resumes its session."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Coroutine
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import (
    agent_messages,
    attach,
    board,
    command_line,
    console,
    context_window,
    conversation,
    debug_trace,
    display as display_mod,
    events,
    headless,
    herdr,
    history_record,
    login_defaults,
    loop_controller,
    mcp_config,
    memory as M,
    messages as msgs,
    network_display,
    observer,
    output,
    owning_loop,
    repl_state,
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
from .config import Config, InvocationSources, config_files
from .conversation import Conversation
from .repl_state import ReplState
from .toolkit import ToolContext, task_jobs


@dataclass(frozen=True)
class PromptClient:
    """A protocol client supplies literal prompt text, session tools, approval
    and what its user says while the turn runs."""

    mcp_servers: dict
    approve: events.Approve | None
    # Awaited at each tool boundary, and while the run waits for its subagents,
    # with the turn's config and what gives the room its message has
    # (`context_window.attachment_room`).
    steer: Callable[[Config, Callable[[], context_window.AttachmentRoom]], Awaitable[dict | None]] | None = None
    # Awaits a turn on the context given, and may cut it short
    # (`acp_turn._Client.run_turn`).
    run_turn: Callable[[Coroutine, ToolContext], Awaitable[None]] | None = None
    # Awaits what the prompt asks for: the message for the model, or None when
    # the prompt was a command, which has run and been answered.
    expand: Callable[[str, ReplState, Config], Awaitable[str | None]] | None = None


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
    show_continue: bool = True
    sources: InvocationSources = InvocationSources()
    tool_context: ToolContext = field(default_factory=lambda: runtime.T.STOCK_CONTEXT)
    files: list[str] = field(default_factory=list)
    stdin_attachment: bytes | None = None
    stats_json: str | None = None
    stats_csv: str | None = None
    # A plain `js -p`: under --debug it ends with the session summary's lines. A
    # side mode that runs its turn through here (`js commit`) leaves it False.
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
            task_owner=inputs.tool_context)
    except run_assembly.RunNotSettled as exc:
        msgs.warn(msgs.FAILED, error=exc.shown)
        return 2
    if inputs.client is not None and (held := session_catalog.read_only(opened.config.session_file)) is not None:
        # Its user would not know that a copy took the turn.
        msgs.warn(msgs.CHAT_OPEN_ELSEWHERE, pid=held.pid, path=session_store.chat_of(held.held))
        session_catalog.close_read_only(opened.config.session_file)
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


class _Remarks:
    """An output sink that shows on stderr what the agent says before its
    tool calls. What it says last is the answer, which `_Run.finish` prints."""

    def __init__(self, markdown: bool) -> None:
        self.markdown, self.text = markdown, ""

    def emit(self, event: output.OutputEvent) -> None:
        if event.name == "answer" and not event.fields["suppressed"]:
            self.text += event.fields["text"]
        elif event.name == "call_stats":
            text, self.text = self.text.strip(), ""
            if text and event.fields["tool_calls"]:
                shown = display_mod.Display.for_stream(sys.stderr, markdown=self.markdown)
                shown.speaker(*display_mod.agent_speaker())
                shown.chunk(text)
                shown.finish()


class _Run:
    """An open `-p` run: its chat, its live state, and the arguments its
    turns share."""

    def __init__(self, inputs: PromptInputs, opened: run_opening.OpenRun) -> None:
        cfg, settled = opened.config, opened.settled
        self.inputs, self.opened = inputs, opened
        self.effort = settled.effort if settled.effort is not None else cfg.reasoning_effort
        self.telemetry = runtime.Telemetry(session_file=cfg.session_file if inputs.save else None)
        self.chat = Conversation(cfg, settled.system, registry=settled.registry, context=inputs.tool_context,
                                 telemetry=self.telemetry, messages=opened.messages)
        context_window.install_context_window_overrides(cfg)
        # What its `on` handlers and its auto-compaction read.
        self.state = ReplState(
            system=settled.system,
            messages=opened.messages,
            settings=cfg.settings,
            events=standalone_hooks.table(cfg, config_files(cfg.project_dir or Path.cwd(), inputs.sources)),
            telemetry=self.telemetry,
        )
        self.telemetry.hooks = self.state.events
        # --debug shows the conversation as the REPL draws it: each user line, typed or
        # fired from the agent's files, ahead of the answer it got.
        self.echo_user = display_mod.echo_user if inputs.debug else None
        self.call_stats: list[dict] = []
        self.started_at = 0.0
        # The prompt was a command, so no turn ran.
        self.was_command = False
        # LOOP or HALT when the agent's user files ended the run on that word.
        self.control: str | None = None
        self.wakes = bool(settings.live_bool_setting(cfg.settings, ("SUBAGENT_WAKE",), True))
        self.turn_kwargs = settled.turn_kwargs(
            call_stats=self.call_stats, event_hooks=self.state.events, steer=self._finished_tasks)
        if inputs.events is not None:
            self.turn_kwargs["event_sink"] = inputs.events.runtime_event
            self.telemetry.sink = output.followed(
                output.Fanout(output.sink_of(self.telemetry), headless.OutputEvents(inputs.events)))
        self.steered: Callable[[], Awaitable[dict | None]] | None = None
        if inputs.client is not None:
            self.turn_kwargs["approve"] = inputs.client.approve
            if inputs.client.steer is not None:
                self.steered = lambda: inputs.client.steer(cfg, self._room)
                self.turn_kwargs["steer"] = self._steered_or_finished

    @property
    def cfg(self) -> Config:
        """What the chat runs on: a turn can move it to its role's next model."""
        return self.chat.cfg

    def add_client_servers(self) -> None:
        """The MCP servers a protocol client's session names, beside the
        run's own. ValueError when one of them is malformed."""
        client = self.inputs.client
        if client is not None and client.mcp_servers and self.cfg.mcp is not None:
            servers = {**(self.cfg.settings.get("MCP_SERVERS") or {}), **client.mcp_servers}
            self.chat.cfg = replace(
                self.cfg, mcp=mcp_config.resolve({**self.cfg.settings, "MCP_SERVERS": servers}))

    def say_continue(self) -> None:
        """The Continue line. It repeats the run's effort and sampling, which
        its flags may have set."""
        flags = ["-r", self.effort or "off"]
        for setting, value in login_defaults.sampling(self.cfg).as_dict_nonnull().items():
            flags += [command_line.flag(setting), json.dumps(list(value)) if isinstance(value, tuple) else str(value)]
        self._notice(msgs.CONTINUE_HINT, command=run_assembly.resume_command(
            self.cfg, prefix=self.inputs.resume_prefix, flags=flags,
            explicit_endpoint=self.inputs.sources.explicit_endpoint))

    def say_summary(self) -> None:
        if not self.state.events.keeps_back("exit_summary"):
            session_summary.print_run_lines(self.cfg.session_file, self.started_at)

    def _notice(self, message: msgs.Message, **fields: Any) -> None:
        """A line on stderr an `on ^EVENT` handler may keep back."""
        console.emit_event(self.telemetry, "notice", message=message, fields=fields, stderr=True, flush=True)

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
        SIGTERM (a runner, `timeout`) and SIGHUP (its terminal closes) end them
        like ^C. The session is saved and the handlers they had put back however
        they end. An exit code when they fail or are interrupted."""
        inputs, cfg, telemetry, state, context = self.inputs, self.cfg, self.telemetry, self.state, self.chat.context
        self.started_at = time.time()
        if inputs.plain and inputs.debug and inputs.save and inputs.events is None and inputs.client is None:
            # A plain -p --debug run's end on stderr: never without --debug, in a side mode,
            # under --json or for a protocol client.
            at_exit.callback(self.say_summary)
        trace_sink = telemetry.trace_sink = debug_trace.open_trace(inputs.debug_file)

        # The main agent's seat on the board: its workers' posts and `js say`
        # reach it at its next tool call, or while it waits on its subagents.
        seat = None if context.seat is not None else board.open_main(context, cfg)
        if inputs.debug:
            board.announce = _say_board
        # The run hands back what its tasks return before it ends (`_background_turns`).
        delivered_before = context.delivers_task_results
        context.delivers_task_results = self.wakes
        previous: dict[int, Any] = {}
        with contextlib.suppress(ValueError):  # not the main thread: no signal hook
            previous[signal.SIGTERM] = signal.signal(signal.SIGTERM, signal.default_int_handler)
            if signal.getsignal(signal.SIGHUP) is signal.SIG_DFL:  # `nohup` has it ignored
                previous[signal.SIGHUP] = signal.signal(signal.SIGHUP, _hung_up)
        # A one-shot holds its Herdr pane while it runs; it has no chat to reopen there.
        herdr.attach(state.events, tokens=lambda: {"model": cfg.model, "agent": cfg.agent_id})
        repl_state.emit_session_event(state, telemetry, cfg, "session_start")
        at_exit.callback(repl_state.emit_session_event, state, telemetry, cfg, "session_end")
        running: list[asyncio.Task] = []

        cap = run_cap.active()

        async def turns() -> None:
            turn, loop = asyncio.current_task(), asyncio.get_running_loop()
            running.append(turn)
            if cap is not None:
                # One that runs out cancels the turns, as ^C does; a script's
                # `js -p … &` ignores SIGINT itself.
                cap.arm(lambda: loop.call_soon_threadsafe(turn.cancel), on_call=run_cap.meter_line)
            try:
                await self._exchanges_and_prompt()
                if self.control is None:
                    await self._background_turns()
            finally:
                if cap is not None:
                    cap.disarm()

        try:
            # The turns and the subagents they start share one loop, so a subagent
            # left running goes on from turn to turn; it ends with the run.
            with owning_loop.owned_loop() as loop:
                try:
                    # Under --debug the trace and the streamed answer are live on the terminal.
                    with contextlib.nullcontext() if inputs.debug else self._captured(trace_sink):
                        loop.run(turns())
                except (KeyboardInterrupt, asyncio.CancelledError):
                    repl_state.emit_repl_event(state, telemetry, "cancel", reason="cancelled")
                    capped = cap is not None and cap.ran_out is not None
                    if capped:
                        message, fields = cap.ran_out_line()
                        msgs.warn(message, **fields)
                    else:
                        self._notice(msgs.TURN_INTERRUPTED)
                    with contextlib.suppress(KeyboardInterrupt):
                        loop.run(_stop_subagents(context.task_owner, running))
                    return run_cap.EXIT if capped else 130
                except Exception as e:  # noqa: BLE001
                    msgs.warn(msgs.FAILED, error=network_display.error_text(e))
                    code = 2 if isinstance(e, (attach.AttachmentError, snippets.SnippetError)) else 1
                    events = inputs.events
                    if events is not None and not events.errored:
                        headless.emit_failure(events, network_display.error_text(e), code)
                    return code
        finally:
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
                for number, handler in previous.items():
                    if handler is not None:
                        signal.signal(number, handler)
        return None

    @contextlib.contextmanager
    def _captured(self, trace_sink):
        """Plain and --debug-file: stdout carries only the final answer, which
        `finish` prints. The --debug-file captures the streamed answer, the
        rows of the tool calls and, via telemetry.trace_sink, the full request
        trace. Those rows also show on stderr as the model runs, with what the
        agent says before them (`_Remarks`)."""
        telemetry = self.telemetry
        telemetry.sink = output.Fanout(output.sink_of(telemetry), _Remarks(display_mod.markdown_enabled(self.cfg.settings)))
        telemetry.answer_stream = trace_sink if trace_sink is not None else io.StringIO()
        capture = debug_trace.StderrTee(trace_sink) if trace_sink is not None else sys.stderr
        try:
            with contextlib.redirect_stdout(capture):
                yield
        finally:
            telemetry.answer_stream = None

    async def _exchanges_and_prompt(self) -> None:
        """The agent's startup exchanges when the session has no messages, then
        the prompt's turn. Exchanges that end on LOOP or HALT end the run: the
        prompt is not sent."""
        inputs, cfg, chat = self.inputs, self.cfg, self.chat
        prompt_spec = self.opened.settled.prompt_spec
        if inputs.client is not None and inputs.client.expand is not None:
            prompt = await inputs.client.expand(inputs.prompt or "", self.state, cfg)
            if prompt is None:
                self.was_command = True
                return
            inputs = self.inputs = replace(inputs, prompt=prompt)
        # When a user file carried the prompt to the model (`takes_prompt`), the
        # prompt's own turn is not sent after the exchanges. A prompt with
        # attachments still sends its turn: the attachments ride on it.
        taken = False
        if prompt_spec.exchanges and not chat.messages:
            initialization = await agent_messages.initialize(
                cfg, prompt_spec, chat.messages, self.telemetry,
                system=chat.system, save=inputs.save, tool_context=chat.context, echo_user=self.echo_user,
                prompt=inputs.prompt or "", **self.turn_kwargs,
            )
            self.control = initialization.control
            taken = initialization.took_prompt and not inputs.files and inputs.stdin_attachment is None
        sent = self.control is None and not taken and inputs.prompt is not None
        message = self._user_message() if sent else None
        if inputs.save:
            M.record_turn_mode(cfg.session_file, self._turn_mode)
        if message is not None:
            repl_state.emit_repl_event(self.state, self.telemetry, "input", text=inputs.prompt,
                                       attachments=[each for each in inputs.files if isinstance(each, str)])
            await self._turn(message, inputs.prompt)

    @property
    def _turn_mode(self) -> str:
        """The mode the model is told of: a protocol client's user is there, as in the REPL."""
        return "-p" if self.inputs.client is None else "repl"

    def _user_message(self) -> dict:
        """The message the prompt sends: its attachments, and the notes on a
        switch of mode or model and on what opening the run found."""
        inputs, cfg, chat, settled = self.inputs, self.cfg, self.chat, self.opened.settled
        # The settled config still names the session that a -n run reads.
        notes = [note for note in (conversation.mode_switch_note(cfg, self._turn_mode),
                                   conversation.agent_switch_note(cfg, chat.messages),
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
        return conversation.noted(message, notes)

    async def _turn(self, message: dict, echoed: str) -> None:
        def started() -> None:
            """The message is on disk and echoed before the model is called."""
            if self.inputs.save:
                conversation.append_turn(self.cfg, message)
                self.opened.told()
            if self.inputs.debug:
                console.emit_event(self.telemetry, "user_echo", text=echoed)

        turn = self.chat.turn(message, started=started, **self.turn_kwargs)
        if self.inputs.client is None or self.inputs.client.run_turn is None:
            await turn
        else:
            await self.inputs.client.run_turn(turn, self.chat.context)

    def _room(self) -> context_window.AttachmentRoom:
        return context_window.attachment_room(self.cfg, self.chat.system, self.chat.messages,
                                              context=self.chat.context)

    def _finished_tasks(self) -> dict | None:
        """A background task that finished since the last tool boundary hands
        the model its result there, as does what came on the board."""
        return board.handover(self._task_notes())

    async def _steered_or_finished(self) -> dict | None:
        """What the client's user said joins the turn, with the results that
        came in meanwhile."""
        said = await self.steered()
        if said is None:
            return self._finished_tasks()
        return {**conversation.noted(said, self._task_notes()), "steered": True}

    def _task_notes(self) -> list[str]:
        context = self.chat.context
        return task_jobs.completion_notes(
            context.task_owner, int(context.max_tool_result_bytes or 0), room_bytes=lambda: self._room().bytes,
        ) + board.notes(context.seat)

    async def _background_turns(self) -> None:
        """With SUBAGENT_WAKE on, the run waits for each background task the
        agent left running and gives it the result in a turn of its own, until
        none is left; the last of those turns' answers is the run's. What comes
        for it on the board meanwhile wakes it too, an observer's flag on a
        worker among it (`js.observer`). With it off, the run only waits for its
        observers, so their reports are saved."""
        owner, seat = self.chat.context.task_owner, self.chat.context.seat
        if not self.wakes:
            await observer.wait(owner)
            return
        while (left := task_jobs.outstanding(owner)) or observer.pending(owner):
            if not task_jobs.unread(owner) and not board.wake_due(seat):
                # In short steps: an observer and the board call nobody.
                await task_jobs.wait_any(left, 0.5)
            if self.steered is not None and (said := await self.steered()) is not None:
                await self._turn(said, str(said["content"]))
                continue
            finished = task_jobs.unread(owner)
            if not finished and not board.wake_due(seat):
                # An observer's quiet `flag: none` starts no turn.
                continue
            notes = self._task_notes()
            if not notes:
                continue
            message = conversation.noted(history_record.js_message(
                snippets.render("background-task-wake" if finished else "board-wake").strip()), notes)
            await self._turn(message, message["content"])

    def finish(self) -> int:
        """The stats files and the JSON result, then the answer printed and the
        saved session compacted when it is due. 1 when there is no answer or a
        stats file was not written. A run its user files ended on a control word
        needs no answer and exits with that word's code; for a protocol client
        the word ends the turn, which exits 0."""
        inputs, cfg = self.inputs, self.cfg
        if self.was_command:
            return 0 if self._record_stats("") else 1
        answer = history_record.turn_answer(self.chat.messages).strip()
        stats_ok = self._record_stats(answer)
        if not answer and self.control is None:
            if inputs.client and inputs.events and inputs.events.stop_reason and stats_ok:
                return 0
            msgs.warn(msgs.NO_ANSWER)
            return 1
        # In debug, run_turn already streamed the answer live to stdout — a
        # second print here is the double-print bug. Only print when the
        # stream was suppressed (non-debug one-shot/pipe) or an `on ^stream`
        # handler kept it back: the answer is what the run is for.
        if answer and inputs.events is None and (not inputs.debug or self.state.events.keeps_back("answer")):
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
        ended = bool(answer) or self.control is not None or self.was_command
        error = None if ended else msgs.NO_ANSWER.words()
        row = {"name": "prompt", "prompt": inputs.prompt or "",
               "max_tokens": cfg.max_output_tokens,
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


def _hung_up(number: int, frame: Any) -> None:
    """The first SIGHUP is a ^C; a shell passes on the one js gets from the terminal too."""
    signal.signal(number, lambda *_: None)
    console.end_after_hangup()
    console.leave_closed_terminals()
    raise KeyboardInterrupt


async def _stop_subagents(owner: str, running: list[asyncio.Task]) -> None:
    """The turn a SIGTERM left ``running`` ended, then the subagents a stopped
    run leaves running stopped too: each running job's tree is killed, and
    they get KILL_GRACE_S in all to wind down. A second ^C stops the wait."""
    for turn in running:
        turn.cancel()
        await asyncio.wait([turn])
    kills = [task_jobs.kill_tree(job) for job in task_jobs.jobs(owner) if job.tree_running()]
    deadline = time.monotonic() + task_jobs.KILL_GRACE_S
    for kill in kills:
        await task_jobs.wait_killed(kill, max(0.0, deadline - time.monotonic()))


def _say_board(root: Path) -> None:
    """A `--debug` run's line, at its first subagent: how to follow the board."""
    msgs.say(msgs.BOARD_FOLLOW, room=root.name, log=settings_file.shown(board.log_file()))
