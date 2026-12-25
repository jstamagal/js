"""The `ptyd` tool: programs in terminals that keep running between calls.

Each session is a `js-term` process: ptyd's engine (rust/term), which runs
the program on a PTY, emulates the screen with Ghostty's VT core, answers
terminal queries, waits until the program settles and draws the PNG. js
builds the command (wrapped by the jail under `-C`) and its environment,
starts the engine, and speaks JSON lines to it (rust/term/README.md). The
actions and their arguments have the names ptyd's own tools give them.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import select
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import board, jail, paranoid, paths
from ..capped_process import descendants, kill_pids, session_members
from . import fs
from .core import MESSAGE_CAME, MESSAGE_WAIT_S, Tool, ToolContext
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation
from .reads import FOR_MODEL
from .results import truncate
from .sanitize import int_or_default, text_or_default

ENGINE = "js-term"
TIMEOUT_MS_DEFAULT = 10_000
TIMEOUT_MS_MAX = 120_000
# How long past its own wait a request may take before the engine counts as hung.
_REPLY_SLACK_S = 30.0
# The engine ends within a second of its stdin closing; past this it is stuck.
_END_S = 5.0
# What each action takes beside `session`.
_TAKES = {
    "start": {"command", "cwd", "cols", "rows", "until", "timeout_ms"},
    "do": {"actions", "until", "timeout_ms", "view"},
    "view": {"view", "search"},
    "screenshot": {"path"},
    "stop": set(),
    "list": set(),
}
# The `view` values of the actions that show the screen, the default first.
_VIEWS = {"do": ("diff", "full", "none"), "view": ("full", "diff", "scrollback")}


def engine_path() -> Path:
    """Where `just rust-build` puts the engine in this checkout."""
    return paths.defaults_dir().parent / "rust" / "target" / "release" / ENGINE


class EngineError(RuntimeError):
    """The engine died or stopped answering; the session is gone."""


class WaitLeft(Exception):
    """A call left a wait the engine is still at."""


class _Session:
    """One `js-term` process and the session it runs. Requests go one at a
    time: each is a line, and each reply is a line. A stopped turn, or a
    message for it, ends a call's wait and not the engine's (`WaitLeft`): the
    next request waits for that and skips its reply."""

    def __init__(self, process: subprocess.Popen, command: str, cwd: Path, shape: tuple) -> None:
        self.process = process
        self.command = command
        self.cwd = cwd
        # The jail settings it started under (`jail.shape`).
        self.jail = shape
        self.pid = 0
        self.lock = threading.RLock()
        self._pending = b""
        self._owed = 0            # requests the engine has not answered
        self._busy_until = 0.0    # when their waits are over, `time.monotonic()`

    def ask(self, request: dict[str, Any], wait_s: float, context: ToolContext) -> dict[str, Any]:
        left, listens = threading.Event(), FOR_MODEL.get()
        leave_at = math.inf
        with self.lock, context.stoppable(left.set, wake=left.set if listens else None):
            if listens and context.stops.message_waits():
                leave_at = time.monotonic() + MESSAGE_WAIT_S
            return self._ask(request, wait_s, lambda: left.is_set() or time.monotonic() >= leave_at)

    def _ask(self, request: dict[str, Any], wait_s: float,
             leaves: Callable[[], bool] = lambda: False) -> dict[str, Any]:
        stdin, stdout = self.process.stdin, self.process.stdout
        try:
            stdin.write(json.dumps(request).encode() + b"\n")
            stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as exc:
            raise EngineError(f"the terminal engine has stopped ({exc})") from exc
        self._owed += 1
        self._busy_until = max(self._busy_until, time.monotonic()) + wait_s
        fd, reply = stdout.fileno(), {}
        while self._owed:
            while b"\n" not in self._pending:
                if leaves():
                    raise WaitLeft
                left = self._busy_until + _REPLY_SLACK_S - time.monotonic()
                if left <= 0:
                    self.close()
                    raise EngineError("the terminal engine stopped answering and was killed")
                ready, _, _ = select.select([fd], [], [], min(left, 0.1))
                if not ready:
                    continue
                chunk = os.read(fd, 1 << 16)
                if not chunk:
                    self.process.wait()
                    raise EngineError(f"the terminal engine has stopped (exit {self.process.returncode})")
                self._pending += chunk
            line, self._pending = self._pending.split(b"\n", 1)
            reply = json.loads(line)
            self.pid = int(reply.get("pid") or self.pid)
            self._owed -= 1
        self._busy_until = 0.0
        return reply

    def state(self) -> str:
        """How the program stands, without waiting behind a call in flight."""
        if not self.lock.acquire(timeout=1):
            return "busy: a call is waiting on it"
        answered = time.monotonic() + 1
        try:
            reply = self._ask({"status": {}}, 5, lambda: time.monotonic() >= answered)
        except EngineError as exc:
            return str(exc)
        except WaitLeft:
            return "busy: a wait a call left is not over"
        finally:
            self.lock.release()
        return reply["text"]

    def running(self) -> bool:
        """Whether the program or anything it started still runs. The engine
        is two processes: the one js started and its child."""
        return len(descendants(self.process.pid)) > 1

    def hang_up(self) -> None:
        """Tell the engine to end, and with it all that runs below it; a call
        that waits on the session ends too. js dying closes the pipe as well."""
        with contextlib.suppress(OSError):
            self.process.stdin.close()

    def close(self) -> None:
        """End the program, everything it started, and the engine."""
        self.hang_up()
        left: list[int] = []
        try:
            self.process.wait(timeout=_END_S)
        except subprocess.TimeoutExpired:
            left = [pid for pid, _ in descendants(self.process.pid)]
            self.process.kill()
            self.process.wait()
        if self.process.returncode < 0 and self.pid:
            # Killed, it ended nothing below it.
            kill_pids([*left, *session_members(self.pid)])
        with self.lock:
            self.process.stdout.close()


def close_terminal_sessions(context: ToolContext) -> None:
    sessions = list(context.terminal_sessions.values())
    context.terminal_sessions.clear()
    for state in sessions:
        state.hang_up()
    for state in sessions:
        state.close()


# Held while a name goes from one session to the next: two calls may start the same one.
_NAMING = threading.Lock()


def _drop(session: str, state: _Session, context: ToolContext) -> None:
    """End ``state``, and free its name unless another session has it by now."""
    with _NAMING:
        if context.terminal_sessions.get(session) is state:
            del context.terminal_sessions[session]
    state.close()


def _until(until: dict[str, Any] | None) -> dict[str, Any] | None | str:
    """The engine's `until` (None: settle), or an ERROR."""
    asked = {name: value for name, value in (until or {}).items() if value not in (None, "", False)}
    if not asked:
        return None
    if len(asked.keys() - {"gone"}) != 1 or ("gone" in asked and not asked.keys() & {"text", "regex"}):
        return "ERROR: until takes one of text, regex, exit, foreground and quiet_ms, and gone only with text or regex"
    if "regex" in asked:
        # ^ and $ match at each screen line.
        asked["regex"] = f"(?m){asked['regex']}"
    return asked


