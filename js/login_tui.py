"""`js --login`: one full-screen, tabbed screen for what js logs in with.

Providers lists the saved logins. Enter opens one (Update, Models, Defaults,
Rename, Remove); the two rows under the list add a registry provider or a
custom endpoint. Keys lists the tool keys js asks for (`install.KEYS`) and
every other name in ~/.js/etc/auth/.env, and edits that file in place.
Roles gives each model role (`js.model_roles`) a model and an effort, written
to the home's settings.json.

The steps that ask several questions in a row (adding a provider, Update,
Models, Defaults) leave the screen, run login_cli's flow for them in the
terminal and come back to the same place. Everything else happens on the
screen. The rows each tab shows come from plain functions (`provider_rows`,
`key_rows`, `role_rows`, `model_choices`, `filter_models`) and the screen
draws from `LoginScreen.lines`, so both are testable without a terminal.
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.widgets import TextArea

from . import (
    dotenv,
    fset,
    install,
    login_cli,
    logins,
    messages as msgs,
    model_roles,
    paranoid,
    paths,
    providers,
    reasoning,
    setting_layers,
)

TABS = ("providers", "keys", "roles")
# What the effort row offers: None leaves the effort to the model.
EFFORTS: tuple[str | None, ...] = (None, "off", *reasoning.EFFORT_LADDER[1:])
_KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ROLE_NAME = re.compile(r"[a-z0-9-]+")

# The frame, drawn as js's exit summary draws its box (SUMMARY_TOP).
_TOP = "┌──────"
_BOTTOM = "└"
_EDGE = "│"
_RULE = "─"
_FADE = "---─--──-- -- -   -"
_ON = "● "
_OFF = "○ "

Part = tuple[str, str]   # (a palette name, text)


# ---------------------------------------------------------------------------
# Rows: what each tab lists
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ProviderRow:
    """A saved login: ``ready`` when it has a key and cached models."""

    id: str
    name: str
    ready: bool
    models: int
    base_url: str


def provider_rows(saved: Mapping[str, logins.Login], cache: Mapping[str, list[str]]) -> list[ProviderRow]:
    """One row per saved login, by id."""
    rows: list[ProviderRow] = []
    for provider_id in sorted(saved):
        login = saved[provider_id]
        provider = providers.get_provider(provider_id)
        count = len(cache.get(provider_id, []))
        url = (login.provider_base_url or (provider.default_base_url if provider else None)
               or msgs.BUILTIN_VALUE.text())
        rows.append(ProviderRow(provider_id, provider.display_name if provider else provider_id,
                                bool(login.provider_api_key) and count > 0, count, url))
    return rows


@dataclass(frozen=True)
class KeyRow:
    """A key: what it is for, where its value comes from (`file` for the
    .env, `environment`, or `missing`) and the value."""

    name: str
    use: str
    source: str
    value: str


def key_rows(file_values: Mapping[str, str], environ: Mapping[str, str],
             keys: Sequence[tuple[str, str]] = install.KEYS) -> list[KeyRow]:
    """``keys`` in their order, then every other name the .env sets, in the
    file's order. ``environ`` is the environment js was started with, without
    what it read from the .env."""
    known = dict(keys)
    rows: list[KeyRow] = []
    for name in [*known, *(name for name in file_values if name not in known)]:
        if file_values.get(name, "").strip():
            source, value = "file", file_values[name]
        elif environ.get(name, "").strip():
            source, value = "environment", environ[name]
        else:
            source, value = "missing", ""
        rows.append(KeyRow(name, known.get(name, ""), source, value))
    return rows


@dataclass(frozen=True)
class RoleRow:
    """A role: its own (model, effort), or else what it falls back to."""

    name: str
    use: str
    own: tuple[str, str | None] | None
    auto: model_roles.Assignment | None


def role_rows(settings: dict | None) -> list[RoleRow]:
    """Every role `model_roles.names` gives, in its order."""
    rows: list[RoleRow] = []
    for name in model_roles.names(settings):
        own = model_roles.own(name, settings)
        known = model_roles.BY_NAME.get(name)
        rows.append(RoleRow(name, known.use if known else "", own,
                            None if own is not None else model_roles.resolve(name, settings)))
    return rows


def model_choices(cache: Mapping[str, list[str]]) -> list[str]:
    """Every cached model as `provider/model`, by provider."""
    return [f"{provider_id}/{model}" for provider_id in sorted(cache) for model in cache[provider_id]]


def _in_order(needle: str, text: str) -> bool:
    found = iter(text)
    return all(char in found for char in needle)


def filter_models(choices: Sequence[str], query: str) -> list[str]:
    """``choices`` that hold every word of ``query``, any case; after them
    the ones that hold its letters in order."""
    words = query.lower().split()
    if not words:
        return list(choices)
    whole = [choice for choice in choices if all(word in choice.lower() for word in words)]
    taken = set(whole)
    letters = "".join(words)
    return whole + [choice for choice in choices if choice not in taken and _in_order(letters, choice.lower())]


# ---------------------------------------------------------------------------
# Drawing
# ---------------------------------------------------------------------------

_COLOURS = {
    "frame": "COLOR_SUMMARY_FRAME", "title": "COLOR_SUMMARY_TITLE", "label": "COLOR_SUMMARY_LABEL",
    "value": "COLOR_SUMMARY_VALUE", "quiet": "COLOR_SUMMARY_QUIET", "money": "COLOR_SUMMARY_MONEY",
    "good": "COLOR_SUMMARY_GOOD", "bad": "COLOR_SUMMARY_BAD", "bar": "COLOR_SUMMARY_BAR",
    "status_text": "COLOR_STATUS_TEXT", "status_bg": "COLOR_STATUS_BACKGROUND",
}
# Parts whose colour a highlighted row keeps; the rest turn to its text.
_KEEP_ON_SELECTED = {"good", "bad", "money"}


def palette() -> dict[str, str]:
    """Each part's prompt_toolkit style in the theme's colours; without
    colour (NO_COLOR) bold and reverse stand in."""
    if not fset.colour_on():
        return {"frame": "", "title": "bold", "label": "", "value": "bold", "quiet": "", "money": "",
                "good": "bold", "bad": "bold", "pill": "reverse bold", "hint": "reverse",
                "selected": "reverse", "selected_text": "", "alert": "reverse bold", "": ""}
    c = {name: colour or "" for name, colour in zip(_COLOURS, fset.hexes(_COLOURS.values()), strict=True)}

    def fg(name: str, bold: bool = False) -> str:
        return " ".join(part for part in (f"fg:{c[name]}" if c[name] else "", "bold" if bold else "") if part)

    status = " ".join(part for part in (f"bg:{c['status_bg']}" if c["status_bg"] else "reverse",
                                        f"fg:{c['status_text']}" if c["status_text"] else "") if part)
    return {
        "frame": fg("frame"), "title": fg("title", True), "label": fg("label"), "value": fg("value", True),
        "quiet": fg("quiet"), "money": fg("money", True), "good": fg("good", True), "bad": fg("bad", True),
        "pill": f"{status} bold", "hint": status,
        "selected": f"bg:{c['bar']}" if c["bar"] else "reverse", "selected_text": fg("value", True),
        "alert": " ".join(part for part in (f"bg:{c['bad']}" if c["bad"] else "reverse",
                                            f"fg:{c['status_text']}" if c["status_text"] else "", "bold") if part),
        "": "",
    }


def _cut(text: str, room: int) -> str:
    """``text`` cut to ``room`` cells, with … where it was cut."""
    if room <= 0:
        return ""
    if get_cwidth(text) <= room:
        return text
    out: list[str] = []
    used = 0
    for char in text:
        width = get_cwidth(char)
        if used + width > room - 1:
            break
        out.append(char)
        used += width
    return "".join(out) + "…"


def _pad(text: str, width: int) -> str:
    """``text`` cut or padded with spaces to ``width`` cells."""
    text = _cut(text, width)
    return text + " " * (width - get_cwidth(text))


def _fit(parts: list[Part], room: int, fill: str = "") -> list[Part]:
    """``parts`` cut to ``room`` cells in all and padded to fill them, the
    padding in part ``fill``."""
    out: list[Part] = []
    used = 0
    for name, text in parts:
        left = room - used
        if left <= 0:
            break
        piece = _cut(text, left) if get_cwidth(text) > left else text
        out.append((name, piece))
        used += get_cwidth(piece)
    if used < room:
        out.append((fill, " " * (room - used)))
    return out


def frame_top(title: str, width: int) -> list[Part]:
    """`┌──────[ title ]────---─--──-- -- -   -` across ``width`` cells."""
    head = f"[ {_cut(title, max(1, width - get_cwidth(_TOP) - get_cwidth(_FADE) - 10))} ]"
    fill = width - get_cwidth(_TOP) - get_cwidth(head)
    fade = _FADE if fill >= get_cwidth(_FADE) + 2 else ""
    return _fit([("frame", _TOP), ("title", head), ("frame", _RULE * (fill - len(fade)) + fade)], width)


def frame_bottom(width: int) -> list[Part]:
    fill = width - get_cwidth(_BOTTOM)
    fade = _FADE if fill >= get_cwidth(_FADE) + 2 else ""
    return _fit([("frame", _BOTTOM + _RULE * (fill - len(fade)) + fade)], width)


def _columns(widths: Sequence[int], caps: Sequence[int], room: int) -> list[int]:
    """Column widths: each its widest cell up to its cap, the last taking
    what is left of ``room`` (the gaps between columns counted)."""
    out = [min(width, cap) for width, cap in zip(widths, caps, strict=True)]
    gaps = 2 * len(out)
    return out + [max(0, room - sum(out) - gaps)]


def provider_line(row: ProviderRow, cols: Sequence[int]) -> list[Part]:
    dot = ("good", _ON) if row.ready else ("quiet", _OFF)
    name = row.name if row.name != row.id else ""
    count = msgs.plural(row.models, "model")
    return [dot, ("value", _pad(row.id, cols[0])), ("", "  "), ("quiet", _pad(name, cols[1])), ("", "  "),
            ("quiet", _pad(count, cols[2])), ("", "  "), ("quiet", row.base_url)]


def key_line(row: KeyRow, shown: str, cols: Sequence[int]) -> list[Part]:
    dot = {"file": ("good", _ON), "environment": ("money", _ON)}.get(row.source, ("quiet", _OFF))
    source = {"file": msgs.LOGIN_KEY_IN_FILE, "environment": msgs.LOGIN_KEY_IN_ENVIRONMENT}.get(
        row.source, msgs.LOGIN_KEY_MISSING).text()
    return [dot, ("value" if row.source != "missing" else "quiet", _pad(row.name, cols[0])), ("", "  "),
            ("label", _pad(row.use, cols[1])), ("", "  "), ("quiet", _pad(source, cols[2])), ("", "  "),
            ("value", shown)]


def role_model(row: RoleRow) -> tuple[list[Part], str]:
    """A role's model cell, and its effort."""
    if row.own is not None:
        return [("good", _ON), ("value", row.own[0])], row.own[1] or ""
    if row.auto is not None:
        return [("quiet", _OFF), ("quiet", msgs.LOGIN_ROLE_AUTO.text(model=row.auto.model))], row.auto.effort or ""
    return [("quiet", _OFF), ("quiet", msgs.LOGIN_ROLE_UNSET.text())], ""


