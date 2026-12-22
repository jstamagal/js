"""The Settings tab of `js --login` (`js.login_tui`), and the per-login
defaults editor that works the same way.

Every setting `/set` changes (`js.settings.REGISTRY`) and the /fset entries
of the theme section, in the tabs and sections of `defaults/settings.json`,
each with the human label, help, example and "takes effect" that
`defaults/settings_ui.json` writes for it. A row shows the value js uses
here and where it comes from: stock, the home's settings.json or jsrc, a
project's files, or the environment. A change is written to the home's
`settings.json` at once (`js.settings_file.update`); `r` takes a row back
to stock. Keys stay in the Keys tab: a key row jumps there.

`RowsView` is the row list and its editors (a toggle, a choice that cycles
or opens a picker, a number or text typed in place, a JSON editor);
`SettingsView` and `DefaultsView` say what the rows are and where a change
goes.
"""

from __future__ import annotations

import copy
import functools
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from prompt_toolkit.utils import get_cwidth

from . import (
    config,
    fset,
    login_defaults,
    messages as msgs,
    paths,
    setting_choices,
    setting_layers,
    setting_values,
    settings as _s,
    settings_file,
    status_bar,
)
from .login_tui_kit import (
    Body,
    Cursor,
    Line,
    LineEdit,
    ListPicker,
    PickItem,
    TextEdit,
    View,
    cut,
    fit,
    matches,
    pad,
    page_keys,
    search_line,
    typeahead_matches,
    wrap,
)

REMOVE = settings_file.REMOVE
short = status_bar.home_short
UI_FILE = "settings_ui.json"
# The settings a turn takes from layers built when js starts
# (`js.login_defaults`): a running REPL sees a file's change of one only
# after a restart, or a `/set` of it there.
FILE_NEEDS_RESTART = frozenset(login_defaults.KEYS)
_WHEN = {
    "now": msgs.LOGIN_WHEN_NOW, "next_turn": msgs.LOGIN_WHEN_NEXT_TURN, "new_agents": msgs.LOGIN_WHEN_NEW_AGENTS,
    "restart": msgs.LOGIN_WHEN_RESTART, "next_command": msgs.LOGIN_WHEN_NEXT_COMMAND,
}
_EMPTY = {_s.EMPTY_UNSET: msgs.LOGIN_VALUE_NOT_SENT, _s.EMPTY_OFF: msgs.LOGIN_VALUE_OFF,
          _s.EMPTY_NONE: msgs.LOGIN_VALUE_NONE}
_MODEL_SETTINGS = frozenset({"MODEL", "OBSERVER_MODEL", "COMPACTION_EXTERNAL_MODEL", "IMAGE_MODEL", "VIDEO_MODEL",
                             "MUSIC_MODEL", "SFX_MODEL", "TTS_MODEL", "STT_MODEL", "JEV_MODEL", "GROK_SEARCH_MODEL"})


@functools.cache
def ui() -> dict:
    """`defaults/settings_ui.json`: the tabs, sections and settings as the
    Settings tab words them."""
    path = paths.find(UI_FILE) or paths.defaults_dir() / UI_FILE
    return json.loads(Path(path).read_text(encoding="utf-8"))


@dataclass(frozen=True)
class Entry:
    """A row of the Settings tab: a setting, or an /fset entry (``fset``)."""

    name: str
    tab: str
    section: str
    fset: bool = False

    @property
    def text(self) -> dict:
        return ui()["settings"].get(self.name, {})

    @property
    def label(self) -> str:
        return self.text.get("label") or self.name

    @property
    def help(self) -> str:
        """What the label does not say; empty when the label is enough."""
        return self.text.get("help", self.spec.doc if self.spec is not None else "")

    @property
    def details(self) -> str:
        """The long version, shown when asked for."""
        return self.text.get("details", "")

    @property
    def example(self) -> str:
        return self.text.get("example", "")

    @property
    def when(self) -> str:
        return "restart" if self.name in FILE_NEEDS_RESTART else self.text.get("when", "")

    @property
    def spec(self) -> _s.SettingSpec | None:
        return _s.SPEC_BY_KEY.get(self.name)

    @property
    def search(self) -> str:
        return " ".join((self.label, self.name, self.help, self.example, self.details))