def _answer(reply: dict[str, Any], context: ToolContext) -> str:
    text = reply.get("text", "")
    return truncate(text if reply.get("ok") else f"ERROR: {text}", context)


def _left(session: str, context: ToolContext) -> str:
    """What a call that left its wait says."""
    came = f"{MESSAGE_CAME}\n" if context.stops.message_waits() else ""
    return f'{came}[{session}] the wait ended early and the program goes on; action="view" shows its screen'


def _start(context: ToolContext, session: str, command: str, cwd: str, cols: int, rows: int,
           until: dict | None, timeout_ms: int) -> str:
    engine = engine_path()
    if not engine.is_file():
        return (f"ERROR: the terminal engine is not built: {engine} is missing. Build it with "
                f"`just install` (or `just rust-build`) in {paths.defaults_dir().parent}.")
    workdir = context.resolve_path(cwd) if cwd else context.cwd.resolve()
    if not workdir.is_dir():
        return f"ERROR: no such directory: {workdir}"
    shell = context.terminal_shell_program or os.environ.get("SHELL") or "/bin/sh"
    if shutil.which(shell) is None:
        return f"ERROR: no such shell: {shell}"
    env = dict(os.environ)
    if jail.active() is not None:
        # In the jail the command gets all of js's environment with
        # PARANOID_MODE off, else the names in SHELL_ENV_KEEP.
        env = paranoid.tool_environment(context, context.shell_env_allow)
    elif not context.terminal_environment_inherit:
        env = {key: os.environ[key] for key in context.shell_env_allow if key in os.environ}
    # A subagent's commits, pushes and file changes are posted to its board.
    env.update(board.tool_env(getattr(context, "seat", None)))
    # The recording and the screenshots go here: shown in the jail, written only from outside it.
    recordings = jail.shown_dir(paths.terminal_snapshots_dir(context.chat_dir), context.chat_dir)
    recordings.mkdir(parents=True, exist_ok=True)
    argv = jail.wrap([shell, "-c", command], context, cwd=workdir, env=env, extra_ro=(Path(shell),),
                     tty=True)
    name = re.sub(r"[^a-zA-Z0-9_.-]+", "-", session).strip("-") or "main"
    record = Path(tempfile.mkdtemp(prefix=f"{name}-", dir=recordings))
    request = {"argv": argv, "command": command, "cwd": str(workdir), "env": env, "name": session,
               "cols": cols, "rows": rows, "dir": str(record), "until": until, "timeout_ms": timeout_ms}

    def engine_session() -> _Session:
        with (record / "engine.log").open("ab") as log:
            # Its own session: ^C at js's terminal is not for the engine.
            process = subprocess.Popen([str(engine)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=log, start_new_session=True)
        return _Session(process, command, workdir, jail.shape(context))

    try:
        if session in context.terminal_sessions:
            # That program ends before the new one runs. What the engine refuses (a
            # regex, a command too long) shows before that, on a shell that does nothing.
            with contextlib.closing(engine_session()) as trial:
                reply = trial._ask({"start": {**request, "argv": [shell, "-c", ":", *argv], "timeout_ms": 0}}, 0)
            if not reply.get("ok"):
                return _answer(reply, context)
        state = engine_session()
    except (OSError, EngineError) as exc:
        return f"ERROR: could not start the terminal engine: {type(exc).__name__}: {exc}"
    # Named before it runs, so that `/jobs` and a stop reach it while this call
    # waits; locked, so that no other call's request comes before its start.
    with state.lock:
        with _NAMING:
            old = context.terminal_sessions.get(session)
            context.terminal_sessions[session] = state
        if old is not None:
            old.close()
        try:
            reply = state.ask({"start": request}, timeout_ms / 1000, context)
        except EngineError as exc:
            reply = {"text": f"terminal session {session!r} is gone: {exc}"}
        except WaitLeft:
            return _left(session, context)
    if not reply.get("ok"):
        _drop(session, state, context)
    return _answer(reply, context)


def _screenshot(state: _Session, path: str, context: ToolContext) -> str:
    """Draw the screen in the session's directory, and at ``path`` when given."""
    if path and Path(path).suffix.lower() != ".png":
        return "ERROR: path must end in .png"
    target = context.resolve_path(path, write=True) if path else None
    reply = state.ask({"screenshot": {}}, 0, context)
    if not reply.get("ok"):
        return _answer(reply, context)
    drawn = Path(reply["path"])
    if target is not None:
        try:
            context.changed(target)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(drawn.read_bytes())
        except OSError as exc:
            return f"ERROR: could not write the screenshot: {exc}"
    return fs.fs_read(file_path=str(target or drawn), context=context)


def ptyd(
    action: str,
    session: str | None = "main",
    command: str | None = "",
    cwd: str | None = "",
    cols: int | None = None,
    rows: int | None = None,
    actions: list[dict[str, Any]] | None = None,
    until: dict[str, Any] | None = None,
    timeout_ms: int | None = None,
    view: str | None = "",
    search: str | None = "",
    path: str | None = "",
    context: ToolContext | None = None,
) -> str:
    """Start, drive, show, stop, or list programs in terminals."""
    if context is None:
        return "ERROR: missing ToolContext"
    given = {"command": command, "cwd": cwd, "cols": cols, "rows": rows, "actions": actions, "until": until,
             "timeout_ms": timeout_ms, "view": view, "search": search, "path": path}
    if action not in _TAKES:
        return f"ERROR: action must be one of {', '.join(_TAKES)}; got {action!r}"
    extra = [name for name, value in given.items() if value not in (None, "", [], {}) and name not in _TAKES[action]]
    if extra:
        return f"ERROR: action={action} takes no {', '.join(extra)}"
    session = text_or_default(session, "main").strip() or "main"
    sessions = context.terminal_sessions

    if action == "list":
        if not sessions:
            return "no terminal sessions running"
        return "\n".join(f"{name}  {state.command}  [{state.state()}]  in {state.cwd}"
                         for name, state in sorted(sessions.items()))

    until_spec = _until(until)
    if isinstance(until_spec, str):
        return until_spec
    wait_ms = min(int_or_default(timeout_ms, TIMEOUT_MS_DEFAULT, minimum=0), TIMEOUT_MS_MAX)

    if action == "start":
        command = text_or_default(command)
        if not command.strip():
            return "ERROR: action=start requires command"
        return _start(context, session, command, text_or_default(cwd),
                      min(int_or_default(cols, context.terminal_cols, minimum=1), 400),
                      min(int_or_default(rows, context.terminal_rows, minimum=1), 200), until_spec, wait_ms)

    state = sessions.get(session)
    if state is None:
        return (f"ERROR: no terminal session {session!r} is running. A session ends with the js that started it, "
                "and a subagent's with its turn; action=start starts one")

    if action == "stop":
        _drop(session, state, context)
        return f"[{session}] stopped"

    if state.jail != jail.shape(context):
        _drop(session, state, context)
        return (f"ERROR: terminal session {session!r} was started under other jail settings (JAIL_BIND, JAIL_HIDE, "
                "JAIL_ENV, PARANOID_MODE or SHELL_ENV_KEEP) and is stopped; start it again")

    try:
        if action == "screenshot":
            return _screenshot(state, text_or_default(path), context)

        view = text_or_default(view) or _VIEWS[action][0]
        if view not in _VIEWS[action]:
            return f"ERROR: view must be {', '.join(_VIEWS[action])} with action={action}; got {view!r}"
        if action == "view":
            if search and view != "scrollback":
                return "ERROR: search needs view=scrollback"
            return _answer(state.ask({"view": {"mode": view, "search": search or None}}, 0, context), context)

        wait = {"until": until_spec, "timeout_ms": wait_ms, "view": view}
        request = {"do": {"actions": actions, **wait}} if actions else {"wait": wait}
        # The engine also takes the pauses, and a gap after each key.
        wait_ms += sum(200 + int_or_default(step.get("pause_ms"), 0, minimum=0) for step in actions or [])
        return _answer(state.ask(request, wait_ms / 1000, context), context)
    except EngineError as exc:
        _drop(session, state, context)
        return f"ERROR: terminal session {session!r} is gone: {exc}"
    except WaitLeft:
        return _left(session, context)


_COLS = {"type": "integer", "minimum": 1, "maximum": 400}
_ROWS = {"type": "integer", "minimum": 1, "maximum": 200}
_CLICK = {
    "type": "object",
    "properties": {
        "row": {"type": "integer", "minimum": 1},
        "col": {"type": "integer", "minimum": 1},
        "text": {"type": "string"},
        "button": {"type": "string", "enum": ["left", "middle", "right"]},
        "count": {"type": "integer", "minimum": 1, "maximum": 3},
    },
    "additionalProperties": False,
}
_SCROLL = {
    "type": "object",
    "properties": {
        "direction": {"type": "string", "enum": ["up", "down"]},
        "count": {"type": "integer", "minimum": 1},
        "row": {"type": "integer", "minimum": 1},
        "col": {"type": "integer", "minimum": 1},
    },
    "required": ["direction"],
    "additionalProperties": False,
}
_RESIZE = {
    "type": "object",
    "properties": {"cols": _COLS, "rows": _ROWS},
    "required": ["cols", "rows"],
    "additionalProperties": False,
}
_ACTION = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "key": {"type": "string"},
        "keys": {"type": "array", "items": {"type": "string"}},
        "paste": {"type": "string"},
        "click": _CLICK,
        "scroll": _SCROLL,
        "resize": _RESIZE,
        "signal": {"type": "string"},
        "pause_ms": {"type": "integer", "minimum": 0, "maximum": 60_000},
    },
    "additionalProperties": False,
}


