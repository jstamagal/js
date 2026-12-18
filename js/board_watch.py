"""The files a worker changes outside its own folder, posted to its board.

Every program a worker's tools start (its shell commands, its terminal
sessions, its kernel, and whatever those run in turn) carries js's board
shim (`board_shim.c`, preloaded with LD_PRELOAD by `board.tool_env`). The
shim adds a line to the worker's own log, ``ROOT/<seat>/writes``, for each
file the program opens for writing, creates, renames onto or removes, and
each directory it makes: `sed -i`'s rename, a Python `open`, a shell
redirect, a `cp`, `rm` or `mkdir`. The worker's file tools add theirs to the
same log (`noted`, from `ToolContext.snapshot`). One thread of js reads the
logs while any worker runs and posts, a burst at a time, the changes outside
the worker's own folder (`post_changes`).

Why this way: the log is written by the worker's own processes, so a line is
that worker's and no one else's, whatever else runs on the machine at the
time (the owner's editor, other agents, builds), and nothing is watched or
walked. It changes nothing about how a program runs: each call goes on to libc
as it was made. Watching the filesystem (inotify, fanotify) sees a change but
not who made it, which on a machine where several agents work at once puts
other agents' changes on this one; fanotify's mount marks would say who, and
need root. Tracing the worker's system calls (ptrace, a seccomp listener)
would see static binaries too, but stops `sudo` and every setuid program,
slows every file open, and leaves daemons a worker started hanging once js is
gone. A jail that keeps writes in an overlay sees them only by keeping them
off the real files. What the shim does not see: a statically linked program
(most Go binaries), one that drops the environment it was given (`env -i`,
`sudo`), and anything in a `-C` jail, which cannot write outside its
directory anyway.

A worker's own folder is its working directory (unless that is the home
directory or /), the js workspace of its agent, and every directory it made
while it ran. Changes there, and in caches, build output, `.git` (git's own
lines come from its hooks, `js.board_hook`), /tmp and js's own files, are its
own business and are not posted.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import board, paths, swarm

# The log each worker's programs write their changes to, in its seat's directory.
WRITES = "writes"
# How often the logs are read, and how long a burst of changes is gathered
# before it is posted (one line for a whole `sed -i *.yaml`).
TICK_S = 0.5
SETTLE_S = 1.5
# A change is posted at most this long after it was made, however long its burst.
BURST_MAX_S = 10.0
# A file noted as written whose content is older than this was opened for
# writing and left as it was (a read-write open): not a change.
FRESH_S = 30.0
# How many paths one board line names.
LISTED = 8

# Directories whose changes are never posted: caches, environments, build
# output, git's own (`js.board_hook` posts commits and pushes).
SKIP = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".cache", "target", ".npm", ".rustup",
                  ".cargo", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".tox", ".gradle", ".zig-cache",
                  "zig-out", ".next", ".direnv", ".ipython"})
# Files at the top of the home that shells and programs write for themselves.
_NOISE = (".bash_history", ".zsh_history", ".python_history", ".lesshst", ".viminfo", ".wget-hsts",
          ".node_repl_history", ".sqlite_history", ".Xauthority", ".ICEauthority")
_SYSTEM = (Path("/dev"), Path("/proc"), Path("/sys"), Path("/run"), Path("/tmp"), Path("/var/tmp"))


@dataclass
class _Watched:
    seat: swarm.Agent
    own: list[Path]
    at: int = 0
    # (op, path, when the line was read), not yet posted.
    pending: list[tuple[str, Path, float]] = field(default_factory=list)
    quiet_since: float = 0.0


_lock = threading.Lock()
_watched: dict[int, _Watched] = {}
_reader: threading.Thread | None = None


def log_of(seat: swarm.Agent) -> Path:
    return seat.room.root / seat.name / WRITES


def own_folders(context: Any) -> list[Path]:
    """A worker's own folder from the start: its working directory unless
    that is the home directory or /, and its agent's js workspace."""
    own = []
    cwd = Path(getattr(context, "cwd", "") or "/").resolve()
    if cwd not in (Path("/"), paths.user_home().resolve()):
        own.append(cwd)
    agent = getattr(getattr(context, "config", None), "agent_id", "") or getattr(context, "agent_id", "") or ""
    if agent:
        own.append((paths.work_dir() / paths.agent_slug(agent)).resolve())
    return own


def watch(seat: swarm.Agent, context: Any) -> None:
    """Post the changes ``seat``'s programs and tools make outside its own folder."""
    global _reader
    log = log_of(seat)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.touch()
    with _lock:
        _watched[id(seat)] = _Watched(seat, own_folders(context))
        if _reader is None:
            _reader = threading.Thread(target=_read_logs, name="js-board-writes", daemon=True)
            _reader.start()
    from . import jail

    if jail.active() is None and shim() is None:
        board.post(seat, "js cannot see the files this subagent's programs change: there is no C compiler "
                         "(cc) to build the board shim with, so only its file tools' changes are posted",
                   board.CHANGED)


