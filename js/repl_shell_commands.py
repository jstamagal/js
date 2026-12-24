"""The commands the REPL runs as the shell does: `js NAME WORDS` in a js of
its own, beside the chat, as each `main` is free to change the process it
runs in. What it prints comes into the window the line was typed in."""
from __future__ import annotations

import functools
import os
import shlex
import sys
from pathlib import Path

from . import (
    child_process,
    commands,
    jail,
    messages as msgs,
    runtime,
    screen,
    supervisor,
    text_layout,
)
from .config import Config
from .repl_state import Outcome, ReplState


def run(name: str, arg: str, state: ReplState | None) -> Outcome:
    """Run `js NAME ARG`. Typed, it is a job (/jobs, /cancel) and the chat
    goes on beside it; a line of a file waits for it, and fails as it does."""
    try:
        words = shlex.split(arg)
    except ValueError as error:
        return msgs.COMMAND_REFUSED.said(error=error)
    slow = _run(name, words)
    jobs = supervisor.get_current()
    if jobs is None or state is None or state.load_stack:
        return slow
    jobs.spawn(slow, kind="command", label=f"{name} {arg}".strip())
    return None


async def _run(name: str, words: list[str]) -> str | None:
    active = jail.active()
    if commands.COMMANDS[name].starts_run and active is not None:
        words = ["-C", str(active.root), *words]
    status = await child_process.run("js", name, *words, cwd=Path(runtime.T.STOCK_CONTEXT.cwd), env=_env(),
                                     write=functools.partial(print, end="", flush=True))
    return msgs.COMMAND_EXITED.said(command=f"/{name}", status=status) if status else None


def _env() -> dict[str, str]:
    """This process's environment, without the chat it is in or its mode,
    and with the width of the window."""
    env = {**os.environ, "COLUMNS": str(text_layout.terminal_width())}
    env.pop("JS_SESSION", None)
    env.pop("JS_MODE", None)
    return env


def auth(arg: str, state: ReplState, cfg: Config) -> Outcome:
    """/auth: `login` and `models` with no flag are the login screen, which
    takes the terminal until it closes."""
    words = arg.split()
    if state.windows is None or not words or words[0] not in ("login", "models"):
        return run("auth", arg, state)

    async def login_screen() -> None:
        await screen.InputEditor.run([sys.executable, "-I", "-m", "js", "auth", *words])

    return login_screen()
