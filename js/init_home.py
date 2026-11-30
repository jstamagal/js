"""`js init` in a js home: the directories of the layout
(`paths.layout_dirs`), the `agents` and `skills` links (`paths.LAYER_LINKS`)
and an empty `jsrc`, each only where nothing is there.

The stock setup is read from the shipped `defaults/` and is not copied into
the home: a file the operator puts in the home replaces the shipped file of
the same relative path.

Three forms:
- plain: makes what is missing and replaces nothing.
- `backup`: `mv <home> <home>-YYYY-MM-DD` (`-2`, `-3`, ... for a second the
  same day), then makes a new home as plain does. Sessions, logs, logins
  and the rest stay in the renamed home.
- `archive`: `backup`, then `tar czvf <home>-YYYY-MM-DD.tar.gz` of the
  renamed home, beside the home or in a directory named, and the renamed
  home removed when the person at the terminal answers yes. When tar
  fails nothing is asked and the renamed home stays.

Something other than a directory where the layout has one, and anything at
`jsrc`, is left alone in every form. No form runs git.
"""

from __future__ import annotations

import datetime
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import home as home_mod, messages as msgs, oslock, paths, session_store


@dataclass
class Laid:
    """What `lay` made in a home and what it found there, by path relative to it."""

    made_files: list[str] = field(default_factory=list)
    made_dirs: list[str] = field(default_factory=list)
    made_links: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)


def lay(home: Path) -> Laid:
    """Make the layout's directories, its two links and an empty `jsrc` in
    ``home`` where nothing is there yet."""
    laid = Laid()
    for directory in paths.layout_dirs():
        if not directory.is_relative_to(home):
            continue
        rel = str(directory.relative_to(home)) + "/"
        try:
            directory.mkdir(parents=True)
        except FileExistsError:
            laid.kept.append(rel)
            continue
        laid.made_dirs.append(rel)
    laid.made_links = paths.make_layer_links(home)
    laid.kept += [name for name, _target in paths.LAYER_LINKS if name not in laid.made_links]
    try:
        with open(home / "jsrc", "x", encoding="utf-8"):
            pass
    except FileExistsError:
        laid.kept.append("jsrc")
    else:
        laid.made_files.append("jsrc")
    return laid


def backup_name(home: Path, tarballs: Path | None = None, today: datetime.date | None = None) -> Path:
    """`<home>-YYYY-MM-DD`, or with `-2`, `-3`, ... the first that is free
    beside the home and, as a `.tar.gz`, in ``tarballs`` (default: beside
    the home)."""
    stamp = (today or datetime.date.today()).isoformat()
    candidate = home.with_name(f"{home.name}-{stamp}")
    number = 1
    while any(path.exists() or path.is_symlink()
              for path in (candidate, tarball_name(candidate, tarballs or home.parent))):
        number += 1
        candidate = home.with_name(f"{home.name}-{stamp}-{number}")
    return candidate


def tarball_name(moved: Path, directory: Path) -> Path:
    """The tarball of the moved home ``moved`` in ``directory``."""
    return directory / f"{moved.name}.tar.gz"


def in_use(home: Path) -> str | None:
    """What keeps ``home`` from being moved, or None: a chat in it a process
    holds (`oslock.locked`, a swarm member waiting on its bus included), or
    another process with a file under it open (a js of the layout before,
    which holds no lock). Asked under the home's exclusive hold, so no chat
    starts while it is asked and the home is moved."""
    # A home of the layout before var/ keeps its chats in sessions/.
    for root in (home / "var" / "sessions", home / "sessions"):
        for session in session_store.chats(root=root):
            if oslock.locked(session_store.chat_of(session)):
                return msgs.INIT_HOME_CHAT_HELD.text(chat=session_store.chat_of(session))
    others = oslock.processes_in(home)
    return msgs.INIT_HOME_OPEN_BY.text(pids=", ".join(str(pid) for pid in others)) if others else None


