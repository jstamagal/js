"""A settings file: `settings.json`, one per layer, laid out in sections.

The stock layer is `defaults/settings.json`; over it the home's
`~/.js/settings.json`, then each project `.js/settings.json` and
`.js/settings.local.json` (`js.config.config_files`). A file is one JSON
object:

    {
      "_comment": "what the file is",
      "subagents": {                      a tab: a group of sections
        "_comment": "what the tab holds",
        "limits": {                       a section of the tab
          "_comment": "what the section holds",
          "_SUBAGENT_WORKERS_MAX": "what the setting does",
          "SUBAGENT_WORKERS_MAX": 16
        }
      }
    }

A key in UPPER_SNAKE is a setting (`js.settings.REGISTRY`) or an /fset entry
(`js.fset`), spelled exactly as registered; its value is real JSON: a string,
a number, true/false, a list or an object, as the setting's type takes, and
`null` for nothing set. A lowercase key is a section holding more keys, at
any depth; js reads a setting wherever it sits, and `/save` writes it where
`defaults/settings.json` has it. A key starting with `_` is a comment.

A file is read whole (`read`): any problem in it, its first one named in one
line (`SettingsFileError`), and none of it is used. Every value goes through
the same check `set` gives it (`js.setting_values.coerce_value`).
`write` edits a file in place (`update`): the keys it is given change, every
other key, comment and section stays.
"""

from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import fset, jsrc_line, messages as msgs, settings as _s

FILE_NAME = "settings.json"
LOCAL_FILE_NAME = "settings.local.json"
# A key holding a comment, and the comment key of a setting or entry NAME: `_NAME`.
COMMENT = "_"
SECTION_COMMENT = "_comment"
# The comment keys `js --migrate-config` keeps a jsrc's commented-out
# `#set NAME value`, and the comment lines above a line it moves, under.
COMMENTED_OUT = "_{name}_commented_out"
NOTE = "_{name}_note"
# `update`'s value for a key the file is to lose.
REMOVE = object()

# The tab the /fset entries are written in (`place`).
LOOK = "look"


class SettingsFileError(ValueError):
    """A settings file js cannot use: the one line that says where and why."""


@dataclass
class Layer:
    """What one settings file sets: ``settings``, a store keyed as every
    store is (`js.settings.set_dotted`), None for a `null`; ``fset``, the
    /fset entries, None for one the file clears."""

    settings: dict = field(default_factory=dict)
    fset: dict[str, str | None] = field(default_factory=dict)


def is_settings_file(path: Path) -> bool:
    """Whether ``path`` is a settings file rather than a jsrc."""
    return Path(path).suffix == ".json"


def shown(path: Path) -> str:
    """``path`` as a message names it: under the home directory as `~/…`."""
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + "/") else text


def _key_line(text: str, key: str) -> int | None:
    """The line of ``text`` key ``key`` is first written on, or None."""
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


def is_entry_name(key: str) -> bool:
    """``key`` is an /fset entry spelled as js holds it."""
    return fset.name_for(key) == key


def _typed(spec: _s.SettingSpec, value: Any) -> str | None:
    """The JSON type ``spec`` takes, when ``value`` is not of it; else None."""
    kind = spec.type
    if kind == "str" and not isinstance(value, str):
        return "a string"
    if kind == "int" and (isinstance(value, bool) or not isinstance(value, int)):
        return "a whole number"
    if kind == "float" and (isinstance(value, bool) or not isinstance(value, (int, float))):
        return "a number"
    if kind == "bool" and not isinstance(value, bool):
        return "true or false"
    if kind == "map" and not isinstance(value, dict):
        return "a JSON object"
    return None


def coerce(spec: _s.SettingSpec, value: Any) -> tuple[Any, str | None]:
    """``value``, as a settings file gives it, as setting ``spec`` holds it,
    through the check `set` gives the same value (`coerce_value`); or the
    reason it cannot be. `null` is None: nothing set."""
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
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 40 else text[:39] + "…"


def _entry_value(name: str, value: Any) -> tuple[str | None, str | None]:
    """An /fset entry's value as a file gives it: a string (or a number, as
    text), checked as `fset` checks it."""
    if value is None:
        return None, None
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None, msgs.SETTINGS_FILE_WANTS.said(wanted="a string", value=_brief(value))
    text = str(value)
    error = fset.check(name, text)
    return (None, error) if error is not None else (fset.held_value(name, text), None)


