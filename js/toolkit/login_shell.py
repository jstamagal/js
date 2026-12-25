"""What /etc/profile makes of a shell, taken from the first command and handed
to those after it: the files it reads start a dozen programs, which costs more
than most commands do. The user's own profile starts few, and is about files
that commands change, so every command reads it itself."""

from __future__ import annotations

import contextlib
import fcntl
import glob
import os
import re
import shlex
import threading
from collections.abc import Iterator

_KEPT = 32
_MARK = b"\0js\0"
_MARKED = r"; printf '\0js\0'; "
# The state of the shell that runs it. Functions are printed with their
# aliases expanded, so the aliases are set after them.
_DUMP = _MARKED.join(("pwd -P; ulimit -a", "shopt -p; umask -p", "declare -f", "declare -F", "declare -p",
                      "alias -p; trap -p", "set +o"))
_PARTS = 18  # of what the first command writes, split at the marks
# Variables that are the shell's own at each start, or about what it runs.
_OWN = re.compile(rb"declare -\S+ (?:BASHOPTS|BASHPID|BASH_(?!ENV|COMPAT)\w+|SHELLOPTS|PPID|S?RANDOM|SECONDS|EPOCH\w+"
                  rb"|LINENO|PIPESTATUS|FUNCNAME|SHLVL|PWD|OLDPWD|_)(?:=|$)")
# With one of these a bash reads no BASH_ENV, or its trace goes elsewhere.
_ODD = {"POSIXLY_CORRECT", "SHELLOPTS", "BASH_XTRACEFD"}
# The rest of a login shell's start as bash does it, its last status too.
_USER = r"""
if [ -e ~/.bash_profile ]; then . ~/.bash_profile
elif [ -e ~/.bash_login ]; then . ~/.bash_login
elif [ -e ~/.profile ]; then . ~/.profile; fi
eval "${BASH_ENV:+if [ -e \"$BASH_ENV\" ]; then . \"$BASH_ENV\"; return; fi;} return $?"
"""
# A path in a shell's trace or in a profile's text, `$HOME/x` and `~/x` too.
_NAMED = re.compile(r"""'(/[^']*)'|"([$~/][^"]*)"|(?<![\w.}\]*?/])((?:[$~][\w{}]*)?/[^\s"'`;|&<>()]*)""")
_SOURCED = re.compile(r"^\++ (?:\.|source) '?([^'\n]+?)'?$", re.M)
_LOOKED_UP = re.compile(r"^\++ (?:command -v|type|which|hash) ", re.M)

_TRACING = re.compile(rb"^\++ set -\w*x", re.M)


class Start:
    """How the shell of a command starts: what BASH_ENV names, and the open
    files that needs."""

    def __init__(self, stamps: dict[tuple[str, bool], tuple | None], trace: bytes | None = None,
                 odd: int = 0) -> None:
        self.stamps = stamps  # of what /etc/profile looks at, from before it was read
        # Of the read before, which told those paths. None when this shell does not read it.
        self.trace = trace
        self.odd = odd  # how many reads in a row went another way with nothing changed
        self.fds: list[int] = []
        for _ in range(1 if trace is None else 2):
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


_starts: dict[tuple, Start | None] = {}  # None: every command reads /etc/profile itself
_lock = threading.Lock()


def _stamp(path: str, whole: bool) -> tuple | None:
    """What shows that ``path`` changed; without ``whole``, only that it came or went."""
    try:
        found = os.stat(path)
    except OSError:
        return None
    return (found.st_ino, found.st_mtime_ns, found.st_size) if whole else (found.st_ino,)


def _looked_at(trace: str, env: dict[str, str]) -> Iterator[tuple[str, bool]]:
    """The paths that /etc/profile and the files it read name, there or not:
    from what they ran, and from their text for a `<` or a glob, which a trace
    leaves out. A directory outside /etc changes all day: what is in it counts
    only when a glob or a program's name is looked up there."""
    texts = [trace]
    for name in {"/etc/profile", *_SOURCED.findall(trace)}:
        yield name, True
        with contextlib.suppress(OSError), open(name, encoding="utf-8", errors="replace") as file:
            texts.append(file.read(1 << 18))
    if _LOOKED_UP.search(trace):
        yield from ((name, True) for name in env.get("PATH", "").split(":"))
    lines = {line for text in texts for line in text.splitlines() if "/" in line and not line.lstrip().startswith("#")}
    words = {"".join(found) for line in lines for found in _NAMED.findall(line)}
    words = {re.sub(r"\$\{?(\w+)\}?", lambda ref: env.get(ref[1], ref[0]), word) for word in words}
    for path in {path for word in words for path in word.split(":")}:
        if path.startswith("~/"):
            path = env.get("HOME", "") + path[1:]
        if "$" in path or not path.startswith("/") or path.startswith(("//", "/proc/", "/dev/", "/sys/")):
            continue
        whole = path.startswith("/etc/")
        while glob.has_magic(path):
            path, whole = os.path.dirname(path), True
        yield path, whole or not os.path.isdir(path)
        if path.startswith("/etc/"):  # `find` and `run-parts` name the directory only
            yield from ((name, True) for name in glob.glob(f"{path}/*"))


