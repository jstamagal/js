"""What js does to its home at startup: sweep `tmp/`, and say when the home,
or a project `.js/` around the run, is in a layout js no longer reads: the
one before `etc/` and `var/`, and, for sessions, the one before one directory
per chat.

A home migrated, or whose `var/` holds records, is of the current layout
(`current_layout`), whatever else is in it: a directory of the layout before
that appears in it again (other programs still write to `~/.js/work` and
`~/.js/logs`) is removed at start when it is empty (`settle_strays`), and
named in one warning when it holds files. Only a home with a directory of the
layout before and not the current layout is of that layout
(`previous_layout`), and js does not start in it.

Nothing here moves or rewrites anything else in the home, and nothing
removes a file; `js migrate` (`js.home_migrate`) moves a home or project
`.js/` of the layout before `etc/` and `var/` into the current one, and
files what a stray directory holds.
"""

from __future__ import annotations

import contextlib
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


def old_dirs(home: Path | None = None) -> list[str]:
    """The top-level directories of the layout before `etc/` and `var/`
    (`paths.PREVIOUS_LAYOUT_DIRS`) in ``home`` (default: the home) that are
    there; `agents` and `skills` only when they are real directories, not the
    layout's links."""
    home = paths.home() if home is None else home
    return [name for name in paths.PREVIOUS_LAYOUT_DIRS
            if (home / name).is_dir() and not (home / name).is_symlink()]


# What `var/` holds that says nothing of the layout: a cache any run may
# write, and the journals of `js migrate`, read on their own.
_NOT_RECORDS = ("cache", "lib/migrate")


def _migrated(home: Path) -> bool | None:
    """How the newest `js migrate` of ``home`` itself stands: True when it
    is complete, False when it stopped part way, None when there is none or
    it was reverted."""
    from . import home_migrate

    root = home / home_migrate.JOURNAL_ROOT
    try:
        entries = sorted((entry.name for entry in os.scandir(root) if entry.is_dir()), reverse=True)
    except OSError:
        return None
    for name in entries:
        journal = home_migrate.read_journal(root / name)
        if journal is None or not journal.layer.is_home or os.path.realpath(journal.layer.root) != os.path.realpath(home):
            continue
        if journal.reverted:
            return None
        return journal.complete
    return None


def current_layout(home: Path | None = None) -> bool:
    """Whether ``home`` has the current layout: its newest migration is
    complete, or, with none, its `var/` holds a record (a file outside
    `var/cache/` and `var/lib/migrate/`). A migration that stopped part way
    leaves the home in the layout before until `js migrate` finishes it."""
    home = paths.home() if home is None else home
    migrated = _migrated(home)
    if migrated is not None:
        return migrated
    var = home / "var"
    if not var.is_dir() or var.is_symlink():
        return False
    skipped = {var / rel for rel in _NOT_RECORDS}
    for root, dirs, files in os.walk(var):
        dirs[:] = [name for name in dirs if Path(root, name) not in skipped]
        if files or any(os.path.islink(os.path.join(root, name)) for name in dirs):
            return True
    return False


def previous_layout(home: Path | None = None) -> list[str]:
    """The directories of the layout before `etc/` and `var/` in ``home``
    when the home is of that layout (`old_dirs`); none when it has the
    current one (`current_layout`), where they are strays (`settle_strays`)."""
    found = old_dirs(home)
    return [] if not found or current_layout(home) else found


def _prune(directory: Path) -> None:
    """Remove the empty directories under ``directory``, and it once it is
    empty, deepest first. Only `rmdir`: a file, and a directory a file has
    reached meanwhile, stay."""
    for root, dirs, _files in os.walk(directory, topdown=False):
        for name in dirs:
            with contextlib.suppress(OSError):
                os.rmdir(os.path.join(root, name))
    with contextlib.suppress(OSError):
        os.rmdir(directory)


def settle_strays(home: Path | None = None) -> list[str]:
    """In a home of the current layout, the directories of the layout before
    that are there again: each one that holds no file is removed; the names
    of those that hold files are returned, left as they are."""
    home = paths.home() if home is None else home
    if not current_layout(home):
        return []
    kept = []
    for name in old_dirs(home):
        _prune(home / name)
        if (home / name).is_dir() and not (home / name).is_symlink():
            kept.append(name)
    return kept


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


def note_old_layout(strays: list[str] | None = None) -> None:
    """Say on stderr, once each, that the home has sessions js no longer
    reads, that the home is in the layout before `etc/` and `var/`, that
    ``strays`` (`settle_strays`) of that layout hold files in a home of the
    current one, and that a project `.js/` around the run is in the shape
    before `etc/` and `lib/`."""
    if has_old_layout():
        msgs.warn(msgs.HOME_OLD_LAYOUT, home=paths.home())
    found = previous_layout()
    if found:
        msgs.warn(msgs.HOME_PREVIOUS_LAYOUT, home=paths.home(), dirs=", ".join(found))
    if strays:
        msgs.warn(msgs.HOME_STRAY_DIRS, dirs=", ".join(str(paths.home() / name) for name in strays),
                  what="a directory" if len(strays) == 1 else "directories")
    for link, target in elsewhere_links():
        msgs.warn(msgs.HOME_LINK_ELSEWHERE, link=link, target=target, layout=paths.home() / dict(paths.LAYER_LINKS)[link.name])
    for layer in paths.old_shape_layers():
        msgs.warn(msgs.PROJECT_OLD_SHAPE, layer=layer, project=layer.parent)