def parse(text: str, path: Path) -> Layer:
    """The layer settings file ``text`` (read from ``path``) sets. Raises
    `SettingsFileError` naming the first problem in it."""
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
    layer = Layer()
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
        if spec is not None:
            held, error = coerce(spec, value)
            if error is not None:
                raise SettingsFileError(msgs.SETTINGS_FILE_BAD_VALUE.said(
                    location=_location(where, text, key), key=key, error=error))
            if _s.get_dotted(layer.settings, spec.path, REMOVE) is not REMOVE:
                raise SettingsFileError(msgs.SETTINGS_FILE_TWICE.said(
                    location=_location(where, text, key), key=key))
            _s.set_dotted(layer.settings, spec.path, held)
        elif is_entry_name(key):
            held, error = _entry_value(key, value)
            if error is not None:
                raise SettingsFileError(msgs.SETTINGS_FILE_BAD_VALUE.said(
                    location=_location(where, text, key), key=key, error=error))
            if key in layer.fset:
                raise SettingsFileError(msgs.SETTINGS_FILE_TWICE.said(
                    location=_location(where, text, key), key=key))
            layer.fset[key] = held
        elif key == key.lower() and isinstance(value, dict):
            _read_section(value, layer, text, where)
        else:
            near = _s.spec_for(key)
            near_name = near.key if near is not None else fset.name_for(key)
            error = (msgs.SETTINGS_FILE_SPELLED.said(key=key, name=near_name) if near_name is not None
                     else msgs.SETTINGS_FILE_SECTION_NOT_OBJECT.said(key=key) if key == key.lower()
                     else msgs.SETTINGS_FILE_UNKNOWN.said(key=key))
            raise SettingsFileError(msgs.SETTINGS_FILE_BAD_KEY.said(
                location=_location(where, text, key), error=error))


def read(path: Path) -> Layer:
    """The layer the settings file at ``path`` sets; an empty layer for no
    file. Raises `SettingsFileError` for a file js cannot read or use."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return Layer()
    except (OSError, UnicodeError) as exc:
        raise SettingsFileError(msgs.SETTINGS_FILE_UNREADABLE.said(
            location=shown(path), error=f"{type(exc).__name__}: {exc}")) from None
    return parse(text, Path(path))


def apply(layer: Layer, settings: dict) -> None:
    """Lay ``layer`` over ``settings`` and the live /fset entries. A `null`
    of a setting whose stock value is none leaves it out of ``settings``, as
    the stock layer does."""
    for spec in _s.REGISTRY:
        value = _s.get_dotted(layer.settings, spec.path, REMOVE)
        if value is REMOVE:
            continue
        if value is None and _s.default_value(spec.key) is None:
            _delete(settings, spec.path)
        else:
            _s.set_dotted(settings, spec.path, copy.deepcopy(value))
    for name, value in layer.fset.items():
        if value is None:
            fset.unset_entry(name)
        else:
            fset.set_entry(name, value)


def _delete(settings: dict, path: tuple[str, ...]) -> None:
    holder = _s.get_dotted(settings, path[:-1]) if len(path) > 1 else settings
    if isinstance(holder, dict):
        holder.pop(path[-1], None)


def apply_file(path: Path, settings: dict, warnings: list[str]) -> bool:
    """Lay the settings file at ``path`` over ``settings`` and the /fset
    entries. A file js cannot use is left out whole, its one line in
    ``warnings``. Whether it was used."""
    try:
        layer = read(path)
    except SettingsFileError as exc:
        warnings.append(msgs.SETTINGS_FILE_SKIPPED.said(error=str(exc)))
        return False
    apply(layer, settings)
    return True


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def place(key: str) -> tuple[str, str]:
    """The tab and section setting or /fset entry ``key`` is written in."""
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
    """The comment a file writes above ``key``: its help."""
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
    """Where setting or /fset entry ``key`` sits in the stock order: settings
    in the layout's order, entries after them in `fset.names` order; None for
    any other key."""
    index = _s.layout_index(key)
    if index is not None:
        return (0, index)
    names = fset.names()
    return (1, names.index(key)) if key in names else None


def _find(container: dict, key: str) -> dict | None:
    """The section of ``container``, at any depth, ``key`` is written in."""
    if key in container:
        return container
    for name, value in container.items():
        if not name.startswith(COMMENT) and name == name.lower() and isinstance(value, dict):
            found = _find(value, key)
            if found is not None:
                return found
    return None


def _insert(container: dict, key: str, entries: list[tuple[str, Any]], rank) -> None:
    """``entries`` (``key`` and the comment keys above it) into ``container``
    before the first key ``rank`` puts after ``key``, above that key's
    comments; at the end when none does. A key ``rank`` knows nothing of
    (None), the operator's own, is passed over."""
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


def _after(container: dict, key: str, name: str, value: Any) -> None:
    """Comment ``name`` into ``container`` right after ``key``."""
    items = [(k, v) for k, v in container.items() if k != name]
    at = next((i + 1 for i, (k, _v) in enumerate(items) if k == key), len(items))
    items[at:at] = [(name, value)]
    container.clear()
    container.update(items)


def _tab_rank(name: str) -> int | None:
    return _s.tab_index(name) if name in _s.tabs() else None