def role_line(row: RoleRow, cols: Sequence[int]) -> list[Part]:
    model, effort = role_model(row)
    model_text = "".join(text for _name, text in model)
    cell = [(name, text) for name, text in model]
    cell = _fit(cell, cols[1]) if get_cwidth(model_text) > cols[1] else cell + [("", " " * (cols[1] - get_cwidth(model_text)))]
    effort_cell: list[Part] = [("value" if row.own is not None else "quiet", _pad(effort, cols[2])),
                               ("", "  ")] if cols[2] else []
    return [("label", _pad(row.name.upper(), cols[0])), ("", "  "), *cell, ("", "  "), *effort_cell,
            ("quiet", row.use or msgs.LOGIN_ROLE_CUSTOM.text())]


def _width(parts: list[Part]) -> int:
    return sum(get_cwidth(text) for _name, text in parts)


# ---------------------------------------------------------------------------
# The screen
# ---------------------------------------------------------------------------

@dataclass
class _Step:
    """A flow run off the screen, in the terminal; ``provider`` is the saved
    login it works on, if any."""

    run: Callable[[], Any]
    provider: str | None = None


class _Watched:
    """A stream that remembers whether anything was written to it."""

    def __init__(self, stream: Any) -> None:
        self.stream = stream
        self.wrote = False

    def write(self, text: str) -> int:
        self.wrote = self.wrote or bool(text.strip())
        return self.stream.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