_UNTIL = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "regex": {"type": "string"},
        "gone": {"type": "boolean"},
        "exit": {"type": "boolean"},
        "foreground": {"type": "string"},
        "quiet_ms": {"type": "integer", "minimum": 0},
    },
    "additionalProperties": False,
}


_PARAMS = {
    "action": {"type": "string", "enum": list(_TAKES)},
    "session": {"type": "string", "default": "main"},
    "command": {"type": "string"},
    "cwd": {"type": "string"},
    "cols": _COLS,
    "rows": _ROWS,
    "actions": {"type": "array", "items": _ACTION},
    "until": _UNTIL,
    "timeout_ms": {"type": "integer", "minimum": 0, "maximum": TIMEOUT_MS_MAX, "default": TIMEOUT_MS_DEFAULT},
    "view": {"type": "string", "enum": ["diff", "full", "none", "scrollback"]},
    "search": {"type": "string"},
    "path": {"type": "string"},
}
# The parameters ptyd.md describes; its text above them covers the others.
_DESCRIBED = ("session", "cols", "actions", "until", "timeout_ms", "view", "search", "path")


def tools() -> tuple[Tool, ...]:
    described = {name: {**_PARAMS[name], "description": load_parameter_description("ptyd", name)}
                 for name in _DESCRIBED}
    return (Tool("ptyd", load_description("ptyd"), ptyd, {**_PARAMS, **described}, required=("action",),
                 presentation=Presentation(key=("command", "action"), body="command", lexer="bash")),)
