"""The jsrc `on` handlers a run outside the REPL keeps: those whose command stands alone, run with no REPL state, what they print sent to stderr."""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

from . import events, jsrc_line, messages as msgs, repl_commands, setcmd, setting_layers
from .config import Config


def _standalone_dispatcher(cfg: Config):
    """Run `on` handler text whose command stands alone, with no REPL state.
    What the command prints goes to stderr: stdout carries the run's answer."""

    def dispatch(hook: events.EventHook, emission: events.EventEmission) -> events.EventHandlerResult:
        line = setcmd.expand_line(hook.handler, cfg.settings)
        verb, arg = jsrc_line.split_command(line) or ("<blank>", "")
        command = repl_commands.standalone(line)
        if command is None:
            return events.EventHandlerResult(hook=hook, error=msgs.EVENT_HANDLER_COMMAND_UNSUPPORTED.words(value=verb))
        with contextlib.redirect_stdout(sys.stderr):
            return events.EventHandlerResult(hook=hook, error=command.handler()(arg, None, cfg))

    return dispatch


def _admit_standalone(hook: events.EventHook) -> str | None:
    for command in jsrc_line.handler_commands(hook.handler):
        if repl_commands.standalone(command) is None:
            verb = (jsrc_line.split_command(command) or ("",))[0]
            return msgs.ON_HANDLER_NEEDS_REPL.said(event=hook.event, command=verb)
    return None


def table(cfg: Config, paths: list[Path], *, reported: set | None = None) -> events.EventHooks:
    """The `on` handlers the jsrc files ``paths`` register for a run outside
    the REPL: those whose command stands alone (`Command.stands_alone`). An
    `on` line that registers no handler, one whose command needs the REPL
    among them, is reported on stderr: once per line when the runs that build
    a table each share ``reported``."""
    hooks = events.EventHooks(_standalone_dispatcher(cfg), admit=_admit_standalone)
    for path, lineno, line, confined in setting_layers.jsrc_commands(paths):
        parsed = jsrc_line.split_command(line)
        if parsed is None or parsed[0] != "on":
            continue
        if error := setcmd.on_command(hooks, parsed[1], confined=confined).error:
            if reported is not None:
                if (path, lineno) in reported:
                    continue
                reported.add((path, lineno))
            msgs.warn(msgs.SCRIPT_LINE_FAILED, path=path, lineno=lineno, error=error)
    return hooks
