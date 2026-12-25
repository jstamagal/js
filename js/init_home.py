"""Plain form replaces nothing; backup and archive move the old home aside first."""

from __future__ import annotations

import datetime
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from . import home as home_mod, messages as msgs, paths, settings_file


@dataclass
class Laid:
    made_files: list[str] = field(default_factory=list)
    made_dirs: list[str] = field(default_factory=list)
    made_links: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)


def make_file(path: Path, text: str) -> bool:
    try:
        with open(path, "x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        return False
    return True


def lay(home: Path) -> Laid:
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
    for name, text in ((settings_file.FILE_NAME, settings_file.new_file_text()), ("jsrc", "")):
        (laid.made_files if make_file(home / name, text) else laid.kept).append(name)
    return laid


def backup_name(home: Path, tarballs: Path | None = None) -> Path:
    stamp = datetime.date.today().isoformat()
    candidate = home.with_name(f"{home.name}-{stamp}")
    number = 1
    while any(map(os.path.lexists, (candidate, tarball_name(candidate, tarballs or home.parent)))):
        number += 1
        candidate = home.with_name(f"{home.name}-{stamp}-{number}")
    return candidate


def tarball_name(moved: Path, directory: Path) -> Path:
    return directory / f"{moved.name}.tar.gz"


def _made(laid: Laid) -> str:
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
    if not directory.is_dir():
        return msgs.INIT_HOME_ARCHIVE_DIR_MISSING.text(directory=directory)
    if not os.access(directory, os.W_OK | os.X_OK):
        return msgs.INIT_HOME_ARCHIVE_DIR_READ_ONLY.text(directory=directory)
    if directory.resolve().is_relative_to(home.resolve()):
        return msgs.INIT_HOME_ARCHIVE_DIR_IN_HOME.text(directory=directory)
    return None


def _delete_agreed(moved: Path) -> bool:
    if not sys.stdin.isatty():
        return False
    try:
        answer = input(msgs.INIT_HOME_DELETE_ASK.words(path=moved))
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return False
    return answer.strip().lower() in ("y", "yes")


def run(home: Path, *, backup: bool = False, archive: Path | None = None) -> int:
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
            moved = backup_name(home, archive)
            # A scheduled job's cron line appends to a log here, and fails without the directory.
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
