"""`/save`: the settings and /fset entries the operator changed, written
into the settings file of the layer `/save` writes (`paths.save_layer`), and
new `on` and `alias` lines appended to that layer's jsrc
(`save_settings`)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fset, jsrc_line, routing, setting_layers, settings_file
from .config import config_files, configured_asks
from .settings import REGISTRY, SPEC_BY_KEY, SettingSpec, knob, seed_defaults


def _at_stock(spec: SettingSpec, value: Any) -> bool:
    return value == spec.default or (value in (None, "") and spec.default in (None, ""))


def changed_keys(before: dict, after: dict) -> list[str]:
    """The registered settings whose value differs between two stores."""
    return [spec.key for spec in REGISTRY if knob(before, spec.key) != knob(after, spec.key)]


def changed_fset_names(before: Mapping[str, str]) -> list[str]:
    """The /fset entries that differ from ``before`` (`fset.overrides()` then)."""
    now = fset.overrides()
    return sorted(name for name in set(now) | set(before) if now.get(name) != before.get(name))


@dataclass
class Saved:
    """What one `/save` wrote: how many settings and entries into the
    settings file, how many lines into the jsrc, and each setting the
    layer's jsrc sets back."""

    settings: int = 0
    lines: int = 0
    set_back: tuple[str, ...] = ()


def _layer_settings(files: list[Path]) -> tuple[dict, dict[str, str]]:
    """What ``files`` give over the stock settings: the settings and the
    /fset entries."""
    settings = seed_defaults()
    with setting_layers.aside():
        setting_layers.load_config_files(files, settings)
        return settings, fset.overrides()


def server_beside_key(files: list[Path], values: Mapping[str, Any], route: routing.ModelRoute, model: str) -> dict[str, Any]:
    """What ``values``, an API_KEY among them, need beside them for a start on
    ``files`` alone to send the key where ``route`` does: nothing, else MODEL
    as ``model``, else the whole address."""
    laid = _layer_settings(files)[0] | values
    for beside in ({}, {"MODEL": model}):
        ask = routing.Ask(routing.CONFIG, **{name: (laid | beside).get(key) for key, name in routing.FIELDS.items()})
        found = routing.resolve(configured_asks([ask], laid))
        if (found.provider_id, found.base_url, found.api_key) == (route.provider_id, route.base_url, route.api_key):
            return beside
    return {"MODEL": route.model, "PROVIDER": route.provider_id, "BASE_URL": route.base_url}


def _key_server(path: Path, values: Mapping[str, Any]) -> Any:
    """The address the API_KEY in the settings file at ``path`` is for with
    ``values`` laid in it, by that file and those below it (`routing.key_kept`)."""
    files = config_files(Path.cwd())
    held = {**settings_file.read(path).settings, **values}
    settings, asks = seed_defaults(), []
    with setting_layers.aside():
        setting_layers.load_config_files(files[:files.index(path)] if path in files else [], settings, asks=asks)
        with setting_layers.asking(settings, asks):
            settings.update({key: value for key, value in held.items() if value is not settings_file.REMOVE})
    return asks[-1].key_at if held.get("API_KEY") else None


def update(path: Path, values: Mapping[str, Any]) -> None:
    """`settings_file.update`. An API_KEY the file holds for the server it
    named goes out with a change that names another: it would be sent there."""
    if "API_KEY" not in values and values.keys() & {"MODEL", "MODEL_ROLES", "PROVIDER", "BASE_URL"}:
        if (server := _key_server(path, {})) is not None and server != _key_server(path, values):
            values = {**values, "API_KEY": settings_file.REMOVE}
    settings_file.update(path, values)


def save_settings(
    settings_path: Path,
    jsrc_path: Path,
    settings: dict,
    *,
    keys: Iterable[str],
    fset_names: Iterable[str] = (),
    extra_lines: Iterable[str] = (),
) -> Saved:
    """Write the settings named in ``keys`` and the /fset entries named in
    ``fset_names`` into the settings file at ``settings_path``, editing it
    in place (`update`): a setting or entry back at js's own
    default leaves the file. ``extra_lines`` (`on` and `alias` lines) not in
    the jsrc at ``jsrc_path`` yet are appended to it.
    The layer is then loaded the way a start loads it; a setting it gives
    differently from ``settings`` (a jsrc line sets it) is named in
    `Saved.set_back`."""
    saved = Saved()
    keys, fset_names, extra_lines = list(keys), list(fset_names), list(extra_lines)
    values: dict[str, Any] = {}
    for key in keys:
        spec = SPEC_BY_KEY[key]
        value = knob(settings, key)
        values[key] = settings_file.REMOVE if _at_stock(spec, value) else value
    entries = fset.overrides()
    for name in fset_names:
        values[name] = entries.get(name, settings_file.REMOVE)
    if values:
        update(settings_path, values)
        saved.settings = len(values)
    if extra_lines:
        text = jsrc_path.read_text(encoding="utf-8-sig") if jsrc_path.exists() else ""
        present = {command.strip() for _number, command in jsrc_line.commands_in(text)}
        new = [line for line in extra_lines if line.strip() not in present]
        if new:
            body = text if not text or text.endswith("\n") else text + "\n"
            settings_file.write_text(jsrc_path, body + "\n".join(new) + "\n")
            saved.lines = len(new)
    if keys or fset_names:
        loaded, loaded_entries = _layer_settings([settings_path, jsrc_path])
        back = [key for key in keys if knob(loaded, key) != knob(settings, key)
                and not (_at_stock(SPEC_BY_KEY[key], knob(loaded, key))
                         and _at_stock(SPEC_BY_KEY[key], knob(settings, key)))]
        back += [name for name in fset_names if loaded_entries.get(name) != entries.get(name)]
        saved.set_back = tuple(back)
    return saved
