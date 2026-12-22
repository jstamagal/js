"""The Providers tab of `js --login` (`js.login_tui`).

The saved logins, each with a dot (green: a key and cached models; gold:
saved but no models cached yet; red: no key where one is needed), its model
count and URL. Adding one is all on the screen: pick a provider from every
one js knows (`AddPicker`), fill in its connection (`ProviderForm`), fetch
its models while the screen shows it working (`FetchView`), keep the ones
you want (`ModelChecklist`), save. A saved login opens to its details
(`ProviderDetail`): Update (the same form, filled in), Models (the
checklist, with re-fetch), Parameters (`js.login_tui_settings.DefaultsView`),
Test (`1+1=` and the answer), Rename and Remove.

The logins and model lists are read and written by `js.logins`; the pieces
that are not on the screen (masking, API shapes, the provider list, the
test request) are `js.login_cli`'s.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from prompt_toolkit.utils import get_cwidth

from . import (
    config,
    login_cli,
    login_defaults,
    logins,
    messages as msgs,
    paths,
    providers,
)
from .login_cli import API_SHAPE_IDS, API_SHAPES, mask
from .login_tui_kit import (
    CHECKED,
    OFF,
    ON,
    SPINNER,
    UNCHECKED,
    Body,
    Cursor,
    Line,
    LineEdit,
    ListPicker,
    PickItem,
    PromptView,
    View,
    cut,
    described,
    fit,
    humanize_tokens,
    is_text_key,
    matches,
    pad,
    page_keys,
    rpad,
    search_line,
    typeahead_matches,
    wrap,
)
from .login_tui_settings import DefaultsView

_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _canonical(provider_id: str) -> str:
    return providers.normalize_provider_id(provider_id) or provider_id


def provider_status(login: logins.Login, models: int) -> str:
    """good: a key (or none needed) and cached models; money: saved, no
    models cached; bad: needs a key it lacks."""
    provider = providers.get_provider(login.provider_id)
    needs_key = provider is not None and provider.requires_api_key and not (provider.local or not provider.established)
    if needs_key and not login.provider_api_key:
        return "bad"
    return "good" if models else "money"


def headers_text(headers: dict[str, str]) -> str:
    return ", ".join(f"{name}={value}" for name, value in headers.items())


def parse_headers(text: str) -> dict[str, str]:
    """`K=V, K=V` as headers; ValueError naming a piece that is not one."""
    out: dict[str, str] = {}
    for piece in (part.strip() for part in text.split(",")):
        if not piece:
            continue
        name, sep, value = piece.partition("=")
        if not sep or not name.strip():
            raise ValueError(msgs.LOGIN_BAD_HEADER.text(piece=piece))
        out[name.strip()] = value.strip()
    return out


def shown_headers(headers: dict[str, str]) -> str:
    return ", ".join(f"{name}={mask(value)}" for name, value in headers.items())


# ---------------------------------------------------------------------------
# The list of saved logins
# ---------------------------------------------------------------------------

class ProvidersView(View):
    """The saved logins, and the rows that add one."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.cursor = 0

    def ids(self) -> list[str]:
        return sorted(self.app.saved)

    def count(self) -> int:
        return len(self.ids()) + 2

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_PROVIDERS.text()), ("quiet", " · "),
                ("label", self.app.short(paths.login_store_dir() / "logins.toml"))]

    def body(self, room: int, height: int) -> Body:
        ids = self.ids()
        self.cursor = max(0, min(self.cursor, self.count() - 1))
        lines: list[Line] = []
        clicks: dict[int, Callable[[int], None]] = {}
        if ids:
            id_w = min(24, max(len(pid) for pid in ids))
            names = {pid: self._name(pid) for pid in ids}
            name_w = min(22, max((get_cwidth(name) for name in names.values()), default=0))
            count_w = max(len(msgs.plural(len(self.app.cache.get(pid, [])), "model")) for pid in ids)
            for index, pid in enumerate(ids):
                login = self.app.saved[pid]
                count = len(self.app.cache.get(pid, []))
                status = provider_status(login, count)
                url = login.provider_base_url or self._default_url(pid) or msgs.BUILTIN_VALUE.text()
                lines.append([(status, ON + " "), ("value", pad(pid, id_w)), ("", "  "),
                              ("plain", pad(names[pid], name_w)), ("", "  "),
                              ("money" if not count else "quiet", rpad(msgs.plural(count, "model"), count_w)),
                              ("", "  "), ("quiet", url)])
                clicks[index] = lambda _x, index=index: self._click(index)
        else:
            lines.append([("quiet", msgs.LOGIN_NO_PROVIDERS.text())])
        lines.append([])
        add_at = len(lines)
        lines.append([("label", msgs.LOGIN_ADD_PROVIDER.text())])
        lines.append([("label", msgs.LOGIN_ADD_ENDPOINT.text())])
        clicks[add_at] = lambda _x: self._click(len(ids))
        clicks[add_at + 1] = lambda _x: self._click(len(ids) + 1)
        at = self.cursor if self.cursor < len(ids) else add_at + self.cursor - len(ids)
        title, foot = self._describe(room)
        return Body(lines=lines, cursor=at, clicks=clicks, foot=foot, foot_title=title)

    def _name(self, pid: str) -> str:
        provider = providers.get_provider(pid)
        name = provider.display_name if provider is not None else pid
        return "" if name == pid else name

    def _default_url(self, pid: str) -> str | None:
        provider = providers.get_provider(pid)
        return provider.default_base_url if provider is not None else None

    def _describe(self, room: int) -> tuple[Line, list[Line]]:
        ids = self.ids()
        if self.cursor == len(ids):
            return [("label", msgs.LOGIN_ADD_PROVIDER.text())], described(msgs.LOGIN_ADD_PROVIDER_HELP.text(), room)
        if self.cursor == len(ids) + 1:
            return [("label", msgs.LOGIN_ADD_ENDPOINT.text())], described(msgs.LOGIN_ADD_ENDPOINT_HELP.text(), room)
        pid = ids[self.cursor]
        return [("value", pid)], login_summary(self.app, self.app.saved[pid], room)

    def _click(self, row: int) -> None:
        if row == self.cursor:
            self.key("enter")
        else:
            self.cursor = row

    def hints(self) -> str:
        if self.cursor >= len(self.ids()):
            return msgs.LOGIN_HINT_PROVIDERS_ADD.text()
        return msgs.LOGIN_HINT_PROVIDERS.text()

    def chosen(self) -> str | None:
        ids = self.ids()
        return ids[self.cursor] if self.cursor < len(ids) else None

    def key(self, key: str, data: str = "") -> bool:
        step = page_keys(key)
        if step is not None:
            self.cursor = Cursor.step(self.cursor, step, self.count())
            return True
        if key in ("j", "k"):
            self.cursor = Cursor.step(self.cursor, 1 if key == "j" else -1, self.count())
            return True
        pid = self.chosen()
        if key == "enter":
            if pid is not None:
                self.app.push(ProviderDetail(self.app, pid))
            elif self.cursor == len(self.ids()):
                open_add_picker(self.app)
            else:
                self.app.push(ProviderForm(self.app, Draft.custom()))
            return True
        if key == "a":
            open_add_picker(self.app)
            return True
        if key == "c":
            self.app.push(ProviderForm(self.app, Draft.custom()))
            return True
        if pid is None:
            return False
        if key == "u":
            self.app.push(ProviderForm(self.app, Draft.update(self.app.saved[pid])))
        elif key == "m":
            open_models(self.app, pid)
        elif key == "t":
            open_test(self.app, self.app.saved[pid])
        elif key == "r":
            ask_rename(self.app, pid)
        elif key in ("d", "delete"):
            confirm_remove(self.app, pid)
        else:
            return False
        return True

    def show(self, pid: str) -> None:
        if pid in self.ids():
            self.cursor = self.ids().index(pid)


