"""The files a worker changes, posted to its board: those outside its own
places for its parent, those in them for the board alone.

Every program a worker's tools start (its shell commands, its terminal
sessions, its kernel, and whatever those run in turn) carries js's board
shim (`board_shim.c`, preloaded with LD_PRELOAD by `board.tool_env`). The
shim adds a line to the worker's own log, ``ROOT/<seat>/writes``, for each
file the program opens for writing, creates, renames onto or removes, and
each directory it makes: `sed -i`'s rename, a Python `open`, a shell
redirect, a `cp`, `rm` or `mkdir`. The worker's file tools add theirs to the
same log (`noted`, from `ToolContext.snapshot`). One thread of js reads the
logs while any worker runs and posts them a burst at a time (`post_changes`).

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

A worker's own places are its working directory (unless that is the home
directory or /) with the git repository or worktree that holds it, every js
workspace, the trash, uv's tools and Pythons, every directory it made and
every git worktree or clone it added (git's post-checkout hook,
`js.board_hook`). What it made or added is kept in its chat
(`paths.OWN_FOLDERS_FILE`), so a run that resumes the chat has it too; a
directory it makes in js's own configuration stays the owner's. A change
outside its own places is handed to the agent it reports to when the worker is
board-style (SUBAGENT_BOARD_LIVE), and kept on its board otherwise; a change in
them is telemetry, for the board alone. Caches, build output, `.git` (git's own
lines come from its hooks), /tmp and js's var files are not posted at all.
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

from . import board, paths, session_store, swarm
from .board_hook import OWN, WRITES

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
_SYSTEM = ("/dev", "/proc", "/sys", "/run", "/tmp", "/var/tmp")


@dataclass
class _Watched:
    seat: swarm.Agent
    own: list[Path]
    # Where the folders it makes are kept for a later run of its chat; None for a chat not saved.
    kept: Path | None = None
    at: int = 0
    # Keep mkdir and ownership separate from the last file operation on the same path.
    pending: dict[tuple[str, str], str] = field(default_factory=dict)
    oldest: float = 0.0
    quiet_since: float = 0.0


_lock = threading.Lock()
_watched: dict[int, _Watched] = {}
_reader: threading.Thread | None = None


def log_of(seat: swarm.Agent) -> Path:
    return seat.room.root / seat.name / WRITES


def own_folders(context: Any) -> list[Path]:
    """A worker's own places from the start: its working directory unless
    that is the home directory or /, with the git repository or worktree that
    holds it; every js workspace (``home/`` of the js home); the trash; uv's
    tools and Pythons; and the folders earlier runs of its chat made or added
    (`kept_in`)."""
    own = []
    home = paths.user_home().resolve()
    cwd = Path(getattr(context, "cwd", "") or "/").resolve()
    if cwd not in (Path("/"), home):
        own.append(cwd)
        # The repository or worktree it works in: its build output and caches at the top are its own.
        top = next((d for d in (cwd, *cwd.parents) if d in (Path("/"), home) or (d / ".git").exists()), None)
        if top is not None and top not in (Path("/"), home, cwd):
            own.append(top)
    share = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    own += [paths.work_dir().resolve(), share / "Trash", share / "uv"]
    kept = kept_in(context)
    if kept is not None:
        with contextlib.suppress(OSError):
            own.extend(Path(line) for line in kept.read_text(encoding="utf-8").splitlines() if line.startswith("/"))
    return list(dict.fromkeys(own))


def _may_own(path: str, js_home: str, work: str) -> bool:
    """Whether a folder a worker makes or adds becomes its own: anywhere but
    js's own configuration (its agents, jsrc, settings), where what it does
    stays the owner's business."""
    return not _within(path, (js_home,)) or _within(path, (work,))


def _within(path: str, folders: list[str] | tuple[str, ...]) -> bool:
    for folder in folders:
        if folder in ("/", "//"):
            if path.startswith(folder) and not path.startswith(folder + "/"):
                return True
        elif path == folder or path.startswith(folder + "/"):
            return True
    return False


def kept_in(context: Any) -> Path | None:
    """The file in ``context``'s chat that keeps the folders its runs made
    or added; None for a run that saves no chat."""
    session = getattr(getattr(context, "config", None), "session_file", None)
    if not session or Path(session) == Path(os.devnull):
        return None
    return session_store.chat_of(Path(session)) / paths.OWN_FOLDERS_FILE


def prepare() -> None:
    """Build the shim `watch` needs, which runs the compiler the first time."""
    from . import jail

    if jail.active() is None:
        shim()


