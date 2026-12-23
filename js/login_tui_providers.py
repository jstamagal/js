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
    settings_file,
)
from .login_cli import API_SHAPE_IDS, API_SHAPES
from .login_tui_kit import (
    CHECKED,
    OFF,
    ON,
    SPINNER,
    UNCHECKED,
    Body,
    Click,
    Line,
    LineEdit,
    ListPicker,
    ListView,
    PickItem,
    PromptView,
    View,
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
from .text_layout import elide

_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def _canonical(provider_id: str) -> str:
    return providers.normalize_provider_id(provider_id) or provider_id


def _keyless(provider: providers.ProviderDef) -> bool:
    """Whether a login to ``provider`` can do without a key."""
    return not provider.requires_api_key or provider.local or not provider.established


def provider_status(login: logins.Login, models: int, provider: providers.ProviderDef) -> str:
    """good: a key (or none needed) and cached models; money: saved, no
    models cached; bad: needs a key it lacks."""
    if not login.provider_api_key and not _keyless(provider):
        return "bad"
    return "good" if models else "money"


def _shape(login: logins.Login, provider: providers.ProviderDef) -> str:
    return login.shape_provider_id or login.sdk_provider_id or provider.transport


def _spinner(elapsed: float) -> str:
    return SPINNER[int(elapsed * 10) % len(SPINNER)] + " "


def store(app: Any, change: Callable[[], Any]) -> str | None:
    """Make ``change`` to the saved logins and read them again; why it could
    not be, or None."""
    try:
        change()
    except (logins.LoginsCorruptError, OSError) as exc:
        return msgs.LOGIN_NOT_SAVED.text(error=exc)
    app.refresh()
    return None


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


def shown_headers(headers: dict[str, str], hidden: bool) -> str:
    return ", ".join(f"{name}={logins.mask_key(value, hidden)}" for name, value in headers.items()) or msgs.NONE_VALUE.text()


# ---------------------------------------------------------------------------
# The list of saved logins
# ---------------------------------------------------------------------------

class ProvidersView(ListView):
    """The saved logins, and the rows that add one."""

    adds = (msgs.LOGIN_ADD_PROVIDER, msgs.LOGIN_ADD_ENDPOINT)

    @property
    def rows(self) -> list[str]:  # type: ignore[override]
        return list(self.app.saved)

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_PROVIDERS.text()), ("quiet", " · "),
                ("label", settings_file.shown(paths.login_store_dir() / "logins.toml"))]

    def body(self, room: int, height: int) -> Body:
        ids = self.rows
        above = [] if ids else [[("quiet", msgs.LOGIN_NO_PROVIDERS.text())]]
        names = {pid: _name(self.app.known[pid], pid) for pid in ids}
        counts = {pid: len(self.app.cache.get(pid, [])) for pid in ids}
        id_w = min(24, max(map(len, ids), default=0))
        name_w = min(22, max(map(get_cwidth, names.values()), default=0))
        count_w = max((len(msgs.plural(count, "model")) for count in counts.values()), default=0)

        def draw(_index: int, pid: str) -> Line:
            login, count, provider = self.app.saved[pid], counts[pid], self.app.known[pid]
            url = login.provider_base_url or provider.default_base_url or msgs.BUILTIN_VALUE.text()
            return [(provider_status(login, count, provider), ON + " "), ("value", pad(pid, id_w)), ("", "  "),
                    ("plain", pad(names[pid], name_w)), ("", "  "),
                    ("money" if not count else "quiet", rpad(msgs.plural(count, "model"), count_w)),
                    ("", "  "), ("quiet", url)]

        self.cursor = min(self.cursor, len(ids) + 1)
        title, foot = self._describe(ids, room)
        return self.listed(ids, draw, above=above, foot=foot, foot_title=title)

    def _describe(self, ids: list[str], room: int) -> tuple[Line, list[Line]]:
        if self.cursor < len(ids):
            pid = ids[self.cursor]
            return [("value", pid)], login_summary(self.app, self.app.saved[pid], room)
        add = self.cursor - len(ids)
        help_text = (msgs.LOGIN_ADD_PROVIDER_HELP, msgs.LOGIN_ADD_ENDPOINT_HELP)[add]
        return [("label", self.adds[add].text())], described(help_text.text(), room)

    def hints(self) -> str:
        return (msgs.LOGIN_HINT_PROVIDERS if self.cursor < len(self.app.saved) else msgs.LOGIN_HINT_PROVIDERS_ADD).text()

    def key(self, key: str, data: str = "") -> bool:
        ids = self.rows
        pid = ids[self.cursor] if self.cursor < len(ids) else None
        step = page_keys(key, letters=True)
        if step is not None:
            self.move(step)
        elif key == "enter" and pid is not None:
            self.app.push(ProviderDetail(self.app, pid))
        elif key == "a" or key == "enter" and self.cursor == len(ids):
            open_add_picker(self.app)
        elif key in ("c", "enter"):
            self.app.push(ProviderForm(self.app, Draft("custom")))
        elif pid is not None and key != "p" and key in _ACTION_KEYS:
            _ACTION_KEYS[key].run(self.app, pid)
        else:
            return False
        return True

    def show(self, pid: str) -> None:
        if pid in self.app.saved:
            self.cursor = self.rows.index(pid)


