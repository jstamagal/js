"""The shell tool."""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import secrets
import shlex
import shutil
import threading
from pathlib import Path
from typing import Any

from .. import board, jail, paranoid as _paranoid, paths, session_store, settings as _settings
from ..capped_process import (
    CappedProcess,
    CappedProcessResult,
    start_capped,
)
from ..control_sequences import StreamCleaner
from ..tool_binaries import TOOLS_DIR
from .core import Tool, ToolContext, ToolOutput, view as _view
from .descriptions import load_description, load_parameter_description
from .presentation import Presentation, looks_around
from .sanitize import int_or_default, text_or_default

# The js/jsrc SHELL_ENV_KEEP, for a context whose own value is not a list.
_ENV_ALLOW = tuple(_settings.default_value("SHELL_ENV_KEEP"))
# Where rustup's cargo and rustc on PATH find their toolchains; a command
# inherits them with PATH, since without them those binaries do not run.
_TOOLCHAIN_ENV = ("RUSTUP_HOME", "CARGO_HOME")


# `$NAME` and `${NAME...}` references in a command's text.
_VAR_REF_RE = re.compile(r"\$\{?[#!]?([A-Za-z_][A-Za-z0-9_]*)")


def _resolve_shell(program: str) -> str | None:
    """The executable the shell tool runs: `SHELL_PROGRAM` looked up on PATH
    (or taken as given when it is a path)."""
    return shutil.which(program)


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
_JOB_SEQ = 0
_JOBS_LOCK = threading.Lock()
KEEP_FINISHED_JOBS = 5
# Handles of finished jobs dropped from _JOBS, and the owner that ran each, so a
# later poll on one is told it ended instead of that it never existed.
_DROPPED: dict[str, str] = {}
# Jobs a shell call is blocked waiting on right now, keyed by id() of the
# ToolContext that made the call. A cancelled turn kills these (see
# interrupt_inflight); a job whose call already returned a handle is not here.
_BLOCKING: dict[int, list[tuple[str, CappedProcess]]] = {}


class _ShellJob:
    def __init__(self, job_id: str, command: str, process: CappedProcess,
                 keep_ansi: bool, cap: int, owner: str) -> None:
        self.id = job_id
        self.owner = owner
        self.command = command
        self.process = process
        self.keep_ansi = keep_ansi
        self.cap = cap
        self.delivered = 0          # bytes of output already handed to the model
        # True once the model has been given the finished result (exit code
        # and the last of the output). Until then the job is never pruned.
        self.result_returned = False

    def running(self) -> bool:
        return self.process.running()


def _register_job(job: _ShellJob) -> None:
    with _JOBS_LOCK:
        _JOBS[job.id] = job
        # Only a job whose finished result the model already has may go: one
        # that exited on its own behind a handle still holds unread output.
        finished = [j for j in _JOBS.values() if not j.running() and j.result_returned]
        for stale in finished[:-KEEP_FINISHED_JOBS] if len(finished) > KEEP_FINISHED_JOBS else []:
            _JOBS.pop(stale.id, None)
            _DROPPED[stale.id] = stale.owner


def _spill_prefix(job_id: str, context: ToolContext) -> Path:
    """Where a job's streams go whole once they pass the cap, in the chat's
    `tool-results/`. Job ids restart at 1 in every js process, so the name
    carries a random part too."""
    return context.tool_results_dir / f"shell-{job_id}-{secrets.token_hex(4)}"


def _next_job_id() -> str:
    global _JOB_SEQ
    with _JOBS_LOCK:
        _JOB_SEQ += 1
        return str(_JOB_SEQ)


def _find_job(handle: str | None, owner: str) -> _ShellJob | None:
    with _JOBS_LOCK:
        mine = [job for job in _JOBS.values() if job.owner == owner]
        if handle:
            return next((job for job in mine if job.id == str(handle)), None)
        running = [j for j in mine if j.running()]
        if running:
            return running[-1]
        return mine[-1] if mine else None


@contextlib.contextmanager
def blocking_command(context: ToolContext | None, command: str, process: CappedProcess):
    job = (command, process)
    key = id(context)
    with _JOBS_LOCK:
        _BLOCKING.setdefault(key, []).append(job)
    try:
        yield
    finally:
        with _JOBS_LOCK:
            jobs = _BLOCKING.get(key, [])
            if job in jobs:
                jobs.remove(job)
            if not jobs:
                _BLOCKING.pop(key, None)