def _first(env: dict[str, str], stamps: dict[tuple[str, bool], tuple | None], trace: bytes, odd: int = 0) -> Start:
    """A shell that reads /etc/profile and writes its state before, a trace of
    it, and its state after. What /etc/profile prints comes once it has ended."""
    start = Start(stamps, trace, odd)
    out, printed = start.fds
    restore = f"export BASH_ENV={shlex.quote(env['BASH_ENV'])}" if "BASH_ENV" in env else "unset BASH_ENV"
    os.write(out, os.fsencode(rf"""{restore}
trap 'command cat /proc/self/fd/{printed}' EXIT
{{ :{_MARKED}{_DUMP}{_MARKED}}} >&{out}
BASH_XTRACEFD={out}; set -x
. /etc/profile >&{printed} 2>&{printed}
{{ set +x{_MARKED}{_DUMP}{_MARKED}[ ! -s /proc/self/fd/{printed} ] || printf printed{_MARKED}}} >&{out}
case $(trap -p EXIT) in *"/fd/{printed}'"*) trap - EXIT; esac
[ ! -s /proc/self/fd/{printed} ] || command cat /proc/self/fd/{printed}
unset BASH_XTRACEFD; exec {printed}>&-
{_USER}"""))
    return start


def _later(parts: list[bytes], stamps: dict[tuple[str, bool], tuple | None]) -> Start | None:
    """A shell set as /etc/profile left the first command's. None when every
    command has to read it: it prints, or changes the directory or a limit."""
    if parts[16] or parts[1] != parts[9]:
        return None

    def both(part: int, start: bytes = b"") -> list[list[bytes]]:
        return [[start + record for record in (b"\n" + text.rstrip(b"\n")).split(b"\n" + start)[1:]]
                for text in (parts[1 + part], parts[9 + part])]

    def names(records: list[bytes]) -> list[bytes]:
        return [record.partition(b"=")[0].split()[-1] for record in records if record]

    lines = [parts[0].partition(b"\n")[0]]
    for part in (1, 2, 3, 4, 5, 6):
        old, new = both(part, b"declare " if part == 4 else b"")
        added = [record for record in new if record not in old]
        if part == 2:
            added = new if added else []
        elif part == 3:
            lines += [b"unset -f " + name for name in {*names(old)} - {*names(new)}]
            added = [record for record in added if not record.startswith(b"declare -f ")]
        elif part == 4:
            added = [record for record in added if not _OWN.match(record)]
            # A changed one may have lost its export.
            lines += [b"unset -v " + name for name in [*({*names(old)} - {*names(new)}), *names(added)]]
        lines += added
    start = Start(stamps)
    os.write(start.fds[0], b"\n".join([*lines, b"exec %d<&-" % start.fds[0], _USER.encode()]))
    return start


def start(argv: list[str], env: dict[str, str]) -> Start | None:
    """How a command that ``argv``, which ends in `bash -l -c`, would run with
    ``env`` is started as `bash --noprofile -l -c`; None when it is not."""
    if not os.path.exists("/etc/profile") or not _ODD.isdisjoint(env):
        return None
    key = (*argv, frozenset(item for item in env.items() if not item[0].startswith("JS_")))
    with _lock:
        found = _starts.pop(key, False)
        stamps = {name: _stamp(*name) for name in found.stamps} if found else {}
        stood = found and stamps == found.stamps
        if found and found.trace is not None:
            with open(f"/proc/self/fd/{found.fds[0]}", "rb") as file:
                parts = file.read().split(_MARK)
            if len(parts) < _PARTS:  # it was stopped, or is not that far yet
                found = _first(env, stamps, found.trace, found.odd)
            # The programs of a pipe are started side by side, and traced in any order.
            elif stood and sorted(parts[8].splitlines()) == sorted(found.trace.splitlines()):
                found = _later(parts, stamps)
            elif (odd := found.odd + bool(stood and found.trace)) > 2 or _TRACING.search(parts[8]):
                found = None  # there is a clock or the like in it, or it prints a trace of its own
            else:
                stamps = {name: _stamp(*name) for name in _looked_at(os.fsdecode(parts[8]), env)}
                found = _first(env, stamps, parts[8], odd)
        elif found is not None and not stood:
            found = _first(env, {}, b"")
        _starts[key] = found
        if len(_starts) > _KEPT:
            del _starts[next(iter(_starts))]
        return found
