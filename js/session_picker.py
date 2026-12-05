"""The session picker: `/session` in the REPL and a bare `js --session`.

The picker is the `js-sessions` binary (`js.session_binary`): js brings the
session index up to date, hands it the terminal with the home, the start
directory, the query, the picker's settings and the theme, and reads back
the choice. Under the REPL prompt_toolkit lets go of the terminal while it
runs (`in_terminal`) and takes it back after. A choice resumes a session or
branches one at a message; js does the branch here.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit.application import in_terminal
from prompt_toolkit.application.current import get_app_or_none

from . import (
    fset,
    messages as msgs,
    paths,
    runtime,
    session_binary,
    session_index,
    session_store,
    settings,
)
from .session_catalog import branch_session

RESUME = "resume"
BRANCH = "branch"
# The settings the binary reads, by name.
_SETTINGS = ("SESSION_HIDDEN_KINDS", "SESSION_SCRIPT_MODES", "SESSION_QUICK_TURNS_MAX",
             "SESSION_QUICK_TOOL_CALLS_MAX", "SESSION_QUICK_REPLY_CHARACTERS_MAX", "SESSION_SORT")
_THEME = {"accent": "COLOR_ACCENT", "ok": "COLOR_OK", "dim": "COLOR_DIM", "warn": "COLOR_WARN"}


@dataclass(frozen=True)
class Choice:
    """What the operator picked: resume the session at `path`, or branch it
    at the message numbered `message`, whose record id is `message_id`.
    `cwd`, `agent` and `jailed` are where and how the session started."""

    action: str
    path: str
    cwd: str | None = None
    agent: str | None = None
    jailed: bool = False
    message: int | None = None
    message_id: str | None = None


def _in_terminal(run):
    """``run()``, on the terminal: under the REPL's running application its
    input and drawing stop while ``run`` has the terminal, and it is redrawn
    after. Called off the REPL's event loop thread."""
    host = get_app_or_none()
    host_loop = getattr(host, "loop", None) if host is not None and host.is_running else None
    if host_loop is None:
        return run()
    try:
        on_host_loop = asyncio.get_running_loop() is host_loop
    except RuntimeError:
        on_host_loop = False
    if on_host_loop:
        raise RuntimeError("the session picker blocks; open it off the REPL's event loop thread")

    async def nested():
        async with in_terminal():
            return await asyncio.get_running_loop().run_in_executor(None, run)

    return asyncio.run_coroutine_threadsafe(nested(), host_loop).result()


def picker_args(cwd: str | Path, query: str = "") -> list[str]:
    """The binary's `pick` command line for a picker opened in `cwd`."""
    return ["pick", "--home", str(paths.home()), "--cwd", str(cwd), "--user-home", str(paths.user_home()),
            "--query", query,
            "--settings", json.dumps({name: settings.live_value(name) for name in _SETTINGS}),
            "--theme", json.dumps({key: fset.hex_for(role) or "" for key, role in _THEME.items()})]


def pick_session(cwd: str | Path, query: str = "") -> Choice | None:
    """Run the picker on the terminal and return the choice, or None when closed."""
    session_index.catch_up()
    args = picker_args(cwd, query)
    found = _in_terminal(lambda: session_binary.run_tty(args))
    if not isinstance(found, dict) or found.get("action") not in (RESUME, BRANCH):
        return None
    return Choice(found["action"], found["path"], found.get("cwd"), found.get("agent"), bool(found.get("jailed")),
                  found.get("message"), found.get("message_id"))


@dataclass(frozen=True)
class SessionTarget:
    """A session the picker chose to continue in: its file, start directory and
    agent, and whether it started under a -C jail rooted at that directory.
    ``options`` are the run options (`command_line.run_option_words`) js
    starts with there: a new chat of the same run keeps the run's."""

    path: Path
    cwd: str | None
    agent: str | None
    jailed: bool = False
    options: tuple[str, ...] = ()


def session_target(choice: Choice) -> SessionTarget:
    """The session a picker choice continues in. A branch choice creates the
    branch first, in the parent's folder."""
    path = Path(choice.path)
    if choice.action == BRANCH and choice.message_id is not None:
        branch = branch_session(path, choice.message_id, cwd=choice.cwd or Path.cwd(),
                                agent=choice.agent, mode="repl")
        msgs.say(msgs.SESSIONS_BRANCHED, parent=session_store.display_name(path),
                 point=session_store.point_label(choice.message) if choice.message is not None else "-",
                 name=session_store.display_name(branch))
        path = branch
    return SessionTarget(path, choice.cwd, choice.agent, choice.jailed)


def enter_session_dir(target: SessionTarget) -> None:
    """Move to the directory the session started in, when it still exists."""
    if not target.cwd:
        return
    if not Path(target.cwd).is_dir():
        msgs.warn(msgs.SESSIONS_DIR_GONE, dir=target.cwd, cwd=Path.cwd())
        return
    os.chdir(target.cwd)
    runtime.T.STOCK_CONTEXT.cwd = Path.cwd()