def live_tail(context: Any, command: Any, lines: int) -> tuple[list[str], float] | None:
    """The last ``lines`` lines a shell call on ``context`` has printed so far
    and how long it has run; None when no call running ``command`` is blocked
    there or it has printed nothing."""
    with _JOBS_LOCK:
        jobs = [process for cmd, process in _BLOCKING.get(id(context), ()) if cmd == command]
    if not jobs:
        return None
    process = jobs[-1]
    text = process.stream("stdout").snapshot()[0][-8192:]
    shown = [line for line in text.decode("utf-8", errors="replace").splitlines() if line.strip()]
    return (shown[-lines:], process.elapsed()) if shown else None


def interrupt_inflight(context: Any) -> int:
    """Kill the commands a shell call on ``context`` is blocked waiting on.

    The runtime calls this on the event loop when the turn running that call
    is cancelled. The worker thread cannot be cancelled; killing the process
    tree makes its wait return, so the turn ends now instead of at the call's
    wait deadline. It only signals: the worker collects the output.
    Returns how many jobs were signalled.
    """
    with _JOBS_LOCK:
        jobs = list(_BLOCKING.get(id(context), ()))
    for _, process in jobs:
        process.send_kill()
    return len(jobs)


@atexit.register
def _kill_live_jobs() -> None:
    for job in list(_JOBS.values()):
        if job.running():
            job.process.kill()


def _clean(raw: bytes, keep_ansi: bool) -> str:
    text = raw.decode("utf-8", errors="replace")
    if keep_ansi:
        return text

    cleaner = StreamCleaner(controls=True)
    return cleaner.feed(text) + cleaner.flush()


# Bytes held back from the inline limit for the lines around the output.
_FRAME_BYTES = 128


def _output_room(context: Any, frame: str) -> int | None:
    """Bytes the rendered output may take so the whole result fits
    TOOL_RESULT_INLINE_MAX, or None without that limit. Past it the runtime
    would spill the result again, and the preview would lose the tail."""
    inline = int(getattr(context, "max_tool_result_inline_bytes", 0) or 0)
    if inline <= 0:
        return None
    return max(0, inline - len(frame.encode("utf-8")) - _FRAME_BYTES)


def _render_excerpt(excerpt, keep_ansi: bool, knob: str) -> str:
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


