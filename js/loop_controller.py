"""Repeat complete CLI invocations as fresh, isolated processes."""
from __future__ import annotations

import atexit
import codecs
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from . import (
    command_line,
    jail,
    messages as msgs,
    settings as _settings,
    snippets,
)
from .capped_process import descendants

_DURATION = r"([1-9][0-9]*)([mMhH])\Z"

# What a run exits with when its agent's user files end it on a control word:
# LOOP asks for another fresh run, HALT for no more of them.
LOOP_EXIT = 75
HALT_EXIT = 76
CONTROL_EXITS = (LOOP_EXIT, HALT_EXIT)
# Set in the environment of a run the controller starts. That run takes it out
# of its environment as it starts, so the commands it runs do not inherit it.
# Its value is the file the run writes the root of its jail to when it ends
# on LOOP, or `_FRESH_CHILD` for a repeat that was given its -C.
_CHILD_ENV = "JS_LOOP_CHILD"
_FRESH_CHILD = "fresh"
_child_mode: str | None = None
# Names the file in which the runs of a loop hand on the logins their providers
# limited (`model_roles.limited`): no later run asks them either.
_LIMITED_ENV = "JS_LOOP_LIMITED"


def claim_child() -> None:
    """Note whether a loop controller started this process."""
    global _child_mode
    _child_mode = os.environ.pop(_CHILD_ENV, None)
    if path := os.environ.pop(_LIMITED_ENV, None):
        from . import model_roles

        with open(path, encoding="utf-8") as file:
            model_roles.limited.update((tuple(login), said) for login, said in json.load(file))
        atexit.register(_write_limited, path)


def _write_limited(path: str) -> None:
    from . import model_roles

    # Not made anew: a loop that was killed took it along.
    with contextlib.suppress(FileNotFoundError), open(path, "r+", encoding="utf-8") as file:
        file.write(json.dumps(list(model_roles.limited.items())))
        file.truncate()


def clear_session_env() -> None:
    """Keep dotenv from restoring a session selector in a fresh repeat."""
    if _child_mode == _FRESH_CHILD:
        os.environ.pop("JS_SESSION", None)


def _fresh_argv(argv: list[str], jail_root: str, *, lock_held: bool = False) -> list[str]:
    """``argv`` for a repeat in a chat of its own, in the jail at ``jail_root``
    that the run before it was in ("" for none). A resumed chat has its jail
    from its own record, and a relative -C DIR was read somewhere else."""
    fresh = ["-C", jail_root] if jail_root else []
    for arg in command_line.read(argv):
        if (arg.dest in ("session", "session_key", "last") or (jail_root and arg.dest == "cd")
                or (lock_held and arg.dest == "lock")):
            continue
        if arg.dest == "last_prompt":
            fresh.append("--prompt=" + (arg.value if arg.value is not None else "-"))
        else:
            fresh.extend(arg.words)
    return fresh


def after_run(code: int, argv: list[str], *, prompt: str | None,
              settings: Callable[[], dict], stdin: bytes | None = None,
              relay: Callable[[Iterable[str]], None] | None = None) -> int:
    """The exit code of a run that ended with ``code``. A run a controller
    started hands its control exit to that controller. A run started by hand
    is its own controller: HALT ends it, and LOOP repeats ``argv`` as fresh
    runs for as long as each one ends on LOOP. Each repeat opens a session of
    its own and reads ``stdin``, what the run read from its stdin. ``relay``
    takes the stdout lines of each repeat."""
    if code not in CONTROL_EXITS:
        return code
    active = jail.active()
    jail_root = "" if active is None else str(active.root)
    if _child_mode is not None:
        if code == LOOP_EXIT and _child_mode != _FRESH_CHILD and jail_root:
            Path(_child_mode).write_text(jail_root, encoding="utf-8", errors="surrogateescape")
        return code
    if code == HALT_EXIT:
        return 0
    # This process keeps its agent lock while it controls the repeats.
    fresh = _fresh_argv(argv, jail_root, lock_held=True)
    return run(fresh, "", prompt=prompt, settings=settings(), while_looping=True,
               stdin_data=stdin, relay=relay)


def parse_limit(value: str) -> tuple[int | None, float | None]:
    if value == "":
        return None, None
    if value.isdecimal() and int(value) > 0:
        return int(value), None
    match = re.fullmatch(_DURATION, value)
    if match:
        return None, int(match[1]) * (60 if match[2].lower() == "m" else 3600)
    raise ValueError(msgs.LOOP_LOOP_EXPECTS_A_POSITIVE_TURN_COUNT_MINUTES.format())


def child_argv(argv: list[str]) -> list[str]:
    """`argv` without its --loop options: the command of one run of the loop."""
    return command_line.words([arg for arg in command_line.read(argv) if arg.dest != "loop"])


def _detached_descendant_groups(root_pid: int) -> set[int]:
    own_group = os.getpgrp()
    return {group for _, group in descendants(root_pid) if group > 0 and group not in (root_pid, own_group)}


def _stop_child(child: subprocess.Popen) -> None:
    detached: set[int] = set()
    for sig, grace in ((signal.SIGINT, 3), (signal.SIGTERM, 2), (signal.SIGKILL, None)):
        # Looked up again before each signal: a run that is told to end can start more.
        detached |= _detached_descendant_groups(child.pid)
        for group in (child.pid, *detached):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=grace)
            if sig == signal.SIGTERM:
                time.sleep(0.2)