def _section(document: dict, tab: str, section: str) -> dict:
    """The document's ``tab`` / ``section`` object, made with its stock
    comment when it has none."""
    holder = document.get(tab)
    if not isinstance(holder, dict):
        holder = {SECTION_COMMENT: _s.tab_comment(tab)}
        _insert(document, tab, [(tab, holder)], _tab_rank)
    inner = holder.get(section)
    if not isinstance(inner, dict):
        inner = {SECTION_COMMENT: _s.section_comment(tab, section)}
        _insert(holder, section, [(section, inner)],
                lambda name: _s.section_index(tab, name) if name in _s.sections(tab) else None)
    return inner


def _sections(container: dict) -> Iterator[dict]:
    for name, value in container.items():
        if not name.startswith(COMMENT) and name == name.lower() and isinstance(value, dict):
            yield value
            yield from _sections(value)


def _bare(section: dict) -> bool:
    return all(key.startswith(COMMENT) for key in section)


def _prune(container: dict, keep: set[int]) -> None:
    """Drop each section of ``container`` that holds nothing but its
    `_comment`, unless its id is in ``keep``: one that held nothing before
    the edit."""
    for name in list(container):
        value = container[name]
        if not name.startswith(COMMENT) and name == name.lower() and isinstance(value, dict):
            _prune(value, keep)
            if all(key == SECTION_COMMENT for key in value) and id(value) not in keep:
                del container[name]


def _as_written(key: str, value: Any) -> Any:
    """``value`` as a file writes it: a whole number held as a float as the number."""
    spec = _s.SPEC_BY_KEY.get(key)
    if spec is not None and spec.type == "float" and isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def commented_out(key: str) -> str:
    """The comment key a commented-out value of ``key`` is kept under."""
    return COMMENTED_OUT.format(name=key)


def note_of(key: str) -> str:
    """The comment key a note the operator wrote about ``key`` is kept under."""
    return NOTE.format(name=key)


def edited(document: dict, values: Mapping[str, Any], notes: Mapping[str, tuple[str, Any]] = {}) -> dict:
    """``document`` with each key of ``values`` set to its value, or taken
    out with its comment for `REMOVE`; a key it lacks goes into its stock
    tab and section (`place`), its help above it. Each entry of ``notes``,
    a comment key and the setting and value it holds, goes right after that
    setting, or where it would go (`commented_out`, `note_of`)."""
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
    for name, (key, value) in notes.items():
        holder = _find(document, key)
        if holder is None:
            holder = _section(document, *place(key))
            help_text = help_of(key)
            if help_text and COMMENT + key not in holder:
                _insert(holder, key, [(COMMENT + key, help_text)], _order)
            holder[name] = _as_written(key, value)
        else:
            _after(holder, key, name, _as_written(key, value))
    _prune(document, bare)
    return document


# A list or object of plain values this short stays on one line (`dumps`).
_INLINE_MAX = 60


def _inline(value: Any) -> str | None:
    """``value`` on one line, when it is a list or object of plain values
    short enough to read that way; else None."""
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
    """A settings document as its file holds it: two-space indents, UTF-8, a
    short list or object of plain values on one line."""
    return _dump(document, 0) + "\n"


def new_file_text() -> str:
    """A new settings file: its one comment, no setting yet."""
    return dumps({SECTION_COMMENT: msgs.SETTINGS_FILE_NEW_COMMENT.words()})


def load_document(path: Path) -> dict:
    """The JSON object at ``path`` as it is, comments and all; a new file's
    one comment line when there is none. Raises `SettingsFileError` for a
    file js cannot use, so it is never written over."""
    if not Path(path).exists():
        return {SECTION_COMMENT: msgs.SETTINGS_FILE_NEW_COMMENT.words()}
    text = Path(path).read_text(encoding="utf-8-sig")
    parse(text, Path(path))
    return json.loads(text)


@contextmanager
def locked(path: Path) -> Iterator[None]:
    """Hold the directory of ``path`` across a read, an edit and a write."""
    directory = Path(path).resolve(strict=False).parent
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def write_text(path: Path, text: str) -> None:
    """Replace the file at ``path`` with ``text`` in one step, its mode kept."""
    path = Path(path).resolve(strict=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    os.close(fd)
    staging = Path(name)
    try:
        staging.write_text(text, encoding="utf-8")
        if path.exists():
            staging.chmod(path.stat().st_mode & 0o7777)
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def update(path: Path, values: Mapping[str, Any], notes: Mapping[str, tuple[str, Any]] = {}) -> bool:
    """Edit the settings file at ``path`` in place (`edited`), made when
    there is none and something to write. Whether the file changed."""
    with locked(path):
        document = load_document(path)
        after = edited(document, values, notes)
        if after == document and Path(path).exists():
            return False
        if not Path(path).exists() and not any(not k.startswith(COMMENT) for k in after):
            return False
        write_text(path, dumps(after))
        return True
