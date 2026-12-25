"""Later layers win: stock, home, then project files; an unusable file is skipped whole."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import atomic, fset, jail, jsrc_line, messages as msgs, oslock, settings as _s
from .text_bytes import elide

FILE_NAME = "settings.json"
COMMENT = "_"
SECTION_COMMENT = "_comment"
# `update`'s value for a key the file is to lose.
REMOVE = object()

LOOK = "look"


class SettingsFileError(ValueError):
    pass


@dataclass
class Layer:
    """fset values of None mean the file clears that /fset entry."""

    document: dict = field(default_factory=dict)
    settings: dict = field(default_factory=dict)
    fset: dict[str, str | None] = field(default_factory=dict)
    unknown: list[str] = field(default_factory=list)


def is_settings_file(path: Path) -> bool:
    return Path(path).suffix == ".json"


def shown(path: Path | str) -> str:
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def _key_line(text: str, key: str) -> int | None:
    match = re.search('"' + re.escape(key) + r'"\s*:', text)
    return None if match is None else text.count("\n", 0, match.start()) + 1


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    found: dict = {}
    for key, value in pairs:
        if key in found and not key.startswith(COMMENT):
            raise _Duplicate(key)
        found[key] = value
    return found


class _Duplicate(Exception):
    pass


# How each type of setting is written in JSON, and its words; any JSON does for the others.
_JSON_TYPES = {"str": (str, "a string"), "int": (int, "a whole number"), "float": ((int, float), "a number"),
               "bool": (bool, "true or false"), "map": (dict, "a JSON object")}


def _typed(spec: _s.SettingSpec, value: Any) -> str | None:
    wanted, words = _JSON_TYPES.get(spec.type, (object, None))
    return None if isinstance(value, wanted) and isinstance(value, bool) == (wanted is bool) else words


def coerce(spec: _s.SettingSpec, value: Any) -> tuple[Any, str | None]:
    """Checks value as set would (coerce_value); a reason string when it fails."""
    from .setting_values import coerce_value, config_value_text

    if value is None:
        return None, None
    wanted = _typed(spec, value)
    if wanted is not None:
        return None, msgs.SETTINGS_FILE_WANTS.said(wanted=wanted, value=_brief(value, spec))
    text = jsrc_line.line_literal(value) if isinstance(value, str) else config_value_text(value)
    return coerce_value(spec, text)


def _brief(value: Any, spec: _s.SettingSpec | None = None) -> str:
    if spec is not None and spec.secret:
        return type(value).__name__
    return elide(json.dumps(value, ensure_ascii=False), 40)


def _entry_value(name: str, value: Any) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None, msgs.SETTINGS_FILE_WANTS.said(wanted="a string", value=_brief(value))
    text = str(value)
    error = fset.check(name, text)
    return (None, error) if error is not None else (fset.held_value(name, text), None)


def parse(text: str, path: Path) -> Layer:
    where = shown(path)
    try:
        data = json.loads(text, object_pairs_hook=_no_duplicates)
    except json.JSONDecodeError as exc:
        raise SettingsFileError(msgs.SETTINGS_FILE_NOT_JSON.said(
            location=f"{where}:{exc.lineno}:{exc.colno}", error=exc.msg)) from None
    except _Duplicate as exc:
        key = str(exc.args[0])
        raise SettingsFileError(msgs.SETTINGS_FILE_TWICE.said(
            location=_location(where, text, key), key=key)) from None
    if not isinstance(data, dict):
        raise SettingsFileError(msgs.SETTINGS_FILE_NOT_OBJECT.said(location=where))
    layer = Layer(data)
    _read_section(data, layer, text, where)
    return layer


def _location(where: str, text: str, key: str) -> str:
    line = _key_line(text, key)
    return where if line is None else f"{where}:{line}"


def _read_section(section: Mapping, layer: Layer, text: str, where: str) -> None:
    for key, value in section.items():
        if key.startswith(COMMENT):
            continue
        spec = _s.SPEC_BY_KEY.get(key)
        if spec is not None or fset.is_held(key):
            held, error = coerce(spec, value) if spec is not None else _entry_value(key, value)
            if error is not None:
                raise SettingsFileError(msgs.SETTINGS_FILE_BAD_VALUE.said(
                    location=_location(where, text, key), key=key, error=error))
            values = layer.settings if spec is not None else layer.fset
            if key in values:
                raise SettingsFileError(msgs.SETTINGS_FILE_TWICE.said(
                    location=_location(where, text, key), key=key))
            values[key] = held
        elif key == key.lower() and isinstance(value, dict):
            _read_section(value, layer, text, where)
        else:
            near = _s.spec_for(key)
            near_name = near.key if near is not None else fset.name_for(key)
            error = (msgs.SETTINGS_FILE_SPELLED.said(key=key, name=near_name) if near_name is not None
                     else msgs.SETTINGS_FILE_SECTION_NOT_OBJECT.said(key=key) if key == key.lower()
                     else msgs.SETTINGS_FILE_UNKNOWN.said(key=key))
            layer.unknown.append(str(msgs.SETTINGS_FILE_BAD_KEY.said(location=_location(where, text, key), error=error)))


def read(path: Path) -> Layer:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return Layer()
    except (OSError, UnicodeError) as exc:
        raise SettingsFileError(msgs.SETTINGS_FILE_UNREADABLE.said(
            location=shown(path), error=f"{type(exc).__name__}: {exc}")) from None
    return parse(text, Path(path))


def apply(layer: Layer, settings: dict) -> None:
    """A null for a setting with no stock value removes it from settings."""
    for key, value in layer.settings.items():
        if value is None and _s.default_value(key) is None:
            settings.pop(key, None)
        else:
            settings[key] = copy.deepcopy(value)
    for name, value in layer.fset.items():
        if value is None:
            fset.unset_entry(name)
        else:
            fset.set_entry(name, value)


def apply_file(path: Path, settings: dict, warnings: list[str]) -> bool:
    """A broken file is skipped whole; an unknown name skips just itself."""
    try:
        layer = read(path)
    except SettingsFileError as exc:
        warnings.append(msgs.SETTINGS_FILE_SKIPPED.said(error=str(exc)))
        return False
    warnings += [msgs.SETTINGS_FILE_IGNORED.said(error=error) for error in layer.unknown]
    apply(layer, settings)
    return True


def place(key: str) -> tuple[str, str]:
    spec = _s.SPEC_BY_KEY.get(key)
    if spec is not None:
        return spec.tab, spec.section
    if key in fset.FIXED:
        return LOOK, "theme"
    if fset.is_colour_name(key) and key.startswith("PALETTE_"):
        return LOOK, "palette"
    if fset.is_colour_name(key):
        return LOOK, "colours"
    return LOOK, "formats"


def help_of(key: str) -> str:
    spec = _s.SPEC_BY_KEY.get(key)
    if spec is not None:
        return spec.doc
    found = _s.read_help(_s.FSET_HELP_FILE).get(key)
    if found:
        return found
    if key.startswith("PALETTE_"):
        return msgs.SETTINGS_FILE_PALETTE_HELP.words(slot=key[-2:])
    if key in msgs.ENTRIES:
        return msgs.SETTINGS_FILE_FORMAT_HELP.words(text=msgs.ENTRIES[key].template)
    return ""


def _order(key: str) -> tuple[int, int] | None:
    index = _s.layout_index(key)
    if index is not None:
        return (0, index)
    names = fset.names()
    return (1, names.index(key)) if key in names else None


def _find(container: dict, key: str) -> dict | None:
    return next((section for section in (container, *_sections(container)) if key in section), None)


def _insert(container: dict, key: str, entries: list[tuple[str, Any]], rank) -> None:
    """Keys rank does not know (the operator's own) are skipped."""
    items = list(container.items())
    mine = rank(key)
    at = len(items)
    for index, (name, _value) in enumerate(items):
        theirs = None if name.startswith(COMMENT) else rank(name)
        if theirs is not None and theirs > mine:
            at = index
            while at > 0 and items[at - 1][0].startswith(COMMENT) and items[at - 1][0] != SECTION_COMMENT:
                at -= 1
            break
    items[at:at] = entries
    container.clear()
    container.update(items)


def _index(names: list[str], name: str) -> int | None:
    return names.index(name) if name in names else None


def _section(document: dict, tab: str, section: str) -> dict:
    holder = document.get(tab)
    if not isinstance(holder, dict):
        holder = {SECTION_COMMENT: _s.tab_comment(tab)}
        _insert(document, tab, [(tab, holder)], lambda name: _index(_s.tabs(), name))
    inner = holder.get(section)
    if not isinstance(inner, dict):
        inner = {SECTION_COMMENT: _s.section_comment(tab, section)}
        _insert(holder, section, [(section, inner)], lambda name: _index(_s.sections(tab), name))
    return inner


def _sections(container: dict) -> Iterator[dict]:
    for name, value in container.items():
        if not name.startswith(COMMENT) and name == name.lower() and isinstance(value, dict):
            yield value
            yield from _sections(value)


def _bare(section: dict) -> bool:
    return all(key.startswith(COMMENT) for key in section)


def _prune(container: dict, keep: set[int]) -> None:
    """Sections that were bare before the edit are kept."""
    for name in list(container):
        value = container[name]
        if not name.startswith(COMMENT) and name == name.lower() and isinstance(value, dict):
            _prune(value, keep)
            if all(key == SECTION_COMMENT for key in value) and id(value) not in keep:
                del container[name]


def _as_written(key: str, value: Any) -> Any:
    spec = _s.SPEC_BY_KEY.get(key)
    if spec is not None and spec.type == "float" and isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def edited(document: dict, values: Mapping[str, Any]) -> dict:
    document = copy.deepcopy(document)
    bare = {id(section) for section in _sections(document) if _bare(section)}
    for key, value in values.items():
        value = value if value is REMOVE else _as_written(key, value)
        holder = _find(document, key)
        if value is REMOVE:
            if holder is not None:
                del holder[key]
                holder.pop(COMMENT + key, None)
            continue
        if holder is not None:
            holder[key] = value
            continue
        help_text = help_of(key)
        entries = ([(COMMENT + key, help_text)] if help_text else []) + [(key, value)]
        _insert(_section(document, *place(key)), key, entries, _order)
    _prune(document, bare)
    return document


_INLINE_MAX = 60


def _inline(value: Any) -> str | None:
    items = value.values() if isinstance(value, dict) else value
    if any(isinstance(item, (dict, list)) for item in items):
        return None
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= _INLINE_MAX else None


def _dump(value: Any, indent: int) -> str:
    if not isinstance(value, (dict, list)) or not value:
        return json.dumps(value, ensure_ascii=False)
    short = _inline(value)
    if short is not None and indent > 0:
        return short
    pad, inner = " " * indent, " " * (indent + 2)
    if isinstance(value, dict):
        rows = [f"{inner}{json.dumps(key, ensure_ascii=False)}: {_dump(item, indent + 2)}" for key, item in value.items()]
        return "{\n" + ",\n".join(rows) + f"\n{pad}}}"
    rows = [f"{inner}{_dump(item, indent + 2)}" for item in value]
    return "[\n" + ",\n".join(rows) + f"\n{pad}]"


def dumps(document: dict) -> str:
    return _dump(document, 0) + "\n"


def new_file_text() -> str:
    return dumps({SECTION_COMMENT: msgs.SETTINGS_FILE_NEW_COMMENT.words()})


def load_document(path: Path) -> dict:
    """Raises on an unusable file, so an edit cannot overwrite it."""
    if not Path(path).exists():
        return {SECTION_COMMENT: msgs.SETTINGS_FILE_NEW_COMMENT.words()}
    text = Path(path).read_text(encoding="utf-8-sig")
    return parse(text, Path(path)).document


@contextmanager
def locked(path: Path) -> Iterator[None]:
    directory = Path(path).resolve(strict=False).parent
    directory.mkdir(parents=True, exist_ok=True)
    with oslock.held(directory, oslock.EXCLUSIVE):
        yield


def write_text(path: Path | str, text: str, *, mode: int | None = 0o600) -> None:
    """Replace the file at ``path``, through any link, with ``text`` in one
    step, its mode kept; ``mode`` is a new file's (`atomic.write`). A path of
    the jail (`jail.JailPath`) is reached through no link: a jailed program
    may have made it."""
    if not isinstance(path, jail.JailPath):
        path = Path(path).resolve(strict=False)
    with jail.pinned(path) as at:
        atomic.write(at, text.encode("utf-8"), mode=at.stat().st_mode & 0o7777 if at.exists() else mode)


def update(path: Path, values: Mapping[str, Any]) -> bool:
    with locked(path):
        document = load_document(path)
        after = edited(document, values)
        if after == document and Path(path).exists():
            return False
        if not Path(path).exists() and not any(not k.startswith(COMMENT) for k in after):
            return False
        write_text(path, dumps(after))
        return True
