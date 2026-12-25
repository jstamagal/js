"""Persistent terminal sessions and their screenshots.

Each session is a `js-term` process: ptyd's engine (rust/term), which runs
the program on a PTY, emulates the screen with Ghostty's VT core, answers
terminal queries, waits until the program settles and draws the PNG. js
builds the command (wrapped by the jail under `-C`) and its environment,
starts the engine, and speaks JSON lines to it (rust/term/README.md).
"""

from __future__ import annotations

import json
import math
import os
import re
import select
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import board, jail, paranoid, paths
from . import fs
from .core import MESSAGE_CAME, MESSAGE_WAIT_S, Tool, ToolContext
from .descriptions import load_description
from .presentation import Presentation
from .reads import FOR_MODEL
from .results import truncate
from .sanitize import int_or_default, text_or_default

ENGINE = "js-term"
WAIT_MS_DEFAULT = 10_000
WAIT_MS_MAX = 120_000
# How long past its own wait a request may take before the engine counts as hung.
_REPLY_SLACK_S = 30.0
_UNTIL = re.compile(r"settle|exit|gone|quiet:\d+|fg:\S+")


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

    def __init__(self, process: subprocess.Popen, command: str, cwd: Path, cols: int, rows: int,
                 shape: tuple, record: Path) -> None:
        self.process = process
        self.command = command
        self.cwd = cwd
        self.cols = cols
        self.rows = rows
        # The jail settings it started under (`jail.shape`).
        self.jail = shape
        self.record = record
        self.pid = 0
        self.snapshot_n = 0
        self.lock = threading.Lock()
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
                    self.kill()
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

    def close(self) -> None:
        """Stop the program and the engine. A call waiting on the session
        holds its lock, and the engine is still at one a call left; then the
        engine is killed and the program's group with it."""
        if self.process.poll() is None and not self._owed and self.lock.acquire(timeout=0.5):
            try:
                self._ask({"stop": {}}, 5)
            except EngineError:
                pass
            finally:
                self.lock.release()
        self.kill()

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        # The engine stops the program before it exits; when it was killed
        # instead, the session's group goes too. Never group 0 or js's own.
        if self.pid > 1 and self.pid != os.getpgrp():
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except OSError:
                pass
        for pipe in (self.process.stdin, self.process.stdout):
            try:
                pipe.close()
            except OSError:
                pass


def close_terminal_sessions(context: ToolContext) -> None:
    for state in list(context.terminal_sessions.values()):
        state.close()
    context.terminal_sessions.clear()


def _jail_refusal(state: _Session, session: str, context: ToolContext) -> str | None:
    if state.jail == jail.shape(context):
        return None
    context.terminal_sessions.pop(session, None)
    state.close()
    return (f'ERROR: terminal session {session!r} was started under other jail settings (JAIL_BIND, JAIL_HIDE, JAIL_ENV, PARANOID_MODE or SHELL_ENV_KEEP) and is stopped; start it again')


def _until(until: str, wait_for: str) -> dict[str, Any] | None | str:
    """The engine's `until` for these arguments (None: settle), or an ERROR."""
    if until and not _UNTIL.fullmatch(until):
        return f"ERROR: until must be settle, exit, gone, quiet:MS or fg:NAME; got {until!r}"
    # ^ and $ match at each screen line.
    pattern = f"(?m){wait_for}" if wait_for else ""
    if until == "gone":
        return {"regex": pattern, "gone": True} if wait_for else "ERROR: until=gone needs wait_for"
    if wait_for:
        if until not in ("", "settle"):
            return "ERROR: wait_for waits for text; give until only as gone with it"
        return {"regex": pattern}
    if until == "exit":
        return {"exit": True}
    if until.startswith("quiet:"):
        return {"quiet_ms": int(until[6:])}
    if until.startswith("fg:"):
        return {"foreground": until[3:]}
    return None


