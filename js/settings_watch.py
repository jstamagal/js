"""The REPL re-reads its settings files when one changes (`SettingsWatch`).

Every settings file a run reads (`js.config.config_files`) is watched by
its size, its change time and its inode. When one changes, every file is
read again; a file js cannot use is named in one line and the settings stay
as they were until it is fixed. Otherwise the layers are collected again
the way a start collects them (env and --extra still on top), and each
setting and /fset entry that came out different from the last collection is
what changed: the REPL takes those, and only those, into its live state
(`js.repl_settings_commands.apply_reload`). A setting the files did not
change keeps its live value, a `/set` of this session included.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import fset, messages as msgs, setting_layers, settings as _s, settings_file

# Seconds between two looks at the files.
POLL_S = 1.0

_MISSING = object()


@dataclass
class Reload:
    """What one change of the settings files brings: ``error``, the one line
    naming why nothing is taken; else the settings whose value changed with
    ``settings`` holding their new values, and the /fset entries that
    changed, None for one no file sets now; ``unknown``, a line for each name
    in the files that js does not have; ``layers``, what each layer sets of the
    route now."""

    error: str | None = None
    keys: list[str] = field(default_factory=list)
    settings: dict = field(default_factory=dict)
    entries: dict[str, str | None] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    layers: list[setting_layers.RouteLayer] = field(default_factory=list)


def _stamp(path: Path) -> tuple | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


class SettingsWatch:
    """The settings files among ``paths``, the config files of a run, and
    what the whole list gave when it was last collected."""

    def __init__(self, paths: list[Path]) -> None:
        self.paths = list(paths)
        self.watched = [path for path in self.paths if settings_file.is_settings_file(path)]
        self._stamps = self._now()
        self._settings, self._entries = self._collect()

    def _now(self) -> dict[Path, tuple | None]:
        return {path: _stamp(path) for path in self.watched}

    def _collect(self, layers: list[setting_layers.RouteLayer] | None = None) -> tuple[dict, dict[str, str]]:
        """What the files give now."""
        with setting_layers.aside():
            return setting_layers.collect_again(self.paths, layers), fset.overrides()

    def saw_own_write(self) -> None:
        """js wrote a settings file itself (`/save`): what is in the files now
        is what the session already has."""
        self._stamps = self._now()
        self._settings, self._entries = self._collect()

    def check(self) -> Reload | None:
        """What changed since the last look; None when no file did."""
        now = self._now()
        if now == self._stamps:
            return None
        self._stamps = now
        unknown: list[str] = []
        for path in self.watched:
            try:
                unknown += settings_file.read(path).unknown
            except settings_file.SettingsFileError as exc:
                return Reload(error=msgs.SETTINGS_FILE_KEPT.said(error=str(exc)))
        layers: list[setting_layers.RouteLayer] = []
        try:
            found, entries = self._collect(layers)
        except (FileNotFoundError, ValueError) as exc:
            return Reload(error=msgs.SETTINGS_FILE_KEPT.said(error=str(exc)))
        keys = [spec.key for spec in _s.REGISTRY
                if found.get(spec.key, _MISSING) != self._settings.get(spec.key, _MISSING)]
        names = {name: entries.get(name) for name in set(entries) | set(self._entries)
                 if entries.get(name) != self._entries.get(name)}
        self._settings, self._entries = found, entries
        return Reload(keys=keys, settings=found, entries=names, unknown=unknown, layers=layers)