def _job_output(job: _ShellJob, context: Any, frame: str, *, since_last: bool) -> tuple[str, str | None]:
    """The output (stderr merged in) to report to the model, from the last
    reported byte when ``since_last``, else from the start. Past the budget it
    shows its head and tail with a marker naming the bytes between them and
    the file holding the whole output. With it, when it was cut, the whole
    output, read back from memory or the spill file, for the operator; else
    None."""
    stream = job.process.stream("stdout")
    total = stream.total
    start = job.delivered if since_last else 0
    job.delivered = total
    budget, knob = job.cap, f"SHELL_OUTPUT_MAX ({job.cap})"
    room = _output_room(context, frame)
    if room is not None and room < budget:
        budget = room
        knob = f"TOOL_RESULT_INLINE_MAX ({context.max_tool_result_inline_bytes})"

    def render(budget: int) -> str:
        return _render_excerpt(stream.excerpt(start, budget, end=total), job.keep_ansi, knob)

    # The budget counts raw bytes. Rendered text can be larger (each invalid
    # UTF-8 byte becomes a 3-byte U+FFFD, and the marker adds its own), so
    # the budget shrinks until the rendered text fits the room.
    rendered = render(budget)
    while room is not None and budget > 0:
        used = len(rendered.encode("utf-8"))
        if used <= room:
            break
        if knob.startswith("SHELL_OUTPUT_MAX"):
            knob = f"TOOL_RESULT_INLINE_MAX ({context.max_tool_result_inline_bytes})"
        budget = max(0, min(budget - 1, budget * room // used - 64))
        rendered = render(budget)
    whole = _clean(stream.read(start, total), job.keep_ansi)
    return rendered, (whole if whole != rendered else None)


def _framed(lead: list[str], output: str, last: str) -> str:
    """``output`` between the ``lead`` lines and the ``last`` line, which
    stands on its own line."""
    if output and not output.endswith("\n"):
        output += "\n"
    return "".join(f"{line}\n" for line in lead) + output + last


def _render_finished(job: _ShellJob, result: CappedProcessResult,
                     allowed: set[str] | None, safe_env: dict[str, str], context: Any, *,
                     since_last: bool, preface: str = "") -> str | ToolOutput:
    job.result_returned = True
    # A shell killed by a signal reads as 128+N, the way a shell reports it.
    code = result.returncode if result.returncode >= 0 else 128 - result.returncode
    lead = [preface] if preface else []
    # JS_HOME and the toolchain names reach the command without being allowed.
    filtered = [] if allowed is None else _filtered_references(job.command, allowed | set(safe_env))
    if filtered:
        allowed_names = ",".join(sorted(allowed)) or '<none>'
        present_names = ",".join(sorted(safe_env)) or '<none>'
        lead.append(
            'environment=filtered unset={join_filtered} allowed={allowed_names} present={present_names}; names not allowed by SHELL_ENV_KEEP or the env parameter are unset'.format(join_filtered=','.join(filtered), allowed_names=allowed_names, present_names=present_names)
        )
    last = f"[exit {code}, {job.process.elapsed():.1f}s]"
    output, whole = _job_output(job, context, "\n".join([*lead, last]), since_last=since_last)
    _view(command=job.command, handle=job.id, running=False, exit_code=code,
          stdout=whole if whole is not None else output, stderr="")
    text = _framed(lead, output, last)
    return text if whole is None else ToolOutput(text, _framed(lead, whole, last))


def _render_running(job: _ShellJob, context: Any) -> str | ToolOutput:
    last = (f'[still running after {job.process.elapsed():.0f}s: handle {job.id}, pid {job.process.pid}. '
            f'action="poll" or "wait" with handle="{job.id}" gets more, action="kill" stops it]')
    output, whole = _job_output(job, context, last, since_last=True)
    _view(command=job.command, handle=job.id, running=True, exit_code=None,
          stdout=whole if whole is not None else output, stderr="")
    text = _framed([], output, last)
    return text if whole is None else ToolOutput(text, _framed([], whole, last))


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
    shell_path = _resolve_shell(program)
    if shell_path is None:
        return f"ERROR: SHELL_PROGRAM {program!r} is not an executable on PATH"
    cap = int(context.max_bash_output_bytes)
    # A command can create/edit/delete anything, so memoized fs_search results are
    # no longer trustworthy once one has run.
    context.invalidate_search_cache()
    job_id = _next_job_id()
    try:
        path_first = str(TOOLS_DIR) if _managed_path(context, allowed) else ""
        argv = jail.wrap(_shell_argv(shell_path, command, path_first), context, cwd=workdir,
                         env=safe_env, extra_ro=(Path(shell_path),))
        process = start_capped(
            argv,
            cwd=str(workdir),
            env=safe_env,
            cap=cap,
            spill_prefix=_spill_prefix(job_id, context),
            merge_stderr=True,
        )
    except OSError as exc:
        return f"ERROR: {exc}"
    job = _ShellJob(job_id, command, process, keep_ansi, cap, context.task_owner)
    job.allowed, job.safe_env = allowed, safe_env
    _register_job(job)
    with blocking_command(context, job.command, job.process):
        result = process.wait(wait_s)
    if result is None and context.shell_kill_unfinished:
        result = process.kill()
    if result is None:
        # The command outlived the window. It is NOT killed: a long build or
        # test run finishing on its own beats one killed at an arbitrary
        # deadline, and the model gets a handle to come back to it instead of
        # the operator sitting through the wait.
        return _render_running(job, context)
    return _render_finished(job, result, allowed, safe_env, context, since_last=False)


def _shell_job_action(action: str, handle: str | None, timeout: int | None,
                      context: ToolContext | None = None) -> str | ToolOutput:
    assert context is not None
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
        return _render_finished(job, result, job.allowed, job.safe_env, context,
                                since_last=True, preface=preface)
    wait_s = 0 if action == "poll" else int_or_default(timeout, int(context.shell_wait_seconds), minimum=1)
    with blocking_command(context, job.command, job.process):
        result = job.process.wait(wait_s)
    if result is None and action == "wait" and context.shell_kill_unfinished:
        result = job.process.kill()
    if result is None:
        return _render_running(job, context)
    return _render_finished(job, result, job.allowed, job.safe_env, context, since_last=True)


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
            presentation=Presentation(key=("command",), body="command", lexer="bash", unlisted=("description",),
                                      kind="command", quiet_when=looks_around, result="command",
                                      fold_noun="look", fold_by_program=True, live=True),
        ),
    )