def _steps(text: str, keys: str, actions: Any) -> list[dict[str, Any]] | str:
    """`text`, then the `keys` tokens, then `actions`, as engine actions."""
    steps: list[dict[str, Any]] = [{"text": text}] if text else []
    for token in keys.split(","):
        name = token.strip()
        if name == "comma":
            steps.append({"text": ","})
        elif name:
            steps.append({"key": name})
        elif token:
            # A token of only whitespace is those characters, typed.
            steps.append({"text": token})
    if isinstance(actions, str) and actions.strip():
        try:
            actions = json.loads(actions)
        except ValueError as exc:
            return f"ERROR: actions is not a JSON array: {exc}"
    if actions:
        if not isinstance(actions, list) or not all(isinstance(step, dict) for step in actions):
            return "ERROR: actions must be an array of objects"
        steps.extend(actions)
    return steps


def _paused_s(steps: list[dict[str, Any]]) -> float:
    """How long the engine spends typing `steps`: pauses and key gaps."""
    return sum(int_or_default(step.get("pause_ms"), 0, minimum=0) for step in steps) / 1000 + 0.2 * len(steps)


def _answer(reply: dict[str, Any], context: ToolContext) -> str:
    text = reply.get("text", "")
    return truncate(text if reply.get("ok") else f"ERROR: {text}", context)


def _left(session: str, context: ToolContext) -> str:
    """What a call that left its wait says."""
    came = f"{MESSAGE_CAME}\n" if context.stops.message_waits() else ""
    return f'{came}[{session}] the wait ended early and the program goes on; action="look" shows its screen'


def _file_name(session: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "-", session).strip("-") or "main"