def shown_key(login: logins.Login) -> str:
    if login.provider_api_key_link:
        return login.provider_api_key_link
    return mask(login.provider_api_key) if login.provider_api_key else msgs.NONE_VALUE.text()


def login_summary(app: Any, login: logins.Login, room: int) -> list[Line]:
    """What the description area says about a saved login."""
    count = len(app.cache.get(login.provider_id, []))
    shape = login.shape_provider_id or login.sdk_provider_id or providers.provider_for_login(login.provider_id).transport
    key = shown_key(login)
    facts = [msgs.LOGIN_FACT_SHAPE.text(shape=shape), msgs.LOGIN_FACT_KEY.text(key=key),
             msgs.LOGIN_FACT_HEADERS.text(headers=shown_headers(login.provider_headers) or msgs.NONE_VALUE.text())]
    lines: list[Line] = [[("plain", line)] for line in wrap(" · ".join(facts), room)]
    defaults = login_defaults.render(login.defaults)
    lines.append([("quiet", cut(msgs.LOGIN_FACT_DEFAULTS.text(defaults=defaults or msgs.NONE_VALUE.text()), room))])
    status = provider_status(login, count)
    if status == "money":
        lines.append([("money", cut(msgs.LOGIN_NO_MODELS_CACHED.text(), room))])
    elif status == "bad":
        lines.append([("bad", cut(msgs.LOGIN_NEEDS_KEY.text(), room))])
    model = str(app.collected.settings.get("MODEL") or "")
    if model.startswith(login.provider_id + "/"):
        lines.append([("good", cut(msgs.LOGIN_MAIN_MODEL_HERE.text(model=model), room))])
    return lines


# ---------------------------------------------------------------------------
# Rename, remove
# ---------------------------------------------------------------------------

def ask_rename(app: Any, pid: str) -> None:
    def rename(name: str) -> str | None:
        name = name.strip()
        if not name or name == pid:
            return None
        try:
            logins.rename_login(pid, name)
        except (ValueError, logins.LoginsCorruptError) as exc:
            return msgs.LOGIN_PROVIDER_NOT_CHANGED.text(error=msgs.of_error(exc))
        new_id = _canonical(name)
        app.refresh()
        app.renamed(pid, new_id)
        login = app.saved.get(new_id)
        problem = logins.cliproxyapi_problem(login.provider_base_url) if login and new_id == "cpa" else ""
        if problem:
            app.say(msgs.LOGIN_NOT_CLIPROXYAPI.text(problem=problem), "bad")
        else:
            app.say(msgs.LOGIN_RENAMED.text(old=pid, new=new_id))
        return None

    app.push(PromptView(app, msgs.LOGIN_FRAME_RENAME.text(provider=pid), msgs.LOGIN_FIELD_NAME.text(), rename,
                        text=pid, help_text=msgs.LOGIN_RENAME_HELP.text()))


def confirm_remove(app: Any, pid: str) -> None:
    def remove() -> None:
        try:
            removed = logins.remove_login(pid)
        except logins.LoginsCorruptError as exc:
            app.say(msgs.LOGOUT_FAILED.text(error=exc), "bad")
            return
        app.refresh()
        app.removed(pid)
        app.say(msgs.LOGGED_OUT.text(provider=pid) if removed else msgs.NOT_LOGGED_IN.text(provider=pid),
                "good" if removed else "bad")

    count = len(app.cache.get(pid, []))
    app.confirm(msgs.LOGIN_CONFIRM_REMOVE.text(provider=pid, models=msgs.plural(count, "cached model")), remove)


# ---------------------------------------------------------------------------
# A saved login's details
# ---------------------------------------------------------------------------

class ProviderDetail(View):
    """A saved login: what it holds, and what can be done with it."""

    ACTIONS = ("update", "models", "defaults", "test", "rename", "remove")

    def __init__(self, app: Any, pid: str) -> None:
        super().__init__(app)
        self.pid = pid
        self.cursor = 0

    def login(self) -> logins.Login | None:
        return self.app.saved.get(self.pid)

    def title(self) -> Line:
        provider = providers.get_provider(self.pid)
        name = provider.display_name if provider is not None else ""
        return [("title", self.pid), *([("quiet", " · "), ("label", name)] if name and name != self.pid else [])]

    def body(self, room: int, height: int) -> Body:
        login = self.login()
        if login is None:
            return Body(lines=[[("quiet", msgs.NOT_LOGGED_IN.text(provider=self.pid))]])
        count = len(self.app.cache.get(self.pid, []))
        shape = login.shape_provider_id or login.sdk_provider_id or providers.provider_for_login(self.pid).transport
        facts = [
            (msgs.LOGIN_LABEL_URL, login.provider_base_url or msgs.BUILTIN_VALUE.text(), "value"),
            (msgs.LOGIN_LABEL_KEY, shown_key(login),
             "value" if login.provider_api_key else "quiet"),
            (msgs.LOGIN_LABEL_SHAPE, shape, "value"),
            (msgs.LOGIN_LABEL_MODELS, msgs.plural(count, "cached model"), "value" if count else "money"),
            (msgs.LOGIN_LABEL_HEADERS, shown_headers(login.provider_headers) or msgs.NONE_VALUE.text(),
             "value" if login.provider_headers else "quiet"),
            (msgs.LOGIN_LABEL_DEFAULTS, login_defaults.render(login.defaults) or msgs.NONE_VALUE.text(),
             "value" if login.defaults else "quiet"),
        ]
        label_w = max(get_cwidth(label.text()) for label, _v, _s in facts)
        lines: list[Line] = []
        for label, value, style in facts:
            lines.append([("label", pad(label.text(), label_w)), ("quiet", " : "), (style, value)])
        lines.append([])
        start = len(lines)
        clicks: dict[int, Callable[[int], None]] = {}
        names = {"update": msgs.LOGIN_ACTION_UPDATE, "models": msgs.LOGIN_ACTION_MODELS,
                 "defaults": msgs.LOGIN_ACTION_DEFAULTS, "test": msgs.LOGIN_ACTION_TEST,
                 "rename": msgs.LOGIN_ACTION_RENAME, "remove": msgs.LOGIN_ACTION_REMOVE}
        keys = {"update": "u", "models": "m", "defaults": "p", "test": "t", "rename": "r", "remove": "d"}
        for index, action in enumerate(self.ACTIONS):
            lines.append([("bad" if action == "remove" else "value", pad(names[action].text(), 24)),
                          ("quiet", keys[action])])
            clicks[start + index] = lambda _x, index=index: self._click(index)
        helps = {"update": msgs.LOGIN_ACTION_UPDATE_HELP, "models": msgs.LOGIN_ACTION_MODELS_HELP,
                 "defaults": msgs.LOGIN_ACTION_DEFAULTS_HELP, "test": msgs.LOGIN_ACTION_TEST_HELP,
                 "rename": msgs.LOGIN_ACTION_RENAME_HELP, "remove": msgs.LOGIN_ACTION_REMOVE_HELP}
        action = self.ACTIONS[self.cursor]
        return Body(lines=lines, cursor=start + self.cursor, clicks=clicks,
                    foot=described(helps[action].text(provider=self.pid), room),
                    foot_title=[("value", names[action].text())])

    def _click(self, index: int) -> None:
        if index == self.cursor:
            self.key("enter")
        else:
            self.cursor = index

    def hints(self) -> str:
        return msgs.LOGIN_HINT_DETAIL.text()

    def key(self, key: str, data: str = "") -> bool:
        step = page_keys(key)
        if step is not None:
            self.cursor = max(0, min(len(self.ACTIONS) - 1, self.cursor + step))
            return True
        if key in ("j", "k"):
            self.cursor = max(0, min(len(self.ACTIONS) - 1, self.cursor + (1 if key == "j" else -1)))
            return True
        if key == "escape":
            self.app.pop()
            return True
        shortcut = {"u": "update", "m": "models", "p": "defaults", "t": "test", "r": "rename", "d": "remove",
                    "delete": "remove"}.get(key)
        if key == "enter":
            shortcut = self.ACTIONS[self.cursor]
        if shortcut is None:
            return False
        login = self.login()
        if login is None:
            self.app.pop()
            return True
        if shortcut == "update":
            self.app.push(ProviderForm(self.app, Draft.update(login)))
        elif shortcut == "models":
            open_models(self.app, self.pid)
        elif shortcut == "defaults":
            open_server_defaults(self.app, self.pid)
        elif shortcut == "test":
            open_test(self.app, login)
        elif shortcut == "rename":
            ask_rename(self.app, self.pid)
        else:
            confirm_remove(self.app, self.pid)
        return True


