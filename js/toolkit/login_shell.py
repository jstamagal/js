"""What /etc/profile makes of a shell, written down by two commands and handed
to those after them: where the files it reads start a dozen programs, that costs
more than most commands do. The user's own profile starts few, and is about
files that commands change, so every command reads it itself."""

from __future__ import annotations

import fcntl
import glob
import itertools
import os
import re
import shlex
import shutil
import threading
import time
from typing import Any

_PROFILE = "/etc/profile"
_KEPT = 32
_PLAIN = 3  # commands that read it themselves first: a short chat never earns back what the two cost
_COST = 5  # commands that have to be handed it to earn back a trace
_OWED = 3 * _COST  # when so much is not earned back, as with a clock in it, all commands read it
_DEAR = 1000  # page faults of the programs it starts, about 150 each; below, handing it on saves nothing
_WATCHED = 200  # files in a directory a program looks through; more cost at every command what is saved
_MARK = b"\0js\0"
_MARKED = r"; printf '\0js\0'; "
# The state of the shell that runs it. Functions are printed with their
# aliases expanded, so the aliases are set after them.
_DUMP = _MARKED.join(("pwd -P; ulimit -a", "shopt -p; umask -p", "declare -f", "declare -F", "declare -p",
                      "alias -p; trap -p; complete -p; enable -n", "set +o"))
# Variables that are the shell's own at each start, or about what it runs.
_OWN = (rb"declare -\S+ (?:BASHOPTS|BASHPID|BASH_(?:ALIASES|ARGC|ARGV0?|CMDS|COMMAND|EXECUTION_STRING|LINENO"
        rb"|MONOSECONDS|REMATCH|SOURCE|SUBSHELL|TRAPSIG|VERSINFO)|SHELLOPTS|PPID|S?RANDOM|SECONDS"
        rb"|EPOCH(?:SECONDS|REALTIME)|LINENO|PIPESTATUS|FUNCNAME|SHLVL|PWD|OLDPWD|_)(?:=|$)")
# With one of these a bash reads no BASH_ENV, or its trace goes elsewhere.
_ODD = {"POSIXLY_CORRECT", "SHELLOPTS", "BASH_XTRACEFD"}
# The rest of a login shell's start as bash does it, its last status too.
_USER = r"""
if [ -e ~/.bash_profile ]; then . ~/.bash_profile
elif [ -e ~/.bash_login ]; then . ~/.bash_login
elif [ -e ~/.profile ]; then . ~/.profile; fi
eval "${BASH_ENV:+if [ -e \"$BASH_ENV\" ]; then . \"$BASH_ENV\"; return; fi;} return $?"
"""

# Patterns as text: `re` compiles them for the few chats that come to use them.
# A line of the trace, `+FILE:LINE COMMAND`, and a path in it. It has every word
# expanded, but not what a `<` opens or where a glob looks: the text tells those.
_RAN = r"(?m)^\++(/[^:\n]*):(\d+) (.*)$"
_PATH = r"""'(/[^'\n]*)'|(?<![\w.}\]*?/'])(/[^\s"'`;|&<>()]*)"""
_LOOKING_UP = {"command", "type", "which", "hash"}
_BUILT_IN = {"[", "test", "echo", "printf"}  # though there are programs of that name
# Commands after which trace and state do not tell all: another directory, a path
# without one, an open file, a mode that changes others, or the trace itself.
_ASTRAY = (r"(?:(?:builtin|command) )?(?:(?:cd|pushd|popd|pwd|exec|hash -p)(?: |$)|(?:\.|source) [^/']"
           r"|set [-+](?:\w*x|o xtrace|o posix)|(?:\w+ )?(?:PS4|BASH_XTRACEFD)=)"
           r"|(?:\[\[?|test) (?:.* )?-[a-hkprsuwxLSGN] [^/' -]")
_QUOTED = r"""'([^'\n]*)'|"([^"\n]*)\""""
_TELLS = r"[<>*?]|\[(?![\s\[])|PWD"  # of a line, that the patterns below can match
_COMMENT = r"(?:^|(?<=\s))#.*"
_READS = r"(?<!<)<(?!<)[ \t]*([^\s;|&()<>`]+)"
_GLOB = (r"(?:^|(?<=[\s;|&(`]))(?=/|[$~][\w{/])((?:\$\{[^{}]*\}|\$(?!\{)|[^\s;|&()<>`*?\[$])*[*?\[]"
         r"[^\s;|&()<>`]*)")
_WRITES = r">[>|]?[ \t]*(?!/dev/)[^\s;|&()<>`]|\$\{?PWD\b"

_Stamps = dict[tuple[str, bool], tuple | None]