def _made(laid: Laid) -> str:
    """What `lay` made, by name for files and by count for directories and links."""
    dirs, links = len(laid.made_dirs), len(laid.made_links)
    parts = [*laid.made_files, *([(msgs.COUNT_DIRECTORY if dirs == 1 else msgs.COUNT_DIRECTORIES).words(number=dirs)]
                                 if dirs else []), *([msgs.plural(links, "link")] if links else [])]
    return " and ".join(parts)


def _say(home: Path, laid: Laid) -> None:
    made = _made(laid)
    if not made:
        msgs.say(msgs.INIT_HOME_NOTHING_MADE, home=home, kept=msgs.plural(len(laid.kept), "path"))
    elif laid.kept:
        msgs.say(msgs.INIT_HOME_MADE_REST_THERE, made=made, home=home, kept=msgs.plural(len(laid.kept), "path"))
    else:
        msgs.say(msgs.INIT_HOME_MADE, made=made, home=home)


def _archive_dir_problem(directory: Path, home: Path) -> str | None:
    """Why the tarball cannot go in ``directory``; None when it can."""
    if not directory.is_dir():
        return msgs.INIT_HOME_ARCHIVE_DIR_MISSING.text(directory=directory)
    if not os.access(directory, os.W_OK | os.X_OK):
        return msgs.INIT_HOME_ARCHIVE_DIR_READ_ONLY.text(directory=directory)
    if directory.resolve().is_relative_to(home.resolve()):
        return msgs.INIT_HOME_ARCHIVE_DIR_IN_HOME.text(directory=directory)
    return None


def _delete_agreed(moved: Path) -> bool:
    """Whether the person at the terminal answers y or yes to deleting
    ``moved``. No terminal, end of input, Ctrl-C or any other answer is no."""
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(msgs.INIT_HOME_DELETE_ASK.words(path=moved))
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return False
    return answer.strip().lower() in ("y", "yes")

def run(home: Path, *, backup: bool = False, archive: Path | None = None) -> int:
    """`js init`, `js init -b`, or with ``archive`` naming the directory the
    tarball goes in, `js init -a [DIR]`, in the home ``home``."""
    if archive is not None and (problem := _archive_dir_problem(archive, home)) is not None:
        msgs.warn(msgs.FAILED, error=problem)
        return 2
    backup = backup or archive is not None
    if not backup and home_mod.previous_layout(home):
        # Laying the skeleton into it would leave it half in each layout.
        msgs.warn(msgs.INIT_HOME_PREVIOUS_LAYOUT, home=home)
        return 1
    moved = None
    had_schedule_logs = False
    try:
        if backup:
            # This process's own hold on the home would follow it into the rename.
            oslock.release_home(home)
            moved = backup_name(home, archive)
            # A scheduled job appends to a log here; without the directory its line fails.
            had_schedule_logs = paths.schedule_logs_dir(home).is_dir()
            os.rename(home, moved)
            msgs.say(msgs.INIT_HOME_MOVED, home=home, moved=moved)
            home.mkdir(exist_ok=True)
        laid = lay(home)
        if had_schedule_logs:
            paths.schedule_logs_dir(home).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        msgs.warn(msgs.FAILED, error=exc)
        return 1
    _say(home, laid)
    if archive is None or moved is None:
        return 0
    tarball = tarball_name(moved, archive)
    sys.stdout.flush()   # tar writes its listing straight to the same stream
    try:
        subprocess.run(["tar", "czvf", str(tarball), "-C", str(moved.parent), moved.name], check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        msgs.warn(msgs.INIT_HOME_ARCHIVE_FAILED, path=tarball, error=exc, moved=moved)
        return 1
    msgs.say(msgs.INIT_HOME_ARCHIVED, path=tarball)
    if not _delete_agreed(moved):
        msgs.say(msgs.INIT_HOME_KEPT, moved=moved)
        return 0
    try:
        shutil.rmtree(moved)
    except OSError as exc:
        msgs.warn(msgs.INIT_HOME_REMOVE_FAILED, moved=moved, error=exc)
        return 1
    return 0
