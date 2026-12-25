"""The REPL's event-hook commands: /on, which runs a command on an event,
and /exec, the shell command a handler runs (or one typed at the prompt),
its stdout queued for the next user message."""

from __future__ import annotations

import asyncio
import threading

from . import (
    events,
    hookexec,
    messages as msgs,
    paranoid,
    runtime,
    setcmd,
    settings,
)
from .config import Config
from .repl_state import Outcome, ReplState


def _cmd_on(arg: str, state: ReplState, cfg: Config) -> str | None:
    result = setcmd.on_command(state.events, arg, confined=state.rc_confined)
    for out in result.lines:
        print(out)
    return result.error


def _cmd_exec(arg: str, state: ReplState | None, cfg: Config) -> Outcome:
    """Run ``arg`` in the shell and queue its stdout for the next user message;
    with no ``state`` there is no next message and the stdout goes nowhere.
    Run by an `on` handler, the command reads the event as JSON on stdin with
    JS_EVENT naming it. Exit status 2 or a timeout under tool_call refuses the call;
    exit status 3 under tool_call runs it with the JSON object on stdout as its arguments.
    A command a jsrc in DIR gives under `js -C DIR` runs in the jail."""
    command = arg.strip()
    if not command:
        return msgs.USAGE.said(usage="/exec <command>")
    call = events.current_call()
    live = state.settings if state is not None else cfg.settings
    timeout = int(settings.knob(live, "EXEC_TIMEOUT"))
    confined = state is not None and state.rc_confined if call is None else call.hook.confined
    env = paranoid.tool_environment(cfg, cfg.shell_env_allow) if confined else paranoid.operator_environment()
    stdin_text = ""
    if call is not None:
        env["JS_EVENT"] = call.emission.event
        stdin_text = hookexec.event_json(call)

    def run(stop: threading.Event | None = None) -> hookexec.ExecOutcome | OSError:
        """How the command ended, or what kept it from starting or stopped it."""
        try:
            return hookexec.run(
                command,
                cwd=str(runtime.T.STOCK_CONTEXT.cwd),
                timeout=timeout,
                cap=int(settings.knob(live, "EXEC_OUTPUT_MAX") or 0),
                stdin_text=stdin_text,
                env=env,
                jail_for=cfg if confined else None,
                stop=stop,
            )
        except OSError as error:
            return error

    async def beside() -> str | None:
        stop = threading.Event()
        running = asyncio.ensure_future(asyncio.to_thread(run, stop))
        try:
            return _exec_ended(command, timeout, call, state, await asyncio.shield(running))
        except asyncio.CancelledError:
            stop.set()
            await running
            raise

    if call is None:
        return beside()
    # What a handler's command says can decide the event, so it is waited for.
    if call.awaited and state is not None:
        call.slow = beside()
        return None
    return _exec_ended(command, timeout, call, state, run())


def _exec_ended(command: str, timeout: int, call: events.HandlerCall | None, state: ReplState | None,
                outcome: hookexec.ExecOutcome | OSError) -> str | None:
    if isinstance(outcome, OSError):
        failure = msgs.EXEC_FAILED.said(command=command, error=outcome)
    else:
        if outcome.returncode is None:
            failure = msgs.EXEC_TIMED_OUT.said(command=command, seconds=timeout)
            hookexec.refuse_unfinished(call, str(failure))
        elif hookexec.apply_refusal(call, outcome) or hookexec.apply_rewrite(call, outcome):
            return None
        elif outcome.returncode != 0:
            detail = next((line.strip() for line in (outcome.stderr or outcome.stdout).splitlines()
                           if line.strip()), "")
            failure = msgs.EXEC_EXITED.said(command=command, status=outcome.returncode, detail=detail)
        else:
            note = hookexec.reminder(outcome.stdout)
            if note is not None and state is not None:
                state.pending_notes.append(note)
            if call is None:
                # Typed at the prompt: show what the model will read.
                if note is None:
                    msgs.say(msgs.EXEC_NO_OUTPUT)
                else:
                    print(outcome.stdout.rstrip("\n"))
                    msgs.say(msgs.EXEC_QUEUED, lines=msgs.plural(len(outcome.stdout.strip().splitlines()), "line"))
            return None
    if call is not None and not call.hook.suppress:
        # An `on` handler's errors otherwise reach only the debug log; a `^` one's are said for it.
        msgs.say_said(failure)
    return failure
