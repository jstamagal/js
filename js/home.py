"""What js does to its home at startup: sweep `tmp/`, and say when the home,
or a project `.js/` around the run, is in a layout js no longer reads: the
one before `etc/` and `var/`, and, for sessions, the one before one directory
per chat.

Nothing here moves, renames or rewrites anything else in the home;
`js migrate` (`js.home_migrate`) moves a home or project `.js/` of the layout
before `etc/` and `var/` into the current one.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from pathlib import Path

from . import messages as msgs, paths, settings as _settings

# `tmp/` entries untouched for this long are removed at startup.
TMP_MAX_AGE_SECONDS = _settings.default_value("TMP_AGE_MAX")


def sweep_tmp(now: float | None = None, *, settings: dict | None = None) -> list[Path]:
    """Remove top-level `tmp/` entries not modified for TMP_AGE_MAX seconds."""
    root = paths.tmp_root()
    cutoff = (time.time() if now is None else now) - float(_settings.live_value("TMP_AGE_MAX", settings))
    removed: list[Path] = []
    try:
        entries = list(os.scandir(root))
    except OSError:
        return removed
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
        removed.append(Path(entry.path))
    return removed


def has_old_layout() -> bool:
    """Whether the sessions directory holds a session file of the old layout:
    a `.jsonl` directly in one of its directories (`var/sessions/<project>/<id>.jsonl`)."""
    try:
        folders = [entry for entry in os.scandir(paths.sessions_root()) if entry.is_dir(follow_symlinks=False)]
    except OSError:
        return False
    for folder in folders:
        try:
            with os.scandir(folder.path) as entries:
                if any(entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False) for entry in entries):
                    return True
        except OSError:
            continue
    return False


def previous_layout(home: Path | None = None) -> list[str]:
    """The top-level directories of the layout before `etc/` and `var/`
    (`paths.PREVIOUS_LAYOUT_DIRS`) in ``home`` (default: the home) that are
    there; `agents` and `skills` only when they are real directories, not the
    layout's links."""
    home = paths.home() if home is None else home
    return [name for name in paths.PREVIOUS_LAYOUT_DIRS
            if (home / name).is_dir() and not (home / name).is_symlink()]


def elsewhere_links() -> list[tuple[Path, str]]:
    """The home's `agents` and `skills` links that lead somewhere other than
    the directory the layout reads (`paths.LAYER_LINKS`): (link, its target)."""
    home = paths.home()
    found = []
    for name, target in paths.LAYER_LINKS:
        link = home / name
        if link.is_symlink() and os.path.realpath(link) != os.path.realpath(home / target):
            found.append((link, os.readlink(link)))
    return found


def note_old_layout() -> None:
    """Say on stderr, once each, that the home has sessions js no longer
    reads, that the home is in the layout before `etc/` and `var/`, and that a
    project `.js/` around the run is in the shape before `etc/` and `lib/`."""
    if has_old_layout():
        msgs.warn(msgs.HOME_OLD_LAYOUT, home=paths.home())
    found = previous_layout()
    if found:
        msgs.warn(msgs.HOME_PREVIOUS_LAYOUT, home=paths.home(), dirs=", ".join(found))
    for link, target in elsewhere_links():
        msgs.warn(msgs.HOME_LINK_ELSEWHERE, link=link, target=target, layout=paths.home() / dict(paths.LAYER_LINKS)[link.name])
    for layer in paths.old_shape_layers():
        msgs.warn(msgs.PROJECT_OLD_SHAPE, layer=layer, project=layer.parent)