def _name(provider: providers.ProviderDef, pid: str) -> str:
    """What js calls the provider of login ``pid``, when that is not its id."""
    return "" if provider.display_name == pid else provider.display_name


def shown_key(login: logins.Login, hidden: bool) -> str:
    if login.provider_api_key_link:
        return login.provider_api_key_link
    return logins.mask_key(login.provider_api_key, hidden) if login.provider_api_key else msgs.NONE_VALUE.text()


def login_summary(app: Any, login: logins.Login, room: int) -> list[Line]:
    """What the description area says about a saved login."""
    pid = login.provider_id
    provider = app.known[pid]
    facts = [msgs.LOGIN_FACT_SHAPE.text(shape=_shape(login, provider)),
             msgs.LOGIN_FACT_KEY.text(key=shown_key(login, app.hidden)),
             msgs.LOGIN_FACT_HEADERS.text(headers=shown_headers(login.provider_headers, app.hidden))]
    lines: list[Line] = [[("plain", line)] for line in wrap(" · ".join(facts), room)]
    defaults = login_defaults.render(login.defaults)
    lines.append([("quiet", elide(msgs.LOGIN_FACT_DEFAULTS.text(defaults=defaults or msgs.NONE_VALUE.text()), room))])
    status = provider_status(login, len(app.cache.get(pid, [])), provider)
    if status == "money":
        lines.append([("money", elide(msgs.LOGIN_NO_MODELS_CACHED.text(), room))])
    elif status == "bad":
        lines.append([("bad", elide(msgs.LOGIN_NEEDS_KEY.text(), room))])
    model = str(app.collected.settings.get("MODEL") or "")
    if model.startswith(pid + "/"):
        lines.append([("good", elide(msgs.LOGIN_MAIN_MODEL_HERE.text(model=model), room))])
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
            if not logins.rename_login(pid, name):
                return msgs.NOT_LOGGED_IN.text(provider=pid)
        except (ValueError, logins.LoginsCorruptError) as exc:
            return msgs.LOGIN_PROVIDER_NOT_CHANGED.text(error=msgs.of_error(exc))
        new_id = _canonical(name)
        app.refresh()
        app.renamed(pid, new_id)
        problem = cpa_problem(app.saved[new_id])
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

def open_server_defaults(app: Any, pid: str) -> None:
    def get() -> dict:
        login = app.saved.get(pid)
        return login.defaults or {} if login is not None else {}

    def put(table: dict) -> str | None:
        return store(app, lambda: logins.update_login(pid, lambda current: replace(current, defaults=table)))

    app.push(DefaultsView(app, msgs.LOGIN_FRAME_DEFAULTS.text(provider=pid), get, put,
                          msgs.LOGIN_DEFAULTS_SERVER_HELP.text(provider=pid)))