def watch(seat: swarm.Agent, context: Any) -> None:
    """Post the changes ``seat``'s programs and tools make outside its own folder."""
    global _reader
    log = log_of(seat)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.touch()
    with _lock:
        _watched[id(seat)] = _Watched(seat, own_folders(context), kept_in(context))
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
                                       or now - each.oldest >= BURST_MAX_S):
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
            if not watched.pending:
                watched.oldest = now
            kind = op if op in (OWN, "mkdir") else "file"
            watched.pending[kind, os.path.normpath(path)] = op
    return end > 0


def _skipped(path: str, home: str, private: tuple[str, str]) -> bool:
    if not _within(path, (home,)) and _within(path, _SYSTEM):
        return True
    if _within(path, private) or not SKIP.isdisjoint(path.split("/")):
        return True
    parent, _, name = path.rpartition("/")
    if name.endswith(".pyc") and name != ".pyc":
        return True
    return (parent or "/") == home and name.startswith(_NOISE)


def _shown(path: str, home: str) -> str:
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


def post_changes(watched: _Watched) -> None:
    """Post what ``watched``'s log gathered: the changes outside its own
    places as one line handed to the agent it reports to, the changes in them
    as one line for the board alone."""
    batch, watched.pending = watched.pending, {}
    if not batch:
        return
    fresh = time.time() - (time.monotonic() - watched.oldest) - FRESH_S
    home = str(paths.user_home())
    js_home, work = str(paths.home()), str(paths.work_dir())
    private = (str(paths.var_dir()), str(paths.tmp_root()))
    own = [str(p) for p in watched.own]
    # A git worktree or clone it added (`js.board_hook`) is its own from the start of the burst.
    added = [path for kind, path in batch
             if kind == OWN and not _within(path, own) and _may_own(path, js_home, work)]
    own.extend(added)
    # The directories it made, first made first.
    made: list[str] = []
    gained: list[str] = []
    mine_lines, foreign_lines = [], []
    final: list[tuple[str, str]] = []
    for (kind, path), op in batch.items():
        if kind == OWN or _skipped(path, home, private):
            continue
        if kind == "mkdir":
            if not _within(path, made) and os.path.isdir(path):
                made.append(path)
                mine = _within(path, own)
                if not mine and _may_own(path, js_home, work):
                    gained.append(path)
                    mine = True
                (mine_lines if mine else foreign_lines).append(f"made {_shown(path, home)}/")
            continue
        final.append((path, op))
    own.extend(gained)
    gained.extend(added)
    for path, op in final:
        if _within(path, made):
            continue
        try:
            changed = os.lstat(path).st_mtime >= fresh
            exists = True
        except OSError:
            changed = exists = False
        if op == "remove" and not exists:
            line = f"removed {_shown(path, home)}"
        elif op == "write" and exists and changed:
            line = f"wrote {_shown(path, home)}"
        else:
            continue
        (mine_lines if _within(path, own) else foreign_lines).append(line)
    # What it made or added is its own from now on, in this run and every later run of its chat.
    watched.own.extend(map(Path, gained))
    if gained and watched.kept is not None and watched.kept.parent.is_dir():
        with contextlib.suppress(OSError), open(watched.kept, "a", encoding="utf-8") as f:
            f.writelines(f"{p}\n" for p in gained)
    if foreign_lines:
        board.post(watched.seat, _said(foreign_lines, OUTSIDE), board.CHANGED)
    if mine_lines:
        board.post(watched.seat, _said(mine_lines, INSIDE), board.CHANGED, deliver=False)


# How a changed line says where the changes were.
OUTSIDE = "outside its folder"
INSIDE = "in its own places"


def _said(lines: list[str], where: str) -> str:
    """The first line says it all for one change, and leads the list of several."""
    if len(lines) == 1:
        return f"{where}: {lines[0]}"
    more = len(lines) - LISTED
    return "\n".join([f"{len(lines)} changes {where}, first: {lines[0]}", *lines[:LISTED],
                      *([f"and {more} more"] if more > 0 else [])])


# -- the shim ----------------------------------------------------------------------

_SOURCE = Path(__file__).with_name("board_shim.c")
_built: dict[str, Path | None] = {}
_building = threading.Lock()


def shim() -> Path | None:
    """The board shim, built from its source with the system's C compiler
    the first time it is needed and kept by the source's hash. None when it
    cannot be built: no compiler, or a failed build."""
    with _building:
        return _shim()


def _shim() -> Path | None:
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
