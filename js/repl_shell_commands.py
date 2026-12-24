"""The commands the REPL runs as the shell does: `js NAME WORDS` in a js of
its own, beside the chat, as each `main` is free to change the process it
runs in. What it prints comes into the window the line was typed in."""
from __future__ import annotations

import functools
import shlex
import sys
from pathlib import Path

from . import (
    child_process,
    commands,
    messages as msgs,
    repl_child,
    runtime,
    screen,
    supervisor,
)
from .config import Config
from .repl_state import Outcome, ReplState
from .subagent_windows import SubagentWindow


def run(name: str, arg: str, state: ReplState, cfg: Config, window=None) -> Outcome:
    """Run `js NAME ARG`. Typed, it is a job (/jobs, /cancel) and the chat
    goes on beside it; a line of a file waits for it, and fails as it does. A
    command that starts a run starts it from the chat of the ``window`` it is
    typed in."""
    try:
        words = shlex.split(arg)
    except ValueError:
        return msgs.COMMAND_NEEDS_QUOTES.said(command=f"/{name}")
    slow = _run(name, words, _turn(state, cfg, window) if commands.COMMANDS[name].starts_run else None)
    jobs = supervisor.get_current()
    if jobs is None or state.load_stack:
        return slow
    jobs.spawn(slow, kind="command", label=f"{name} {arg}".strip())
    return None


def _turn(state: ReplState, cfg: Config, window) -> Config:
    """What the next turn of ``window``'s chat runs with, the main chat's
    where the window has none."""
    turn = state.config_for_turn(cfg)
    if isinstance(window, SubagentWindow) and not window.benchmark:
        return window.config or window.initial_model_config(turn)
    return turn


async def _run(name: str, words: list[str], turn: Config | None) -> str | None:
    cwd, write = Path(runtime.T.STOCK_CONTEXT.cwd), functools.partial(print, end="", flush=True)
    if turn is None:
        status = await child_process.run("js", name, *words, cwd=cwd, env=child_process.environment(), write=write)
    else:
        status = await repl_child.run([name, *words], turn, cwd=cwd, write=write)
    return msgs.COMMAND_EXITED.said(command=f"/{name}", status=status) if status else None


def auth(arg: str, state: ReplState, cfg: Config) -> Outcome:
    """/auth: `login` and `models` with no flag are the login screen, which
    takes the terminal until it closes."""
    words = arg.split()
    if state.windows is None or not words or words[0] not in ("login", "models"):
        return run("auth", arg, state, cfg)

    async def login_screen() -> None:
        await screen.InputEditor.run([sys.executable, "-I", "-m", "js", "auth", *words])

    return login_screen()
