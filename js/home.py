"""sweep_tmp deletes old tmp/ files too; nothing else here removes files."""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import time
from pathlib import Path

from . import messages as msgs, paths, settings as _settings


def sweep_tmp() -> None:
    root = paths.tmp_root()
    cutoff = time.time() - float(_settings.live_value("TMP_AGE_MAX"))
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        try:
            info = entry.stat(follow_symlinks=False)
            if info.st_mtime >= cutoff:
                continue
            if stat.S_ISDIR(info.st_mode):
                shutil.rmtree(entry.path)
            else:
                os.unlink(entry.path)
        except OSError:
            continue


def old_dirs(home: Path) -> list[str]:
    """The top-level directories of the layout before `etc/` and `var/`
    (`paths.PREVIOUS_LAYOUT_DIRS`) in ``home`` that are there; `agents` and
    `skills` only when they are real directories, not the layout's links."""
    return [name for name in paths.PREVIOUS_LAYOUT_DIRS
            if (home / name).is_dir() and not (home / name).is_symlink()]


def current_layout(home: Path) -> bool:
    """Whether ``home`` has the current layout: its `var/` holds a record (a
    file outside `var/cache/`, which any run may write)."""
    var = home / "var"
    if not var.is_dir() or var.is_symlink():
        return False
    for root, dirs, files in os.walk(var):
        if root == str(var):
            dirs[:] = [name for name in dirs if name != "cache"]
        if files or any(os.path.islink(os.path.join(root, name)) for name in dirs):
            return True
    return False


def previous_layout(home: Path | None = None) -> list[str]:
    home = paths.home() if home is None else home
    found = old_dirs(home)
    return [] if not found or current_layout(home) else found


def _prune(directory: Path) -> None:
    """Uses only rmdir, so a file, and a directory a file has reached meanwhile, stay."""
    for root, dirs, _files in os.walk(directory, topdown=False):
        for name in dirs:
            with contextlib.suppress(OSError):
                os.rmdir(os.path.join(root, name))
    with contextlib.suppress(OSError):
        os.rmdir(directory)


def settle_strays() -> list[str]:
    home = paths.home()
    found = old_dirs(home)
    if not found or not current_layout(home):
        return []
    for name in found:
        _prune(home / name)
    return old_dirs(home)


def elsewhere_links() -> list[tuple[Path, str]]:
    home = paths.home()
    found = []
    for name, target in paths.LAYER_LINKS:
        link = home / name
        if link.is_symlink() and os.path.realpath(link) != os.path.realpath(home / target):
            found.append((link, os.readlink(link)))
    return found


def note_old_layout(strays: list[str] | None = None) -> None:
    found = previous_layout()
    if found:
        msgs.warn(msgs.HOME_PREVIOUS_LAYOUT, home=paths.home(), dirs=", ".join(found))
    if strays:
        msgs.warn(msgs.HOME_STRAY_DIRS, dirs=", ".join(str(paths.home() / name) for name in strays),
                  what="a directory" if len(strays) == 1 else "directories")
    for link, target in elsewhere_links():
        msgs.warn(msgs.HOME_LINK_ELSEWHERE, link=link, target=target, layout=paths.home() / dict(paths.LAYER_LINKS)[link.name])
    for layer in paths.old_shape_layers():
        msgs.warn(msgs.PROJECT_OLD_SHAPE, layer=layer)
