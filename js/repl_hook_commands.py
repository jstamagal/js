"""The REPL's event-hook commands: /on, which runs a command on an event,
/exec, the shell command a handler runs (or one typed at the prompt), its
stdout queued for the next user message, and /echo and /xecho, which print a
line the model does not see."""

from __future__ import annotations

import asyncio
import sys
import threading

from . import (
    control_sequences,
    events,
    hookexec,
    jsrc_line,
    messages as msgs,
    paranoid,
    runtime,
    screen,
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


def _cmd_echo(arg: str, state: ReplState | None, cfg: Config) -> str | None:
    if state is not None and state.rc_replay:
        state.to_show.append(arg)
    else:
        print(arg)
    return None


def _cmd_xecho(arg: str, state: ReplState | None, cfg: Config) -> str | None:
    """`/echo` with ircII's flags. A flag is known by its first letter; from the
    first that is none of them on, all is text."""
    windows = state.windows.windows if state is not None and state.windows is not None else None
    everywhere, banner, view, seconds = False, False, None, 0.0
    text = arg
    while text.startswith("-") and not text.lower().startswith("-as"):
        flag, rest = jsrc_line.first_word(text)
        letter = flag[1:2].lower()
        if letter in ("w", "e"):
            value, rest = jsrc_line.first_word(rest)
            if letter == "e":
                try:
                    seconds = max(0.0, float(value))
                except ValueError:
                    return msgs.XECHO_SECONDS.said(value=value)
            elif windows is not None and (view := windows.find(value)) is None:
                return msgs.NO_SUCH_WINDOW.said(number=value)
        elif letter == "v":
            view = windows.view() if windows is not None else None
        elif letter == "a":
            everywhere = True
        elif letter == "b":
            banner = True
        elif flag != "--":
            break
        text = rest
        if flag == "--":
            break
    line = msgs.line_for(msgs.XECHO, text=text) if banner else text
    if windows is None:
        return _cmd_echo(line, state, cfg)
    panes = ([windows.view(number).pane for number in windows.numbers()] if everywhere
             else [view.pane if view is not None else screen.writing_to.get() or windows.main.pane])
    for pane in panes:
        if seconds:
            row = pane.exchange()
            row.update(line + "\n")
            pane.loop.call_soon_threadsafe(pane.loop.call_later, seconds, row.close, "")
        else:
            pane.print(line + "\n")
    return None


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
        stop = call.stop if call is not None else threading.Event()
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
    if call.awaited:
        call.slow = beside()
        return None
    return _exec_ended(command, timeout, call, state, run(call.stop))


def _exec_ended(command: str, timeout: int, call: events.HandlerCall | None, state: ReplState | None,
                outcome: hookexec.ExecOutcome | OSError) -> str | None:
    if isinstance(outcome, InterruptedError):
        return "stopped"
    if isinstance(outcome, OSError):
        failure = msgs.EXEC_FAILED.said(command=command, error=outcome)
    else:
        if outcome.returncode is None:
            failure = msgs.EXEC_TIMED_OUT.said(command=command, seconds=timeout)
            hookexec.refuse_unfinished(call, str(failure))
        elif hookexec.apply_refusal(call, outcome) or hookexec.apply_rewrite(call, outcome):
            return None
        elif outcome.returncode != 0:
            detail = hookexec.first_line(outcome.stderr or outcome.stdout)
            failure = msgs.EXEC_EXITED.said(command=command, status=outcome.returncode, detail=detail)
        else:
            said = control_sequences.clean(outcome.stdout, controls=True)
            note = hookexec.reminder(said)
            if note is not None and state is not None:
                state.pending_notes.append(note)
            if call is None:
                # Typed at the prompt: show what the model will read.
                if note is None:
                    msgs.say(msgs.EXEC_NO_OUTPUT)
                else:
                    # Each carriage return starts a row, as `lines` counts them.
                    print(control_sequences.clean("\n".join(said.rstrip().splitlines())))
                    msgs.say(msgs.EXEC_QUEUED, lines=msgs.plural(len(said.strip().splitlines()), "line"))
            return None
    if call is not None and not call.hook.suppress:
        # An `on` handler's errors otherwise reach only the debug log; a `^` one's are said for it.
        # Outside the REPL stdout carries the run's answer.
        msgs.say_said(failure, file=None if state is not None else sys.stderr)
    return failure
