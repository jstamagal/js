"""The shell tool."""

from __future__ import annotations

import atexit
import functools
import itertools
import os
import re
import secrets
import shlex
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .. import board, jail, paranoid as _paranoid, paths, session_store, settings as _settings
from ..capped_process import (
    CappedProcess,
    CappedProcessResult,
    Excerpt,
    _StreamCapture,
    start_capped,
)
from ..control_sequences import SGR, clean
from ..tool_binaries import TOOLS_DIR
from .core import MESSAGE_WAIT_S, Stored, Tool, ToolContext, ToolOutput, changed, view as _view
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation, command_counts
from .reads import FOR_MODEL
from .sanitize import int_or_default, text_or_default

# The stock SHELL_ENV_KEEP, for a context whose own value is not a list.
_ENV_ALLOW = tuple(_settings.default_value("SHELL_ENV_KEEP"))
# Where rustup's cargo and rustc on PATH find their toolchains; a command
# inherits them with PATH, since without them those binaries do not run.
_TOOLCHAIN_ENV = ("RUSTUP_HOME", "CARGO_HOME")


# `$NAME` and `${NAME...}` references in a command's text.
_VAR_REF_RE = re.compile(r"\$\{?[#!]?([A-Za-z_][A-Za-z0-9_]*)")


# Shells run as login shells (`-l`), so their profile puts on PATH what a
# terminal has there (ROCm, nix, pnpm). Other shells run the command as given.
_LOGIN_SHELLS = frozenset({"bash", "zsh"})


def _shell_argv(shell_path: str, command: str, path_first: str = "") -> list[str]:
    """The command line running ``command``. A login profile can put its own
    directories ahead of PATH, so ``path_first`` is put back on top after it."""
    name = Path(shell_path).name
    flags = ["-l"] if name in _LOGIN_SHELLS else []
    if name == "zsh":
        flags.extend(["-o", "nonomatch"])
    if path_first and name in _LOGIN_SHELLS:
        command = f'PATH={shlex.quote(path_first)}:"$PATH"; {command}'
    return [shell_path, *flags, "-c", command]


# Names the shell sets for itself at startup, whatever its environment holds;
# keeping them out of the command's environment does not unset them.
_SHELL_OWN_NAMES = frozenset({
    "SHLVL", "PWD", "OLDPWD", "_", "PPID", "UID", "EUID", "RANDOM", "LINENO",
    "SECONDS", "HOSTNAME", "HOST", "BASHPID",
})


def _filtered_references(command: str, allowed: set[str]) -> list[str]:
    """Names the command references that are set in js's environment but kept
    out of the command's, and that the shell does not set on its own."""
    names = set(_VAR_REF_RE.findall(command))
    return sorted(
        name for name in names
        if name in os.environ and name not in allowed and name not in _SHELL_OWN_NAMES
    )


# Commands the shell tool started that had not exited when their call returned.
# Keyed by handle id; one table per process, shared across turns so a poll in a
# later turn finds the job a previous turn started.
_JOBS: dict[str, _ShellJob] = {}
_JOB_IDS = itertools.count(1)
_JOBS_LOCK = threading.Lock()
KEEP_FINISHED_JOBS = 5
# Handles of finished jobs dropped from _JOBS, and the owner that ran each, so a
# later poll on one is told it ended instead of that it never existed.
_DROPPED: dict[str, str] = {}

class _ShellJob:
    def __init__(self, job_id: str, command: str, process: CappedProcess,
                 keep_ansi: bool, cap: int, owner: str,
                 allowed: set[str] | None, safe_env: dict[str, str]) -> None:
        self.id = job_id
        self.owner = owner
        self.command = command
        self.process = process
        self.keep_ansi = keep_ansi
        self.cap = cap
        self.allowed = allowed      # the environment's names and values (`shell_environment`)
        self.safe_env = safe_env
        self.delivered = 0          # bytes of output already handed to the model
        # True once the model has been given the finished result (exit code
        # and the last of the output). Until then the job is never pruned.
        self.result_returned = False
        # True once a call has returned with the command still running.
        self.left = False

    def running(self) -> bool:
        return self.process.running()


