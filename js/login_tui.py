"""`js --login`: one full-screen app for everything js logs in with and runs on.

Four tabs, each a stack of views (`js.login_tui_kit.View`):

  Providers  the saved logins; add one from every provider js knows or as a
             custom endpoint, update, fetch and pick its models, set its
             defaults, test it, rename or remove it (`js.login_tui_providers`).
  Keys       the keys js asks for at install (`install.KEYS`) and any other
             name in ~/.js/etc/auth/.env, edited in place.
  Roles      the models, in order of choice, and an effort per role
             (`js.model_roles`); DEFAULT is js's main model and effort,
             MODEL and EFFORT.
  Settings   every setting `/set` changes, in tabs and sections, each
             described for a human, saved to ~/.js/settings.json at once
             (`js.login_tui_settings`).

Nothing here leaves the screen: every form, picker and checklist is drawn
in it, and slow work (fetching models, a test request) runs in a thread
while the screen shows it working. The whole screen is drawn from
`LoginScreen.lines`, plain parts of text, in the colours of the theme's
/fset roles, so it can be drawn and driven without a terminal.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.input import create_input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from prompt_toolkit.output import create_output
from prompt_toolkit.utils import get_cwidth

from . import (
    dotenv,
    install,
    logins,
    messages as msgs,
    model_roles,
    paranoid,
    paths,
    providers,
    settings_file,
)
from .login_tui_kit import (
    BOTTOM,
    EDGE,
    FADE_EDGE,
    KEEP_ON_SELECTED,
    MID,
    OFF,
    ON,
    POINTER,
    THUMB,
    TOP,
    TRACK,
    Body,
    Line,
    ListPicker,
    ListView,
    PickItem,
    PromptView,
    View,
    described,
    fade_rule,
    fit,
    frame_line,
    keys_hint,
    pad,
    page_keys,
    palette,
    width,
    wrap,
)
from .login_tui_models import EffortPicker, ModelFacts, ModelPicker
from .login_tui_providers import (
    Draft,
    ProviderDetail,
    ProviderForm,
    ProvidersView,
    open_models,
)
from .login_tui_settings import Collected, SettingsView, collect, entries
from .text_layout import elide

TABS = ("providers", "keys", "roles", "settings")
_TAB_NAMES = (msgs.LOGIN_TAB_PROVIDERS, msgs.LOGIN_TAB_KEYS, msgs.LOGIN_TAB_ROLES, msgs.LOGIN_TAB_SETTINGS)
_KEY_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ROLE_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")
# What each stock role is for, as its description says it.
_ROLE_ABOUT = {
    "tiny": msgs.LOGIN_ROLE_ABOUT_TINY, "smol": msgs.LOGIN_ROLE_ABOUT_SMOL, "vision": msgs.LOGIN_ROLE_ABOUT_VISION, "fast": msgs.LOGIN_ROLE_ABOUT_FAST,
    "slow": msgs.LOGIN_ROLE_ABOUT_SLOW, "visual-design": msgs.LOGIN_ROLE_ABOUT_VISUAL_DESIGN,
    "look": msgs.LOGIN_ROLE_ABOUT_LOOK, "do": msgs.LOGIN_ROLE_ABOUT_DO,
    "check": msgs.LOGIN_ROLE_ABOUT_CHECK, "custom": msgs.LOGIN_ROLE_ABOUT_CUSTOM,
}
_KEY_NAMES = {"c-m": "enter", "c-j": "enter", "c-i": "tab", "c-h": "backspace", "c-?": "backspace"}


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class KeyRow:
    """A key: what it is for, where the value js uses comes from (`file`
    for the .env, `environment`, or `missing`), that value, and whether the
    .env holds one too."""

    name: str
    use: str
    source: str
    value: str
    in_file: bool = False


def key_rows(file_values: Mapping[str, str], environ: Mapping[str, str],
             keys: Sequence[tuple[str, str]] = install.KEYS) -> list[KeyRow]:
    """``keys`` in their order, then every other name the .env sets, in the
    file's order. ``environ`` is the environment js was started with,
    without what it read from the .env; it wins over the .env, as
    `dotenv.load` lets it."""
    known = dict(keys)
    rows: list[KeyRow] = []
    for name in [*known, *(name for name in file_values if name not in known)]:
        in_file = bool(file_values.get(name, "").strip())
        if environ.get(name, "").strip():
            source, value = "environment", environ[name]
        elif in_file:
            source, value = "file", file_values[name]
        else:
            source, value = "missing", ""
        rows.append(KeyRow(name, known.get(name, ""), source, value, in_file))
    return rows


def _read_env(path: Path) -> dict[str, str]:
    try:
        return dotenv.parse(path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return {}


def _key_setting_help(name: str) -> str:
    """What the Settings tab says of the setting a key feeds, if one does."""
    for entry in entries():
        if entry.spec is not None and name in (entry.spec.env, f"JS_{entry.name}"):
            return entry.help
    return ""


# Where a key comes from: its dot, the word and colour a row has for it.
_KEY_SOURCES = {
    "file": ("good", ON, msgs.LOGIN_KEY_IN_FILE, "quiet"),
    "environment": ("money", ON, msgs.LOGIN_KEY_IN_ENVIRONMENT, "money"),
    "missing": ("quiet", OFF, msgs.LOGIN_KEY_MISSING, "quiet"),
}


class KeysView(ListView):
    """The keys in ~/.js/etc/auth/.env and the ones js asks for."""

    adds = (msgs.LOGIN_ADD_KEY,)

    @property
    def rows(self) -> list[KeyRow]:  # type: ignore[override]
        return self.app.keys

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_KEYS.text()), ("quiet", " · "), ("label", settings_file.shown(self.app.env_file))]

    def body(self, room: int, height: int) -> Body:
        rows = self.rows
        name_w = min(28, max((len(row.name) for row in rows), default=8))
        source_w = max(get_cwidth(word.text()) for _dot, _mark, word, _style in _KEY_SOURCES.values())
        # What a key is for gives way to its value on a narrow screen.
        use_w = max(8, min(30, max((get_cwidth(row.use) for row in rows), default=0),
                           room - 2 - name_w - source_w - 6 - 22))

        def draw(_index: int, row: KeyRow) -> Line:
            dot, mark, word, style = _KEY_SOURCES[row.source]
            return [(dot, mark + " "), ("value" if row.source != "missing" else "plain", pad(row.name, name_w)),
                    ("", "  "), ("label", pad(row.use, use_w)), ("", "  "), (style, pad(word.text(), source_w)),
                    ("", "  "), ("plain", logins.mask_key(row.value, self.app.hidden))]

        self.cursor = min(self.cursor, len(rows))
        title, foot = self._describe(rows, room)
        return self.listed(rows, draw, foot=foot, foot_title=title)

    def _describe(self, rows: list[KeyRow], room: int) -> tuple[Line, list[Line]]:
        if self.cursor >= len(rows):
            return [("label", msgs.LOGIN_ADD_KEY.text())], described(msgs.LOGIN_ADD_KEY_HELP.text(), room)
        row = rows[self.cursor]
        text = _key_setting_help(row.name) or (msgs.LOGIN_KEY_USED_BY.text(use=row.use) if row.use
                                                  else msgs.LOGIN_KEY_EXTRA_HELP.text())
        extra: list[Line] = []
        where = {"file": msgs.LOGIN_KEY_WHERE_FILE.text(path=settings_file.shown(self.app.env_file)),
                 "environment": msgs.LOGIN_KEY_WHERE_ENV.text(),
                 "missing": msgs.LOGIN_KEY_WHERE_MISSING.text()}[row.source]
        extra += [[("quiet", line)] for line in wrap(where, room)]
        if row.source == "environment" and row.in_file:
            extra += [[("money", line)] for line in wrap(msgs.LOGIN_KEY_SHADOWED.text(), room)]
        extra += [[("quiet", line)] for line in wrap(msgs.LOGIN_KEY_RESTART.text(), room)]
        return [("value", row.name)], described(text, room, extra)

    def hints(self) -> str:
        return msgs.LOGIN_HINT_KEYS.text()

    def key(self, key: str, data: str = "") -> bool:
        rows = self.rows
        row = rows[self.cursor] if self.cursor < len(rows) else None
        step = page_keys(key, letters=True)
        if step is not None:
            self.move(step)
        elif key in ("a", "+") or key == "enter" and row is None:
            self.ask_name()
        elif row is None:
            return False
        elif key == "enter":
            self.ask_value(row.name)
        elif key in ("d", "delete"):
            self.clear(row)
        else:
            return False
        return True

    def show(self, name: str) -> None:
        names = [row.name for row in self.rows]
        if name in names:
            self.cursor = names.index(name)

    def ask_name(self) -> None:
        def named(text: str) -> str | None:
            text = text.strip()
            if not text:
                return None
            if not _KEY_NAME.fullmatch(text):
                return msgs.LOGIN_BAD_KEY_NAME.text(name=text)
            self.ask_value(text)
            return None

        self.app.push(PromptView(self.app, msgs.LOGIN_FRAME_ADD_KEY.text(), msgs.LOGIN_FIELD_KEY_NAME.text(), named,
                                 help_text=msgs.LOGIN_ADD_KEY_HELP.text(), placeholder="EXAMPLE_API_KEY"))

    def ask_value(self, name: str) -> None:
        def save(value: str) -> str | None:
            value = value.strip()
            if not value:
                self.app.say(msgs.LOGIN_KEY_UNCHANGED.text(name=name))
                return None
            try:
                dotenv.set_value(self.app.env_file, name, value)
            except OSError as exc:
                return msgs.LOGIN_FAILED.text(error=exc)
            self.app.refresh()
            self.show(name)
            self.app.say(msgs.LOGIN_KEY_SAVED.text(name=name))
            return None

        current = self.app.file_values.get(name, "")
        help_text = _key_setting_help(name) or msgs.LOGIN_KEY_VALUE_HELP.text()
        self.app.push(PromptView(self.app, msgs.LOGIN_FRAME_KEY.text(name=name), name, save, text=current, secret=True,
                                 help_text=help_text, placeholder=msgs.LOGIN_KEY_PASTE.text()))

    def clear(self, row: KeyRow) -> None:
        if not row.in_file:
            if row.source == "environment":
                self.app.say(msgs.LOGIN_KEY_NOT_IN_FILE.text(name=row.name), "bad")
            return

        def clear() -> None:
            try:
                dotenv.unset(self.app.env_file, row.name)
            except OSError as exc:
                self.app.say(msgs.LOGIN_FAILED.text(error=exc), "bad")
                return
            self.app.refresh()
            self.app.say(msgs.LOGIN_KEY_CLEARED.text(name=row.name))

        self.app.confirm(msgs.LOGIN_CONFIRM_CLEAR_KEY.text(name=row.name), clear)


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RoleRow:
    """A role: its own (choices, effort), None when it has none, and what it
    runs on here (`model_roles.resolve`), its own or one it falls back to."""

    name: str
    use: str
    own: tuple[str | list[str], str | None] | None
    auto: model_roles.Assignment | None


def role_rows(settings: dict | None) -> list[RoleRow]:
    """Every role `model_roles.names` gives, in its order."""
    known = model_roles.listed()
    return [RoleRow(name, role.use if (role := model_roles.BY_NAME.get(name)) else "", model_roles.own(name, settings),
                    model_roles.resolve(name, settings, known=known)) for name in model_roles.names(settings)]


def _joined(model: str | list[str]) -> str:
    return ", ".join(model_roles.choices(model))


def role_cell(row: RoleRow) -> Line:
    """What a role runs on: `provider/model · effort`, and of how many
    choices, or what it falls back to."""
    if row.auto is None:
        if model_roles.of_subagent(row.name):
            return [("quiet", msgs.LOGIN_ROLE_AUTO_MAIN.text())]
        return [("quiet", msgs.LOGIN_ROLE_UNSET.text())] if row.own is None else [("bad", msgs.LOGIN_CHOICE_NOTHING.text())]
    if row.own is None:
        return [("quiet", msgs.LOGIN_ROLE_AUTO.text(model=row.auto.model))]
    provider, slash, bare = row.auto.model.partition("/")
    count = len(model_roles.choices(row.own[0]))
    return ([("quiet", provider + slash), ("value", bare)] + ([("quiet", " · "), ("money", row.own[1])] if row.own[1] else [])
            + ([("quiet", " " + msgs.LOGIN_ROLE_CHOICES.text(count=count))] if count > 1 else []))


class RolesView(ListView):
    """What each role runs on and its effort; DEFAULT first, as js's main model."""

    adds = (msgs.LOGIN_NEW_ROLE,)

    @property
    def rows(self) -> list[RoleRow]:  # type: ignore[override]
        return self.app.roles

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_ROLES.text()), ("quiet", " · "), ("label", settings_file.shown(self.app.settings_file))]

    def body(self, room: int, height: int) -> Body:
        rows = self.rows
        cells = [role_cell(row) for row in rows]
        name_w = min(16, max(len(row.name) for row in rows)) + 1
        model_w = max(16, min(max(map(width, cells)) + 2, room - name_w - 4 - 20))
        head = [[("quiet", "  " + pad(msgs.LOGIN_ROLES_COL_ROLE.text(), name_w)), ("", "  "),
                 ("quiet", pad(msgs.LOGIN_ROLES_COL_MODEL.text(), model_w)), ("", "  "),
                 ("quiet", msgs.LOGIN_ROLES_COL_USE.text())]]

        def draw(index: int, row: RoleRow) -> Line:
            return [("good", ON + " ") if row.own is not None else ("quiet", OFF + " "),
                    ("title" if row.name == model_roles.DEFAULT else "label", pad(row.name.upper(), name_w)), ("", "  "),
                    *fit(cells[index], model_w), ("", "  "), ("quiet", row.use or msgs.LOGIN_ROLE_CUSTOM.text())]

        self.cursor = min(self.cursor, len(rows))
        title, foot = self._describe(rows, room)
        return self.listed(rows, draw, head=head, foot=foot, foot_title=title)

    def _describe(self, rows: list[RoleRow], room: int) -> tuple[Line, list[Line]]:
        if self.cursor >= len(rows):
            return [("label", msgs.LOGIN_NEW_ROLE.text())], described(msgs.LOGIN_NEW_ROLE_HELP.text(), room)
        row = rows[self.cursor]
        known = model_roles.BY_NAME.get(row.name)
        if row.name == model_roles.DEFAULT:
            text = msgs.LOGIN_ROLE_DEFAULT_HELP.text()
        elif known is not None:
            text = _ROLE_ABOUT[row.name].text() if row.name in _ROLE_ABOUT else known.use
        else:
            text = msgs.LOGIN_ROLE_CUSTOM_HELP.text(role=row.name)
        extra: list[Line] = []
        if row.own is not None and row.own[0] != (row.auto and row.auto.model):
            extra.append([("label", elide(msgs.LOGIN_ROLE_CHOSEN.text(choices=_joined(row.own[0])), room))])
        chain = model_roles.chain(row.name)[1:]
        if chain:
            extra.append([("quiet", elide(msgs.LOGIN_ROLE_FALLS_BACK.text(chain=" → ".join(chain)), room))])
        if known is not None and not known.wired:
            extra.append([("money", elide(msgs.LOGIN_ROLE_NOT_WIRED.text(), room))])
        if row.name == model_roles.DEFAULT:
            for key in ("MODEL", "EFFORT"):
                source = self.app.collected.sources.get(key)
                if source is not None and source != self.app.settings_file:
                    extra.append([("money", elide(msgs.LOGIN_ROLE_DEFAULT_FROM.text(setting=key, path=settings_file.shown(source)),
                                                room))])
        return [("value", row.name.upper())], described(text, room, extra)

    def hints(self) -> str:
        return msgs.LOGIN_HINT_ROLES.text()

    def key(self, key: str, data: str = "") -> bool:
        rows = self.rows
        row = rows[self.cursor] if self.cursor < len(rows) else None
        step = page_keys(key, letters=True)
        if step is not None:
            self.move(step)
        elif key in ("n", "+") or key == "enter" and row is None:
            self.ask_new()
        elif row is None:
            return False
        elif key in ("enter", "f"):
            self.open(row.name)
        elif key == "e" and row.own is None:
            self.app.say(msgs.LOGIN_ROLE_NEEDS_MODEL.text(role=row.name), "bad")
        elif key == "e":
            self.pick_effort(row.name, row.own[0])
        elif key in ("d", "delete"):
            self.clear(row)
        else:
            return False
        return True

    def roles_holding(self, choice: str) -> list[str]:
        held = [(row.name, row.own[1]) for row in self.rows
                if row.own is not None and choice in (*model_roles.choices(row.own[0]), row.auto and row.auto.model)]
        return [name + (f" ({effort})" if effort else "") for name, effort in held]

    def open(self, role: str) -> None:
        """A role's choices, with the model picker over them while it has
        none; DEFAULT takes one model."""
        own = model_roles.own(role, self.app.collected.settings)
        if role == model_roles.DEFAULT:
            self.pick_model(role, lambda model: self.pick_effort(role, model), own[0] if own else None)
            return
        self.app.push(ChoicesView(self, role))
        if own is None:
            def first(model: str) -> None:
                self.app.pop()
                self.pick_effort(role, model)

            self.pick_model(role, first)

    def pick_model(self, role: str, on_pick: Callable[[str], None], current: str | None = None) -> None:
        self.app.push(ModelPicker(self.app, msgs.LOGIN_FRAME_PICK.text(role=role.upper()), on_pick,
                                  current=current, roles=self.roles_holding))

    def pick_effort(self, role: str, model: str | list[str]) -> None:
        own = model_roles.own(role, self.app.collected.settings)
        current = own[1] if own is not None else None
        if role == model_roles.DEFAULT:
            from . import settings as _s

            stock = _s.default_value("EFFORT") or msgs.LOGIN_EFFORT_NONE.text()
            inherit, inherit_help = msgs.LOGIN_EFFORT_STOCK.text(), msgs.LOGIN_EFFORT_STOCK_HELP.text(effort=stock)
            if self.app.collected.sources.get("EFFORT") is None:
                current = None
        else:
            means = msgs.LOGIN_EFFORT_MEANS_MAIN if model_roles.of_subagent(role) else msgs.LOGIN_EFFORT_MEANS_INHERIT
            inherit, inherit_help = msgs.LOGIN_EFFORT_AUTO.text(), means.text()
        runs = next((one for choice in model_roles.choices(model) for one in model_roles.models_of(choice, self.app.listed)),
                    _joined(model))
        self.app.push(EffortPicker(self.app, msgs.LOGIN_FRAME_EFFORT.text(role=role.upper()), role, runs, current,
                                   lambda effort: self.save(role, model, effort), inherit=inherit,
                                   inherit_help=inherit_help))

    def save(self, role: str, model: str | list[str], effort: str | None) -> None:
        try:
            model_roles.set_role(self.app.settings_file, role, model, effort)
        except (OSError, ValueError) as exc:
            self.app.say(msgs.LOGIN_FAILED.text(error=msgs.of_error(exc)), "bad")
            return
        self.app.reload_settings()
        names = [row.name for row in self.rows]
        if role in names:
            self.cursor = names.index(role)
        now = model_roles.own(role, self.app.collected.settings)
        if now is None or now[0] != model:
            self.app.say(msgs.LOGIN_ROLE_SHADOWED.text(role=role), "bad")
            return
        shown_effort = now[1] or ""
        message = msgs.LOGIN_ROLE_SET_EFFORT if shown_effort else msgs.LOGIN_ROLE_SET
        self.app.say(message.text(role=role, model=_joined(model), effort=shown_effort))

    def ask_new(self) -> None:
        def named(text: str) -> str | None:
            name = text.strip().lower()
            if not name:
                return None
            if not _ROLE_NAME.fullmatch(name):
                return msgs.LOGIN_BAD_ROLE_NAME.text(name=name)
            if name in model_roles.names(self.app.collected.settings):
                return msgs.LOGIN_ROLE_EXISTS.text(role=name)
            self.open(name)
            return None

        self.app.push(PromptView(self.app, msgs.LOGIN_FRAME_NEW_ROLE.text(), msgs.LOGIN_FIELD_ROLE_NAME.text(), named,
                                 help_text=msgs.LOGIN_NEW_ROLE_HELP.text(), placeholder="review"))

    def clear(self, row: RoleRow) -> None:
        if row.own is None:
            self.app.say(msgs.LOGIN_ROLE_NOT_SET.text(role=row.name), "bad")
            return
        question = (msgs.LOGIN_CONFIRM_REMOVE_ROLE if row.name not in model_roles.BY_NAME else
                    msgs.LOGIN_CONFIRM_CLEAR_DEFAULT if row.name == model_roles.DEFAULT else msgs.LOGIN_CONFIRM_CLEAR_ROLE)
        self.app.confirm(question.text(role=row.name), lambda: self.unset(row.name))

    def unset(self, role: str) -> None:
        try:
            model_roles.set_role(self.app.settings_file, role, None)
        except (OSError, ValueError) as exc:
            self.app.say(msgs.LOGIN_FAILED.text(error=msgs.of_error(exc)), "bad")
            return
        self.app.reload_settings()
        still = model_roles.own(role, self.app.collected.settings)
        if still is not None:
            self.app.say(msgs.LOGIN_ROLE_STILL.text(role=role, model=_joined(still[0])))
        else:
            self.app.say((msgs.LOGIN_ROLE_CLEARED if role in model_roles.BY_NAME else msgs.LOGIN_ROLE_REMOVED).text(role=role))