class Start:
    """How the shell of a command starts: what BASH_ENV names, and the open
    files that needs. Of three kinds, each made from the one before: it traces
    a read of /etc/profile, it only reads it, it is handed what that made."""

    def __init__(self, owed: int, stamps: _Stamps | None = None, made: list[bytes] | None = None,
                 handed: bool = False) -> None:
        self.owed = owed
        self.stamps = stamps  # of what /etc/profile looks at, from before it was read; None when it is traced
        self.made = made  # what the read before made of a shell, as lines that do the same
        self.handed = handed
        self.born = time.time_ns() - 20_000_000  # the clock of file times is a little behind
        self.fds: list[int] = []
        for _ in range(2 if stamps is None else 1):
            # In memory, so a full disk stops no command; numbered as no profile does itself.
            low = os.memfd_create("js-profile")
            try:
                self.fds.append(fcntl.fcntl(low, fcntl.F_DUPFD_CLOEXEC, 100))
            finally:
                os.close(low)

    def __del__(self) -> None:
        for fd in self.fds:
            os.close(fd)

    def environment(self, env: dict[str, str]) -> dict[str, str]:
        return {**env, "BASH_ENV": f"/proc/self/fd/{self.fds[0]}"}


# A number: so many commands read /etc/profile themselves first, below 0 all do.
_starts: dict[tuple, Start | int] = {}
_lock = threading.Lock()


def _stamp(path: str, whole: bool) -> tuple | None:
    """What shows that ``path`` changed (its ctime tells of a move too); without ``whole``, only that it came or went."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return (found.st_ino, found.st_ctime_ns, found.st_size) if whole else (found.st_ino,)


def _paths(text: str) -> set[str]:
    return {path for found in re.findall(_PATH, text) for path in "".join(found).split(":")
            if path.startswith("/") and not path.startswith("//")}


def _unquoted(found: re.Match[str]) -> str:
    """A quoted string as one word, with a `$` for what is no part of a plain path."""
    text = found[1] if found[2] is None else found[2]
    return text if found[2] and ("$(" in text or "`" in text) else re.sub(r"[\s*?\[<>]", "$", text)


def _looked_at(trace: str, env: dict[str, str]) -> set[tuple[str, bool]] | None:
    """The paths whose change can make /etc/profile come out another way, there
    or not. None when that cannot be told: then every command reads it. What is
    in a directory counts only when a glob or a program looks there."""
    looked = {(path, not os.path.isdir(path)) for path in {_PROFILE, *_paths(trace)}}
    opened: set[str] = set()
    ran: dict[str, set[int]] = {}
    commands: dict[str, set[str]] = {}
    for name, line, command in re.findall(_RAN, trace):
        if name.startswith("/proc/"):  # our own
            continue
        ran.setdefault(name, set()).add(int(line))
        commands.setdefault(command.partition(" ")[0], set()).add(command)
    if any(re.match(_ASTRAY, command) for same in commands.values() for command in same):
        return None
    if not _LOOKING_UP.isdisjoint(commands):
        looked |= {(path, True) for text in {env.get("PATH", ""), *re.findall(r"\bPATH='?(.*)", trace)}
                   for path in _paths(text)}
    for program in commands.keys() - _BUILT_IN:
        if shutil.which(program, path=env.get("PATH")):
            for folder in filter(os.path.isdir, _paths("\n".join(commands[program]))):
                below = {*itertools.islice(glob.iglob(f"{folder}/**", recursive=True, include_hidden=True), _WATCHED)}
                if len(below) == _WATCHED:
                    return None
                looked |= {(path, True) for path in below}
    for name, numbers in ran.items():
        try:
            with open(name, encoding="utf-8", errors="replace") as file:
                lines = [(number, line) for number, line in enumerate(file, 1) if re.search(_TELLS, line)]
        except OSError:
            return None
        for number, line in lines:
            line = re.sub(_COMMENT, "", re.sub(_QUOTED, _unquoted, line))
            if number in numbers and re.search(_WRITES, line):
                return None
            opened.update(re.findall(_READS, line), re.findall(_GLOB, line))
    for path in {*opened, *(path for path, _ in looked if glob.has_magic(path))}:
        if not path.startswith("/") or "$" in path or "{" in path:
            return None
        looked.add((path, True))
        while glob.has_magic(path):
            path = os.path.dirname(path)
            looked |= {(folder, True) for folder in glob.glob(path) or [path]}
    return {name for name in looked if not f"{name[0]}/".startswith(("/proc/", "/dev/", "/sys/"))}


def _restore(env: dict[str, str]) -> str:
    return f"export BASH_ENV={shlex.quote(env['BASH_ENV'])}" if "BASH_ENV" in env else "unset BASH_ENV"


def _read(env: dict[str, str], *known: Any) -> Start:
    """A shell that reads /etc/profile and writes down its state before and
    after. A trace is of a read of its own, in a subshell: a script can see
    that it is traced, and what it prints of that is not for the model."""
    start = Start(*known)
    out = start.fds[0]
    traced = "" if start.stamps is not None else rf"""{{ :{_MARKED}}} >&{out}