def open_server_defaults(app: Any, pid: str) -> None:
    def get() -> dict:
        login = app.saved.get(pid)
        return dict(login.defaults or {}) if login is not None else {}

    def put(table: dict) -> str | None:
        try:
            logins.update_login(pid, lambda current: replace(current, defaults=table))
        except (logins.LoginsCorruptError, OSError) as exc:
            return msgs.LOGIN_NOT_SAVED.text(error=exc)
        app.refresh()
        return None

    app.push(DefaultsView(app, msgs.LOGIN_FRAME_DEFAULTS.text(provider=pid), get, put,
                          msgs.LOGIN_DEFAULTS_SERVER_HELP.text(provider=pid)))


# ---------------------------------------------------------------------------
# Adding a provider: pick it, fill in its connection
# ---------------------------------------------------------------------------

def open_add_picker(app: Any) -> None:
    """Every provider one can log in to, by source, to type a few letters of."""
    items: list[PickItem] = [PickItem("__custom__", [("label", msgs.LOGIN_ADD_ENDPOINT.text())],
                                      msgs.LOGIN_ADD_ENDPOINT.text(), msgs.LOGIN_ADD_ENDPOINT_HELP.text())]
    headings = {"saved": msgs.LOGIN_PICK_SECTION_SAVED, "environment": msgs.LOGIN_PICK_SECTION_ENV,
                "registry": msgs.LOGIN_PICK_SECTION_REGISTRY}
    helps = {"saved": msgs.LOGIN_PICK_SAVED_HELP, "environment": msgs.LOGIN_PICK_ENV_HELP,
             "registry": msgs.LOGIN_PICK_REGISTRY_HELP}
    choices = login_cli.provider_choices()
    width = min(28, max((len(row.id) for row in choices), default=10))
    source = None
    for row in choices:
        if row.source != source:
            source = row.source
            items.append(PickItem(None, [("heading", headings[source].text())], heading=True))
        provider = providers.get_provider(row.id)
        url = provider.default_base_url if provider is not None and provider.default_base_url else ""
        items.append(PickItem(row.id, [("value", pad(row.id, width)), ("", "  "),
                                       ("plain" if row.name != row.id else "quiet", row.name)],
                              f"{row.id} {row.name}",
                              helps[row.source].text(provider=row.name, url=url or msgs.LOGIN_NO_DEFAULT_URL.text())))

    def picked(pid: str) -> None:
        if pid == "__custom__":
            app.push(ProviderForm(app, Draft.custom()))
        elif pid in app.saved:
            app.push(ProviderForm(app, Draft.update(app.saved[pid], refetch=True)))
        else:
            app.push(ProviderForm(app, Draft.new(pid)))

    app.push(ListPicker(app, msgs.LOGIN_FRAME_ADD.text(), items, picked,
                        placeholder=msgs.LOGIN_PICK_PROVIDER_PLACEHOLDER.text(), match=typeahead_matches))


@dataclass
class Draft:
    """A login being filled in: ``mode`` is `new` (a provider js knows),
    `custom` (an endpoint with an id and an API shape of its own) or
    `update` (a saved login)."""

    mode: str
    provider_id: str = ""
    shape: str = "openai-completions"
    existing: logins.Login | None = None
    refetch: bool = False
    model_defaults: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def new(cls, pid: str) -> Draft:
        return cls("new", _canonical(pid))

    @classmethod
    def custom(cls) -> Draft:
        return cls("custom")

    @classmethod
    def update(cls, login: logins.Login, *, refetch: bool = False) -> Draft:
        return cls("update", login.provider_id, shape=login.shape_provider_id or "openai-completions",
                   existing=login, refetch=refetch, model_defaults=dict(login.model_defaults or {}))

    def known(self) -> bool:
        """Whether js knows this provider itself, not only as a saved login."""
        return self.mode != "custom" and any(p.id == self.provider_id for p in providers.login_providers())

    def custom_shape(self) -> bool:
        """Whether the login speaks an API shape of its own choosing: a
        custom endpoint, new or saved."""
        if self.mode == "custom":
            return True
        return self.mode == "update" and not self.known() and self.existing is not None \
            and self.existing.shape_provider_id in API_SHAPE_IDS

    def provider(self) -> providers.ProviderDef:
        """The provider js knows this login as; for a custom endpoint, saved
        or not, the API shape it speaks."""
        if self.mode == "custom" or self.custom_shape():
            return providers.provider_for_login(self.shape)
        known = next((p for p in providers.login_providers() if p.id == self.provider_id), None)
        return known or providers.provider_for_login(self.provider_id)


@dataclass
class FormField:
    """A row of the form: a text field, a choice, a toggle or a button."""

    key: str
    kind: str
    label: str = ""
    edit: LineEdit | None = None
    help: str = ""
    error: str = ""