def _register_job(job: _ShellJob) -> None:
    with _JOBS_LOCK:
        _JOBS[job.id] = job
        # Only a job whose finished result the model already has may go: one
        # that exited on its own behind a handle still holds unread output.
        finished = [j for j in _JOBS.values() if not j.running() and j.result_returned]
        for stale in finished[:-KEEP_FINISHED_JOBS]:
            _JOBS.pop(stale.id, None)
            _DROPPED[stale.id] = stale.owner


def _spill_prefix(job_id: str, context: ToolContext) -> Path:
    """Where a job's streams go whole once they pass the cap, in the chat's
    `tool-results/`. Job ids restart at 1 in every js process, so the name
    carries a random part too."""
    return context.tool_results_dir / f"shell-{job_id}-{secrets.token_hex(4)}"


def _find_job(handle: str | None, owner: str) -> _ShellJob | None:
    with _JOBS_LOCK:
        mine = [job for job in _JOBS.values() if job.owner == owner]
        if handle:
            return next((job for job in mine if job.id == str(handle)), None)
        return ([job for job in mine if job.running()] or mine or [None])[-1]


def left_running() -> list[str]:
    """The commands of any agent whose call returned before they ended, oldest first."""
    with _JOBS_LOCK:
        return [job.command for job in _JOBS.values() if job.left and job.running()]


def live_tail(context: ToolContext, command: Any, lines: int) -> tuple[list[str], float] | None:
    """The last ``lines`` lines a shell call on ``context`` has printed so far
    and how long it has run; None when no call running ``command`` is blocked
    there or it has printed nothing."""
    waits = [what for what in context.stops.waiting_on() if what is not None and what[0] == command]
    if not waits:
        return None
    process = waits[-1][1]
    stream = process.stream("stdout")
    text = stream.read(stream.total - 8192, stream.total)
    shown = [line for line in text.decode("utf-8", errors="replace").splitlines() if line.strip()]
    return (shown[-lines:], process.elapsed()) if shown else None


@atexit.register
def _kill_live_jobs() -> None:
    for job in list(_JOBS.values()):
        if job.running():
            job.process.kill()


def _clean(raw: bytes, keep_ansi: bool) -> str:
    text = raw.decode("utf-8", errors="replace")
    if keep_ansi:
        return text
    # Most output holds no escape sequence, or only colours; C1 controls are not ASCII.
    plain = SGR.sub("", text) if "\x1b" in text else text
    if plain.isascii() and "\x1b" not in plain:
        return plain
    return clean(text, controls=True)


# Bytes held back from the inline limit for the lines around the output.
_FRAME_BYTES = 128


def _output_room(context: Any, frame: str) -> tuple[int, str] | None:
    """The bytes the rendered output may take so the whole result fits
    TOOL_RESULT_INLINE_MAX and TOOL_RESULT_MAX, and the one that decides, or
    None without either. Past the first the runtime would spill the result
    again and past the second clip it, and the tail would be lost."""
    limits = [(size, name) for size, name in (
        (int(getattr(context, "max_tool_result_inline_bytes", 0) or 0), "TOOL_RESULT_INLINE_MAX"),
        (int(getattr(context, "max_tool_result_bytes", 0) or 0), "TOOL_RESULT_MAX")) if size > 0]
    if not limits:
        return None
    size, name = min(limits)
    return max(0, size - len(frame.encode("utf-8")) - _FRAME_BYTES), f"{name} ({size})"


def _render_excerpt(excerpt: Excerpt, keep_ansi: bool, knob: str) -> str:
    if excerpt.omitted is None:
        return _clean(excerpt.head, keep_ansi)
    first, stop = excerpt.omitted
    where = (f"the whole output is in {excerpt.path}" if excerpt.path is not None
             else "the whole output could not be saved")
    marker = (f"[truncated at {knob}: bytes {first}-{stop} of {excerpt.total} "
              f"are not shown; {where}]")
    head = _clean(excerpt.head, keep_ansi)
    tail = _clean(excerpt.tail, keep_ansi)
    head = f"{head}\n" if head and not head.endswith("\n") else head
    return f"{head}{marker}\n{tail}" if tail else f"{head}{marker}"