def _short(path: Path) -> str:
    home = str(Path.home())
    text = str(path)
    return "~" + text[len(home):] if home not in ("", "/") and text.startswith(home + "/") else text


def _read_env(path: Path) -> dict[str, str]:
    try:
        return dotenv.parse(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


class LoginScreen:
    """The state of `js --login`'s screen and what each key does to it."""

    DETAIL_ACTIONS = ("update", "models", "defaults", "rename", "remove")

    def __init__(self, tab: int = 0) -> None:
        self.tab = tab
        self.cursor = [0, 0, 0]
        self.offset: dict[str, int] = {}
        self.mode = "list"          # list, detail, input, confirm, pick, effort
        self.status: tuple[str, str] | None = None   # (good|bad, text)
        self.pending: _Step | None = None
        self.done = False
        self.detail_id: str | None = None
        self.detail_cursor = 0
        self.prompt = ""
        self.secret = False
        self.on_submit: Callable[[str], None] | None = None
        self.on_yes: Callable[[], None] | None = None
        self.question = ""
        self.after = "list"
        self.pick_role = ""
        self.pick_cursor = 0
        self.pick_rows: list[str] = []
        self.typed = ""
        self.chosen = ""
        self.effort_cursor = 0
        self.env_file = paths.global_env_file()
        self.settings_file = paths.global_settings_file()
        self.field = TextArea(multiline=False, wrap_lines=False, password=Condition(lambda: self.secret),
                              style="")
        self.field.buffer.on_text_changed += lambda _buffer: self._filter()
        # The environment js started with, without what dotenv.load put in
        # from the .env: a name that only came from the file is not "set in
        # the environment" once the file loses it.
        in_file = _read_env(self.env_file)
        self.environ = {name: value for name, value in os.environ.items() if in_file.get(name) != value}
        self.refresh()

    # -- data ---------------------------------------------------------------

    def refresh(self) -> None:
        """Read the logins, the model cache, the .env and the settings again."""
        # The home's own layers, the file the Roles tab writes, so an edit
        # shows even when a project here sets its own MODEL_ROLES.
        self.settings = setting_layers.collect_settings(paths.home_config_files(), env=dict(os.environ))
        self.hidden = paranoid.masks(paranoid.mode(self.settings))
        self.saved = logins.load_logins()
        self.cache = logins.load_model_cache()
        self.providers = provider_rows(self.saved, self.cache)
        self.file_values = _read_env(self.env_file)
        self.keys = key_rows(self.file_values, self.environ)
        self.shown = {row.name: login_cli._mask(row.value) if row.value else "" for row in self.keys}
        self.roles = role_rows(self.settings)
        self.choices = model_choices(self.cache)
        self.cursor = [min(c, self._count(i) - 1) for i, c in enumerate(self.cursor)]

    def _count(self, tab: int) -> int:
        """The rows of tab ``tab`` the cursor can be on: its list and the
        add rows under it."""
        return (len(self.providers) + 2, len(self.keys) + 1, len(self.roles) + 1)[tab]

    def _say(self, text: str, kind: str = "good") -> None:
        self.status = (kind, text)

    # -- keys ---------------------------------------------------------------

    def switch(self, step: int) -> None:
        self.tab = (self.tab + step) % len(TABS)
        self.mode = "list"

    def go(self, tab: int) -> None:
        self.tab = tab
        self.mode = "list"

    def move(self, step: int) -> None:
        if self.mode == "detail":
            self.detail_cursor = max(0, min(len(self.DETAIL_ACTIONS) - 1, self.detail_cursor + step))
        elif self.mode == "pick":
            self.pick_cursor = max(0, min(len(self._pick_list()) - 1, self.pick_cursor + step))
        elif self.mode == "effort":
            self.effort_cursor = max(0, min(len(EFFORTS) - 1, self.effort_cursor + step))
        elif self.mode == "list":
            self.cursor[self.tab] = max(0, min(self._count(self.tab) - 1, self.cursor[self.tab] + step))

    def back(self) -> None:
        """Esc: leave what is open, or the screen from a tab's list."""
        if self.mode == "list":
            self.done = True
        elif self.mode in ("input", "confirm"):
            self.mode = self.after
        elif self.mode == "effort":
            self.mode = "pick"
        else:
            self.mode = "list"

    def activate(self) -> None:
        """Enter."""
        if self.mode == "detail":
            self._detail_action(self.DETAIL_ACTIONS[self.detail_cursor])
        elif self.mode == "pick":
            self._choose_model()
        elif self.mode == "effort":
            self._save_role(self.pick_role, self.chosen, EFFORTS[self.effort_cursor])
        elif self.mode == "list":
            (self._enter_provider, self._enter_key, self._enter_role)[self.tab](self.cursor[self.tab])

    def clear(self) -> None:
        """d: remove a provider, clear a key, take a role back to auto."""
        index = self.cursor[self.tab]
        if self.mode == "detail":
            self._confirm_remove(self.detail_id or "")
        elif self.mode != "list":
            return
        elif self.tab == 0 and index < len(self.providers):
            self._confirm_remove(self.providers[index].id)
        elif self.tab == 1 and index < len(self.keys):
            self._clear_key(self.keys[index])
        elif self.tab == 2 and index < len(self.roles):
            self._clear_role(self.roles[index])

    def rename(self) -> None:
        """r on a provider."""
        index = self.cursor[0]
        if self.tab == 0 and self.mode == "detail" and self.detail_id:
            self._ask_rename(self.detail_id)
        elif self.tab == 0 and self.mode == "list" and index < len(self.providers):
            self._ask_rename(self.providers[index].id)

    def submit(self) -> None:
        text = self.field.text
        callback = self.on_submit
        self.mode = self.after
        if callback is not None:
            callback(text)

    def answer(self, yes: bool) -> None:
        callback = self.on_yes
        self.mode = self.after
        if yes and callback is not None:
            callback()

    def ask(self, prompt: str, on_submit: Callable[[str], None], *, text: str = "", secret: bool = False) -> None:
        self.after = self.mode if self.mode not in ("input", "confirm") else self.after
        self.mode = "input"
        self.prompt = prompt
        self.secret = secret
        self.on_submit = on_submit
        self.field.text = text
        self.field.buffer.cursor_position = len(text)

    def confirm(self, question: str, on_yes: Callable[[], None]) -> None:
        self.after = self.mode if self.mode not in ("input", "confirm") else self.after
        self.mode = "confirm"
        self.question = question
        self.on_yes = on_yes

    # -- providers ------------------------------------------------------------

    def _enter_provider(self, index: int) -> None:
        if index < len(self.providers):
            self.detail_id = self.providers[index].id
            self.detail_cursor = 0
            self.mode = "detail"
        elif index == len(self.providers):
            self.pending = _Step(_add_registry_provider)
        else:
            self.pending = _Step(lambda: login_cli._run_login("__custom__"))

    def _detail_action(self, action: str) -> None:
        login = self.saved.get(self.detail_id or "")
        if login is None:
            self.mode = "list"
            return
        if action == "update":
            self.pending = _Step(lambda: login_cli._edit_saved_provider(login), login.provider_id)
        elif action == "models":
            self.pending = _Step(lambda: login_cli._manage_models(login), login.provider_id)
        elif action == "defaults":
            self.pending = _Step(lambda: login_cli._edit_defaults(login), login.provider_id)
        elif action == "rename":
            self._ask_rename(login.provider_id)
        else:
            self._confirm_remove(login.provider_id)

    def _ask_rename(self, provider_id: str) -> None:
        def rename(name: str) -> None:
            name = name.strip()
            if not name or name == provider_id:
                return
            try:
                logins.rename_login(provider_id, name)
            except (ValueError, logins.LoginsCorruptError) as exc:
                self._say(msgs.LOGIN_PROVIDER_NOT_CHANGED.text(error=msgs.of_error(exc)), "bad")
                return
            new_id = providers.normalize_provider_id(name) or name
            self.refresh()
            if self.detail_id == provider_id:
                self.detail_id = new_id
            self.cursor[0] = next((i for i, row in enumerate(self.providers) if row.id == new_id), self.cursor[0])
            login = self.saved.get(new_id)
            problem = logins.cliproxyapi_problem(login.provider_base_url) if login and new_id == "cpa" else ""
            if problem:
                self._say(msgs.LOGIN_NOT_CLIPROXYAPI.text(problem=problem), "bad")
            else:
                self._say(msgs.LOGIN_RENAMED.text(old=provider_id, new=new_id))

        self.ask(msgs.LOGIN_RENAME.text(), rename, text=provider_id)

    def _confirm_remove(self, provider_id: str) -> None:
        def remove() -> None:
            try:
                removed = logins.remove_login(provider_id)
            except logins.LoginsCorruptError as exc:
                self._say(msgs.LOGOUT_FAILED.text(error=exc), "bad")
                return
            self.mode = "list"
            self.refresh()
            if removed:
                self._say(msgs.LOGGED_OUT.text(provider=provider_id))
            else:
                self._say(msgs.NOT_LOGGED_IN.text(provider=provider_id), "bad")

        self.confirm(msgs.LOGIN_CONFIRM_REMOVE.text(provider=provider_id), remove)

    def after_step(self, step: _Step, before: tuple[dict, dict], warned: bool) -> None:
        """Back from a flow in the terminal: read everything again and say
        what changed."""
        saved_before, cache_before = before
        self.refresh()
        added = [pid for pid in self.saved if pid not in saved_before]
        if step.provider is not None and step.provider not in self.saved:
            self.mode = "list"
        if added:
            self.cursor[0] = next(i for i, row in enumerate(self.providers) if row.id == added[0])
            self._say(msgs.PROVIDER_ADDED.text(provider=added[0],
                                               models=msgs.plural(len(self.cache.get(added[0], [])), "model")))
        elif self.saved != saved_before or self.cache != cache_before:
            changed = step.provider or next((pid for pid in self.saved if self.saved[pid] != saved_before.get(pid)
                                             or self.cache.get(pid) != cache_before.get(pid)), "")
            self._say(msgs.LOGIN_PROVIDER_UPDATED.text(provider=changed))
        elif not warned:
            self._say(msgs.LOGIN_NOTHING_CHANGED.text())

    # -- keys -----------------------------------------------------------------

    def _enter_key(self, index: int) -> None:
        if index < len(self.keys):
            self._ask_key_value(self.keys[index].name)
            return

        def named(name: str) -> None:
            name = name.strip()
            if not name:
                return
            if not _KEY_NAME.fullmatch(name):
                self._say(msgs.LOGIN_BAD_KEY_NAME.text(name=name), "bad")
                return
            self._ask_key_value(name)

        self.ask(msgs.LOGIN_ASK_KEY_NAME.text(), named)

    def _ask_key_value(self, name: str) -> None:
        def save(value: str) -> None:
            value = value.strip()
            if not value:
                self._say(msgs.LOGIN_KEY_UNCHANGED.text(name=name))
                return
            try:
                dotenv.set_value(self.env_file, name, value)
            except OSError as exc:
                self._say(msgs.LOGIN_FAILED.text(error=exc), "bad")
                return
            self.refresh()
            self.cursor[1] = next((i for i, row in enumerate(self.keys) if row.name == name), self.cursor[1])
            self._say(msgs.LOGIN_KEY_SAVED.text(name=name))

        self.ask(msgs.LOGIN_ASK_KEY_VALUE.text(name=name), save, secret=self.hidden)

    def _clear_key(self, row: KeyRow) -> None:
        if row.source == "environment":
            self._say(msgs.LOGIN_KEY_NOT_IN_FILE.text(name=row.name), "bad")
            return
        if row.name not in self.file_values:
            return

        def clear() -> None:
            try:
                dotenv.unset(self.env_file, row.name)
            except OSError as exc:
                self._say(msgs.LOGIN_FAILED.text(error=exc), "bad")
                return
            self.refresh()
            self._say(msgs.LOGIN_KEY_CLEARED.text(name=row.name))

        self.confirm(msgs.LOGIN_CONFIRM_CLEAR_KEY.text(name=row.name), clear)

    # -- roles ----------------------------------------------------------------

    def _enter_role(self, index: int) -> None:
        if index < len(self.roles):
            self._open_picker(self.roles[index].name)
            return

        def named(name: str) -> None:
            name = name.strip()
            if not name:
                return
            if not _ROLE_NAME.fullmatch(name):
                self._say(msgs.LOGIN_BAD_ROLE_NAME.text(name=name), "bad")
                return
            self._open_picker(name)

        self.ask(msgs.LOGIN_ASK_ROLE_NAME.text(), named)

    def _open_picker(self, role: str) -> None:
        self.pick_role = role
        self.mode = "pick"
        self.secret = False
        self.prompt = msgs.LOGIN_PICK_FILTER.text()
        self.field.text = ""
        own = model_roles.own(role, self.settings)
        self._filter()
        if own is not None and own[0] in self.pick_rows:
            self.pick_cursor = self.pick_rows.index(own[0])

    def _filter(self) -> None:
        if self.mode != "pick":
            return
        self.typed = self.field.text.strip()
        self.pick_rows = filter_models(self.choices, self.typed)
        self.pick_cursor = 0

    def _typed_first(self) -> bool:
        """Whether the typed text leads the picker: no cached model holds
        every word of it, so it is more likely an id than a filter."""
        words = self.typed.lower().split()
        return not any(all(word in row.lower() for word in words) for row in self.pick_rows)

    def _pick_list(self) -> list[str]:
        """The picker's rows: the matching models, and the typed text when it
        names no cached model and could be a model id: first when no model
        holds it, else last."""
        if not self.typed or self.typed in self.pick_rows or any(char.isspace() for char in self.typed):
            return list(self.pick_rows)
        return [self.typed, *self.pick_rows] if self._typed_first() else [*self.pick_rows, self.typed]

    def _choose_model(self) -> None:
        rows = self._pick_list()
        if not rows:
            return
        self.chosen = rows[self.pick_cursor]
        if self.pick_role == model_roles.DEFAULT:
            self._save_role(self.pick_role, self.chosen, None)
            return
        own = model_roles.own(self.pick_role, self.settings)
        effort = own[1] if own is not None else None
        self.effort_cursor = EFFORTS.index(effort) if effort in EFFORTS else 0
        self.mode = "effort"

    def _save_role(self, role: str, model: str, effort: str | None) -> None:
        try:
            model_roles.set_role(self.settings_file, role, model, effort)
        except (OSError, ValueError) as exc:
            self._say(msgs.LOGIN_FAILED.text(error=msgs.of_error(exc)), "bad")
            return
        self.mode = "list"
        self.refresh()
        self.cursor[2] = next((i for i, row in enumerate(self.roles) if row.name == role), self.cursor[2])
        message = msgs.LOGIN_ROLE_SET_EFFORT if effort else msgs.LOGIN_ROLE_SET
        self._say(message.text(role=role, model=model, effort=effort or ""))

    def _clear_role(self, row: RoleRow) -> None:
        if row.own is None:
            self._say(msgs.LOGIN_ROLE_NOT_SET.text(role=row.name), "bad")
            return
        try:
            model_roles.set_role(self.settings_file, row.name, None)
        except (OSError, ValueError) as exc:
            self._say(msgs.LOGIN_FAILED.text(error=msgs.of_error(exc)), "bad")
            return
        self.refresh()
        still = model_roles.own(row.name, self.settings)
        if still is None:
            self._say(msgs.LOGIN_ROLE_CLEARED.text(role=row.name))
        else:
            self._say(msgs.LOGIN_ROLE_SET.text(role=row.name, model=still[0]))

    # -- drawing --------------------------------------------------------------

    def tab_bar(self, width: int) -> list[Part]:
        parts: list[Part] = [("", " "), ("title", msgs.LOGIN_SCREEN_TITLE.text()), ("", "   ")]
        names = (msgs.LOGIN_TAB_PROVIDERS, msgs.LOGIN_TAB_KEYS, msgs.LOGIN_TAB_ROLES)
        for index, name in enumerate(names):
            label = f" {index + 1} {name.text()} "
            parts.append(("pill", label) if index == self.tab else ("label", label))
            parts.append(("", " "))
        return _fit(parts, width)

    def frame_title(self) -> str:
        if self.mode == "detail" and self.detail_id:
            return self.detail_id
        if self.mode == "pick" or (self.mode == "effort"):
            message = msgs.LOGIN_FRAME_PICK if self.mode == "pick" else msgs.LOGIN_FRAME_EFFORT
            return message.text(role=self.pick_role)
        if self.mode in ("input", "confirm") and self.after == "detail" and self.detail_id:
            return self.detail_id
        return (msgs.LOGIN_FRAME_PROVIDERS.text(path=_short(paths.login_store_dir() / "logins.toml")),
                msgs.LOGIN_FRAME_KEYS.text(path=_short(self.env_file)),
                msgs.LOGIN_FRAME_ROLES.text(path=_short(self.settings_file)))[self.tab]

    def body(self, room: int) -> tuple[list[list[Part]], int | None]:
        """The body's lines, ``room`` cells wide, and the one highlighted."""
        view = self.after if self.mode in ("input", "confirm") else self.mode
        if view == "detail":
            return self._detail_body(room)
        if view == "pick":
            return self._pick_body(room)
        if view == "effort":
            return self._effort_body(room)
        return (self._providers_body, self._keys_body, self._roles_body)[self.tab](room)

    def _providers_body(self, room: int) -> tuple[list[list[Part]], int | None]:
        rows = self.providers
        lines: list[list[Part]] = []
        if rows:
            cols = _columns([max(len(r.id) for r in rows),
                             max(get_cwidth(r.name) if r.name != r.id else 0 for r in rows),
                             max(len(msgs.plural(r.models, "model")) for r in rows)],
                            [24, 22, 12], room - 2)
            lines = [provider_line(row, cols) for row in rows]
        else:
            lines = [[("quiet", msgs.LOGIN_NO_PROVIDERS.text())]]
        lines.append([])
        lines.append([("label", msgs.LOGIN_ADD_PROVIDER.text())])
        lines.append([("label", msgs.LOGIN_ADD_ENDPOINT.text())])
        index = self.cursor[0]
        at = index if index < len(rows) else len(lines) - 2 + (index - len(rows))
        return lines, at

    def _detail_body(self, room: int) -> tuple[list[list[Part]], int | None]:
        login = self.saved.get(self.detail_id or "")
        if login is None:
            return [], None
        details = login_cli._provider_details(login, len(self.cache.get(login.provider_id, [])))
        lines: list[list[Part]] = [[("value", details[0])]]
        for detail in details[1:]:
            label, sep, value = detail.partition(": ")
            lines.append([("label", label + sep), ("value", value)] if sep else [("value", detail)])
        lines.append([])
        names = (msgs.LOGIN_UPDATE, msgs.LOGIN_MODELS, msgs.LOGIN_DEFAULTS, msgs.LOGIN_RENAME_ACTION,
                 msgs.LOGIN_REMOVE)
        start = len(lines)
        for action, name in zip(self.DETAIL_ACTIONS, names, strict=True):
            lines.append([("bad" if action == "remove" else "label", name.text())])
        return lines, start + self.detail_cursor

    def _keys_body(self, room: int) -> tuple[list[list[Part]], int | None]:
        rows = self.keys
        cols = _columns([max((len(r.name) for r in rows), default=0), max((len(r.use) for r in rows), default=0),
                         max(len(m.text()) for m in (msgs.LOGIN_KEY_IN_FILE, msgs.LOGIN_KEY_IN_ENVIRONMENT,
                                                     msgs.LOGIN_KEY_MISSING))],
                        [28, 30, 12], room - 2)
        lines = [key_line(row, self.shown.get(row.name, ""), cols) for row in rows]
        lines.append([])
        lines.append([("label", msgs.LOGIN_ADD_KEY.text())])
        index = self.cursor[1]
        return lines, index if index < len(rows) else len(lines) - 1

    def _roles_body(self, room: int) -> tuple[list[list[Part]], int | None]:
        rows = self.roles
        widths = [max(len(r.name) for r in rows),
                  max(_width(role_model(r)[0]) for r in rows),
                  max(len(role_model(r)[1]) for r in rows)]
        # The model gets the room it needs before the use text, down to 14
        # cells left for that.
        model_cap = max(12, room - min(widths[0], 24) - widths[2] - 6 - 14)
        cols = _columns(widths, [24, model_cap, 8], room)
        lines = [role_line(row, cols) for row in rows]
        lines.append([])
        lines.append([("label", msgs.LOGIN_NEW_ROLE.text())])
        index = self.cursor[2]
        return lines, index if index < len(rows) else len(lines) - 1

    def _pick_body(self, room: int) -> tuple[list[list[Part]], int | None]:
        own = model_roles.own(self.pick_role, self.settings)
        known = model_roles.BY_NAME.get(self.pick_role)
        lines: list[list[Part]] = [[("label", self.pick_role.upper()), ("", "  "),
                                    ("quiet", known.use if known else msgs.LOGIN_ROLE_CUSTOM.text())], []]
        start = len(lines)
        for choice in self._pick_list():
            if choice not in self.pick_rows:
                lines.append([("", "  "), ("label", msgs.LOGIN_PICK_TYPED.text(model=choice))])
                continue
            provider, _sep, model = choice.partition("/")
            mark = ("good", _ON) if own is not None and own[0] == choice else ("", "  ")
            lines.append([mark, ("quiet", provider + "/"), ("value", model)])
        if not self.pick_rows:
            lines.append([])
            lines.append([("quiet", msgs.LOGIN_PICK_NO_MODELS.text())])
        return lines, (start + self.pick_cursor) if self._pick_list() else None

    def _effort_body(self, room: int) -> tuple[list[list[Part]], int | None]:
        lines: list[list[Part]] = [[("label", self.pick_role.upper()), ("quiet", "  →  "), ("value", self.chosen)], []]
        row: list[Part] = [("", " ")]
        for index, effort in enumerate(EFFORTS):
            word = effort or msgs.LOGIN_EFFORT_INHERIT.text()
            row.append(("pill", f" {word} ") if index == self.effort_cursor else ("label", f" {word} "))
            row.append(("", " "))
        lines.append(row)
        return lines, None

    def hint_bar(self, width: int) -> list[Part]:
        if self.mode == "confirm":
            return _fit([("alert", " " + self.question)], width, "alert")
        if self.status is not None:
            kind, text = self.status
            part = "pill" if kind == "good" else "alert"
            return _fit([(part, " " + text)], width, part)
        hint = {"detail": msgs.LOGIN_HINT_DETAIL, "effort": msgs.LOGIN_HINT_EFFORT}.get(self.mode)
        if hint is None:
            hint = (msgs.LOGIN_HINT_PROVIDERS, msgs.LOGIN_HINT_KEYS, msgs.LOGIN_HINT_ROLES)[self.tab]
        return _fit([("hint", " " + hint.text())], width, "hint")

    def input_hint(self) -> str:
        return (msgs.LOGIN_HINT_PICK if self.mode == "pick" else msgs.LOGIN_HINT_INPUT).text()

    def lines(self, width: int, height: int) -> list[list[Part]]:
        """The whole screen, ``width`` by ``height`` cells, as lines of parts;
        an open text field is drawn as its prompt and text."""
        body_height = max(1, height - 4)
        # The edge and a space lead each body line; one cell is left free
        # at the right.
        room = max(1, width - 3)
        body, at = self.body(room)
        view = f"{self.tab}:{self.mode if self.mode not in ('input', 'confirm') else self.after}"
        top = self.offset.get(view, 0)
        if at is not None:
            if at < top:
                top = at
            elif at >= top + body_height:
                top = at - body_height + 1
        top = max(0, min(top, max(0, len(body) - body_height)))
        self.offset[view] = top
        shown = body[top:top + body_height]
        out = [self.tab_bar(width), frame_top(self.frame_title(), width)]
        for offset, line in enumerate(shown):
            selected = at is not None and top + offset == at
            out.append([("frame", _EDGE), ("", " "), *self._paint_row(_fit(line, room), selected)])
        out.extend([[("frame", _EDGE)]] * (body_height - len(shown)))
        out.append(frame_bottom(width))
        if self.mode in ("input", "pick"):
            text = "•" * len(self.field.text) if self.secret else self.field.text
            out.append(_fit([("title", f" {self.prompt} › "), ("value", text)], width))
        else:
            out.append(self.hint_bar(width))
        return out

    @staticmethod
    def _paint_row(parts: list[Part], selected: bool) -> list[Part]:
        if not selected:
            return parts
        return [(f"selected:{name}", text) for name, text in parts]

    def text(self, width: int, height: int) -> str:
        """`lines` as plain text."""
        return "\n".join("".join(text for _name, text in line).rstrip() for line in self.lines(width, height))

    # -- the application ------------------------------------------------------

    def application(self, *, input: Any = None, output: Any = None) -> Application[None]:
        pal = palette()

        def style(name: str) -> str:
            if name.startswith("selected:"):
                inner = name.split(":", 1)[1]
                colour = pal.get(inner, "") if inner in _KEEP_ON_SELECTED else pal["selected_text"]
                return f"{pal['selected']} {colour}".strip()
            return pal.get(name, "")

        def painted(parts: list[Part]) -> StyleAndTextTuples:
            return [(style(name), text) for name, text in parts]

        def size() -> tuple[int, int]:
            got = get_app().output.get_size()
            return got.columns, got.rows

        def screen_lines() -> list[list[Part]]:
            width, height = size()
            return self.lines(width, height)

        editing = Condition(lambda: self.mode in ("input", "pick"))
        confirming = Condition(lambda: self.mode == "confirm")
        browsing = ~editing & ~confirming
        picking = Condition(lambda: self.mode == "pick")
        choosing_effort = Condition(lambda: self.mode == "effort")

        body = FormattedTextControl(lambda: [frag for line in screen_lines()[2:-2] for frag in
                                             [*painted(line), ("", "\n")]][:-1], focusable=True, show_cursor=False)
        body_window = Window(body, wrap_lines=False, always_hide_cursor=True)
        label = FormattedTextControl(lambda: painted([("title", f" {self.prompt} › ")]))
        root = HSplit([
            Window(FormattedTextControl(lambda: painted(screen_lines()[0])), height=1),
            Window(FormattedTextControl(lambda: painted(screen_lines()[1])), height=1),
            body_window,
            Window(FormattedTextControl(lambda: painted(screen_lines()[-2])), height=1),
            ConditionalContainer(Window(FormattedTextControl(lambda: painted(self.hint_bar(size()[0]))), height=1),
                                 filter=~editing),
            ConditionalContainer(VSplit([
                Window(label, width=lambda: Dimension.exact(get_cwidth(f" {self.prompt} › ")), height=1),
                self.field,
                Window(FormattedTextControl(lambda: painted([("quiet", f" {self.input_hint()} ")])),
                       width=lambda: Dimension.exact(get_cwidth(f" {self.input_hint()} ")), height=1),
            ], height=1), filter=editing),
        ])
        self.field.window.style = pal["value"]

        kb = KeyBindings()

        def handler(action: Callable[[], None]) -> Callable[[KeyPressEvent], None]:
            def handle(event: KeyPressEvent) -> None:
                self.status = None
                action()
                if self.done or self.pending is not None:
                    event.app.exit()
                    return
                event.app.layout.focus(self.field if self.mode in ("input", "pick") else body_window)
            return handle

        def add(keys: Sequence[str | Keys], action: Callable[[], None], filter: Any) -> None:
            for key in keys:
                sequence = key if isinstance(key, tuple) else (key,)
                kb.add(*sequence, filter=filter)(handler(action))

        kb.add("c-c")(lambda event: event.app.exit())
        add(["tab", ("escape", "right")], lambda: self.switch(1), browsing)
        add(["s-tab", ("escape", "left")], lambda: self.switch(-1), browsing)
        for index in range(len(TABS)):
            add([str(index + 1)], lambda index=index: self.go(index), browsing)
        add(["up", "k"], lambda: self.move(-1), browsing & ~choosing_effort)
        add(["down", "j"], lambda: self.move(1), browsing & ~choosing_effort)
        add(["up", "c-p"], lambda: self.move(-1), picking)
        add(["down", "c-n"], lambda: self.move(1), picking)
        add(["pageup"], lambda: self.move(-10), browsing | picking)
        add(["pagedown"], lambda: self.move(10), browsing | picking)
        add(["left", "up", "h", "k"], lambda: self.move(-1), choosing_effort)
        add(["right", "down", "l", "j"], lambda: self.move(1), choosing_effort)
        add(["home"], lambda: self.move(-10**6), browsing)
        add(["end"], lambda: self.move(10**6), browsing)
        add(["enter"], self.activate, browsing | picking)
        add(["enter"], self.submit, editing & ~picking)
        add(["escape", "q"], self.back, browsing)
        add(["escape"], self.back, editing)
        add(["d", "delete", "backspace"], self.clear, browsing)
        add(["r"], self.rename, browsing)

        @kb.add(Keys.Any, filter=confirming)
        def _(event: KeyPressEvent) -> None:
            handler(lambda: self.answer(event.data.lower() == "y"))(event)

        app: Application[None] = Application(layout=Layout(root, focused_element=body_window), key_bindings=kb,
                                             full_screen=True, input=input, output=output)
        app.timeoutlen = 0.3
        app.ttimeoutlen = 0.05
        if self.mode in ("input", "pick"):
            app.layout.focus(self.field)
        return app


def _add_registry_provider() -> None:
    provider_id = login_cli._select_provider()
    if provider_id is not None:
        login_cli._run_login(provider_id)


def _terminal() -> tuple[Any, Any]:
    """The input and output each run of the screen draws on; (None, None)
    is the terminal js runs in. Tests put a pipe here."""
    return None, None


def _run_step(step: _Step) -> bool:
    """Run ``step`` in the terminal; whether it warned. After a warning the
    terminal waits for Enter, so it is read before the screen comes back."""
    watched = _Watched(sys.stderr)
    sys.stderr = watched
    try:
        step.run()
    finally:
        sys.stderr = watched.stream
    if watched.wrote:
        try:
            input(msgs.LOGIN_BACK_TO_SCREEN.text() + " ")
        except (EOFError, KeyboardInterrupt, OSError):
            print()
    return watched.wrote


def run(tab: int = 0) -> int:
    """`js --login` with no provider: the screen until the operator leaves."""
    screen = LoginScreen(tab)
    while True:
        terminal_input, terminal_output = _terminal()
        screen.application(input=terminal_input, output=terminal_output).run()
        step, screen.pending = screen.pending, None
        if step is None:
            return 0
        before = (dict(screen.saved), dict(screen.cache))
        warned = _run_step(step)
        screen.after_step(step, before, warned)