def run(argv: list[str], limit: str, **options) -> int:
    """`_repeat`, which SIGTERM and SIGHUP stop as ^C does, and the run it is at."""
    from . import console

    with console.stopped_like_ctrl_c():
        return _repeat(argv, limit, **options)


def _repeat(argv: list[str], limit: str, *, prompt: str | None, bench: list[str] | None = None,
            child_command: list[str] | None = None, settings: dict | None = None,
            while_looping: bool = False, stdin_data: bytes | None = None,
            relay: Callable[[Iterable[str]], None] | None = None) -> int:
    """Repeat ``argv`` as fresh runs up to ``limit``. A run that ends on HALT
    ends the loop. A run that ends on LOOP makes subsequent runs open a new
    session. With ``while_looping``, the first run already follows a LOOP and
    the loop ends once a run succeeds without asking to repeat. Each run reads
    the same piped input, supplied in ``stdin_data`` for ``while_looping`` or
    read from this process's stdin otherwise. With ``relay``, each run's stdout
    is piped and its lines handed to it."""
    count, seconds = parse_limit(limit)
    command = list(child_command or [sys.executable, "-P", "-m", "js"])
    args = child_argv(argv)
    if not while_looping:
        stdin_data = sys.stdin.buffer.read() if not sys.stdin.isatty() else None
    if prompt is None and bench is None and not stdin_data and not while_looping and "--commit" not in args:
        args += ["-p", snippets.render("fresh-session")]
    told = tempfile.NamedTemporaryFile(prefix="js-loop-", encoding="utf-8", errors="surrogateescape", mode="r")
    limited = tempfile.NamedTemporaryFile(prefix="js-loop-")
    _write_limited(limited.name)
    env = {**os.environ, _CHILD_ENV: told.name, _LIMITED_ENV: limited.name}
    if while_looping:
        env.pop("JS_SESSION", None)
        env[_CHILD_ENV] = _FRESH_CHILD
    stdout_encoding = env.get("PYTHONIOENCODING", "").partition(":")[0] or None
    if relay is not None and stdout_encoding:
        stdout_encoding = codecs.lookup(stdout_encoding).name
        if stdout_encoding in ("utf-16", "utf-32"):
            # Python writes native-endian stdout on a pipe without a BOM.
            stdout_encoding += "-le" if sys.byteorder == "little" else "-be"
    deadline = time.monotonic() + seconds if seconds is not None else None
    completed = failures = attempts = 0
    max_attempts = count * int(_settings.knob(settings, "LOOP_ATTEMPTS_MULTIPLIER")) if count is not None else None
    failure_limit = int(_settings.knob(settings, "LOOP_FAILURES_MAX"))
    backoff_max = int(_settings.knob(settings, "LOOP_BACKOFF_MAX"))
    try:
        while (count is None or completed < count) and (deadline is None or time.monotonic() < deadline):
            if max_attempts is not None and attempts >= max_attempts:
                print(msgs.LOOP_ATTEMPTS_EXHAUSTED.words(completed=completed, attempts=attempts), file=sys.stderr)
                return 1
            attempts += 1
            print(msgs.LOOP_ATTEMPT.words(attempts=attempts, completed=completed, value=count or msgs.LOOP_UNLIMITED), flush=True)
            if relay is None:
                child = subprocess.Popen(command + args, start_new_session=True,
                                         stdin=subprocess.PIPE if stdin_data is not None else None,
                                         env=env)
            else:
                # Stdin comes from a file, so the run never waits on a write
                # while its stdout is read.
                with tempfile.TemporaryFile() as stdin_file:
                    if stdin_data is not None:
                        stdin_file.write(stdin_data)
                        stdin_file.seek(0)
                    child = subprocess.Popen(command + args, start_new_session=True,
                                             stdin=stdin_file if stdin_data is not None else None,
                                             stdout=subprocess.PIPE, encoding=stdout_encoding,
                                             text=True, env=env)
            try:
                if relay is None:
                    child.communicate(input=stdin_data)
                else:
                    with child.stdout:
                        relay(child.stdout)
                    child.wait()
                code = child.returncode
                if code is not None and code < 0:
                    # Killed by a signal: the shell's 128 + N, so ^C is 130.
                    code = 128 - code
            except BaseException:
                _stop_child(child)
                raise
            if code == HALT_EXIT or (while_looping and code == 0):
                return 0
            if code in (0, LOOP_EXIT):
                if code == LOOP_EXIT and env[_CHILD_ENV] != _FRESH_CHILD:
                    args = _fresh_argv(args, told.read())
                    env.pop("JS_SESSION", None)
                    env[_CHILD_ENV] = _FRESH_CHILD
                completed += 1
                failures = 0
                continue
            if code == 130:
                return 130
            failures += 1
            if count is not None or failures >= failure_limit:
                print(msgs.LOOP_CHILD_STOPPED.words(code=code, completed=completed), file=sys.stderr)
                return code or 1
            delay = min(2 ** (failures - 1), backoff_max)
            print(msgs.LOOP_CHILD_RETRY.format(code=code, delay=delay, failures=failures, failure_limit=failure_limit), file=sys.stderr)
            if deadline is not None and time.monotonic() + delay >= deadline:
                return code or 1
            time.sleep(delay)
    except KeyboardInterrupt:
        print(msgs.LOOP_STOPPED.words(), file=sys.stderr)
        return 130
    return 0