class ChoicesView(ListView):
    """A role's choices in order, what each is here, and which one js runs now."""

    adds = (msgs.LOGIN_ADD_FAMILY, msgs.LOGIN_ADD_MODEL)

    def __init__(self, roles: RolesView, role: str) -> None:
        super().__init__(roles.app)
        self.roles, self.role = roles, role

    @property
    def rows(self) -> list[str]:  # type: ignore[override]
        own = model_roles.own(self.role, self.app.collected.settings)
        return model_roles.choices(own[0]) if own else []

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_CHOICES.text(role=self.role.upper())), ("quiet", " · "),
                ("label", settings_file.shown(self.app.settings_file))]

    def body(self, room: int, height: int) -> Body:
        rows, listed = self.rows, self.app.listed
        here = [model_roles.models_of(choice, listed) for choice in rows]
        runs = next((index for index, models in enumerate(here) if models), None)
        choice_w = min(max([*map(get_cwidth, rows), 16]), max(16, room - 34))

        def what(choice: str, models: list[str]) -> str:
            if model_roles.FAMILY.fullmatch(choice):
                return (msgs.LOGIN_CHOICE_NOTHING if not models else msgs.LOGIN_CHOICE_MORE if len(models) > 1
                        else msgs.LOGIN_CHOICE_ONE).text(model=models[0] if models else "", more=len(models) - 1)
            return (msgs.LOGIN_CHOICE_NO_LOGIN if not models else msgs.LOGIN_CHOICE_HERE if choice in listed
                    else msgs.LOGIN_CHOICE_UNLISTED).text()

        def draw(index: int, choice: str) -> Line:
            now = index == runs
            return [("good", ON + " ") if now else ("quiet", OFF + " "), ("quiet", f"{index + 1:>2} "),
                    ("value", pad(choice, choice_w)), ("", "  "),
                    ("plain" if here[index] else "bad", what(choice, here[index])),
                    *([("good", "  " + msgs.LOGIN_CHOICE_RUNS.text())] if now else [])]

        self.cursor = min(self.cursor, len(rows) + len(self.adds) - 1)
        models = here[self.cursor] if self.cursor < len(rows) else []
        extra: list[Line] = [[("label", line)] for line in wrap(msgs.LOGIN_CHOICE_ORDER.text(models=", ".join(models)), room)
                             ] if len(models) > 1 else []
        return self.listed(rows, draw, foot=described(msgs.LOGIN_CHOICES_HELP.text(), room, extra),
                           foot_title=[("value", rows[self.cursor])] if self.cursor < len(rows) else [])

    def hints(self) -> str:
        return msgs.LOGIN_HINT_CHOICES.text()

    def key(self, key: str, data: str = "") -> bool:
        rows, at = self.rows, self.cursor
        on = at < len(rows)
        step = page_keys(key, letters=True)
        if step is not None:
            self.move(step)
        elif key == "escape":
            self.app.pop()
        elif key == "f" or key == "enter" and at == len(rows):
            self.pick_family()
        elif key == "m" or key == "enter" and at == len(rows) + 1:
            self.roles.pick_model(self.role, lambda model: self.put(len(rows), model))
        elif not on:
            return False
        elif key == "enter" and (family := model_roles.FAMILY.fullmatch(rows[at])):
            self.ask_version(at, family[1], family[2])
        elif key == "enter":
            self.roles.pick_model(self.role, lambda model: self.put(at, model), rows[at])
        elif key in ("K", "s-up", "J", "s-down"):
            to = at + (1 if key in ("J", "s-down") else -1)
            if 0 <= to < len(rows):
                rows = [*rows]
                rows.insert(to, rows.pop(at))
                self.save(rows, to)
        elif key in ("d", "delete"):
            self.app.confirm(msgs.LOGIN_CONFIRM_REMOVE_CHOICE.text(role=self.role, choice=rows[at]),
                             lambda: self.save([*rows[:at], *rows[at + 1:]], at))
        elif key == "e":
            self.roles.pick_effort(self.role, rows)
        else:
            return False
        return True

    def pick_family(self) -> None:
        """A family out of those the logins' models are of, then its lowest version."""
        newest = model_roles.families(self.app.listed)
        family_w = max(map(get_cwidth, newest), default=0) + 2
        items = [PickItem((family, version), [("value", pad(family, family_w)), ("money", pad(version, 6)), ("quiet", model)],
                          search=family) for family, (version, model) in newest.items()]
        self.app.push(ListPicker(self.app, msgs.LOGIN_FRAME_FAMILY.text(role=self.role.upper()), items,
                                 lambda picked: self.ask_version(len(self.rows), *picked),
                                 placeholder=msgs.LOGIN_FAMILY_PLACEHOLDER.text()))

    def ask_version(self, at: int, family: str, version: str) -> None:
        def typed(text: str) -> str | None:
            choice = f"{family} >= {text.strip()}"
            if not model_roles.FAMILY.fullmatch(choice):
                return msgs.LOGIN_BAD_VERSION.text(version=text.strip())
            self.put(at, choice)
            return None

        self.app.push(PromptView(self.app, family, msgs.LOGIN_FIELD_VERSION.text(), typed, text=version,
                                 help_text=msgs.LOGIN_VERSION_HELP.text(family=family)))

    def put(self, at: int, choice: str) -> None:
        """``choice`` in place ``at``, or under the last one."""
        rows = self.rows
        if choice in rows and rows.index(choice) != at:
            self.cursor = rows.index(choice)
            self.app.say(msgs.LOGIN_CHOICE_THERE.text(role=self.role, choice=choice), "bad")
            return
        self.save([*rows[:at], choice, *rows[at + 1:]], at)

    def save(self, rows: list[str], cursor: int) -> None:
        if not rows:
            self.roles.unset(self.role)
            return
        own = model_roles.own(self.role, self.app.collected.settings)
        self.roles.save(self.role, rows[0] if len(rows) == 1 else rows, own[1] if own else None)
        self.cursor = max(0, min(cursor, len(rows) - 1))


