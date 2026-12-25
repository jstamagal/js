"""Only settings the files changed reach the REPL; the rest keep their live value."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from . import fset, messages as msgs, routing, setting_layers, settings as _s, settings_file

POLL_S = 1.0

_MISSING = object()


@dataclass
class Reload:
    """What one change of the settings files brings: ``error``, the one line
    naming why nothing is taken; else the settings whose value changed with
    ``settings`` holding their new values, and the /fset entries that
    changed, None for one no file sets now; ``unknown``, a line for each name
    in the files that js does not have; ``asks``, what the files ask of the
    route now."""

    error: str | None = None
    keys: list[str] = field(default_factory=list)
    settings: dict = field(default_factory=dict)
    entries: dict[str, str | None] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)
    asks: list[routing.Ask] = field(default_factory=list)


def _stamp(path: Path) -> tuple | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


class SettingsWatch:
    def __init__(self, paths: list[Path]) -> None:
        self.paths = list(paths)
        self.watched = [path for path in self.paths if settings_file.is_settings_file(path)]
        self._stamps = self._now()
        self._settings, self._entries = self._collect()

    def _now(self) -> dict[Path, tuple | None]:
        return {path: _stamp(path) for path in self.watched}

    def _collect(self, asks: list[routing.Ask] | None = None) -> tuple[dict, dict[str, str]]:
        with setting_layers.aside():
            return setting_layers.collect_again(self.paths, asks), fset.overrides()

    def saw_own_write(self) -> None:
        self._stamps = self._now()
        self._settings, self._entries = self._collect()

    def check(self) -> Reload | None:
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
        asks: list[routing.Ask] = []
        try:
            found, entries = self._collect(asks)
        except (FileNotFoundError, ValueError) as exc:
            return Reload(error=msgs.SETTINGS_FILE_KEPT.said(error=str(exc)))
        keys = [spec.key for spec in _s.REGISTRY
                if found.get(spec.key, _MISSING) != self._settings.get(spec.key, _MISSING)]
        names = {name: entries.get(name) for name in set(entries) | set(self._entries)
                 if entries.get(name) != self._entries.get(name)}
        self._settings, self._entries = found, entries
        return Reload(keys=keys, settings=found, entries=names, unknown=unknown, asks=asks)