class ProviderForm(View):
    """A login's connection: base URL, API key, headers; for a custom
    endpoint its id and API shape first. The buttons fetch its models (and
    go on to the checklist) or save it as it is."""

    typing = True

    def __init__(self, app: Any, draft: Draft) -> None:
        super().__init__(app)
        self.draft = draft
        provider = draft.provider()
        existing = draft.existing
        environ = os.environ
        self.env_url = providers.first_env(provider.base_url_env, environ) if draft.mode != "custom" else None
        self.env_model = providers.first_env(provider.model_env, environ) if draft.mode != "custom" else None
        url = (existing.provider_base_url if existing else None) or self.env_url or provider.default_base_url or ""
        saved_key = (existing.provider_api_key_link or existing.provider_api_key) if existing else None
        key = saved_key or provider.default_api_key or ""
        headers = headers_text(existing.provider_headers) if existing else ""
        self.use_env_key = False
        self.fields: list[FormField] = []
        if draft.mode == "custom":
            self.fields.append(FormField("name", "text", msgs.LOGIN_FIELD_NAME.text(), LineEdit(),
                                         msgs.LOGIN_FIELD_NAME_HELP.text()))
        if draft.custom_shape():
            self.fields.append(FormField("shape", "choice", msgs.LOGIN_FIELD_SHAPE.text(),
                                         help=msgs.LOGIN_FIELD_SHAPE_HELP.text()))
        self.fields.append(FormField("url", "text", msgs.LOGIN_FIELD_URL.text(), LineEdit(url), self._url_help()))
        self.fields.append(FormField("key", "text", msgs.LOGIN_FIELD_KEY.text(), LineEdit(key, secret=True),
                                     self._key_help()))
        self.fields.append(FormField("env_key", "toggle", ""))
        self.fields.append(FormField("headers", "text", msgs.LOGIN_FIELD_HEADERS.text(), LineEdit(headers),
                                     msgs.LOGIN_FIELD_HEADERS_HELP.text()))
        if draft.mode == "update" and not draft.refetch:
            self.fields.append(FormField("save", "button", msgs.LOGIN_BUTTON_SAVE.text(),
                                         help=msgs.LOGIN_BUTTON_SAVE_HELP.text()))
            self.fields.append(FormField("fetch", "button", msgs.LOGIN_BUTTON_SAVE_FETCH.text(),
                                         help=msgs.LOGIN_BUTTON_SAVE_FETCH_HELP.text()))
        else:
            self.fields.append(FormField("fetch", "button", msgs.LOGIN_BUTTON_FETCH.text(),
                                         help=msgs.LOGIN_BUTTON_FETCH_HELP.text()))
            self.fields.append(FormField("save", "button", msgs.LOGIN_BUTTON_SAVE_ONLY.text(),
                                         help=msgs.LOGIN_BUTTON_SAVE_ONLY_HELP.text()))
        self.cursor = 0
        self.error = ""

    @property
    def env_key(self) -> tuple[str, str] | None:
        """The provider's key variable the environment sets, and its value."""
        return login_cli.env_key(self.draft.provider())

    def visible(self) -> list[int]:
        """The fields shown: the environment key's toggle only when there is one."""
        return [i for i, f in enumerate(self.fields) if f.kind != "toggle" or self.env_key is not None]

    def _step(self, step: int) -> None:
        shown = self.visible()
        at = shown.index(self.cursor) if self.cursor in shown else 0
        self.cursor = shown[(at + step) % len(shown)]

    def _url_help(self) -> str:
        provider = self.draft.provider()
        parts = [msgs.LOGIN_FIELD_URL_HELP.text()]
        if self.env_url:
            names = ", ".join(provider.base_url_env)
            parts.append(msgs.LOGIN_FIELD_URL_FROM_ENV.text(names=names))
        elif provider.default_base_url and self.draft.known():
            parts.append(msgs.LOGIN_FIELD_URL_DEFAULT.text(url=provider.default_base_url))
        if provider.local:
            parts.append(msgs.LOGIN_FIELD_URL_LOCAL.text())
        if self.env_model:
            parts.append(msgs.LOGIN_ENV_MODEL.text(model=self.env_model))
        return " ".join(parts)

    def _keyless(self) -> bool:
        provider = self.draft.provider()
        return not provider.requires_api_key or provider.local or not provider.established

    def _key_help(self) -> str:
        parts = [msgs.LOGIN_FIELD_KEY_HELP.text()]
        existing = self.draft.existing
        if existing and existing.provider_api_key and not existing.provider_api_key_link:
            parts.append(msgs.LOGIN_FIELD_KEY_SAVED.text())
        if self._keyless():
            parts.append(msgs.LOGIN_FIELD_KEY_OPTIONAL.text())
        return " ".join(parts)

    def field(self, key: str) -> FormField | None:
        return next((f for f in self.fields if f.key == key), None)

    def title(self) -> Line:
        if self.draft.mode == "custom":
            return [("title", msgs.LOGIN_FRAME_CUSTOM.text())]
        if self.draft.mode == "update":
            return [("title", msgs.LOGIN_FRAME_UPDATE.text(provider=self.draft.provider_id))]
        provider = self.draft.provider()
        return [("title", msgs.LOGIN_FRAME_NEW.text(provider=provider.display_name))]

    def body(self, room: int, height: int) -> Body:
        label_w = max(get_cwidth(f.label) for f in self.fields if f.kind == "text" or f.kind == "choice") + 2
        value_w = max(8, room - label_w)
        lines: list[Line] = []
        clicks: dict[int, Callable[[int], None]] = {}
        cursor_line = 0
        buttons: Line = []
        button_lines: list[int] = []
        shown = self.visible()
        if self.cursor not in shown:
            self.cursor = shown[0]
            self.use_env_key = False
        for index, f in enumerate(self.fields):
            if index not in shown:
                continue
            focused = index == self.cursor
            if f.kind == "button":
                if not buttons:
                    lines.append([])
                if focused:
                    buttons += [("pill", f"[ {f.label} ]"), ("", "   ")]
                else:
                    buttons += [("frame", "[ "), ("label", f.label), ("frame", " ]"), ("", "   ")]
                button_lines.append(index)
                continue
            if f.kind == "text":
                hide = f.key == "key" and self.app.hidden and not logins.is_key_link(f.edit.text)
                placeholder = ""
                if f.key == "key" and self.use_env_key and self.env_key is not None:
                    cell: Line = fit([("quiet", msgs.LOGIN_FIELD_KEY_FROM_ENV.text(name=self.env_key[0]))], value_w)
                else:
                    if f.key == "key" and self._keyless():
                        placeholder = msgs.LOGIN_FIELD_KEY_NONE.text()
                    if f.key == "headers":
                        placeholder = msgs.LOGIN_FIELD_HEADERS_NONE.text()
                    if f.key == "url" and not f.edit.text:
                        placeholder = (msgs.LOGIN_FIELD_URL_NONE if self.draft.provider().default_base_url
                                       and self.draft.known() else msgs.LOGIN_FIELD_URL_NEEDED).text()
                    if f.key == "key" and not focused and f.edit.text:
                        cell = fit([("value", mask(f.edit.text) if hide else f.edit.text)], value_w)
                    else:
                        cell = f.edit.render(value_w, focused=focused, hide=hide, placeholder=placeholder)
                lines.append([("label" if not f.error else "bad", pad(f.label, label_w)), *cell])
            elif f.kind == "choice":
                shape = next(s for s in API_SHAPES if s.id == self.draft.shape)
                lines.append([("label", pad(f.label, label_w)), ("quiet", "‹ "), ("value", shape.id), ("quiet", " ›  "),
                              ("plain", shape.description)])
            elif f.kind == "toggle":
                name, value = self.env_key
                mark = (ON, "good") if self.use_env_key else (OFF, "quiet")
                lines.append([("", " " * label_w), (mark[1], mark[0] + " "),
                              ("plain", msgs.LOGIN_FIELD_ENV_KEY.text(name=name, key=mask(value)))])
            if focused:
                cursor_line = len(lines) - 1
            clicks[len(lines) - 1] = lambda _x, index=index: self._focus(index)
            if f.error:
                lines.append([("", " " * label_w), ("bad", cut(f.error, value_w))])
        if buttons:
            lines.append(buttons)
            if self.cursor in button_lines:
                cursor_line = len(lines) - 1
            clicks[len(lines) - 1] = lambda x: self._click_button(x, button_lines)
        if self.error:
            lines += [[], *[[("bad", line)] for line in wrap(self.error, room)]]
        f = self.fields[self.cursor]
        help_text = f.help
        if f.key == "key" and self.app.hidden and not logins.is_key_link(f.edit.text):
            help_text += " " + msgs.LOGIN_FIELD_KEY_HIDDEN.text()
        if f.kind == "toggle" and self.env_key is not None:
            help_text = msgs.LOGIN_FIELD_ENV_KEY_HELP.text(name=self.env_key[0])
        return Body(lines=lines, cursor=cursor_line, clicks=clicks, foot=described(help_text, room),
                    foot_title=[("value", f.label or msgs.LOGIN_FIELD_ENV_KEY_TITLE.text())])

    def _focus(self, index: int) -> None:
        if self.fields[index].kind in ("toggle", "choice") and index == self.cursor:
            self.key(" ")
        self.cursor = index

    def _click_button(self, x: int, indexes: list[int]) -> None:
        at = 0
        for index in indexes:
            cells = get_cwidth(self.fields[index].label) + 4
            if at <= x < at + cells:
                self.cursor = index
                self.key("enter")
                return
            at += cells + 3

    def hints(self) -> str:
        kind = self.fields[self.cursor].kind
        if kind == "button":
            return msgs.LOGIN_HINT_FORM_BUTTON.text()
        if kind in ("choice", "toggle"):
            return msgs.LOGIN_HINT_FORM_CHOICE.text()
        return msgs.LOGIN_HINT_FORM.text()

    def key(self, key: str, data: str = "") -> bool:
        f = self.fields[self.cursor]
        if key == "escape":
            self.app.pop()
            return True
        if key in ("down", "tab", "c-n"):
            self._step(1)
            return True
        if key in ("up", "s-tab", "c-p"):
            self._step(-1)
            return True
        if f.kind == "button":
            if key in ("left", "right"):
                buttons = [i for i, other in enumerate(self.fields) if other.kind == "button"]
                at = buttons.index(self.cursor)
                self.cursor = buttons[(at + (1 if key == "right" else -1)) % len(buttons)]
                return True
            if key in ("enter", " "):
                self.submit(f.key)
                return True
            return False
        if f.kind == "choice":
            if key in ("left", "right", " ", "enter"):
                ids = [shape.id for shape in API_SHAPES]
                if key == "enter":
                    self._step(1)
                    return True
                at = ids.index(self.draft.shape)
                self.draft.shape = ids[(at + (-1 if key == "left" else 1)) % len(ids)]
                return True
            return False
        if f.kind == "toggle":
            if key in (" ", "enter", "left", "right"):
                self.use_env_key = not self.use_env_key
                return True
            return False
        if key == "enter":
            self._step(1)
            return True
        if f.edit.key(key, data):
            f.error = ""
            self.error = ""
            if f.key == "key" and self.use_env_key and is_text_key(key):
                self.use_env_key = False
            return True
        return False

    # -- turning the form into a login ---------------------------------------------

    def build(self) -> logins.Login | None:
        """The login the form says, or None with each field's error set."""
        for f in self.fields:
            f.error = ""
        draft = self.draft
        provider = draft.provider()
        pid = draft.provider_id
        if draft.mode == "custom":
            pid = self.field("name").edit.text.strip()
            if not pid:
                self.field("name").error = msgs.LOGIN_NEEDS_NAME.text()
            elif not _NAME.fullmatch(pid):
                self.field("name").error = msgs.LOGIN_BAD_NAME.text()
            elif _canonical(pid) in self.app.saved:
                self.field("name").error = msgs.LOGIN_NAME_TAKEN.text(provider=_canonical(pid))
        url = self.field("url").edit.text.strip()
        if url and not url.startswith(("http://", "https://")):
            self.field("url").error = msgs.LOGIN_BAD_URL.text()
        env_key = self.env_key if self.use_env_key else None
        text = self.field("key").edit.text
        link = None
        if env_key:
            key = env_key[1]
        elif logins.is_key_link(text):
            link = text
            try:
                key = logins.read_key_link(link)
            except logins.KeyLinkError as exc:
                self.field("key").error = str(exc)
                key = None
        else:
            key = text.strip()
        if not key and not link and provider.requires_api_key:
            if self._keyless():
                key = str(config.run_settings()["LOCAL_API_KEY_PLACEHOLDER"])
            else:
                self.field("key").error = msgs.LOGIN_NO_KEY_GIVEN.text()
        try:
            headers = parse_headers(self.field("headers").edit.text)
        except ValueError as exc:
            self.field("headers").error = str(exc)
            headers = {}
        if any(f.error for f in self.fields):
            self.cursor = next(i for i, f in enumerate(self.fields) if f.error)
            return None
        existing = draft.existing
        if draft.custom_shape():
            shape = next(s for s in API_SHAPES if s.id == draft.shape)
            sdk, shape_id = shape.sdk, shape.id
        else:
            sdk = (existing.sdk_provider_id if existing and existing.sdk_provider_id
                   else provider.effective_sdk_provider_id)
            shape_id = (existing.shape_provider_id if existing and existing.shape_provider_id
                        else (provider.id if provider.id in API_SHAPE_IDS else None))
        return replace(existing or logins.Login(provider_id=_canonical(pid)),
                       sdk_provider_id=sdk, shape_provider_id=shape_id, provider_base_url=url or None,
                       provider_api_key=key or None, provider_api_key_link=link, provider_headers=headers)

    def submit(self, action: str) -> None:
        login = self.build()
        if login is None:
            return
        login = replace(login, model_defaults=dict(self.draft.model_defaults))
        if action == "save":
            try:
                logins.save_login(login)
            except (logins.LoginsCorruptError, OSError) as exc:
                self.error = msgs.LOGIN_NOT_SAVED.text(error=exc)
                return
            self.app.refresh()
            self.app.pop()
            if self.draft.mode == "update":
                self.app.say(msgs.LOGIN_PROVIDER_UPDATED.text(provider=login.provider_id))
            else:
                self.app.say(msgs.LOGIN_SAVED_WITHOUT_MODELS.text(provider=login.provider_id), "bad")
                self.app.land_on(login.provider_id)
            warn_unless_cliproxyapi(self.app, login)
            return
        if self.draft.mode == "update" and not self.draft.refetch:
            try:
                logins.save_login(login)
            except (logins.LoginsCorruptError, OSError) as exc:
                self.error = msgs.LOGIN_NOT_SAVED.text(error=exc)
                return
            self.app.refresh()
        self.app.push(FetchView(self.app, login, self.draft))