(BASH_XTRACEFD={out} PS4='+$BASH_SOURCE:$LINENO '; set -x; . {_PROFILE}
set +x; read -r REPLY </proc/self/stat; {{ :{_MARKED}printf %s "$REPLY"; }} >&{out}) >&{start.fds[1]} 2>&1
exec {start.fds[1]}>&-
"""
    os.write(out, os.fsencode(rf"""{_restore(env)}
{traced}{{ :{_MARKED}{_DUMP}{_MARKED}}} >&{out}
. {_PROFILE}
{{ {_DUMP}{_MARKED}}} >&{out}
exec {out}>&-
{_USER}"""))
    return start


def _made(before: list[bytes], after: list[bytes]) -> list[bytes]:
    """Lines that set a shell in the state ``before`` to the one ``after``."""

    def both(part: int, start: bytes = b"") -> list[list[bytes]]:
        return [[start + record for record in (b"\n" + text.rstrip(b"\n")).split(b"\n" + start)[1:]]
                for text in (before[part], after[part])]

    def names(records: list[bytes]) -> list[bytes]:
        return [record.partition(b"=")[0].split()[-1] for record in records if record]

    lines = []
    for part in (1, 2, 3, 4, 5, 6):
        old, new = both(part, b"declare " if part == 4 else b"")
        added = [record for record in new if record not in old]
        if part == 2:
            added = new if added else []
        elif part == 3:
            lines += [b"unset -f " + name for name in sorted({*names(old)} - {*names(new)})]
            added = [record for record in added if not record.startswith(b"declare -f ")]
        elif part == 4:
            added = [record for record in added if not re.match(_OWN, record)]
            # A changed one may have lost its export.
            lines += [b"unset -v " + name for name in [*sorted({*names(old)} - {*names(new)}), *names(added)]]
        lines += added
    return lines


def _next(found: Start, env: dict[str, str]) -> tuple[Start | int, Start | None]:
    """What is kept for the command after the one that comes now, and how that one starts."""
    stamps = {name: _stamp(*name) for name in found.stamps or ()}
    if found.handed and stamps == found.stamps:
        found.owed = max(found.owed - 1, 0)
        return found, found
    if not found.handed:
        with open(f"/proc/self/fd/{found.fds[0]}", "rb") as file:
            parts = file.read().split(_MARK)
        if len(parts) < (18 if found.stamps is None else 16):  # it is not that far yet, or /etc/profile ended it
            return found, None
        before, after = parts[-15:-8], parts[-8:-1]
        if (before[0] != after[0]  # it changes the directory or a limit, or prints, or costs little
                or found.stamps is None and (os.fstat(found.fds[1]).st_size or int(parts[2].split()[10]) < _DEAR)):
            return -1, None
        made = _made(before, after)
        start = None
        if found.stamps is None:
            looked = _looked_at(os.fsdecode(parts[1]), env)
            if looked is None:
                return -1, None
            stamps = {name: _stamp(*name) for name in looked}
            if not any(name[1] and stamp and stamp[1] >= found.born for name, stamp in stamps.items()):
                start = _read(env, found.owed, stamps, made)
        elif stamps == found.stamps and made == found.made:
            start = Start(found.owed, stamps, made, True)
            os.write(start.fds[0], b"\n".join([os.fsencode(_restore(env)), *made, b"exec %d<&-" % start.fds[0],
                                               _USER.encode()]))
        if start is not None:
            return start, start
    if found.owed >= _OWED:
        return -1, None
    start = _read(env, found.owed + _COST)
    return start, start


def start(argv: list[str], env: dict[str, str]) -> Start | None:
    """How a command that ``argv``, which ends in `bash -l -c`, would run with
    ``env`` is started as `bash --noprofile -l -c`; None when it is not."""
    if not os.path.exists(_PROFILE) or not _ODD.isdisjoint(env):
        return None
    key = (*argv, frozenset(item for item in env.items() if not item[0].startswith("JS_")))
    with _lock:
        found = _starts.pop(key, _PLAIN)
        if isinstance(found, Start):
            found, start = _next(found, env)
        elif found:
            found, start = found - 1, None
        else:
            found = start = _read(env, _COST)
        _starts[key] = found
        if len(_starts) > _KEPT:
            del _starts[next(iter(_starts))]
        return start