@dataclass(frozen=True)
class Action:
    """Something done with a saved login: its key, its row in the login's
    details, and the function that starts it."""

    key: str
    name: msgs.Message
    help: msgs.Message
    run: Callable[[Any, str], None]


ACTIONS = (
    Action("u", msgs.LOGIN_ACTION_UPDATE, msgs.LOGIN_ACTION_UPDATE_HELP,
           lambda app, pid: app.push(ProviderForm(app, Draft.update(app.saved[pid])))),
    Action("m", msgs.LOGIN_ACTION_MODELS, msgs.LOGIN_ACTION_MODELS_HELP, lambda app, pid: open_models(app, pid)),
    Action("p", msgs.LOGIN_ACTION_DEFAULTS, msgs.LOGIN_ACTION_DEFAULTS_HELP, open_server_defaults),
    Action("t", msgs.LOGIN_ACTION_TEST, msgs.LOGIN_ACTION_TEST_HELP, lambda app, pid: open_test(app, app.saved[pid])),
    Action("r", msgs.LOGIN_ACTION_RENAME, msgs.LOGIN_ACTION_RENAME_HELP, ask_rename),
    Action("d", msgs.LOGIN_ACTION_REMOVE, msgs.LOGIN_ACTION_REMOVE_HELP, confirm_remove),
)
_ACTION_KEYS = {action.key: action for action in ACTIONS} | {"delete": ACTIONS[-1]}