def warn_unless_cliproxyapi(app: Any, login: logins.Login, problem: str | None = None) -> None:
    """A login named cpa that is not CLIProxyAPI is saved, with a warning."""
    if _canonical(login.provider_id) != "cpa":
        return
    problem = logins.cliproxyapi_problem(login.provider_base_url) if problem is None else problem
    if problem:
        app.say(msgs.LOGIN_NOT_CLIPROXYAPI.text(problem=problem), "bad")


# ---------------------------------------------------------------------------
# Fetching models
# ---------------------------------------------------------------------------

class FetchView(View):
    """The model list being fetched, then what came of it. Success goes on
    to the checklist; a failure offers to try again, edit the connection or
    save the login without models."""

    def __init__(self, app: Any, login: logins.Login, draft: Draft) -> None:
        super().__init__(app)
        self.login = login
        self.draft = draft
        self.error = ""
        self.started = 0.0
        self.running = False
        self.start()

    def start(self) -> None:
        self.error = ""
        self.started = time.monotonic()
        self.running = True
        login = self.login

        def work() -> tuple[list[str], dict, dict[str, str], str]:
            models, metadata = logins.test_login_with_metadata(login)
            tags = login_cli.dialect_map(login.provider_id) if self.draft.mode != "update" else {}
            problem = (logins.cliproxyapi_problem(login.provider_base_url)
                       if _canonical(login.provider_id) == "cpa" else "")
            return models, metadata, tags, problem

        self.app.job(work, self.done)

    def done(self, result: Any, error: BaseException | None) -> None:
        self.running = False
        if self.app.top() is not self:
            return
        if error is not None:
            self.error = f"{type(error).__name__}: {error}"
            return
        models, metadata, tags, problem = result
        self.app.pop()
        self.app.push(ModelChecklist(self.app, self.login, self.draft, models=models, metadata=metadata, tags=tags,
                                     problem=problem))

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_FETCH.text(provider=self.login.provider_id))]

    def body(self, room: int, height: int) -> Body:
        url = self.login.provider_base_url or msgs.BUILTIN_VALUE.text()
        elapsed = time.monotonic() - self.started
        if self.running:
            spin = SPINNER[int(elapsed * 10) % len(SPINNER)]
            lines: list[Line] = [[], [("label", spin + " "), ("value", msgs.LOGIN_FETCHING_FROM.text(url=url)),
                                      ("quiet", f"  {elapsed:.1f}s")]]
            return Body(lines=lines, foot=described(msgs.LOGIN_FETCH_HELP.text(), room))
        lines = [[], [("bad", "✗ "), ("value", msgs.LOGIN_FETCH_FAILED.text(url=url))], []]
        lines += [[("bad", line)] for line in wrap(self.error, room)]
        return Body(lines=lines, foot=described(msgs.LOGIN_FETCH_FAILED_HELP.text(), room),
                    foot_title=[("bad", msgs.LOGIN_FETCH_FAILED_TITLE.text())])

    def hints(self) -> str:
        return (msgs.LOGIN_HINT_FETCHING if self.running else msgs.LOGIN_HINT_FETCH_FAILED).text()

    def key(self, key: str, data: str = "") -> bool:
        if key == "escape":
            self.app.pop()
            return True
        if self.running:
            return False
        if key in ("r", "enter"):
            self.start()
        elif key == "e":
            self.app.pop()
        elif key == "s":
            try:
                logins.save_login(self.login)
            except (logins.LoginsCorruptError, OSError) as exc:
                self.error = msgs.LOGIN_NOT_SAVED.text(error=exc)
                return True
            self.app.refresh()
            self.app.back_to_root()
            self.app.say(msgs.LOGIN_SAVED_WITHOUT_MODELS.text(provider=self.login.provider_id), "bad")
            self.app.land_on(self.login.provider_id)
        else:
            return False
        return True


