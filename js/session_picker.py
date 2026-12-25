"""The session picker: `/session` in the REPL, `js session search` and a bare
`js --session`.

The picker is the `js-sessions` binary (`js.session_binary`): js brings the
session index up to date, for chats that only grew while the picker is on the
screen already, hands it the terminal with the home, the start
directory, the query, the picker's settings and the theme, and reads back
the choice. Under the REPL prompt_toolkit lets go of the terminal while it
runs (`in_terminal`) and takes it back after. A choice resumes a session or
branches one at a message; js does the branch here.
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
from dataclasses import dataclass
from pathlib import Path

from . import (
    fset,
    memory,
    messages as msgs,
    paths,
    picker,
    resume_view,
    run_assembly,
    runtime,
    session_binary,
    session_index,
    session_store,
    settings,
)
from .session_catalog import branch_session, last_agent
from .toolkit import task_jobs

RESUME = "resume"
BRANCH = "branch"
# The settings the binary reads, by name.
_SETTINGS = ("SESSION_HIDDEN_KINDS", "SESSION_SCRIPT_MODES", "SESSION_QUICK_TURNS_MAX",
             "SESSION_QUICK_TOOL_CALLS_MAX", "SESSION_QUICK_REPLY_CHARACTERS_MAX", "SESSION_SORT",
             "EXIT_ARM_TIMEOUT")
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


def query_args(cwd: str | Path, query: str = "") -> list[str]:
    """What the binary's `query` and `pick` take to list the chats of `query`
    as a picker opened in `cwd` does."""
    return ["--home", str(paths.home()), "--cwd", str(cwd), "--user-home", str(paths.user_home()),
            "--query", query,
            "--settings", json.dumps({name: settings.live_value(name) for name in _SETTINGS})]


def picker_args(cwd: str | Path, query: str = "") -> list[str]:
    """The binary's `pick` command line for a picker opened in `cwd`."""
    return ["pick", *query_args(cwd, query),
            "--theme", json.dumps({key: fset.hex_for(role) or "" for key, role in _THEME.items()})]


def pick_session(cwd: str | Path, query: str = "") -> Choice | None:
    """Run the picker on the terminal and return the choice, or None when closed."""
    grown = session_index.catch_up_but_grown()
    failed: list[Exception] = []

    def catch_up() -> None:
        try:
            session_index.catch_up((grown, []))
        except Exception as exc:  # noqa: BLE001 - said once the picker is off the screen
            failed.append(exc)

    args = picker_args(cwd, query)
    run = (functools.partial(session_binary.run_tty, [*args, "--catching-up"], meanwhile=catch_up) if grown
           else functools.partial(session_binary.run_tty, args))
    # Under the REPL's running application its input and drawing stop while the
    # binary has the terminal, and it is redrawn after.
    found = picker.with_terminal(run, functools.partial(asyncio.to_thread, run))
    for exc in failed:
        msgs.warn(msgs.ERROR_OF_KIND, kind=type(exc).__name__, error=exc)
    if not isinstance(found, dict) or found.get("action") not in (RESUME, BRANCH):
        return None
    return Choice(found["action"], found["path"], found.get("cwd"), found.get("agent"), bool(found.get("jailed")),
                  found.get("message"), found.get("message_id"))


def pick_message(session_file: Path, numbers: list[int]) -> int | None:
    """Let the operator pick one of the messages numbered ``numbers`` of the
    chat of ``session_file``; its number, None when closed."""
    session_index.catch_up(([Path(session_file)], []))
    run = functools.partial(session_binary.run_tty, [
        *picker_args(Path.cwd()), "--chat", os.path.realpath(session_file), "--messages", ",".join(map(str, numbers))])
    found = picker.with_terminal(run, functools.partial(asyncio.to_thread, run))
    return found.get("message") if isinstance(found, dict) else None


def pick_unsaved(wrote: list[dict]) -> int | None:
    """`pick_message` for a chat with no file: one of the messages the user
    ``wrote``, by its place from the end; None for "(current)" too."""
    labels = [task_jobs.task_label(memory.user_wrote(message) or resume_view.content_text(message["content"]))
              for message in wrote]
    chosen = picker.ask(msgs.REWIND_PICK.words(), [], [*labels, msgs.REWIND_CURRENT.words()], at=len(wrote))
    return None if chosen in (None, len(wrote)) else chosen - len(wrote)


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
    branch first, in the parent's folder. It names no agent that is gone, so
    js opens the session on the default one and says so."""
    path, agent = Path(choice.path), choice.agent
    if choice.action == BRANCH and choice.message_id is not None:
        branch = branch_session(path, choice.message_id, cwd=choice.cwd or Path.cwd(),
                                agent=choice.agent, mode="repl")
        msgs.say(msgs.SESSIONS_BRANCHED, parent=session_store.display_name(path),
                 point=session_store.point_label(choice.message) if choice.message is not None else "-",
                 name=session_store.display_name(branch))
        path, agent = branch, last_agent(branch)
    return SessionTarget(path, choice.cwd, None if run_assembly.agent_gone(agent, choice.cwd) else agent, choice.jailed)


def enter_session_dir(target: SessionTarget) -> None:
    """Move to the directory the session started in, when it still exists."""
    if not target.cwd:
        return
    if not Path(target.cwd).is_dir():
        msgs.warn(msgs.SESSIONS_DIR_GONE, dir=target.cwd, cwd=Path.cwd())
        return
    os.chdir(target.cwd)
    runtime.T.STOCK_CONTEXT.cwd = Path.cwd()