class ProviderDetail(ListView):
    """A saved login: what it holds, and what can be done with it."""

    rows = ACTIONS

    def __init__(self, app: Any, pid: str) -> None:
        super().__init__(app)
        self.pid = pid

    def title(self) -> Line:
        name = _name(self.app.known[self.pid], self.pid) if self.pid in self.app.saved else ""
        return [("title", self.pid), *([("quiet", " · "), ("label", name)] if name else [])]

    def body(self, room: int, height: int) -> Body:
        login = self.app.saved.get(self.pid)
        if login is None:  # another js logged it out
            return Body(lines=[[("quiet", msgs.NOT_LOGGED_IN.text(provider=self.pid))]])
        count = len(self.app.cache.get(self.pid, []))
        facts = [
            (msgs.LOGIN_LABEL_URL, login.provider_base_url or msgs.BUILTIN_VALUE.text(), "value"),
            (msgs.LOGIN_LABEL_KEY, shown_key(login, self.app.hidden), "value" if login.provider_api_key else "quiet"),
            (msgs.LOGIN_LABEL_SHAPE, _shape(login, self.app.known[self.pid]), "value"),
            (msgs.LOGIN_LABEL_MODELS, msgs.plural(count, "cached model"), "value" if count else "money"),
            (msgs.LOGIN_LABEL_HEADERS, shown_headers(login.provider_headers, self.app.hidden),
             "value" if login.provider_headers else "quiet"),
            (msgs.LOGIN_LABEL_DEFAULTS, login_defaults.render(login.defaults) or msgs.NONE_VALUE.text(),
             "value" if login.defaults else "quiet"),
        ]
        label_w = max(get_cwidth(label.text()) for label, _v, _s in facts)
        above: list[Line] = [[("label", pad(label.text(), label_w)), ("quiet", " : "), (style, value)]
                             for label, value, style in facts]

        def draw(_index: int, action: Action) -> Line:
            return [("bad" if action.key == "d" else "value", pad(action.name.text(), 24)), ("quiet", action.key)]

        action = ACTIONS[self.cursor]
        return self.listed(ACTIONS, draw, above=[*above, []], foot=described(action.help.text(provider=self.pid), room),
                           foot_title=[("value", action.name.text())])

    def hints(self) -> str:
        return msgs.LOGIN_HINT_DETAIL.text()

    def key(self, key: str, data: str = "") -> bool:
        step = page_keys(key, letters=True)
        action = ACTIONS[self.cursor] if key == "enter" else _ACTION_KEYS.get(key)
        if step is not None:
            self.move(step)
        elif key == "escape" or action is not None and self.pid not in self.app.saved:
            self.app.pop()
        elif action is not None:
            action.run(self.app, self.pid)
        else:
            return False
        return True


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
            app.push(ProviderForm(app, Draft("custom")))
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
    def update(cls, login: logins.Login, *, refetch: bool = False) -> Draft:
        return cls("update", login.provider_id, shape=login.shape_provider_id or "openai-completions",
                   existing=login, refetch=refetch, model_defaults=dict(login.model_defaults or {}))

    def known(self) -> bool:
        """Whether js knows this provider itself, not only as a saved login."""
        return self.mode != "custom" and any(p.id == self.provider_id for p in providers.login_providers())

    def saves_first(self) -> bool:
        """Whether this edits a saved login, rather than fetching models for one."""
        return self.mode == "update" and not self.refetch

    def custom_shape(self) -> bool:
        """Whether the login speaks an API shape of its own choosing: a
        custom endpoint, new or saved."""
        if self.mode == "custom":
            return True
        return self.mode == "update" and self.existing.shape_provider_id in API_SHAPE_IDS and not self.known()

    def provider(self) -> providers.ProviderDef:
        """The provider js knows this login as; for a custom endpoint, saved
        or not, the API shape it speaks."""
        if self.custom_shape():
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
        self.fields += [
            FormField("url", "text", msgs.LOGIN_FIELD_URL.text(), LineEdit(url), self._url_help()),
            FormField("key", "text", msgs.LOGIN_FIELD_KEY.text(), LineEdit(key, secret=True), self._key_help()),
            FormField("env_key", "toggle"),
            FormField("headers", "text", msgs.LOGIN_FIELD_HEADERS.text(), LineEdit(headers),
                      msgs.LOGIN_FIELD_HEADERS_HELP.text()),
        ]
        # The likelier one first.
        buttons = ((("save", msgs.LOGIN_BUTTON_SAVE, msgs.LOGIN_BUTTON_SAVE_HELP),
                    ("fetch", msgs.LOGIN_BUTTON_SAVE_FETCH, msgs.LOGIN_BUTTON_SAVE_FETCH_HELP))
                   if draft.saves_first() else
                   (("fetch", msgs.LOGIN_BUTTON_FETCH, msgs.LOGIN_BUTTON_FETCH_HELP),
                    ("save", msgs.LOGIN_BUTTON_SAVE_ONLY, msgs.LOGIN_BUTTON_SAVE_ONLY_HELP)))
        self.buttons = range(len(self.fields), len(self.fields) + len(buttons))
        self.fields += [FormField(name, "button", label.text(), help=help_text.text())
                        for name, label, help_text in buttons]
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

    def _key_help(self) -> str:
        parts = [msgs.LOGIN_FIELD_KEY_HELP.text()]
        existing = self.draft.existing
        if existing and existing.provider_api_key and not existing.provider_api_key_link:
            parts.append(msgs.LOGIN_FIELD_KEY_SAVED.text())
        if _keyless(self.draft.provider()):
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
        label_w = max(get_cwidth(f.label) for f in self.fields if f.kind in ("text", "choice")) + 2
        value_w = max(8, room - label_w)
        shown = self.visible()
        if self.cursor not in shown:
            self.cursor = shown[0]
            self.use_env_key = False
        lines: list[Line] = []
        self.on_line: dict[int, int] = {}  # the field each line is
        for index in shown:
            f = self.fields[index]
            if f.kind != "button":
                self.on_line[len(lines)] = index
                lines.append(self._field_line(f, index == self.cursor, label_w, value_w))
                if f.error:
                    lines.append([("", " " * label_w), ("bad", elide(f.error, value_w))])
        self.button_line = len(lines) + 1
        lines += [[], self._button_line()]
        cursor = next((line for line, index in self.on_line.items() if index == self.cursor), self.button_line)
        if self.error:
            lines += [[], *[[("bad", line)] for line in wrap(self.error, room)]]
        f = self.fields[self.cursor]
        help_text = f.help
        if f.key == "key" and self.app.hidden and not logins.is_key_link(f.edit.text):
            help_text += " " + msgs.LOGIN_FIELD_KEY_HIDDEN.text()
        if f.kind == "toggle":
            help_text = msgs.LOGIN_FIELD_ENV_KEY_HELP.text(name=self.env_key[0])
        return Body(lines=lines, cursor=cursor, foot=described(help_text, room),
                    foot_title=[("value", f.label or msgs.LOGIN_FIELD_ENV_KEY_TITLE.text())])

    def _field_line(self, f: FormField, focused: bool, label_w: int, value_w: int) -> Line:
        if f.kind == "choice":
            shape = next(s for s in API_SHAPES if s.id == self.draft.shape)
            return [("label", pad(f.label, label_w)), ("quiet", "‹ "), ("value", shape.id), ("quiet", " ›  "),
                    ("plain", shape.description)]
        if f.kind == "toggle":
            name, value = self.env_key
            key = logins.mask_key(value, self.app.hidden)
            return [("", " " * label_w), ("good", ON + " ") if self.use_env_key else ("quiet", OFF + " "),
                    ("plain", msgs.LOGIN_FIELD_ENV_KEY.text(name=name, key=key))]
        hide = f.key == "key" and self.app.hidden and not logins.is_key_link(f.edit.text)
        if f.key == "key" and self.use_env_key:
            cell = fit([("quiet", msgs.LOGIN_FIELD_KEY_FROM_ENV.text(name=self.env_key[0]))], value_w)
        elif f.key == "key" and not focused and f.edit.text:
            cell = fit([("value", logins.mask_key(f.edit.text, hide))], value_w)
        else:
            cell = f.edit.render(value_w, focused=focused, hide=hide, placeholder=self._placeholder(f.key))
        return [("bad" if f.error else "label", pad(f.label, label_w)), *cell]

    def _placeholder(self, key: str) -> str:
        if key == "headers":
            return msgs.LOGIN_FIELD_HEADERS_NONE.text()
        provider = self.draft.provider()
        if key == "url":
            return (msgs.LOGIN_FIELD_URL_NONE if provider.default_base_url and self.draft.known()
                    else msgs.LOGIN_FIELD_URL_NEEDED).text()
        return msgs.LOGIN_FIELD_KEY_NONE.text() if key == "key" and _keyless(provider) else ""

    def _button_line(self) -> Line:
        line: Line = []
        for index in self.buttons:
            label = self.fields[index].label
            line += ([("pill", f"[ {label} ]")] if index == self.cursor
                     else [("frame", "[ "), ("label", label), ("frame", " ]")])
            line.append(("", "   "))
        return line

    def click(self, line: int) -> Click | None:
        if line == self.button_line:
            return self._click_button
        index = self.on_line.get(line)
        return None if index is None else lambda _x: self._focus(index)

    def _focus(self, index: int) -> None:
        if self.fields[index].kind in ("toggle", "choice") and index == self.cursor:
            self.key(" ")
        self.cursor = index

    def _click_button(self, x: int) -> None:
        at = 0
        for index in self.buttons:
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
        elif key in ("down", "tab", "c-n") or key == "enter" and f.kind in ("text", "choice"):
            self._step(1)
        elif key in ("up", "s-tab", "c-p"):
            self._step(-1)
        elif f.kind == "text":
            if not f.edit.key(key, data):
                return False
            f.error = self.error = ""
            if f.key == "key" and is_text_key(key):
                self.use_env_key = False
        elif key not in ("left", "right", " ", "enter"):
            return False
        elif f.kind == "toggle":
            self.use_env_key = not self.use_env_key
        elif f.kind == "choice":
            ids = [shape.id for shape in API_SHAPES]
            self.draft.shape = ids[(ids.index(self.draft.shape) + (-1 if key == "left" else 1)) % len(ids)]
        elif key in ("left", "right"):
            self.cursor = sum(self.buttons) - self.cursor  # the other of the two
        else:
            self.submit(f.key)
        return True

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
            if _keyless(self.draft.provider()):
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
        if action == "save" or self.draft.saves_first():
            self.error = store(self.app, lambda: logins.save_login(login)) or ""
            if self.error:
                return
        if action == "fetch":
            self.app.push(FetchView(self.app, login, self.draft))
            return
        self.app.pop()
        if self.draft.mode == "update":
            self.app.say(msgs.LOGIN_PROVIDER_UPDATED.text(provider=login.provider_id))
        else:
            self.app.say(msgs.LOGIN_SAVED_WITHOUT_MODELS.text(provider=login.provider_id), "bad")
            self.app.land_on(login.provider_id)
        problem = cpa_problem(login)
        if problem:
            self.app.say(msgs.LOGIN_NOT_CLIPROXYAPI.text(problem=problem), "bad")