def _start(context: ToolContext, sessions: dict[str, _Session], session: str, command: str,
           cwd: str, width: int, height: int, until: dict | None, wait: int) -> str:
    engine = engine_path()
    if not engine.is_file():
        return (f"ERROR: the terminal engine is not built: {engine} is missing. Build it with "
                f"`just install` (or `just rust-build`) in {paths.defaults_dir().parent}.")
    workdir = context.resolve_path(cwd) if cwd else context.cwd.resolve()
    if not workdir.is_dir():
        return f"ERROR: no such directory: {workdir}"
    shell = context.terminal_shell_program or os.environ.get("SHELL") or "/bin/sh"
    env = dict(os.environ)
    if jail.active() is not None:
        # In the jail the command gets all of js's environment with
        # PARANOID_MODE off, else the names in SHELL_ENV_KEEP.
        env = paranoid.tool_environment(context, context.shell_env_allow)
    elif not context.terminal_environment_inherit:
        env = {key: os.environ[key] for key in context.shell_env_allow if key in os.environ}
    # A subagent's commits, pushes and file changes are posted to its board.
    env.update(board.tool_env(getattr(context, "seat", None)))
    argv = jail.wrap([shell, "-c", command], context, cwd=workdir, env=env, extra_ro=(Path(shell),),
                     tty=True)
    recordings = paths.terminal_snapshots_dir(context.chat_dir)
    recordings.mkdir(parents=True, exist_ok=True)
    record = Path(tempfile.mkdtemp(prefix=f"{_file_name(session)}-", dir=recordings))
    try:
        with (record / "engine.log").open("wb") as log:
            # Its own session: ^C at js's terminal is not for the engine.
            process = subprocess.Popen([str(engine)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=log, start_new_session=True)
    except OSError as exc:
        return f"ERROR: could not start the terminal engine: {type(exc).__name__}: {exc}"
    state = _Session(process, command, workdir, width, height, jail.shape(context), record)
    request = {"argv": argv, "command": command, "cwd": str(workdir), "env": env, "name": session,
               "cols": width, "rows": height, "dir": str(record), "until": until, "timeout_ms": wait}
    try:
        reply = state.ask({"start": request}, wait / 1000, context)
    except EngineError as exc:
        state.kill()
        return f"ERROR: could not start terminal command: {exc}"
    except WaitLeft:
        reply = None
    if reply is not None and not reply.get("ok"):
        state.kill()
        return _answer(reply, context)
    old = sessions.get(session)
    if old is not None:
        old.close()
    sessions[session] = state
    return _left(session, context) if reply is None else _answer(reply, context)


def terminal_session(
    action: str,
    session: str | None = "main",
    command: str | None = "",
    keys: str | None = "",
    cwd: str | None = "",
    wait_ms: int | None = None,
    cols: int | None = None,
    rows: int | None = None,
    context: ToolContext | None = None,
    text: str | None = "",
    wait_for: str | None = "",
    until: str | None = "",
    actions: Any = None,
    view: str | None = "",
    search: str | None = "",
) -> str:
    """Start, drive, inspect, stop, or list a persistent terminal session."""
    if context is None:
        return "ERROR: missing ToolContext"
    action = text_or_default(action).strip().lower()
    session = text_or_default(session, "main").strip() or "main"
    command = text_or_default(command)
    keys = text_or_default(keys)
    text = text_or_default(text)
    view = text_or_default(view).strip().lower()
    search = text_or_default(search)
    until_spec = _until(text_or_default(until).strip(), text_or_default(wait_for))
    if isinstance(until_spec, str):
        return until_spec
    wait_given = wait_ms is not None
    wait = min(int_or_default(wait_ms, WAIT_MS_DEFAULT, minimum=0), WAIT_MS_MAX)
    cols_supplied = cols is not None
    rows_supplied = rows is not None
    width = min(int_or_default(cols, context.terminal_cols, minimum=1), 400)
    height = min(int_or_default(rows, context.terminal_rows, minimum=1), 200)
    sessions = context.terminal_sessions

    if action not in ("start", "resize") and (cols_supplied or rows_supplied):
        return "ERROR: cols and rows apply only to action=start and action=resize"
    if view == "scrollback" and action != "look":
        return "ERROR: view=scrollback applies only to action=look"
    if view not in ("", "diff", "full", "scrollback"):
        return f"ERROR: view must be diff, full or scrollback; got {view!r}"

    if action == "list":
        if not sessions:
            return "no terminal sessions"
        return "\n".join(f"{name}  {state.command}  [{state.state()}]  in {state.cwd}"
                         for name, state in sorted(sessions.items()))

    if action == "start":
        if not command.strip():
            return "ERROR: action=start requires command"
        return _start(context, sessions, session, command, text_or_default(cwd), width, height,
                      until_spec, wait)

    state = sessions.get(session)
    if state is None:
        return f"ERROR: no terminal session named {session!r}; use action=start first"

    if action != "stop":
        refusal = _jail_refusal(state, session, context)
        if refusal is not None:
            return refusal

    try:
        if action == "stop":
            sessions.pop(session, None)
            state.close()
            return f"[{session}] stopped"

        if action == "look":
            if view == "scrollback":
                request = {"view": {"mode": "scrollback", "search": search or None}}
            elif until_spec is not None or wait_given:
                request = {"wait": {"until": until_spec, "timeout_ms": wait, "view": view or "full"}}
            else:
                request = {"view": {"mode": view or "full"}}
            return _answer(state.ask(request, wait / 1000, context), context)

        if action == "resize":
            if not (cols_supplied or rows_supplied):
                return "ERROR: action=resize requires cols, rows or both"
            new_cols = width if cols_supplied else state.cols
            new_rows = height if rows_supplied else state.rows
            steps = [{"resize": {"cols": new_cols, "rows": new_rows}}]
            reply = state.ask({"do": {"actions": steps, "until": until_spec, "timeout_ms": wait,
                                      "view": view or "full"}}, wait / 1000, context)
            if reply.get("ok"):
                state.cols, state.rows = new_cols, new_rows
            return _answer(reply, context)

        if action == "send":
            steps = _steps(text, keys, actions)
            if isinstance(steps, str):
                return steps
            if not steps:
                return "ERROR: action=send needs text, keys or actions"
            reply = state.ask({"do": {"actions": steps, "until": until_spec, "timeout_ms": wait,
                                      "view": view or "diff"}}, wait / 1000 + _paused_s(steps), context)
            return _answer(reply, context)
    except EngineError as exc:
        sessions.pop(session, None)
        state.kill()
        return f"ERROR: terminal session {session!r} is gone: {exc}"
    except WaitLeft:
        return _left(session, context)

    return f"ERROR: action must be one of start, send, look, resize, stop, list; got {action!r}"


def terminal_snapshot(
    session: str | None = "main",
    output_path: str | None = "",
    wait_ms: int | None = 100,
    context: ToolContext | None = None,
) -> str:
    """Draw one live terminal screen to PNG and return it through js vision handling."""
    if context is None:
        return "ERROR: missing ToolContext"
    session = text_or_default(session, "main").strip() or "main"
    state = context.terminal_sessions.get(session)
    if state is None:
        return f"ERROR: no terminal session named {session!r}; use terminal_session first"
    refusal = _jail_refusal(state, session, context)
    if refusal is not None:
        return refusal
    raw_output_path = text_or_default(output_path)
    if raw_output_path and Path(raw_output_path).suffix.lower() != ".png":
        return "ERROR: output_path must end in .png"
    wait = min(int_or_default(wait_ms, 100, minimum=0), 10_000)
    snapshot_n = state.snapshot_n + 1
    if raw_output_path:
        target = context.resolve_path(raw_output_path, write=True)
        # The engine writes by name, outside the jail: there only where no jailed program can put a link.
        drawn = target if jail.active() is None else jail.scratch_dir() / f"{id(state)}.png"
    else:
        snapshots = jail.shown_dir(paths.terminal_snapshots_dir(context.chat_dir), context.chat_dir)
        drawn = target = snapshots / f"{_file_name(session)}-{snapshot_n:02d}.png"
    try:
        context.changed(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        if wait:
            state.ask({"wait": {"timeout_ms": wait, "view": "none"}}, wait / 1000, context)
        reply = state.ask({"screenshot": {"path": str(drawn)}}, 0, context)
    except EngineError as exc:
        context.terminal_sessions.pop(session, None)
        state.kill()
        return f"ERROR: terminal session {session!r} is gone: {exc}"
    except WaitLeft:
        return _left(session, context)
    if not reply.get("ok"):
        return f"ERROR: could not render terminal snapshot: {reply.get('text', '')}"
    state.snapshot_n = snapshot_n
    if drawn != target:
        png = drawn.read_bytes()
        drawn.unlink()
        try:
            target.write_bytes(png)
        except OSError as exc:
            return f"ERROR: could not write terminal snapshot: {exc}"
    return fs.fs_read(file_path=str(target), context=context)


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
_ACTION = {
    "type": "object",
    "properties": {
        "text": {"type": "string"},
        "key": {"type": "string"},
        "keys": {"type": "array", "items": {"type": "string"}},
        "paste": {"type": "string"},
        "click": _CLICK,
        "scroll": _SCROLL,
        "signal": {"type": "string"},
        "pause_ms": {"type": "integer", "minimum": 0, "maximum": 60_000},
    },
    "additionalProperties": False,
}


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "terminal_session",
            load_description("terminal_session"),
            terminal_session,
            {
                "action": {"type": "string", "enum": ["start", "send", "look", "resize", "stop", "list"]},
                "session": {"type": "string", "default": "main"},
                "command": {"type": "string"},
                "keys": {"type": "string"},
                "text": {"type": "string"},
                "actions": {"type": "array", "items": _ACTION},
                "cwd": {"type": "string"},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": WAIT_MS_MAX, "default": WAIT_MS_DEFAULT},
                "wait_for": {"type": "string"},
                "until": {"type": "string"},
                "view": {"type": "string", "enum": ["diff", "full", "scrollback"]},
                "search": {"type": "string"},
                "cols": {"type": "integer", "minimum": 1, "maximum": 400},
                "rows": {"type": "integer", "minimum": 1, "maximum": 200},
            },
            required=("action",),
            presentation=Presentation(key=("command",), body="command", lexer="bash"),
        ),
        Tool(
            "terminal_snapshot",
            load_description("terminal_snapshot"),
            terminal_snapshot,
            {
                "session": {"type": "string", "default": "main"},
                "output_path": {"type": "string"},
                "wait_ms": {"type": "integer", "minimum": 0, "maximum": 10_000, "default": 100},
            },
        ),
    )