def unwatch(seat: swarm.Agent | None) -> None:
    """``seat``'s run has ended: what its log holds is posted, then it is read no more."""
    with _lock:
        watched = _watched.pop(id(seat), None)
    if watched is not None:
        with contextlib.suppress(Exception):
            _take(watched, time.monotonic())
            post_changes(watched)


def noted(context: Any, path: str | os.PathLike[str], op: str = "write") -> None:
    """A file tool of ``context``'s agent is about to change ``path``: its line in the log."""
    seat = getattr(context, "seat", None)
    if seat is None or id(seat) not in _watched:
        return
    with contextlib.suppress(OSError), open(log_of(seat), "a", encoding="utf-8") as f:
        f.write(f"{op}\t{os.path.abspath(path)}\n")


def _read_logs() -> None:
    global _reader
    while True:
        time.sleep(TICK_S)
        with _lock:
            watched = list(_watched.values())
            if not watched:
                _reader = None
                return
        now = time.monotonic()
        for each in watched:
            with contextlib.suppress(Exception):
                if _take(each, now):
                    each.quiet_since = now
                elif each.pending and (now - each.quiet_since >= SETTLE_S
                                       or now - each.pending[0][2] >= BURST_MAX_S):
                    post_changes(each)


def _take(watched: _Watched, now: float) -> bool:
    """Read what the log gained since the last look; True when it gained any."""
    try:
        with open(log_of(watched.seat), "rb") as f:
            f.seek(watched.at)
            chunk = f.read()
    except OSError:
        return False
    end = chunk.rfind(b"\n") + 1
    watched.at += end
    for line in chunk[:end].decode("utf-8", "replace").splitlines():
        op, _, path = line.partition("\t")
        if path:
            watched.pending.append((op, Path(os.path.normpath(path)), now))
    return end > 0


def _skipped(path: Path) -> bool:
    home = paths.user_home()
    if not path.is_relative_to(home) and any(path == top or path.is_relative_to(top) for top in _SYSTEM):
        return True
    if path.is_relative_to(paths.var_dir()) or path.is_relative_to(paths.tmp_root()):
        return True
    if any(part in SKIP for part in path.parts) or path.suffix == ".pyc":
        return True
    return path.parent == home and path.name.startswith(_NOISE)


def _shown(path: Path) -> str:
    home = str(paths.user_home())
    text = str(path)
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def post_changes(watched: _Watched) -> None:
    """Post what ``watched``'s log gathered outside its own folder, as one line."""
    batch, watched.pending = watched.pending, []
    made: list[Path] = []
    final: dict[Path, str] = {}
    oldest = min((at for _op, _path, at in batch), default=time.monotonic())
    fresh = time.time() - (time.monotonic() - oldest) - FRESH_S
    for op, path, _at in batch:
        if _skipped(path) or any(path == own or path.is_relative_to(own) for own in watched.own + made):
            continue
        if op == "mkdir":
            if path.is_dir():
                made.append(path)
            continue
        final[path] = op
    lines = [f"made {_shown(p)}/" for p in made if not any(p != q and p.is_relative_to(q) for q in made)]
    for path, op in final.items():
        if any(path.is_relative_to(d) for d in made):
            continue
        try:
            changed = path.lstat().st_mtime >= fresh
            exists = True
        except OSError:
            changed = exists = False
        if op == "remove" and not exists:
            lines.append(f"removed {_shown(path)}")
        elif op == "write" and exists and changed:
            lines.append(f"wrote {_shown(path)}")
    # The directories it made are its own folder from now on.
    watched.own.extend(made)
    if not lines:
        return
    # The first line says it all for one change, and leads the list of several.
    if len(lines) == 1:
        body = f"outside its folder: {lines[0]}"
    else:
        more = len(lines) - LISTED
        body = "\n".join([f"{len(lines)} changes outside its folder, first: {lines[0]}", *lines[:LISTED],
                          *([f"and {more} more"] if more > 0 else [])])
    board.post(watched.seat, body, board.CHANGED)


# -- the shim ----------------------------------------------------------------------

_SOURCE = Path(__file__).with_name("board_shim.c")
_built: dict[str, Path | None] = {}


def shim() -> Path | None:
    """The board shim, built from its source with the system's C compiler
    the first time it is needed and kept by the source's hash. None when it
    cannot be built: no compiler, or a failed build."""
    source = _SOURCE.read_bytes()
    key = hashlib.sha256(source).hexdigest()[:16]
    if key in _built:
        return _built[key]
    target = paths.var_lib_dir() / "board" / f"libjsboard-{key}.so"
    if not target.is_file():
        compiler = next((found for name in ("cc", "gcc", "clang") if (found := shutil.which(name))), None)
        if compiler is None:
            _built[key] = None
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.{os.getpid()}")
        try:
            subprocess.run([compiler, "-shared", "-fPIC", "-O2", "-o", str(partial), str(_SOURCE), "-ldl"],
                           check=True, capture_output=True, timeout=60)
            os.replace(partial, target)
        except (OSError, subprocess.SubprocessError):
            partial.unlink(missing_ok=True)
            _built[key] = None
            return None
    _built[key] = target
    return target