@functools.cache
def entries() -> tuple[Entry, ...]:
    """Every row, in the order `defaults/settings.json` lays them out; the
    theme section's /fset entries first in their section."""
    out: list[Entry] = []
    by_place: dict[tuple[str, str], list[_s.SettingSpec]] = {}
    for spec in _s.in_layout_order():
        by_place.setdefault((spec.tab, spec.section), []).append(spec)
    for tab in _s.tabs():
        for section in _s.sections(tab):
            if (tab, section) == (settings_file.LOOK, "theme"):
                out.extend(Entry(name, tab, section, fset=True) for name in fset.FIXED)
            out.extend(Entry(spec.key, tab, section) for spec in by_place.get((tab, section), []))
    return tuple(out)


def tab_names() -> list[str]:
    """The tabs that hold a row, in order."""
    return list(dict.fromkeys(entry.tab for entry in entries()))


def tab_label(tab: str) -> str:
    return ui()["tabs"].get(tab, {}).get("label") or tab.title()


def section_label(tab: str, section: str) -> str:
    return ui()["sections"].get(f"{tab}/{section}", {}).get("label") or section.title()


# ---------------------------------------------------------------------------
# What each setting is here, and where it comes from
# ---------------------------------------------------------------------------

@dataclass
class Collected:
    """The settings js uses in a directory, and the layer each one came
    from: a config file's path, `env` for the environment; a name with no
    source is stock."""

    settings: dict
    fset: dict[str, str]
    sources: dict[str, Path | str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def value(self, entry: Entry) -> Any:
        if entry.fset:
            return self.fset.get(entry.name, "")
        return _s.get_dotted(self.settings, entry.spec.path, None)


def collect(cwd: Path | None = None) -> Collected:
    """Every config file a run here reads (`js.config.config_files`), laid
    over the stock layer one at a time to see what each sets, then the
    environment. The /fset entries the files set are left in force."""
    files = config.config_files(Path.cwd() if cwd is None else cwd)
    fset.reset()
    settings = _s.seed_defaults()
    sources: dict[str, Path | str] = {}
    warnings: list[str] = []
    missing = object()
    for path in files:
        if not path.exists():
            continue
        before = copy.deepcopy(settings)
        entries_before = fset.overrides()
        try:
            warnings.extend(setting_layers.load_config_files([path], settings))
        except FileNotFoundError as exc:
            warnings.append(str(exc))
        for spec in _s.REGISTRY:
            if _s.get_dotted(before, spec.path, missing) != _s.get_dotted(settings, spec.path, missing):
                sources[spec.key] = path
        after = fset.overrides()
        for name in fset.FIXED:
            if entries_before.get(name) != after.get(name):
                sources[name] = path
    for spec in _s.REGISTRY:
        value = setting_layers.env_value(spec, os.environ, missing)
        if value is not missing:
            _s.set_dotted(settings, spec.path, value)
            sources[spec.key] = "env"
    shown = {name: fset.lookup(name) or "" for name in fset.FIXED}
    return Collected(settings, shown, sources, warnings)


def stock(entry: Entry) -> Any:
    """What ``entry`` is with no layer setting it."""
    if entry.fset:
        return fset.defaults().get(entry.name, "")
    return _s.default_value(entry.name)


def where(source: Path | str | None) -> str:
    """A layer as a row names it: home, jsrc, project, local, env."""
    if source is None:
        return ""
    if source == "env":
        return msgs.LOGIN_SOURCE_ENV.text()
    path = Path(source)
    home = paths.home()
    if path == paths.global_settings_file():
        return msgs.LOGIN_SOURCE_HOME.text()
    if path == paths.global_config_file():
        return msgs.LOGIN_SOURCE_JSRC.text()
    if path.name.endswith(".local.json") or path.name.endswith(".local"):
        return msgs.LOGIN_SOURCE_LOCAL.text()
    if home in path.parents:
        return msgs.LOGIN_SOURCE_HOME.text()
    return msgs.LOGIN_SOURCE_PROJECT.text()


def shown_value(entry: Entry, value: Any, hidden: bool) -> tuple[str, bool]:
    """``value`` as a row shows it, and whether it is empty."""
    spec = entry.spec
    if entry.fset:
        return (value, False) if value else (msgs.LOGIN_VALUE_NONE.text(), True)
    if value is None:
        return _EMPTY.get(spec.empty, msgs.LOGIN_VALUE_NONE).text(), True
    if spec.secret and hidden and value not in ("", {}, []):
        return msgs.LOGIN_VALUE_HIDDEN.text(), False
    if isinstance(value, bool):
        return ("on" if value else "off"), False
    if isinstance(value, float) and value.is_integer():
        return str(int(value)), False
    if isinstance(value, (dict, list)):
        return (json.dumps(value, ensure_ascii=False), False) if value else (json.dumps(value), True)
    if value == "":
        return msgs.LOGIN_VALUE_EMPTY_TEXT.text(), True
    return str(value), False


def as_text(entry: Entry, value: Any) -> str:
    """``value`` as it is typed back in."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dict, list)):
        return json.dumps(value, indent=2, ensure_ascii=False)
    return str(value)


def parse(entry: Entry, text: str) -> tuple[Any, str | None]:
    """What typing ``text`` into ``entry`` sets: a value, `REMOVE` (back to
    stock), or why it cannot be."""
    if entry.fset:
        error = fset.check(entry.name, text)
        return (None, error) if error else (fset.held_value(entry.name, text), None)
    spec = entry.spec
    if not text.strip() and (spec.type in ("int", "float", "json", "map") or stock(entry) is None):
        return REMOVE, None
    return setting_values.coerce_value(spec, text)


def choices(entry: Entry) -> setting_choices.Choices | None:
    return setting_choices.for_fset(entry.name) if entry.fset else setting_choices.for_setting(entry.name)


def editor(entry: Entry) -> str:
    """How a row is changed: bool, choice, open (choices and any word),
    model, roles, key, json or text."""
    spec = entry.spec
    if entry.name == "MODEL_ROLES":
        return "roles"
    if spec is not None and spec.type == "bool":
        return "bool"
    if spec is not None and spec.secret and spec.type == "str" and entry.name.endswith("_KEY"):
        return "key"
    if entry.name in _MODEL_SETTINGS:
        return "model"
    found = choices(entry)
    if found is not None:
        return "open" if found.open else "choice"
    if spec is not None and spec.type in ("json", "map"):
        return "json"
    return "text"


def key_variable(entry: Entry) -> str:
    """The environment variable the Keys tab keeps a key setting in."""
    spec = entry.spec
    return spec.env or f"JS_{spec.key}"


# ---------------------------------------------------------------------------
# A list of rows and their editors
# ---------------------------------------------------------------------------

def _phrase(text: str, query: str) -> bool:
    """Whether the words of ``query`` run on from the start of a word of
    ``text``, its `-`, `_` and `/` read as spaces."""
    for mark in "-_/":
        text = text.replace(mark, " ")
    return typeahead_matches(text, query)


def search_rank(entry: Entry, query: str) -> int:
    """How well ``entry`` answers a search, 0 best."""
    tests = (lambda: _phrase(entry.label, query), lambda: _phrase(entry.name, query),
             lambda: matches(entry.label, query), lambda: matches(entry.name, query))
    return next((rank for rank, test in enumerate(tests) if test()), len(tests))


class RowsView(View):
    """Rows of settings, each with its value; what they are and where a
    change goes is the subclass's (`rows`, `value`, `write`, `source`)."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.cursor = 0
        self.editing: LineEdit | None = None
        self.error = ""
        self.detailed = ""  # the setting whose details show

    # -- what the subclass says ------------------------------------------------

    def rows(self) -> list[Entry | str]:
        """The rows: an `Entry`, or a section heading."""
        return []

    def value(self, entry: Entry) -> Any:
        return None

    def stock_text(self, entry: Entry) -> str:
        return shown_value(entry, stock(entry), self.app.hidden)[0]

    def display(self, entry: Entry) -> tuple[str, bool]:
        """The row's value as it shows, and whether it is empty."""
        return shown_value(entry, self.value(entry), self.app.hidden)

    def changed(self, entry: Entry) -> bool:
        """Whether ``entry`` has a value other than its stock one here."""
        return False

    def tag(self, entry: Entry) -> tuple[str, str]:
        """A short word at the row's end and its palette name."""
        return "", "quiet"

    def write(self, entry: Entry, value: Any) -> str | None:
        """Save ``value`` (`REMOVE`: back to stock) for ``entry``; why not, or None."""
        return None

    def meta(self, entry: Entry, room: int) -> list[Line]:
        """The description area's last lines for ``entry``, ``room`` cells wide."""
        return []

    # -- rows -------------------------------------------------------------------

    @property
    def typing(self) -> bool:  # type: ignore[override]
        return self.editing is not None

    def current(self) -> Entry | None:
        rows = self.rows()
        if not rows:
            return None
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        if isinstance(rows[self.cursor], str):
            self.cursor = Cursor.step(self.cursor, 1, len(rows), lambda i: isinstance(rows[i], str))
        row = rows[self.cursor]
        return row if isinstance(row, Entry) else None

    def move(self, step: int) -> None:
        rows = self.rows()
        self.cursor = Cursor.step(self.cursor, step, len(rows), lambda i: isinstance(rows[i], str))
        self.detailed = ""

    def toggle_details(self) -> None:
        entry = self.current()
        self.detailed = "" if entry is None or self.detailed == entry.name else entry.name

    def row_lines(self, room: int) -> tuple[list[Line], dict[int, Callable[[int], None]]]:
        rows = self.rows()
        labels = [get_cwidth(row.label) for row in rows if isinstance(row, Entry)]
        label_w = min(max(labels, default=10) + 2, max(14, room * 2 // 5))
        tag_w = 8
        value_w = max(6, room - label_w - tag_w - 1)
        lines: list[Line] = []
        clicks: dict[int, Callable[[int], None]] = {}
        for index, row in enumerate(rows):
            if isinstance(row, str):
                lines.append([("heading", row)])
                continue
            clicks[index] = lambda _x, index=index: self._click(index)
            changed = self.changed(row)
            if self.editing is not None and index == self.cursor:
                cell = self.editing.render(value_w, focused=True, hide=self.app.hidden and bool(row.spec and row.spec.secret))
            else:
                text, empty = self.display(row)
                kind = editor(row)
                if kind == "bool" and not empty:
                    on = text == "on"
                    cell = fit([("good" if on else "quiet", "● " if on else "○ "),
                                ("value" if changed else "plain", text)], value_w)
                else:
                    cell = fit([("quiet" if empty else ("value" if changed else "plain"), text.replace("\n", " "))],
                               value_w)
            word, style = self.tag(row)
            lines.append([("label" if not changed else "title", pad(row.label, label_w - 2)), ("", "  "), *cell, ("", " "),
                          (style, pad(word, tag_w))])
        return lines, clicks

    def describe(self, entry: Entry, room: int) -> tuple[Line, list[Line]]:
        """The description area for ``entry``: its title and lines."""
        lines: list[Line] = []
        if self.error:
            lines += [[("bad", line)] for line in wrap(self.error, room)]
        text = entry.details if self.detailed == entry.name and entry.details else entry.help
        if text:
            lines += [[("plain", line)] for line in wrap(text, room)]
        if entry.example:
            for index, line in enumerate(wrap(msgs.LOGIN_EXAMPLE.text(example=entry.example), room)):
                lines.append([("quiet", line)] if index else [("quiet", line[:4]), ("plain", line[4:])])
        lines += self.meta(entry, room)
        title: Line = [("value", entry.label), ("quiet", "  " + entry.name)]
        return title, lines

    def _click(self, index: int) -> None:
        if index == self.cursor and self.editing is None:
            self.activate("enter")
        elif self.editing is None:
            self.cursor = index

    # -- changing a row -----------------------------------------------------------

    def save(self, entry: Entry, value: Any) -> bool:
        error = self.write(entry, value)
        self.error = error or ""
        return error is None

    def activate(self, how: str) -> None:
        """Enter, space, ← or → on the row under the cursor."""
        entry = self.current()
        if entry is None:
            return
        self.error = ""
        kind = editor(entry)
        current = self.value(entry)
        if kind == "bool":
            if how in ("enter", " ", "left", "right"):
                self.save(entry, not bool(current))
        elif kind in ("choice", "open"):
            if how == "enter":
                self.pick_choice(entry)
            else:
                self.cycle(entry, -1 if how == "left" else 1)
        elif how != "enter":
            return
        elif kind == "roles":
            self.app.go_tab("roles")
        elif kind == "key":
            self.app.open_key(key_variable(entry))
        elif kind == "model":
            from .login_tui_models import ModelPicker

            def picked(model: str) -> None:
                value, error = parse(entry, model)
                if error:
                    self.error = error
                else:
                    self.save(entry, value)

            self.app.push(ModelPicker(self.app, msgs.LOGIN_FRAME_PICK_SETTING.text(setting=entry.label), picked,
                                      current=current if isinstance(current, str) else None))
        elif kind == "json":
            self.app.push(JsonEditor(self.app, entry, as_text(entry, current), lambda text: self._typed(entry, text)))
        else:
            self.editing = LineEdit(as_text(entry, current), secret=bool(entry.spec and entry.spec.secret))

    def _typed(self, entry: Entry, text: str) -> str | None:
        value, error = parse(entry, text)
        if error:
            return error
        return self.write(entry, value)

    def choice_values(self, entry: Entry) -> list[str]:
        found = choices(entry)
        values = list(found.values) if found is not None else []
        return ([""] if found is not None and found.empty is not None else []) + values

    def cycle(self, entry: Entry, step: int) -> None:
        values = self.choice_values(entry)
        if not values:
            return
        text = as_text(entry, self.value(entry))
        at = values.index(text) if text in values else -1
        value, error = parse(entry, values[(at + step) % len(values)])
        if error:
            self.error = error
        else:
            self.save(entry, value)

    def pick_choice(self, entry: Entry) -> None:
        found = choices(entry)
        current = as_text(entry, self.value(entry))
        items: list[PickItem] = []
        groups = found.groups or ((None, found.values),)
        if found.empty is not None:
            items.append(PickItem("", [("quiet", msgs.LOGIN_VALUE_NONE.text())], msgs.LOGIN_VALUE_NONE.text(),
                                  found.empty.words()))
        meanings = dict(found.meanings)
        if entry.name in ("EFFORT", "OBSERVER_EFFORT"):
            from .login_tui_models import EFFORT_MEANINGS

            meanings.update({effort: text for effort, text in EFFORT_MEANINGS.items() if effort})
        value_w = max((get_cwidth(value) for _heading, values in groups for value in values), default=0) + 2
        for heading, values in groups:
            if heading is not None:
                items.append(PickItem(None, [("heading", heading.words())], heading=True))
            for value in values:
                meaning = meanings.get(value)
                items.append(PickItem(value, [("value", pad(value, value_w) if meaning is not None else value),
                                              ("quiet", meaning.words() if meaning is not None else "")],
                                      value, meaning.words() if meaning is not None else entry.help))

        def picked(value: str) -> None:
            parsed, error = parse(entry, value)
            if error:
                self.error = error
            else:
                self.save(entry, parsed)

        title = msgs.LOGIN_FRAME_PICK_SETTING.text(setting=entry.label)
        if found.open:
            items.insert(0, PickItem(None, [("quiet", msgs.LOGIN_PICK_OPEN.text())], heading=True))
        self.app.push(ChoicePicker(self.app, title, items, picked, current=current, typed=found.open,
                                   foot_title=entry.label))

    def edit_key(self, key: str, data: str) -> bool:
        """A key while a value is being typed in place."""
        entry = self.current()
        if entry is None or self.editing is None:
            self.editing = None
            return False
        if key == "escape":
            self.editing = None
            self.error = ""
            return True
        if key == "enter":
            value, error = parse(entry, self.editing.text)
            if error:
                self.error = error
                return True
            if self.save(entry, value):
                self.editing = None
            return True
        if self.editing.key(key, data):
            self.error = ""
            return True
        return True

    def reset(self) -> None:
        entry = self.current()
        if entry is not None:
            self.error = ""
            self.save(entry, REMOVE)


class ChoicePicker(ListPicker):
    """A `ListPicker` of a setting's choices; for a setting that takes any
    word too (``typed``), what was typed can be used as it is."""

    def __init__(self, app: Any, title: str, items: list[PickItem], on_pick: Callable[[Any], None], *,
                 current: Any = None, typed: bool = False, foot_title: str = "") -> None:
        self.typed = typed
        super().__init__(app, title, items, on_pick, current=current, foot_title=foot_title)

    def _filtered(self) -> list[PickItem]:
        rows = super()._filtered()
        query = self.edit.text.strip()
        if self.typed and query and " " not in query and not any(
                not item.heading and item.value == query for item in rows):
            rows.append(PickItem(query, [("label", msgs.LOGIN_PICK_TYPED.text(model=query))], query,
                                 msgs.LOGIN_PICK_TYPED_WORD.text(word=query)))
        return rows


class JsonEditor(View):
    """A setting's JSON value in a small editor. Ctrl-S hands the text to
    ``on_save``, which says why it cannot take it, or None (and the editor
    closes)."""

    typing = True

    def __init__(self, app: Any, entry: Entry, text: str, on_save: Callable[[str], str | None]) -> None:
        super().__init__(app)
        self.entry = entry
        self.edit = TextEdit(text)
        self.on_save = on_save
        self.error = ""

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_JSON.text(setting=self.entry.label))]

    def body(self, room: int, height: int) -> Body:
        foot_lines: list[Line] = [[("bad", line)] for line in wrap(self.error, room)] if self.error else []
        if self.entry.help:
            foot_lines += [[("plain", line)] for line in wrap(self.entry.help, room)]
        if self.entry.example:
            foot_lines += [[("quiet", line)] for line in wrap(msgs.LOGIN_EXAMPLE.text(example=self.entry.example), room)]
        foot_rows = min(len(foot_lines), max(2, height // 3))
        editor_rows = max(3, height - foot_rows - 1)
        return Body(head=self.edit.render(room, editor_rows), foot=foot_lines, foot_max=foot_rows,
                    foot_title=[("value", self.entry.label), ("quiet", "  " + self.entry.name)])

    def hints(self) -> str:
        return msgs.LOGIN_HINT_JSON.text()

    def key(self, key: str, data: str = "") -> bool:
        if key == "escape":
            self.app.pop()
            return True
        if key == "c-s":
            text = self.edit.text
            error = self.on_save(text)
            if error:
                self.error = error
            else:
                self.app.pop()
            return True
        if self.edit.key(key, data):
            self.error = ""
            return True
        return False


# ---------------------------------------------------------------------------
# The Settings tab
# ---------------------------------------------------------------------------

class SettingsView(RowsView):
    """Every setting, a tab of `defaults/settings.json` at a time; `/`
    searches them all."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.tabs = tab_names()
        self.tab = 0
        self.search: LineEdit | None = None
        self.cursors: dict[int, int] = {}
        self.tab_spans: list[tuple[int, int, int]] = []

    @property
    def typing(self) -> bool:  # type: ignore[override]
        return self.editing is not None or self.search is not None

    def rows(self) -> list[Entry | str]:
        if self.search is not None:
            query = self.search.text.strip()
            if not query:
                return []
            # Best first: the words run on in the label, then in the /set
            # name, then they are anywhere in the label, the name, the
            # description. A section ranks as its best row.
            groups: dict[tuple[str, str], list[tuple[int, Entry]]] = {}
            for entry in entries():
                if matches(entry.search, query):
                    groups.setdefault((entry.tab, entry.section), []).append((search_rank(entry, query), entry))
            out: list[Entry | str] = []
            for (tab, section), found in sorted(groups.items(), key=lambda item: min(r for r, _e in item[1])):
                out.append(f"{tab_label(tab)} › {section_label(tab, section)}")
                out.extend(entry for _rank, entry in sorted(found, key=lambda pair: pair[0]))
            return out
        tab = self.tabs[self.tab]
        out = []
        section = None
        for entry in entries():
            if entry.tab != tab:
                continue
            if entry.section != section:
                section = entry.section
                out.append(section_label(tab, section))
            out.append(entry)
        return out

    def value(self, entry: Entry) -> Any:
        return self.app.collected.value(entry)

    def changed(self, entry: Entry) -> bool:
        return entry.name in self.app.collected.sources

    def tag(self, entry: Entry) -> tuple[str, str]:
        source = self.app.collected.sources.get(entry.name)
        word = where(source)
        if not word:
            return "", "quiet"
        return word, ("quiet" if word == msgs.LOGIN_SOURCE_HOME.text() else "money")

    def write(self, entry: Entry, value: Any) -> str | None:
        target = self.app.settings_file
        try:
            settings_file.update(target, {entry.name: value})
        except (OSError, settings_file.SettingsFileError) as exc:
            return msgs.LOGIN_NOT_SAVED_SETTING.text(error=exc)
        self.app.reload_settings()
        source = self.app.collected.sources.get(entry.name)
        shown = shown_value(entry, self.value(entry), self.app.hidden)[0]
        if value is REMOVE and source is None:
            self.app.say(msgs.LOGIN_SETTING_RESET.text(setting=entry.label, value=shown))
        elif source is not None and source != target:
            self.app.say(msgs.LOGIN_SETTING_SHADOWED.text(setting=entry.label, path=short(source), value=shown),
                         "bad")
        else:
            self.app.say(msgs.LOGIN_SETTING_SAVED.text(setting=entry.label, value=shown))
        return None

    def meta(self, entry: Entry, room: int) -> list[Line]:
        parts: list[str] = [msgs.LOGIN_META_STOCK.text(value=self.stock_text(entry))]
        source = self.app.collected.sources.get(entry.name)
        if source == "env":
            parts.append(msgs.LOGIN_META_FROM_ENV.text(variable=key_variable(entry) if entry.spec else entry.name))
        elif source is not None:
            parts.append(msgs.LOGIN_META_SET_IN.text(path=short(source)))
        when = _WHEN.get(entry.when)
        if when is not None:
            parts.append(when.text())
        out: list[Line] = []
        if editor(entry) == "key":
            out += [[("label", line)] for line in wrap(msgs.LOGIN_SETTING_IS_A_KEY.text(variable=key_variable(entry)),
                                                       room)]
        if self.editing is None:
            found = (setting_choices.fset_listing(entry.name) if entry.fset
                     else setting_choices.setting_listing(entry.name)) if editor(entry) not in ("bool", "model") else []
            if editor(entry) in ("choice", "text") and found:
                out += [[("quiet", line)] for line in wrap(found[0], room)[:2]]
        else:
            found = setting_choices.fset_listing(entry.name) if entry.fset else setting_choices.setting_listing(entry.name)
            out += [[("quiet", line)] for text in found[:2] for line in wrap(text, room)[:2]]
        return out + [[("quiet", line)] for line in wrap(" · ".join(parts), room)]

    def _subtabs(self, room: int) -> tuple[Line, list[tuple[int, int, int]]]:
        """The row of tabs, scrolled so the current one shows; and each
        tab's columns, for a click."""
        names = [f" {tab_label(tab)} " for tab in self.tabs]
        widths = [get_cwidth(name) + 1 for name in names]
        start = 0
        while sum(widths[start:self.tab + 1]) > room - 4 and start < self.tab:
            start += 1
        out: Line = [("quiet", "‹ " if start else "  ")]
        used = 2
        spans: list[tuple[int, int, int]] = []
        for index in range(start, len(names)):
            if used + widths[index] > room - 2:
                out.append(("quiet", " ›"))
                break
            spans.append((used, used + widths[index], index))
            out.append(("pill", names[index]) if index == self.tab else ("tab", names[index]))
            out.append(("", " "))
            used += widths[index]
        return out, spans

    def body(self, room: int, height: int) -> Body:
        head: list[Line] = []
        head_clicks: dict[int, Callable[[int], None]] = {}
        if self.search is not None:
            matched = sum(1 for row in self.rows() if isinstance(row, Entry))
            head.append(search_line(self.search, room, shown=matched, total=len(entries()),
                                    focused=self.editing is None, placeholder=msgs.LOGIN_SEARCH_SETTINGS.text()))
        else:
            line, spans = self._subtabs(room)
            head.append(line)
            head_clicks[0] = lambda x, spans=spans: self._click_tab(spans, x)
        head.append([])
        lines, clicks = self.row_lines(room)
        entry = self.current()
        if entry is None:
            if self.search is not None and self.search.text.strip():
                lines = [[("quiet", msgs.LOGIN_SEARCH_NOTHING.text())]]
            elif self.search is not None:
                lines = [[("quiet", msgs.LOGIN_SEARCH_HELP.text())]]
            return Body(lines=lines, head=head, head_clicks=head_clicks)
        title, foot = self.describe(entry, room)
        return Body(lines=lines, cursor=self.cursor, head=head, head_clicks=head_clicks, foot=foot,
                    foot_title=title, clicks=clicks, foot_max=max(4, (height - 4) // 2))

    def _click_tab(self, spans: list[tuple[int, int, int]], x: int) -> None:
        for start, end, index in spans:
            if start <= x < end:
                self.switch(index - self.tab)

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_SETTINGS.text()), ("quiet", " · "),
                ("label", short(self.app.settings_file))]

    def hints(self) -> str:
        if self.editing is not None:
            return msgs.LOGIN_HINT_SETTING_EDIT.text()
        if self.search is not None:
            return msgs.LOGIN_HINT_SETTINGS_SEARCH.text()
        return msgs.LOGIN_HINT_SETTINGS.text()

    def switch(self, step: int) -> None:
        self.cursors[self.tab] = self.cursor
        self.tab = (self.tab + step) % len(self.tabs)
        self.cursor = self.cursors.get(self.tab, 0)
        self.top = 0
        self.error = ""

    def show(self, name: str) -> None:
        """Put the cursor on setting ``name``."""
        for index, tab in enumerate(self.tabs):
            if any(entry.name == name and entry.tab == tab for entry in entries()):
                self.search = None
                self.tab = index
                rows = self.rows()
                self.cursor = next(i for i, row in enumerate(rows) if isinstance(row, Entry) and row.name == name)
                return

    def key(self, key: str, data: str = "") -> bool:
        if self.editing is not None:
            return self.edit_key(key, data)
        step = page_keys(key)
        if step is not None:
            self.error = ""
            self.move(step)
            return True
        if self.search is not None:
            if key == "escape":
                found = self.current()
                self.search = None
                if found is not None:
                    self.show(found.name)
                else:
                    self.cursor = self.cursors.get(self.tab, 0)
                return True
            if key == "enter":
                self.activate("enter")
                return True
            if key == "c-r":
                self.reset()
                return True
            if self.search.key(key, data):
                self.cursor = 0
                self.move(0)
                return True
            return False
        if key in ("left", "right"):
            self.switch(-1 if key == "left" else 1)
            return True
        if key in ("enter", " "):
            self.activate(key)
            return True
        if key == "r":
            self.reset()
            return True
        if key == "?":
            self.toggle_details()
            return True
        if key == "/":
            self.search = LineEdit()
            self.cursors[self.tab] = self.cursor
            self.cursor = 0
            self.top = 0
            return True
        return False


# ---------------------------------------------------------------------------
# A login's parameters
# ---------------------------------------------------------------------------

def default_entries() -> list[Entry | str]:
    """The rows of the parameters editor: `login_defaults.KEYS`, the model's
    own settings and then sampling."""
    by_name = {entry.name: entry for entry in entries()}
    model = [by_name[key] for key in login_defaults.KEYS if by_name[key].section != "sampling"]
    sampling = [by_name[key] for key in login_defaults.KEYS if by_name[key].section == "sampling"]
    return [section_label("model", "model"), *model, section_label("model", "sampling"), *sampling]


class DefaultsView(RowsView):
    """The values a run routed to a login takes (`js.login_defaults`): for
    the server, or for one of its models. ``get`` reads the table and
    ``put`` saves a new one, returning why it could not."""

    def __init__(self, app: Any, title: str, get: Callable[[], Mapping[str, Any]],
                 put: Callable[[dict[str, Any]], str | None], scope_help: str) -> None:
        super().__init__(app)
        self._title = title
        self.get = get
        self.put = put
        self.scope_help = scope_help

    def rows(self) -> list[Entry | str]:
        return default_entries()

    def value(self, entry: Entry) -> Any:
        return self.get().get(entry.name)

    def changed(self, entry: Entry) -> bool:
        return entry.name in self.get()

    def stock_text(self, entry: Entry) -> str:
        return msgs.LOGIN_VALUE_FALLS_BACK.text()

    def display(self, entry: Entry) -> tuple[str, bool]:
        value = self.value(entry)
        return (msgs.LOGIN_VALUE_FALLS_BACK.text(), True) if value is None else shown_value(entry, value, self.app.hidden)

    def write(self, entry: Entry, value: Any) -> str | None:
        table = dict(self.get())
        if value is REMOVE:
            table.pop(entry.name, None)
        else:
            table[entry.name] = value
        error = self.put(table)
        if error is None:
            shown = shown_value(entry, value if value is not REMOVE else None, self.app.hidden)[0]
            self.app.say(msgs.LOGIN_DEFAULT_SAVED.text(setting=entry.label, value=shown))
        return error

    def meta(self, entry: Entry, room: int) -> list[Line]:
        current = self.get().get(entry.name)
        lines = [[("quiet", line)] for line in wrap(self.scope_help, room)]
        if current is None:
            return lines
        return [[("quiet", cut(msgs.LOGIN_DEFAULT_IS.text(value=shown_value(entry, current, self.app.hidden)[0]), room))],
                *lines]

    def title(self) -> Line:
        return [("title", self._title)]

    def body(self, room: int, height: int) -> Body:
        lines, clicks = self.row_lines(room)
        entry = self.current()
        title, foot = self.describe(entry, room) if entry is not None else ([], [])
        return Body(lines=lines, cursor=self.cursor, foot=foot, foot_title=title, clicks=clicks,
                    foot_max=max(4, (height - 4) // 2))

    def hints(self) -> str:
        return (msgs.LOGIN_HINT_SETTING_EDIT if self.editing is not None else msgs.LOGIN_HINT_DEFAULTS).text()

    def key(self, key: str, data: str = "") -> bool:
        if self.editing is not None:
            return self.edit_key(key, data)
        step = page_keys(key)
        if step is not None:
            self.error = ""
            self.move(step)
            return True
        if key in ("enter", " ", "left", "right"):
            self.activate(key)
            return True
        if key in ("r", "d", "delete"):
            self.reset()
            return True
        if key == "?":
            self.toggle_details()
            return True
        if key == "escape":
            self.app.pop()
            return True
        return False
