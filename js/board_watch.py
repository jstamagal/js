"""The files a worker changes, read from the log its LD_PRELOAD shim writes. inotify sees a change
but not who made it, fanotify needs root to say who, and ptrace stops sudo and every setuid program.
The shim misses direct syscalls, static binaries, mkstemp, remove(3) and programs given a fresh
environment."""

from __future__ import annotations

import contextlib
import functools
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
from .board_hook import OWN, WRITES, shown

TICK_S = 0.5
SETTLE_S = 1.5
BURST_MAX_S = 10.0
# A file noted as written that last changed before this was opened for
# writing and left as it was (a read-write open): not a change.
FRESH_S = 30.0
LISTED = 8

# Changes under folders of these names go unposted; git's commits and pushes come from
# js.board_hook.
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
    own: list[str]
    # Where the folders it makes are kept for a later run of its chat; None for a chat not saved.
    kept: Path | None = None
    at: int = 0
    # Keep mkdir and ownership separate from the last file operation on the same path.
    pending: dict[tuple[str, str], str] = field(default_factory=dict)
    oldest: float = 0.0
    quiet_since: float = 0.0
    log: str = field(init=False)

    def __post_init__(self) -> None:
        self.log = str(log_of(self.seat))


_lock = threading.Lock()
_watched: dict[int, _Watched] = {}
_reader: threading.Thread | None = None


def log_of(seat: swarm.Agent) -> Path:
    return seat.room.root / seat.name / WRITES


def own_folders(context: Any) -> list[str]:
    own = []
    home = os.path.realpath(paths.user_home())
    cwd = os.path.realpath(getattr(context, "cwd", "") or "/")
    if cwd not in ("/", home):
        own.append(cwd)
        # The repository or worktree it works in: its build output and caches at the top are its own.
        top = cwd
        while top not in ("/", home) and not os.path.exists(f"{top}/.git"):
            top = os.path.dirname(top)
        if top not in ("/", home):
            own.append(top)
    share = os.path.normpath(os.environ.get("XDG_DATA_HOME") or f"{home}/.local/share")
    own += [os.path.realpath(paths.work_dir()), f"{share}/Trash", f"{share}/uv"]
    kept = kept_in(context)
    if kept is not None:
        with contextlib.suppress(OSError):
            own.extend(line for line in kept.read_text(encoding="utf-8").splitlines() if line.startswith("/"))
    return list(dict.fromkeys(own))


def _may_own(path: str, js_home: str, work: str) -> bool:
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
    session = getattr(getattr(context, "config", None), "session_file", None)
    if not session or str(session) == os.devnull:
        return None
    return session_store.chat_of(Path(session)) / paths.OWN_FOLDERS_FILE


def prepare() -> None:
    """Build the shim `watch` needs, which runs the compiler the first time."""
    from . import jail

    if jail.active() is None:
        shim()


def watch(seat: swarm.Agent, context: Any) -> None:
    global _reader
    log_of(seat).touch()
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
    with _lock:
        watched = _watched.pop(id(seat), None)
    if watched is not None:
        with contextlib.suppress(Exception):
            _take(watched, time.monotonic())
            post_changes(watched)


def noted(context: Any, path: str | os.PathLike[str], op: str = "write") -> None:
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
    lines, watched.at = board.grown(watched.log, watched.at)
    for line in lines.splitlines():
        op, _, path = line.decode("utf-8", "replace").partition("\t")
        if path:
            if not watched.pending:
                watched.oldest = now
            kind = op if op in (OWN, "mkdir") else "file"
            watched.pending[kind, os.path.normpath(path)] = op
    return bool(lines)


def _skipped(path: str, home: str, private: tuple[str, str]) -> bool:
    if not _within(path, (home,)) and _within(path, _SYSTEM):
        return True
    if _within(path, private) or not SKIP.isdisjoint(path.split("/")):
        return True
    parent, _, name = path.rpartition("/")
    if name.endswith(".pyc") and name != ".pyc":
        return True
    return (parent or "/") == home and name.startswith(_NOISE)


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
    own = [str(folder) for folder in watched.own]
    # A git worktree or clone it added (`js.board_hook`) is its own from the start of the burst.
    added = [path for kind, path in batch
             if kind == OWN and not _within(path, own) and _may_own(path, js_home, work)]
    own.extend(added)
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
                (mine_lines if mine else foreign_lines).append(f"made {shown(path, home)}/")
            continue
        final.append((path, op))
    own.extend(gained)
    gained.extend(added)
    for path, op in final:
        if _within(path, made):
            continue
        try:
            changed = os.lstat(path).st_ctime >= fresh  # a moved file keeps its mtime
            exists = True
        except OSError:
            changed = exists = False
        if op == "remove" and not exists:
            line = f"removed {shown(path, home)}"
        elif op == "write" and exists and changed:
            line = f"wrote {shown(path, home)}"
        else:
            continue
        (mine_lines if _within(path, own) else foreign_lines).append(line)
    # What it made or added is its own from now on, in this run and every later run of its chat.
    watched.own.extend(gained)
    if gained and watched.kept is not None and watched.kept.parent.is_dir():
        with contextlib.suppress(OSError), open(watched.kept, "a", encoding="utf-8") as f:
            f.writelines(f"{p}\n" for p in gained)
    if foreign_lines:
        board.post(watched.seat, _said(foreign_lines, OUTSIDE), board.CHANGED)
    if mine_lines:
        board.post(watched.seat, _said(mine_lines, INSIDE), board.CHANGED, deliver=False)


OUTSIDE = "outside its folder"
INSIDE = "in its own places"


def _said(lines: list[str], where: str) -> str:
    if len(lines) == 1:
        return f"{where}: {lines[0]}"
    more = len(lines) - LISTED
    return "\n".join([f"{len(lines)} changes {where}, first: {lines[0]}", *lines[:LISTED],
                      *([f"and {more} more"] if more > 0 else [])])


# -- the shim ----------------------------------------------------------------------

_SOURCE = Path(__file__).with_name("board_shim.c")
_building = threading.Lock()


def shim() -> Path | None:
    """The board shim, built from its source with the system's C compiler
    the first time it is needed and kept by the source's hash. None when it
    cannot be built: no compiler, or a failed build."""
    with _building:
        return _built()


@functools.cache
def _built() -> Path | None:
    key = hashlib.sha256(_SOURCE.read_bytes()).hexdigest()[:16]
    target = paths.var_lib_dir() / "board" / f"libjsboard-{key}.so"
    if not target.is_file():
        compiler = next((found for name in ("cc", "gcc", "clang") if (found := shutil.which(name))), None)
        if compiler is None:
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f".{target.name}.{os.getpid()}")
        try:
            subprocess.run([compiler, "-shared", "-fPIC", "-O2", "-o", str(partial), str(_SOURCE), "-ldl"],
                           check=True, capture_output=True, timeout=60)
            os.replace(partial, target)
        except (OSError, subprocess.SubprocessError):
            partial.unlink(missing_ok=True)
            return None
    return target