def stream_output(stream: _StreamCapture, start: int, end: int, context: Any, frame: str, *,
                  shell_cap: int | None = None, keep_ansi: bool = False) -> tuple[str, str | None]:
    """The output to report to the model: bytes ``start`` to ``end`` of
    ``stream``, at most ``shell_cap`` (SHELL_OUTPUT_MAX) of them when given,
    and no more than leave room for ``frame``, the lines around it. Past the
    budget it shows its head and tail with a marker naming the bytes between
    them and the file holding the whole output. With it, when it was cut, the
    whole output, read back from memory or the spill file, for the operator
    (`Stored` when a file in the chat has it); else None."""
    budget, knob = end - start if shell_cap is None else shell_cap, f"SHELL_OUTPUT_MAX ({shell_cap})"
    room, limit = _output_room(context, frame) or (None, "")
    if room is not None and room < budget:
        budget, knob = room, limit

    # The budget counts raw bytes. Rendered text can be larger (each invalid
    # UTF-8 byte becomes a 3-byte U+FFFD, and the marker adds its own), so
    # the budget shrinks until the rendered text fits the room.
    while True:
        excerpt = stream.excerpt(start, budget, end=end)
        rendered = _render_excerpt(excerpt, keep_ansi, knob)
        if room is None or budget <= 0 or (used := len(rendered.encode("utf-8"))) <= room:
            break
        knob = limit
        budget = max(0, min(budget - 1, budget * room // used - 64))
    if excerpt.omitted is None:
        return rendered, None
    whole = _clean(stream.read(start, end), keep_ansi)
    # The scratch directory of an unsaved chat is swept while its window is open.
    if excerpt.path is not None and context.chat_dir in excerpt.path.parents:
        whole = Stored(whole)
        whole.again = functools.partial(_stored_output, excerpt.path, start, end, keep_ansi)
    return rendered, whole


def _stored_output(path: Path, start: int, end: int, keep_ansi: bool) -> str:
    with open(path, "rb") as stream:
        stream.seek(start)
        return _clean(stream.read(end - start), keep_ansi)


def _framed(lead: list[str], output: str, last: str) -> str:
    """``output`` between the ``lead`` lines and the ``last`` line, which
    stands on its own line."""
    if output and not output.endswith("\n"):
        output += "\n"
    return "".join(f"{line}\n" for line in lead) + output + last


def _report(job: _ShellJob, result: CappedProcessResult | None, context: Any, *,
            since_last: bool, preface: str = "") -> str | ToolOutput:
    """What the model gets of ``job``: its output and how it ended, or with
    no ``result`` that it still runs."""
    lead = [preface] if preface else []
    if result is None:
        code = None
        pid = "" if jail.active() else f", pid {job.process.pid}"   # in the jail it has another
        last = (f'[still running after {job.process.elapsed():.0f}s: handle {job.id}{pid}. '
                f'action="poll" or "wait" with handle="{job.id}" gets more, action="kill" stops it]')
    else:
        job.result_returned = True
        # A shell killed by a signal reads as 128+N, the way a shell reports it.
        code = result.returncode if result.returncode >= 0 else 128 - result.returncode
        last = f"[exit {code}, {job.process.elapsed():.1f}s]"
        # JS_HOME and the toolchain names reach the command without being allowed.
        filtered = ([] if job.allowed is None
                    else _filtered_references(job.command, job.allowed | set(job.safe_env)))
        if filtered:
            lead.append(
                f"environment=filtered unset={','.join(filtered)} allowed={','.join(sorted(job.allowed)) or '<none>'} "
                f"present={','.join(sorted(job.safe_env)) or '<none>'}; "
                "names not allowed by SHELL_ENV_KEEP or the env parameter are unset"
            )
    stream = job.process.stream("stdout")
    start, job.delivered = job.delivered if since_last else 0, stream.total
    output, whole = stream_output(stream, start, job.delivered, context, "\n".join([*lead, last]),
                                  shell_cap=job.cap, keep_ansi=job.keep_ansi)
    _view(command=job.command, handle=job.id, running=result is None, exit_code=code,
          stdout=whole if whole is not None else output, stderr="")
    text = _framed(lead, output, last)
    return text if whole is None else ToolOutput(text, changed(whole, lambda body: _framed(lead, body, last)))


def _wait(job: _ShellJob, seconds: int, context: ToolContext, stop: Callable[[], None], *,
          since_last: bool) -> str | ToolOutput:
    """Wait for ``job`` and report on it (`_report`). One that outlives the
    wait is NOT killed unless SHELL_KILL_UNFINISHED says so: a long build or
    test run finishing on its own beats one killed at an arbitrary deadline,
    and the model gets a handle to come back to it instead of the operator
    sitting through the wait. A poll waits 0 seconds and never kills. ``stop``
    is what a cancelled turn does about it. A message for the turn ends the
    wait early, and never kills; a kernel cell's call, whose code waits for
    the command's end, does not listen for one."""
    stops, listens = context.stops, FOR_MODEL.get()
    deadline = time.monotonic() + seconds
    with context.stoppable(stop, (job.command, job.process), job.process.stop_waiting if listens else None):
        result = job.process.wait(min(seconds, MESSAGE_WAIT_S) if listens and stops.message_waits() else seconds)
    early = time.monotonic() < deadline
    if result is None and seconds and context.shell_kill_unfinished and not early:
        result = job.process.kill()
    if told := result is None and early and listens and stops.message_waits():
        stops.cut.append(job.process.send_kill)
    job.left = result is None
    return _report(job, result, context, since_last=since_last, preface=stops.message_came if told else "")


def _managed_path(context: ToolContext, allowed: set[str] | None) -> bool:
    """Whether the managed binaries' directory leads the command's PATH."""
    return bool(context.shell_managed_path) and (allowed is None or "PATH" in allowed)


def shell_environment(context: ToolContext, env: list[str] | None = None) -> tuple[set[str] | None, dict[str, str]]:
    """Build the command environment shared by shell tools: the names it
    allowed and the environment. With PARANOID_MODE off the command gets all
    of js's environment and the names are None; on, it gets the names in
    `SHELL_ENV_KEEP` and ``env``."""
    allowed: set[str] | None = None
    if _paranoid.filters_environment(context):
        configured_allow = context.shell_env_allow
        if not isinstance(configured_allow, (list, tuple, set, frozenset)):
            configured_allow = _ENV_ALLOW
        allowed = {str(key) for key in configured_allow if str(key)} | set(env or [])
    safe_env = _paranoid.tool_environment(context, (*(allowed or ()), *_TOOLCHAIN_ENV))
    safe_env["JS_HOME"] = str(paths.home())
    cfg = context.config
    safe_env["JS_WORK"] = str(session_store.work_dir(getattr(cfg, "agent_id", "") or context.agent_id or "",
                                                     getattr(cfg, "session_file", None)))
    # A subagent's commits, pushes and file changes are posted to its board.
    safe_env.update(board.tool_env(getattr(context, "seat", None)))
    # The managed binaries are downloaded for a command to call by name, so the
    # directory holding them leads PATH. Without this fd, bat and fzf are
    # installed and unreachable.
    if _managed_path(context, allowed):
        managed_bin = str(TOOLS_DIR)
        inherited = safe_env.get("PATH", "")
        safe_env["PATH"] = f"{managed_bin}{os.pathsep}{inherited}" if inherited else managed_bin
    return allowed, safe_env


def shell(
    command: str = "",
    cwd: str | None = None,
    timeout: int | None = None,
    keep_ansi: bool = False,
    env: list[str] | None = None,
    description: str | None = None,  # the row's label; the screen reads it from the call
    action: str = "run",
    handle: str | None = None,
    context: ToolContext | None = None,
    *,
    read_only: bool = False,
) -> str:
    assert context is not None
    action = (text_or_default(action, "run") or "run").strip().lower()
    if action in ("poll", "wait", "kill"):
        return _shell_job_action(action, handle, timeout, context)
    if action != "run":
        return f"ERROR: unknown action {action!r}; expected run, poll, wait, or kill"
    command = text_or_default(command)
    if not command.strip():
        return "ERROR: command is required for action=\"run\""
    wait_s = int_or_default(timeout, int(context.shell_wait_seconds), minimum=1)
    workdir = context.resolve_path(cwd) if cwd else context.cwd
    allowed, safe_env = shell_environment(context, env)
    program = str(getattr(context, "shell_program", "") or _settings.default_value("SHELL_PROGRAM"))
    shell_path = shutil.which(program)
    if shell_path is None:
        return f"ERROR: SHELL_PROGRAM {program!r} is not an executable on PATH"
    cap = int(context.max_bash_output_bytes)
    # A command can create/edit/delete anything, so memoized fs_search results are
    # no longer trustworthy once one has run.
    context.invalidate_search_cache()
    job_id = str(next(_JOB_IDS))
    try:
        path_first = str(TOOLS_DIR) if _managed_path(context, allowed) else ""
        argv, extra_ro = _shell_argv(shell_path, command, path_first), (Path(shell_path),)
        if read_only:
            argv = jail.wrap(argv, context, cwd=str(workdir), env=safe_env, extra_ro=extra_ro, read_only=True)
        process = start_capped(
            argv,
            None if read_only else context,
            extra_ro=extra_ro,
            cwd=str(workdir),
            env=safe_env,
            cap=cap,
            spill_prefix=_spill_prefix(job_id, context),
            merge_stderr=True,
        )
    except OSError as exc:
        return f"ERROR: {exc}"
    job = _ShellJob(job_id, command, process, keep_ansi, cap, context.task_owner, allowed, safe_env)
    _register_job(job)
    return _wait(job, wait_s, context, process.send_kill, since_last=False)


@functools.wraps(shell)
def _read_only_shell(**args: Any) -> str:
    return shell(**{**args, "read_only": True})


def _shell_job_action(action: str, handle: str | None, timeout: int | None,
                      context: ToolContext) -> str | ToolOutput:
    job = _find_job(handle, context.task_owner)
    if job is None:
        with _JOBS_LOCK:
            dropped = handle is not None and _DROPPED.get(str(handle)) == context.task_owner
        if dropped:
            return f"ERROR: shell job {handle} already finished and its result was returned; nothing left to {action}"
        return f"ERROR: no shell job{' ' + str(handle) if handle else ''} to {action}"
    if action == "kill":
        was_running = job.running()
        result = job.process.kill()
        preface = (f"killed handle {job.id} after {job.process.elapsed():.0f}s" if was_running
                   else f"handle {job.id} had already exited")
        return _report(job, result, context, since_last=True, preface=preface)
    wait_s = 0 if action == "poll" else int_or_default(timeout, int(context.shell_wait_seconds), minimum=1)
    # ^C ends the wait; a job the model left running goes on, one only a message cut short does not.
    cut = job.process.send_kill in context.stops.cut
    return _wait(job, wait_s, context, job.process.send_kill if cut else job.process.stop_waiting, since_last=True)


def tools() -> tuple[Tool, ...]:
    return (
        Tool(
            "shell",
            load_description("shell"),
            shell,
            {
                "command": {"type": "string"},
                "cwd": {"type": "string"},
                "timeout": {
                    "type": "integer",
                    "description": load_parameter_description('shell', 'timeout'),
                },
                "action": {"type": "string", "enum": ["run", "poll", "wait", "kill"], "default": "run"},
                "handle": {"type": "string", "description": load_parameter_description('shell', 'handle')},
                "keep_ansi": {"type": "boolean", "default": False},
                "env": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": load_parameter_description('shell', 'env'),
                },
                "description": {"type": "string"},
            },
            required=(),
            read_only_handler=_read_only_shell,
            presentation=Presentation(key=("command",), body="command", lexer="bash", result="command",
                                      counts=command_counts, live=True),
        ),
    )