# ---------------------------------------------------------------------------
# The screen
# ---------------------------------------------------------------------------

def key_name(press: Any) -> str:
    """A key press as the views name it: `enter`, `up`, `c-s`, `a`."""
    key = press.key
    name = key.value if isinstance(key, Keys) else str(key)
    if name == Keys.BracketedPaste.value:
        return "paste"
    return _KEY_NAMES.get(name, name)


class LoginScreen:
    """The state of `js --login`'s screen: the data it shows, a stack of
    views per tab, and what is said at the bottom."""

    def __init__(self, tab: str = "providers") -> None:
        self.env_file = paths.global_env_file()
        self.settings_file = paths.global_settings_file()
        # The environment js started with, without what dotenv.load put in
        # from the .env: a name that only came from the file is not "set in
        # the environment" once the file loses it.
        in_file = _read_env(self.env_file)
        self.environ = {name: value for name, value in os.environ.items() if in_file.get(name) != value}
        self.facts = ModelFacts(lambda: self.call_soon(lambda: None))
        self.status: tuple[str, str] | None = None
        self.question: tuple[str, Callable[[], None]] | None = None
        self.done = False
        self.jobs = 0
        self.app: Application[None] | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.tab_spans: list[tuple[int, int, int]] = []
        # Of the body as it was last drawn: its head's lines, all its lines
        # and the rows they had.
        self.drawn = (0, 0, 0)
        self.reload_settings()
        self.refresh()
        self.stacks: list[list[View]] = [[ProvidersView(self)], [KeysView(self)], [RolesView(self)],
                                         [SettingsView(self)]]
        self.tab = TABS.index(tab) if tab in TABS else 0

    # -- data ---------------------------------------------------------------------

    def reload_settings(self) -> None:
        """Read every settings layer again (a theme change recolours the screen)."""
        self.collected: Collected = collect()
        # As a run started here would: every layer, the environment and the
        # command line's --extra.
        self.hidden = paranoid.masks(paranoid.mode())
        self.roles = role_rows(self.collected.settings)
        self.pal = palette()

    def refresh(self) -> None:
        """Read the logins, the model cache and the .env again."""
        self.saved = dict(sorted(logins.load_logins().items()))
        self.known = {pid: providers.provider_for_login(pid) for pid in self.saved}
        self.cache = logins.load_model_cache()
        self.listed = model_roles.listed()
        self.roles = role_rows(self.collected.settings)
        self.file_values = _read_env(self.env_file)
        self.keys = key_rows(self.file_values, self.environ)

    # -- views ----------------------------------------------------------------------

    def top(self) -> View:
        return self.stacks[self.tab][-1]

    def push(self, view: View) -> None:
        self.stacks[self.tab].append(view)

    def pop(self) -> None:
        stack = self.stacks[self.tab]
        if len(stack) > 1:
            stack.pop()

    def back_to_root(self) -> None:
        del self.stacks[self.tab][1:]

    def go_tab(self, name: str) -> None:
        self.tab = TABS.index(name)

    def open_key(self, name: str) -> None:
        """The Keys tab, on key ``name``; asking for its value when the
        .env does not have it."""
        self.go_tab("keys")
        view = self.stacks[self.tab][0]
        assert isinstance(view, KeysView)
        self.back_to_root()
        view.show(name)
        if not any(row.name == name for row in view.rows):
            view.ask_value(name)

    def land_on(self, pid: str) -> None:
        """The Providers list, on login ``pid``, with its details open."""
        providers_view = self.stacks[0][0]
        assert isinstance(providers_view, ProvidersView)
        providers_view.show(pid)
        if self.tab == 0 and len(self.stacks[0]) == 1 and pid in self.saved:
            self.push(ProviderDetail(self, pid))

    def renamed(self, old: str, new: str) -> None:
        for view in self.stacks[0]:
            if isinstance(view, ProviderDetail) and view.pid == old:
                view.pid = new
        providers_view = self.stacks[0][0]
        assert isinstance(providers_view, ProvidersView)
        providers_view.show(new)

    def removed(self, pid: str) -> None:
        self.stacks[0] = [view for view in self.stacks[0]
                          if not (isinstance(view, ProviderDetail) and view.pid == pid)]

    def open_provider(self, name: str, models: bool = False) -> None:
        """Where `js --login NAME` and `js --models-edit NAME` open: a saved
        login's details or its models; else the form that adds it."""
        pid = providers.normalize_provider_id(name) or name
        self.tab = 0
        providers_view = self.stacks[0][0]
        assert isinstance(providers_view, ProvidersView)
        if pid in self.saved:
            providers_view.show(pid)
            self.push(ProviderDetail(self, pid))
            if models:
                open_models(self, pid)
        elif models:
            self.say(msgs.LOGIN_NO_CACHED_MODELS.text(provider=pid), "bad")
        else:
            self.push(ProviderForm(self, Draft.new(pid)))

    # -- what is said ---------------------------------------------------------------

    def say(self, text: str, kind: str = "good") -> None:
        self.status = (kind, text)

    def confirm(self, question: str, on_yes: Callable[[], None]) -> None:
        self.question = (question, on_yes)

    # -- background work --------------------------------------------------------------

    def invalidate(self) -> None:
        if self.app is not None:
            self.app.invalidate()

    def call_soon(self, action: Callable[[], None]) -> None:
        """Run ``action`` on the screen's loop (from a worker thread)."""
        def run() -> None:
            action()
            self.invalidate()

        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(run)
        else:
            run()

    def job(self, work: Callable[[], Any], done: Callable[[Any, BaseException | None], None]) -> None:
        """Run ``work`` in a thread; ``done`` gets its result or its error
        on the screen's loop. The screen redraws while any job runs."""
        self.jobs += 1

        def finish(result: Any, error: BaseException | None) -> None:
            self.jobs -= 1
            done(result, error)

        def run() -> None:
            try:
                result, error = work(), None
            except Exception as exc:  # noqa: BLE001 - every failure is shown on the screen
                result, error = None, exc
            self.call_soon(lambda: finish(result, error))

        threading.Thread(target=run, daemon=True).start()
        if self.app is not None and self.jobs == 1:
            self.app.create_background_task(self._tick())

    async def _tick(self) -> None:
        while self.jobs > 0:
            self.invalidate()
            await asyncio.sleep(0.1)
        self.invalidate()

    # -- keys and the mouse -----------------------------------------------------------

    def key(self, key: str, data: str = "") -> None:
        if key == "c-c":
            self.done = True
            return
        if self.question is not None:
            question, on_yes = self.question
            self.question = None
            if key in ("y", "Y"):
                on_yes()
            else:
                self.say(msgs.LOGIN_NOTHING_CHANGED.text())
            return
        self.status = None
        view = self.top()
        root = len(self.stacks[self.tab]) == 1
        if not view.typing:
            if key in ("tab", "s-tab"):
                self.tab = (self.tab + (1 if key == "tab" else -1)) % len(TABS)
                return
            if key in ("1", "2", "3", "4"):
                self.tab = int(key) - 1
                return
        if view.key(key, data):
            return
        if root and key in ("escape", "q") and not view.typing:
            self.done = True

    def mouse(self, event: MouseEvent) -> None:
        if event.event_type == MouseEventType.SCROLL_UP:
            self.top().scroll(-3)
        elif event.event_type == MouseEventType.SCROLL_DOWN:
            self.top().scroll(3)
        elif event.event_type == MouseEventType.MOUSE_UP:
            click = self._click(event.position.x, event.position.y)
            if click is not None:
                self.status = None
                click()

    def _click(self, x: int, y: int) -> Callable[[], None] | None:
        """What a click there does: the tabs are on the first line, the
        view's body under the frame's top, four cells in."""
        view, line = self.top(), y - 2
        head, total, rows = self.drawn
        if y == 0:
            return lambda: self._click_tab(x)
        if 0 <= line < head:
            click = view.head_click(line)
        elif head <= line < head + rows and view.top + line - head < total:
            click = view.click(view.top + line - head)
        else:
            return None
        return None if click is None else lambda: click(x - 4)

    # -- drawing ------------------------------------------------------------------------

    def tab_bar(self, room: int) -> Line:
        parts: Line = [("title", " js "), ("label", msgs.LOGIN_SCREEN_TITLE.text()), ("", "   ")]
        used = width(parts)
        self.tab_spans = []
        for index, name in enumerate(_TAB_NAMES):
            label = f" {index + 1} {name.text()} "
            self.tab_spans.append((used, used + get_cwidth(label), index))
            parts.append(("pill", label) if index == self.tab else ("tab", label))
            parts.append(("", " "))
            used += get_cwidth(label) + 1
        return fit(parts, room)

    def _click_tab(self, x: int) -> None:
        for start, end, index in self.tab_spans:
            if start <= x < end:
                self.tab = index

    def hint_line(self, width: int) -> Line:
        if self.question is not None:
            return fit(keys_hint(msgs.LOGIN_HINT_CONFIRM.text(), width), width)
        view = self.top()
        text = view.hints()
        if len(self.stacks[self.tab]) == 1 and not view.typing:
            text = " · ".join(part for part in (text, msgs.LOGIN_HINT_TABS.text()) if part)
        return fit(keys_hint(text, width), width)

    def bottom_line(self, width: int) -> Line:
        if self.question is not None:
            return frame_line(BOTTOM, [("money", "? " + self.question[0])], width)
        if self.status is not None:
            kind, text = self.status
            mark = "✓ " if kind == "good" else "✗ "
            return frame_line(BOTTOM, [(kind, mark + text)], width)
        if self.jobs:
            return frame_line(BOTTOM, [("label", msgs.LOGIN_WORKING.text())], width)
        return frame_line(BOTTOM, [], width)

    def lines(self, width: int, height: int) -> list[Line]:
        """The whole screen, ``width`` by ``height`` cells, as lines of parts."""
        width, height = max(width, 40), max(height, 12)
        view = self.top()
        out: list[Line] = [self.tab_bar(width), frame_line(TOP, view.title(), width)]
        body_h = height - 4
        # The edge, a space, the pointer and a space lead each line; the
        # scrollbar takes the last cell.
        room = width - 5
        body = view.body(room, body_h)
        head, rows, foot = body.head, body.lines, body.foot
        foot_rows = 0
        if foot:
            cap = body.foot_max if body.foot_max is not None else max(2, body_h // 3)
            foot_rows = max(1, min(len(foot), cap, body_h - len(head) - 4))
        list_h = max(1, body_h - len(head) - (foot_rows + 1 if foot else 0))
        top = view.top
        if body.cursor is not None:
            if body.cursor < top:
                top = body.cursor
            elif body.cursor >= top + list_h:
                top = body.cursor - list_h + 1
        top = max(0, min(top, max(0, len(rows) - list_h)))
        view.top = top
        bar = self._scrollbar(len(rows), top, list_h)
        self.drawn = (len(head), len(rows), list_h)
        body_lines: list[Line] = [[("", "  "), *fit(line, room), ("", " ")] for line in head]
        for offset in range(list_h):
            index = top + offset
            if index >= len(rows):
                body_lines.append([])
                continue
            selected = index == body.cursor
            row = rows[index]
            if len(row) == 1 and row[0][0] == "heading":
                # A section title, ruled to the edge.
                row = [row[0], ("frame", " " + fade_rule(max(0, room - get_cwidth(row[0][1]) - 3)))]
            line: Line = [("label", POINTER + " ") if selected else ("", "  "), *fit(row, room)]
            if selected:
                line = [(f"selected:{name}", text) for name, text in line]
            body_lines.append([*line, ("label" if bar[offset] == THUMB else "frame", bar[offset])])
        drawn: list[Line] = []
        for index, line in enumerate(body_lines):
            edge = FADE_EDGE if not foot and index >= body_h - 2 else EDGE
            drawn.append([("frame", edge), ("", " "), *line])
        if foot:
            drawn.append(frame_line(MID, body.foot_title, width))
            shown = foot[:foot_rows]
            if len(foot) > foot_rows and shown:
                last = shown[-1]
                shown[-1] = [*fit(last, room - 1), ("quiet", "…")]
            for index, line in enumerate(shown):
                edge = FADE_EDGE if index >= foot_rows - 2 and foot_rows >= 3 else EDGE
                drawn.append([("frame", edge), ("", "   "), *fit(line, room)])
            drawn.extend([[("frame", FADE_EDGE)]] * (foot_rows - len(shown)))
        out.extend(drawn[:body_h])
        out.extend([[("frame", EDGE)]] * (body_h - len(drawn)))
        out.append(self.bottom_line(width))
        out.append(self.hint_line(width))
        return out

    @staticmethod
    def _scrollbar(total: int, top: int, height: int) -> list[str]:
        if total <= height or height <= 0:
            return [" "] * height
        size = max(1, height * height // total)
        start = min(height - size, round(top * (height - size) / max(1, total - height)))
        return [THUMB if start <= row < start + size else TRACK for row in range(height)]

    def text(self, width: int, height: int) -> str:
        """`lines` as plain text."""
        return "\n".join("".join(text for _name, text in line).rstrip() for line in self.lines(width, height))

    # -- the application ----------------------------------------------------------------

    def style(self, name: str) -> str:
        pal = self.pal
        if name.startswith("selected:"):
            inner = name.split(":", 1)[1]
            colour = pal.get(inner, "") if inner in KEEP_ON_SELECTED else pal["selected_text"]
            return f"{pal['selected']} {colour}".strip()
        return pal.get(name, "")

    def application(self, *, input: Any = None, output: Any = None) -> Application[None]:
        def handler(event: MouseEvent) -> None:
            self.mouse(event)
            if self.done:
                get_app().exit()

        def fragments() -> StyleAndTextTuples:
            size = get_app().output.get_size()
            out: StyleAndTextTuples = []
            for index, line in enumerate(self.lines(size.columns, size.rows)):
                if index:
                    out.append(("", "\n"))
                out.extend((self.style(name), text, handler) for name, text in line)
            return out

        kb = KeyBindings()

        def handle(event: KeyPressEvent) -> None:
            press = event.key_sequence[0]
            name = key_name(press)
            try:
                self.key(name, press.data if name == "paste" else "")
            except Exception as exc:  # noqa: BLE001 - a fault in one view must not take the screen down
                self.say(msgs.LOGIN_FAULT.text(error=f"{type(exc).__name__}: {exc}"), "bad")
            if self.done:
                event.app.exit()

        kb.add(Keys.Any)(handle)
        kb.add(Keys.BracketedPaste)(handle)
        root = HSplit([Window(FormattedTextControl(fragments, focusable=True, show_cursor=False),
                              always_hide_cursor=True, wrap_lines=False)])
        app: Application[None] = Application(layout=Layout(root), key_bindings=kb, full_screen=True,
                                             mouse_support=True, input=input, output=output)
        app.timeoutlen = 0.1
        app.ttimeoutlen = 0.05
        self.app = app
        return app


def _terminal() -> tuple[Any, Any]:
    """The input and output the screen draws on; (None, None) is the
    terminal js runs in. Tests put a pipe here."""
    return None, None


def run(*, tab: str = "providers", provider: str | None = None, models: bool = False) -> int:
    """`js --login`: the screen, open on ``tab``; ``provider`` opens that
    login's details, or the form that adds it when it is not saved;
    ``models`` opens its model list."""
    screen = LoginScreen(tab)
    if provider:
        screen.open_provider(provider, models)
    terminal_input, terminal_output = _terminal()
    # The screen owns the terminal: what anything else prints while it runs
    # (a library's warning, a request's notice) would tear it, so it goes
    # nowhere. The screen draws on the terminal it was given before that.
    app = screen.application(input=terminal_input or create_input(), output=terminal_output or create_output())

    async def main() -> None:
        screen.loop = asyncio.get_running_loop()
        await app.run_async()

    sink = io.StringIO()
    with contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
        asyncio.run(main())
    return 0