# ---------------------------------------------------------------------------
# Which models to keep
# ---------------------------------------------------------------------------

def open_models(app: Any, pid: str) -> None:
    """The checklist of a saved login's cached models; with none cached, it
    fetches them first."""
    login = app.saved.get(pid)
    if login is None:
        app.say(msgs.NOT_LOGGED_IN.text(provider=pid), "bad")
        return
    draft = Draft.update(login, refetch=True)
    cached = app.cache.get(pid, [])
    if not cached:
        app.push(FetchView(app, login, draft))
        return
    app.push(ModelChecklist(app, login, draft, models=None))


class ModelChecklist(View):
    """The models to keep for a login: space keeps or drops one, `a` all or
    none of those shown, `/` filters, `p` edits a model's inference parameters,
    `+` adds an id the server did not list, `t` tests one; Enter saves.

    ``models`` is what the server just listed (None: the cached list as it
    is). For a login with a cached list the kept ones stay kept and the new
    ones are marked new; a first list keeps everything."""

    def __init__(self, app: Any, login: logins.Login, draft: Draft, *, models: list[str] | None,
                 metadata: dict | None = None, tags: dict[str, str] | None = None, problem: str = "") -> None:
        super().__init__(app)
        self.login = login
        self.draft = draft
        self.pid = login.provider_id
        self.metadata = metadata or {}
        self.tags = tags or {}
        self.problem = problem
        cached = list(app.cache.get(self.pid, []))
        fetched = list(models) if models is not None else list(cached)
        self.options = list(dict.fromkeys([*fetched, *cached]))
        self.fetched = set(fetched)
        if models is None or not cached:
            self.kept = set(fetched)
        else:
            self.kept = set(cached) & self.fetched
        self.new = set(fetched) - set(cached) if cached and models is not None else set()
        self.gone = set(cached) - self.fetched if models is not None else set()
        self.added: set[str] = set()
        self.kept_at_start = set(self.kept)
        self.filter: LineEdit | None = None
        self.query = ""
        self.cursor = 0
        self.refetching = False
        self.started = 0.0

    @property
    def typing(self) -> bool:  # type: ignore[override]
        return self.filter is not None

    def rows(self) -> list[str]:
        query = self.query
        return [m for m in self.options if matches(m, query)] if query else list(self.options)

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_MODELS.text(provider=self.pid))]

    def body(self, room: int, height: int) -> Body:
        rows = self.rows()
        self.cursor = max(0, min(self.cursor, len(rows)))
        head: list[Line] = []
        kept = len(self.kept & set(self.options))
        summary = msgs.LOGIN_MODELS_KEPT.text(kept=kept, total=len(self.options))
        if self.filter is not None:
            head.append(search_line(self.filter, room, shown=len(rows), total=len(self.options),
                                    placeholder=msgs.LOGIN_FILTER_MODELS.text()))
        else:
            line: Line = [("value", summary)]
            if self.query:
                line += [("quiet", "   "), ("label", msgs.LOGIN_FILTERED_BY.text(query=self.query))]
            if self.refetching:
                spin = SPINNER[int((time.monotonic() - self.started) * 10) % len(SPINNER)]
                line += [("", "   "), ("label", spin + " " + msgs.LOGIN_REFETCHING.text())]
            elif self.new:
                line += [("quiet", "   "), ("good", msgs.LOGIN_MODELS_NEW.text(count=len(self.new)))]
            head.append(line)
        if self.problem:
            head.append([("bad", cut(msgs.LOGIN_NOT_CLIPROXYAPI.text(problem=self.problem), room))])
        head.append([])
        ctx_w = 6
        defaults_w = max(0, min(30, room // 3))
        name_w = max(10, room - 4 - ctx_w - defaults_w - 12)
        lines: list[Line] = []
        clicks: dict[int, Callable[[int], None]] = {}
        for index, model in enumerate(rows):
            box = (CHECKED, "good") if model in self.kept else (UNCHECKED, "quiet")
            tag = ""
            tag_style = "quiet"
            if model in self.new:
                tag, tag_style = msgs.LOGIN_TAG_NEW.text(), "good"
            elif model in self.gone:
                tag, tag_style = msgs.LOGIN_TAG_GONE.text(), "money"
            elif model in self.added:
                tag, tag_style = msgs.LOGIN_TAG_ADDED.text(), "label"
            elif self.tags.get(model) not in (None, "", "openai"):
                tag = self.tags[model]
            meta = self.metadata.get(model)
            context = getattr(meta, "context_window", None) if meta is not None else None
            if context is None:
                context = self.app.facts.peek(f"{self.pid}/{model}")[0] if abs(index - self.cursor) <= height else None
            defaults = login_defaults.render(self.draft.model_defaults.get(model))
            lines.append([(box[1], box[0] + " "), ("value" if model in self.kept else "plain", pad(model, name_w)),
                          ("", " "), ("quiet", rpad(humanize_tokens(context), ctx_w)), ("", "  "),
                          (tag_style, pad(tag, 10)), ("", " "), ("label", cut(defaults, defaults_w))])
            clicks[index] = lambda _x, index=index: self._click(index)
        lines.append([])
        lines.append([("label", msgs.LOGIN_ADD_MODEL_ID.text())])
        clicks[len(rows) + 1] = lambda _x: self._click(len(rows))
        at = self.cursor if self.cursor < len(rows) else len(rows) + 1
        return Body(lines=lines, cursor=at, head=head, clicks=clicks, foot=self._describe(rows, room),
                    foot_title=[("value", rows[self.cursor] if self.cursor < len(rows) else msgs.LOGIN_ADD_MODEL_ID.text())])

    def _describe(self, rows: list[str], room: int) -> list[Line]:
        if self.cursor >= len(rows):
            return described(msgs.LOGIN_ADD_MODEL_ID_HELP.text(), room)
        model = rows[self.cursor]
        facts: list[str] = []
        choice = f"{self.pid}/{model}"
        context, output, price, images = self.app.facts.peek(choice)
        meta = self.metadata.get(model)
        context = getattr(meta, "context_window", None) or context
        if context:
            facts.append(msgs.LOGIN_FACT_CONTEXT.text(tokens=humanize_tokens(context)))
        if output:
            facts.append(msgs.LOGIN_FACT_OUTPUT.text(tokens=humanize_tokens(output)))
        if price:
            facts.append(msgs.LOGIN_FACT_PRICE.text(input=f"{price[0]:g}", output=f"{price[1]:g}"))
        if images:
            facts.append(msgs.LOGIN_FACT_IMAGES.text())
        lines: list[Line] = [[("plain", cut(" · ".join(facts) or self.app.facts.unknown(choice), room))]]
        if model in self.new:
            lines.append([("good", msgs.LOGIN_MODEL_IS_NEW.text())])
        if model in self.gone:
            lines.append([("money", cut(msgs.LOGIN_MODEL_IS_GONE.text(), room))])
        if self.tags.get(model) not in (None, "", "openai"):
            lines.append([("quiet", cut(msgs.LOGIN_MODEL_DIALECT.text(dialect=self.tags[model]), room))])
        defaults = login_defaults.render(self.draft.model_defaults.get(model))
        lines.append([("quiet", cut(msgs.LOGIN_MODEL_DEFAULTS.text(defaults=defaults or msgs.NONE_VALUE.text()), room))])
        provider = providers.get_provider(self.pid)
        if provider is not None and not provider.models_list_validates_auth:
            lines.append([("money", cut(msgs.LOGIN_LISTING_NOT_PROOF.text(), room))])
        return lines

    def _click(self, index: int) -> None:
        if index == self.cursor:
            self.key(" ") if index < len(self.rows()) else self.key("enter")
        else:
            self.cursor = index

    def hints(self) -> str:
        if self.filter is not None:
            return msgs.LOGIN_HINT_MODELS_FILTER.text()
        return msgs.LOGIN_HINT_MODELS.text()

    def key(self, key: str, data: str = "") -> bool:
        rows = self.rows()
        step = page_keys(key)
        if step is not None:
            self.cursor = max(0, min(len(rows), self.cursor + step))
            return True
        if self.filter is not None:
            if key == "escape":
                self.filter = None
                self._requery("", rows)
                return True
            if key == "enter":
                self.filter = None
                return True
            if key == " ":
                self._toggle(rows)
                return True
            if self.filter.key(key, data):
                self.query = self.filter.text
                self.cursor = 0
                return True
            return False
        if key in ("j", "k"):
            self.cursor = max(0, min(len(rows), self.cursor + (1 if key == "j" else -1)))
            return True
        if key == "escape":
            if self.query:
                self._requery("", rows)
            elif self.kept != self.kept_at_start or self.added:
                self.app.confirm(msgs.LOGIN_CONFIRM_DROP_MODELS.text(), self.app.pop)
            else:
                self.app.pop()
            return True
        if key == "/":
            self.filter = LineEdit(self.query)
            self.cursor = 0
            return True
        if key == " ":
            self._toggle(rows)
            return True
        if key == "a":
            shown = set(rows)
            if shown <= self.kept:
                self.kept -= shown
            else:
                self.kept |= shown
            return True
        if key == "enter":
            if self.cursor >= len(rows):
                self.ask_model_id()
            else:
                self.save()
            return True
        if key == "+":
            self.ask_model_id()
            return True
        if key == "p" and self.cursor < len(rows):
            self.edit_defaults(rows[self.cursor])
            return True
        if key == "t" and self.cursor < len(rows):
            self.app.push(TestView(self.app, self.login, rows[self.cursor], choices=self.options))
            return True
        if key == "r" and not self.refetching:
            self.refetch()
            return True
        return False

    def _requery(self, query: str, rows: list[str]) -> None:
        """A new filter, the cursor kept on the model it was on."""
        model = rows[self.cursor] if self.cursor < len(rows) else None
        self.query = query
        fresh = self.rows()
        self.cursor = fresh.index(model) if model in fresh else 0

    def _toggle(self, rows: list[str]) -> None:
        if self.cursor < len(rows):
            model = rows[self.cursor]
            self.kept.symmetric_difference_update({model})
            self.cursor = min(len(rows) - 1, self.cursor + 1)

    def ask_model_id(self) -> None:
        def add(text: str) -> str | None:
            ids = [piece.strip() for piece in text.split(",") if piece.strip()]
            for model in ids:
                if model not in self.options:
                    self.options.append(model)
                    self.added.add(model)
                self.kept.add(model)
            if ids:
                self.query = ""
                self.cursor = self.rows().index(ids[-1])
            return None

        self.app.push(PromptView(self.app, msgs.LOGIN_FRAME_ADD_MODEL.text(provider=self.pid),
                                 msgs.LOGIN_FIELD_MODEL_ID.text(), add, help_text=msgs.LOGIN_ADD_MODEL_ID_HELP.text()))

    def edit_defaults(self, model: str) -> None:
        def get() -> dict:
            return dict(self.draft.model_defaults.get(model) or {})

        def put(table: dict) -> str | None:
            if table:
                self.draft.model_defaults[model] = table
            else:
                self.draft.model_defaults.pop(model, None)
            if self.draft.mode == "update" and self.pid in self.app.saved:
                try:
                    logins.update_login(self.pid, lambda current: replace(
                        current, model_defaults=dict(self.draft.model_defaults)))
                except (logins.LoginsCorruptError, OSError) as exc:
                    return msgs.LOGIN_NOT_SAVED.text(error=exc)
                self.app.refresh()
            return None

        scope = (msgs.LOGIN_DEFAULTS_MODEL_HELP if self.draft.mode == "update" else msgs.LOGIN_DEFAULTS_MODEL_PENDING_HELP)
        self.app.push(DefaultsView(self.app, msgs.LOGIN_FRAME_MODEL_DEFAULTS.text(model=model), get, put,
                                   scope.text(model=model, provider=self.pid)))

    def refetch(self) -> None:
        self.refetching = True
        self.started = time.monotonic()
        login = self.login

        def done(result: Any, error: BaseException | None) -> None:
            self.refetching = False
            if error is not None:
                self.app.say(msgs.LOGIN_REFETCH_FAILED.text(error=f"{type(error).__name__}: {error}"), "bad")
                return
            models, metadata = result
            self.metadata.update(metadata)
            fresh = set(models)
            self.new = fresh - set(self.options)
            self.gone = set(self.options) - fresh - self.added
            self.fetched = fresh
            self.options = list(dict.fromkeys([*models, *self.options]))
            self.app.say(msgs.LOGIN_REFETCHED.text(models=msgs.plural(len(models), "model"),
                                                   new=len(self.new)))

        self.app.job(lambda: logins.test_login_with_metadata(login), done)

    def save(self) -> None:
        keep = [model for model in self.options if model in self.kept]
        login = replace(self.login, model_defaults=dict(self.draft.model_defaults))
        try:
            if self.draft.mode in ("new", "custom") or (self.draft.mode == "update" and self.pid not in self.app.saved):
                logins.save_login(login)
            elif self.draft.refetch and self.draft.existing is not None and login != self.draft.existing:
                logins.save_login(login)
            logins.cache_models(self.pid, keep, metadata=self.metadata)
        except (logins.LoginsCorruptError, OSError) as exc:
            self.app.say(msgs.LOGIN_NOT_SAVED.text(error=exc), "bad")
            return
        added = self.draft.mode in ("new", "custom")
        self.app.refresh()
        self.app.back_to_root()
        self.app.land_on(self.pid)
        if added:
            self.app.say(msgs.PROVIDER_ADDED.text(provider=self.pid, models=msgs.plural(len(keep), "model")))
        else:
            self.app.say(msgs.LOGIN_CACHED.text(models=msgs.plural(len(keep), "model"), provider=self.pid))
        if self.problem:
            self.app.say(msgs.LOGIN_NOT_CLIPROXYAPI.text(problem=self.problem), "bad")


# ---------------------------------------------------------------------------
# Test: 1+1=
# ---------------------------------------------------------------------------

def open_test(app: Any, login: logins.Login) -> None:
    cached = app.cache.get(login.provider_id, [])
    if not cached:
        app.say(msgs.LOGIN_TEST_NEEDS_MODEL.text(provider=login.provider_id), "bad")
        return
    model = str(app.collected.settings.get("MODEL") or "")
    pid, _slash, bare = model.partition("/")
    chosen = bare if pid == login.provider_id and bare in cached else cached[0]
    app.push(TestView(app, login, chosen, choices=cached))


class TestView(View):
    """`1+1=` sent to a model through a login, and its answer as it comes."""

    def __init__(self, app: Any, login: logins.Login, model: str, *, choices: list[str]) -> None:
        super().__init__(app)
        self.login = login
        self.model = model
        self.choices = choices
        self.answer = ""
        self.error = ""
        self.running = False
        self.started = 0.0
        self.took = 0.0
        self.run()

    def run(self) -> None:
        self.answer = ""
        self.error = ""
        self.running = True
        self.started = time.monotonic()
        login, model = self.login, self.model

        def streamed(chunk: str) -> None:
            self.app.call_soon(lambda: self._more(chunk))

        def done(result: Any, error: BaseException | None) -> None:
            self.running = False
            self.took = time.monotonic() - self.started
            if error is not None:
                self.error = f"{type(error).__name__}: {error}"
            else:
                self.answer = str(result)

        self.app.job(lambda: login_cli.test_call(login, model, streamed), done)

    def _more(self, chunk: str) -> None:
        if self.running:
            self.answer += chunk

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_TEST.text(provider=self.login.provider_id))]

    def body(self, room: int, height: int) -> Body:
        label_w = 8
        lines: list[Line] = [
            [("label", pad(msgs.LOGIN_TEST_MODEL.text(), label_w)), ("value", f"{self.login.provider_id}/{self.model}")],
            [("label", pad(msgs.LOGIN_TEST_YOU.text(), label_w)), ("plain", login_cli.TEST_PROMPT)],
        ]
        answer = self.answer.strip()
        reply = wrap(answer, room - label_w) if answer else [""]
        for index, text in enumerate(reply[:max(1, height - 6)]):
            lines.append([("label", pad(msgs.LOGIN_TEST_REPLY.text() if not index else "", label_w)), ("value", text)])
        lines.append([])
        elapsed = time.monotonic() - self.started
        if self.running:
            spin = SPINNER[int(elapsed * 10) % len(SPINNER)]
            lines.append([("label", spin + " "), ("quiet", msgs.LOGIN_TEST_WAITING.text(seconds=f"{elapsed:.1f}"))])
        elif self.error:
            lines.append([("bad", "✗ "), ("bad", msgs.LOGIN_TEST_FAILED_SHORT.text(seconds=f"{self.took:.1f}"))])
            lines += [[("bad", line)] for line in wrap(self.error, room)]
        else:
            lines.append([("good", "✓ "), ("good", msgs.LOGIN_TEST_ANSWERED.text(seconds=f"{self.took:.1f}"))])
        return Body(lines=lines, foot=described(msgs.LOGIN_TEST_HELP.text(), room))

    def hints(self) -> str:
        return msgs.LOGIN_HINT_TEST.text()

    def key(self, key: str, data: str = "") -> bool:
        if key == "escape":
            self.app.pop()
            return True
        if self.running:
            return False
        if key in ("enter", "t", "r"):
            self.run()
            return True
        if key == "m":
            items = [PickItem(model, [("value", model)], model) for model in self.choices]

            def picked(model: str) -> None:
                self.model = model
                self.run()

            self.app.push(ListPicker(self.app, msgs.LOGIN_FRAME_TEST_MODEL.text(provider=self.login.provider_id), items,
                                     picked, current=self.model))
            return True
        return False
