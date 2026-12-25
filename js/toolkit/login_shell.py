"""What bash's login profile makes of a command's environment, read once and
given to each command after it: /etc/profile and the files it reads start a
dozen programs, which costs more than most commands do."""

from __future__ import annotations

import glob
import os
import re
import shlex
import tempfile
import threading
from collections.abc import Iterator
from typing import IO, Any, NamedTuple

from ..capped_process import start_capped

# A profile that has not ended by then is left to each command to read.
_PROFILE_TIMEOUT = 10
_KEPT = 8
_MARK = b"\0js\0"
# The state of the shell that runs it, in the order it can be set in again:
# functions are printed with their aliases expanded, so the aliases come after.
_MARKED = r"; printf '\0js\0'; "
_DUMP = _MARKED.join(("shopt -p; umask -p", "declare -f", "declare -p", "alias -p; trap -p", "set +o"))
# The profile's, then that of a shell that reads what `_read` writes instead,
# as the commands do. `read` shows that this bash does.
_PLAIN = f'printf %s "$js_read"; unset js_read{_MARKED}{_DUMP}'
_SCRIPT = (f'printf ""{_MARKED}{_DUMP}{_MARKED}command env -0{_MARKED}pwd -P; printf %s "$(</proc/self/limits)"{_MARKED}'
           f'umask 0; BASH_ENV=/proc/self/fd/3 exec "$BASH" --noprofile -l -c {shlex.quote(_PLAIN)} 3<<<js_read=read')
# Variables that are the shell's own at each start, or about what it runs.
_OWN = re.compile(rb"declare -\S+ (?:BASHOPTS|BASHPID|BASH_(?!ENV|COMPAT|XTRACEFD)\w+|SHELLOPTS|PPID|S?RANDOM|SECONDS|EPOCH\w+"
                  rb"|LINENO|PIPESTATUS|FUNCNAME|SHLVL|PWD|OLDPWD|_)(?:=|$)")
_START_ANEW = ("SHLVL", "PWD", "OLDPWD", "_")
# `. FILE` and `source FILE` in a profile.
_SOURCED = (re.compile(r"\.[ \t]+([^\s;&|)]+)"), re.compile(r"source[ \t]+([^\s;&|)]+)"))


class State(NamedTuple):
    changed: dict[str, str]          # of the environment
    removed: list[str]
    file: IO[bytes] | None           # sets what is not in the environment, as BASH_ENV
    stamps: dict[str, tuple | None]  # of the profile's files

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        """``env`` as the profile leaves it."""
        env = {**env, **self.changed}
        for name in self.removed:
            env.pop(name, None)
        if self.file is not None:
            env["BASH_ENV"] = f"/proc/self/fd/{self.file.fileno()}"
        return env


_states: dict[tuple, State | None] = {}
_reading = threading.Lock()


def _stamp(path: str) -> tuple | None:
    try:
        found = os.stat(path)
    except OSError:
        return None
    return found.st_mtime_ns, found.st_size, found.st_ino


def _profile_files(env: dict[str, str]) -> Iterator[str]:
    """The files a login bash reads, and those they name to read, there or not."""
    home = env.get("HOME", "")
    waiting = ["/etc/profile", "/etc/profile.d", *glob.glob("/etc/profile.d/*.sh"), "/etc/bash.bashrc",
               *(f"{home}/{name}" for name in (".bash_profile", ".bash_login", ".profile", ".bashrc"))]
    seen = set()
    while waiting:
        path = waiting.pop()
        if path in seen or not path.startswith("/"):
            continue
        seen.add(path)
        yield path
        if not os.path.isfile(path) or not os.access(path, os.R_OK):
            continue
        with open(path, encoding="utf-8", errors="replace") as file:
            text = file.read(1 << 16)
        for name in (name for pattern in _SOURCED for name in pattern.findall(text)):
            name = re.sub(r"\$\{?(\w+)\}?", lambda ref: env.get(ref[1], ""), name.strip("\"'"))
            waiting.append(home + name[1:] if name.startswith("~/") else name)


def _read(argv: list[str], env: dict[str, str], cwd: str, context: Any) -> State | None:
    """What the profile sets in a shell ``argv`` starts. None when a command
    has to read it itself: it prints something, fails, takes too long, or
    changes the directory or a limit. Raises InterruptedError when stopped."""
    job = start_capped([*argv, _SCRIPT], None, cwd=cwd, env=env, cap=1 << 24)
    with context.stoppable(job.send_kill):
        result = job.wait(_PROFILE_TIMEOUT)
    if result is None:
        job.kill()
        return None
    if result.returncode < 0:
        raise InterruptedError
    parts = result.stdout.split(_MARK)
    if result.returncode or result.stderr or len(parts) != 14 or parts[0] or parts[8] != b"read":
        return None
    with open("/proc/self/limits", "rb") as file:
        if parts[7] != os.fsencode(os.path.realpath(cwd)) + b"\n" + file.read().rstrip(b"\n"):
            return None
    after = dict(os.fsdecode(entry).split("=", 1) for entry in parts[6].split(b"\0") if entry)
    for name in _START_ANEW:
        after.pop(name, None)
    rest = []
    for each, login, plain in zip((b"\n", None, b"\ndeclare ", None, b"\n"), parts[1:6], parts[9:]):
        if each is None:
            rest += [login] if login != plain else []
            continue
        known = set((b"\n" + plain.rstrip(b"\n")).split(each))
        for record in (b"\n" + login.rstrip(b"\n")).split(each):
            if record not in known and not _OWN.match(record := each[1:] + record):
                # One without a value takes away the one the shell started with.
                rest.append(record if b"=" in record or len(each) == 1 else
                            b"unset -v %s; %s" % (record.rpartition(b" ")[2], record))
    file = None
    if rest or "BASH_ENV" in env:
        file = tempfile.TemporaryFile()
        file.write(b"\n".join([b"unset BASH_ENV", *rest, b"exec %d<&-\n" % file.fileno()]))
        file.flush()
    return State({name: value for name, value in after.items() if env.get(name) != value},
                 [name for name in env if name not in after and name not in _START_ANEW],
                 file, {path: _stamp(path) for path in _profile_files({**env, **after})})


def state(argv: list[str], env: dict[str, str], cwd: str, context: Any) -> State | None:
    """What a command that ``argv``, which ends in `bash -l -c`, would run in
    ``cwd`` with ``env`` gets from the profile, for `bash --noprofile -l -c`;
    None when it has to read the profile itself."""
    key = (*argv, cwd, frozenset(item for item in env.items() if not item[0].startswith("JS_")))
    with _reading:
        found = _states.get(key)
        if key in _states and (found is None or all(_stamp(path) == at for path, at in found.stamps.items())):
            return found
        _states.pop(key, None)
        try:
            found = _states[key] = _read(argv, env, cwd, context)
        except InterruptedError:
            return None
        if len(_states) > _KEPT:
            del _states[next(iter(_states))]
        return found