def cpa_problem(login: logins.Login) -> str:
    """Why a login named cpa is not CLIProxyAPI; "" when it is, and for
    every other login. It is saved all the same, with a warning."""
    return logins.cliproxyapi_problem(login.provider_base_url) if login.provider_id == "cpa" else ""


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
            return models, metadata, tags, cpa_problem(login)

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
            lines: list[Line] = [[], [("label", _spinner(elapsed)), ("value", msgs.LOGIN_FETCHING_FROM.text(url=url)),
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
            error = store(self.app, lambda: logins.save_login(self.login))
            if error:
                self.error = error
                return True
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


class ModelChecklist(ListView):
    """The models to keep for a login: space keeps or drops one, `a` all or
    none of those shown, `/` filters, `p` edits a model's inference parameters,
    `+` adds an id the server did not list, `t` tests one; Enter saves.

    ``models`` is what the server just listed (None: the cached list as it
    is). For a login with a cached list the kept ones stay kept and the new
    ones are marked new; a first list keeps everything."""

    adds = (msgs.LOGIN_ADD_MODEL_ID,)

    def __init__(self, app: Any, login: logins.Login, draft: Draft, *, models: list[str] | None,
                 metadata: dict | None = None, tags: dict[str, str] | None = None, problem: str = "") -> None:
        super().__init__(app)
        self.login = login
        self.draft = draft
        self.pid = login.provider_id
        self.metadata = metadata or {}
        self.tags = tags or {}
        self.problem = problem
        cached = app.cache.get(self.pid, [])
        fetched = cached if models is None else models
        self.options = list(dict.fromkeys([*fetched, *cached]))
        self.kept = set(fetched) & set(cached) if cached else set(fetched)
        self.new = set(fetched) - set(cached) if cached else set()
        self.gone = set(cached) - set(fetched)
        self.added: set[str] = set()
        self.kept_at_start = set(self.kept)
        self.filter: LineEdit | None = None
        self.refetching = False
        self.started = 0.0
        self.requery("")

    @property
    def typing(self) -> bool:  # type: ignore[override]
        return self.filter is not None

    def requery(self, query: str) -> None:
        """List the models that answer ``query``."""
        self.query = query
        self.rows = [model for model in self.options if matches(model, query)]

    def title(self) -> Line:
        return [("title", msgs.LOGIN_FRAME_MODELS.text(provider=self.pid))]

    def tag(self, model: str) -> tuple[str, str]:
        """The word after a model that says what is special about it, and
        its palette name."""
        if model in self.new:
            return msgs.LOGIN_TAG_NEW.text(), "good"
        if model in self.gone:
            return msgs.LOGIN_TAG_GONE.text(), "money"
        if model in self.added:
            return msgs.LOGIN_TAG_ADDED.text(), "label"
        return self.dialect(model), "quiet"

    def dialect(self, model: str) -> str:
        """The wire a gateway's model speaks when it is not openai's."""
        dialect = self.tags.get(model, "")
        return "" if dialect == "openai" else dialect

    def context(self, model: str) -> int | None:
        """The context window the server states for ``model``."""
        return self.metadata[model].context_window if model in self.metadata else None

    def body(self, room: int, height: int) -> Body:
        if self.filter is not None:
            head = [search_line(self.filter, room, shown=len(self.rows), total=len(self.options),
                                placeholder=msgs.LOGIN_FILTER_MODELS.text())]
        else:
            line: Line = [("value", msgs.LOGIN_MODELS_KEPT.text(kept=len(self.kept), total=len(self.options)))]
            if self.query:
                line += [("quiet", "   "), ("label", msgs.LOGIN_FILTERED_BY.text(query=self.query))]
            if self.refetching:
                line += [("", "   "), ("label", _spinner(time.monotonic() - self.started) + msgs.LOGIN_REFETCHING.text())]
            elif self.new:
                line += [("quiet", "   "), ("good", msgs.LOGIN_MODELS_NEW.text(count=len(self.new)))]
            head = [line]
        if self.problem:
            head.append([("bad", elide(msgs.LOGIN_NOT_CLIPROXYAPI.text(problem=self.problem), room))])
        head.append([])
        ctx_w = 6
        defaults_w = max(0, min(30, room // 3))
        name_w = max(10, room - 4 - ctx_w - defaults_w - 12)

        def draw(_index: int, model: str) -> Line:
            box, style = (("good", CHECKED + " "), "value") if model in self.kept else (("quiet", UNCHECKED + " "), "plain")
            tag, tag_style = self.tag(model)
            context = self.context(model)
            if context is None:
                context = self.app.facts.peek(f"{self.pid}/{model}")[0]
            defaults = login_defaults.render(self.draft.model_defaults.get(model))
            return [box, (style, pad(model, name_w)), ("", " "), ("quiet", rpad(humanize_tokens(context), ctx_w)),
                    ("", "  "), (tag_style, pad(tag, 10)), ("", " "), ("label", elide(defaults, defaults_w))]

        self.cursor = min(self.cursor, len(self.rows))
        model = self.rows[self.cursor] if self.cursor < len(self.rows) else None
        foot = self._describe(model, room) if model else described(msgs.LOGIN_ADD_MODEL_ID_HELP.text(), room)
        return self.listed(self.rows, draw, head=head, foot=foot,
                           foot_title=[("value", model or msgs.LOGIN_ADD_MODEL_ID.text())])

    def _describe(self, model: str, room: int) -> list[Line]:
        lines: list[Line] = [self.app.facts.line(f"{self.pid}/{model}", room, context=self.context(model))]
        if model in self.new:
            lines.append([("good", msgs.LOGIN_MODEL_IS_NEW.text())])
        if model in self.gone:
            lines.append([("money", elide(msgs.LOGIN_MODEL_IS_GONE.text(), room))])
        if self.dialect(model):
            lines.append([("quiet", elide(msgs.LOGIN_MODEL_DIALECT.text(dialect=self.dialect(model)), room))])
        defaults = login_defaults.render(self.draft.model_defaults.get(model))
        lines.append([("quiet", elide(msgs.LOGIN_MODEL_DEFAULTS.text(defaults=defaults or msgs.NONE_VALUE.text()), room))])
        provider = providers.get_provider(self.pid)
        if provider is not None and not provider.models_list_validates_auth:
            lines.append([("money", elide(msgs.LOGIN_LISTING_NOT_PROOF.text(), room))])
        return lines

    def press(self) -> None:
        self.key(" " if self.cursor < len(self.rows) else "enter")

    def hints(self) -> str:
        if self.filter is not None:
            return msgs.LOGIN_HINT_MODELS_FILTER.text()
        return msgs.LOGIN_HINT_MODELS.text()

    def key(self, key: str, data: str = "") -> bool:
        model = self.rows[self.cursor] if self.cursor < len(self.rows) else None
        step = page_keys(key, letters=self.filter is None)
        if step is not None:
            self.move(step)
        elif key == " ":
            if model is not None:
                self.kept ^= {model}
                self.cursor = min(len(self.rows) - 1, self.cursor + 1)
        elif key == "escape" and (self.query or self.filter is not None):
            self.filter = None
            self.requery("")
            # The cursor stays on the model it was on.
            self.cursor = self.rows.index(model) if model is not None else 0
        elif self.filter is not None:
            if key == "enter":
                self.filter = None
            elif self.filter.key(key, data):
                self.requery(self.filter.text)
                self.cursor = 0
            else:
                return False
        elif key == "escape":
            if self.kept != self.kept_at_start or self.added:
                self.app.confirm(msgs.LOGIN_CONFIRM_DROP_MODELS.text(), self.app.pop)
            else:
                self.app.pop()
        elif key == "/":
            self.filter = LineEdit(self.query)
            self.cursor = 0
        elif key == "a":
            shown = set(self.rows)
            self.kept = self.kept - shown if shown <= self.kept else self.kept | shown
        elif key == "+" or key == "enter" and model is None:
            self.ask_model_id()
        elif key == "enter":
            self.save()
        elif key == "p" and model is not None:
            self.edit_defaults(model)
        elif key == "t" and model is not None:
            self.app.push(TestView(self.app, self.login, model, choices=self.options))
        elif key == "r" and not self.refetching:
            self.refetch()
        else:
            return False
        return True

    def ask_model_id(self) -> None:
        def add(text: str) -> str | None:
            ids = [piece.strip() for piece in text.split(",") if piece.strip()]
            for model in ids:
                if model not in self.options:
                    self.options.append(model)
                    self.added.add(model)
                self.kept.add(model)
            if ids:
                self.requery("")
                self.cursor = self.rows.index(ids[-1])
            return None

        self.app.push(PromptView(self.app, msgs.LOGIN_FRAME_ADD_MODEL.text(provider=self.pid),
                                 msgs.LOGIN_FIELD_MODEL_ID.text(), add, help_text=msgs.LOGIN_ADD_MODEL_ID_HELP.text()))

    def edit_defaults(self, model: str) -> None:
        def get() -> dict:
            return self.draft.model_defaults.get(model, {})

        def put(table: dict) -> str | None:
            if table:
                self.draft.model_defaults[model] = table
            else:
                self.draft.model_defaults.pop(model, None)
            if self.draft.mode != "update" or self.pid not in self.app.saved:
                return None
            return store(self.app, lambda: logins.update_login(self.pid, lambda current: replace(
                current, model_defaults=dict(self.draft.model_defaults))))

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
            self.options = list(dict.fromkeys([*models, *self.options]))
            self.requery(self.query)
            self.app.say(msgs.LOGIN_REFETCHED.text(models=msgs.plural(len(models), "model"),
                                                   new=len(self.new)))

        self.app.job(lambda: logins.test_login_with_metadata(login), done)

    def save(self) -> None:
        keep = [model for model in self.options if model in self.kept]
        login = replace(self.login, model_defaults=dict(self.draft.model_defaults))

        def change() -> None:
            if (self.draft.mode != "update" or self.pid not in self.app.saved
                    or self.draft.refetch and login != self.draft.existing):
                logins.save_login(login)
            logins.cache_models(self.pid, keep, metadata=self.metadata)

        error = store(self.app, change)
        if error:
            self.app.say(error, "bad")
            return
        self.app.back_to_root()
        self.app.land_on(self.pid)
        models = msgs.plural(len(keep), "model")
        said = msgs.LOGIN_CACHED if self.draft.mode == "update" else msgs.PROVIDER_ADDED
        self.app.say(said.text(provider=self.pid, models=models))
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
            lines.append([("label", _spinner(elapsed)), ("quiet", msgs.LOGIN_TEST_WAITING.text(seconds=f"{elapsed:.1f}"))])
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
