"""What js does to its home at startup: sweep `cache/tmp`, and say when the
home holds sessions in the layout js used before one directory per chat.

Nothing here moves, renames or rewrites anything else in the home.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from pathlib import Path

from . import messages as msgs, paths, settings as _settings

# `cache/tmp` entries untouched for this long are removed at startup.
TMP_MAX_AGE_SECONDS = _settings.default_value("TMP_AGE_MAX")


def sweep_tmp(now: float | None = None, *, settings: dict | None = None) -> list[Path]:
    """Remove top-level `cache/tmp` entries not modified for TMP_AGE_MAX seconds."""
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
    a `.jsonl` directly in one of its directories (`sessions/<project>/<id>.jsonl`)."""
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


def note_old_layout() -> None:
    """Say once, on stderr, that the home has sessions js no longer reads."""
    if has_old_layout():
        msgs.warn(msgs.HOME_OLD_LAYOUT, home=paths.home())
