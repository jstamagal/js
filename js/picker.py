"""prompt_toolkit provider/model picker used inside the js REPL.

The CLI login flow owns credentials and model discovery. This picker only
chooses from saved provider logins and their cached model lists, and the route
the chat is on when no login has it.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any

from prompt_toolkit.application import Application, in_terminal
from prompt_toolkit.application.current import get_app_or_none
from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.input import Input, create_input
from prompt_toolkit.input.typeahead import get_typeahead
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.key_binding.key_processor import KeyProcessor
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output import Output, create_output
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame

from . import frame as frames, fset, keys, logins, messages as msgs, providers

MODEL_KEYMAP: keys.Keymap = {
    "up": (("up",), ("k",)), "down": (("down",), ("j",)),
    "page_up": (("pageup",),), "page_down": (("pagedown",),),
    "focus": (("tab",), ("left",), ("right",)), "choose": (("enter",),),
    "quit": (("escape",), ("q",), ("c-c",)), "fetch": (("f",),),
}


@dataclass(frozen=True)
class ProviderRow:
    id: str
    name: str
    source: str
    provider_base_url: str | None = None
    provider_api_key: str | None = None
    provider_headers: dict[str, str] | None = None

@dataclass(frozen=True)
class ModelRow:
    id: str
    provider: str


# ---------------------------------------------------------------------------
# A list picker: one searchable list on the whole screen (skills)
# ---------------------------------------------------------------------------

class _Closed:
    pass


# What a list picker's `press` returns when the operator closed it.
CLOSED = _Closed()
PAGE = 10
MOVES = {"up": -1, "down": 1, "page_up": -PAGE, "page_down": PAGE}
_KEY_NAMES = {Keys.ControlM: "enter", Keys.ControlJ: "enter", Keys.ControlH: "backspace",
              Keys.Backspace: "backspace", Keys.Escape: "escape", Keys.ControlC: "c-c",
              Keys.ControlU: "c-u", Keys.ControlW: "c-w", Keys.Up: "up", Keys.Down: "down",
              Keys.PageUp: "pageup", Keys.PageDown: "pagedown", Keys.Home: "home", Keys.End: "end"}


def search_key(state: Any, key: Any) -> None:
    """One key on a list picker's search screen: it moves the highlight,
    leaves the search, or edits ``state.query_text`` and refreshes the list.
    A keymap without an action never gets it."""
    action = keys.action_for(state.keymaps[state.screen], key)
    text = state.query_text
    if action in MOVES:
        state.move(MOVES[action])
        return
    if action == "choose":
        state.screen = "list"
        return
    if action == "back":
        state.query_text = ""
        state.screen = "list"
    elif action == "backspace":
        state.query_text = text[:-1]
    elif action == "clear":
        state.query_text = ""
    elif action == "delete_word":
        state.query_text = text.rstrip()[: len(text.rstrip()) - len(text.rstrip().split(" ")[-1])]
    elif isinstance(key, str) and len(key) == 1 and key.isprintable():
        state.query_text = text + key
    if state.query_text != text:
        state.refresh()


def list_application(state: Any, style: Style, *,
                     input: Input | None = None, output: Output | None = None) -> Application[Any]:
    """A list picker on the screen: a title row, a subtitle, and the list.
    Every key goes to ``state.press``; the application exits with what it
    returns, or with None on `CLOSED`."""
    kb = KeyBindings()

    def dispatch(event: KeyPressEvent) -> None:
        pressed = event.key_sequence[0].key
        key = _KEY_NAMES.get(pressed, pressed if isinstance(pressed, str) and len(pressed) == 1 else None)
        if key is None:
            key = event.data if len(event.data) == 1 and event.data.isprintable() else ""
        if not key:
            return
        if len(event.key_sequence) > 1:
            key = tuple(_KEY_NAMES.get(press.key, press.key) for press in event.key_sequence)
        result = state.press(key)
        if result is CLOSED:
            event.app.exit(result=None)
        elif result is not None:
            event.app.exit(result=result)

    kb.add(Keys.Any)(dispatch)
    kb.add("escape", eager=Condition(
        lambda: keys.action_for(state.keymaps[state.screen], "escape") is not None,
    ))(dispatch)

    for keymap in state.keymaps.values():
        for sequences in keymap.values():
            for sequence in sequences:
                if len(sequence) > 1:
                    kb.add(*sequence)(dispatch)

    body = FormattedTextControl(
        lambda: state.body()[0],
        get_cursor_position=lambda: Point(0, state.body()[1]),
        show_cursor=False,
    )
    root = HSplit(
        [
            Window(FormattedTextControl(state.title), height=1),
            Window(FormattedTextControl(state.subtitle), height=lambda: Dimension.exact(state.subtitle_height())),
            Window(body, wrap_lines=False, always_hide_cursor=True),
        ]
    )
    app: Application[Any] = Application(layout=Layout(root), key_bindings=kb, style=style, full_screen=True,
                                        input=input, output=output)
    app.key_processor = KeyProcessor(frames.Bindings(app))
    return app


def _provider_rows() -> list[ProviderRow]:
    saved = logins.load_logins()
    rows: list[ProviderRow] = []

    for provider_id, login in sorted(saved.items()):
        provider = providers.get_provider(provider_id)
        rows.append(
            ProviderRow(
                id=provider_id,
                name=provider.display_name if provider else provider_id,
                source="login",
                provider_base_url=login.provider_base_url,
                provider_api_key=login.provider_api_key,
                provider_headers=dict(login.provider_headers),
            )
        )
    rows.sort(key=lambda row: row.name.lower())
    return rows


def _model_rows(provider_id: str) -> list[ModelRow]:
    cached = logins.load_model_cache().get(provider_id)
    if not cached:
        return []
    return [ModelRow(id=model_id, provider=provider_id) for model_id in cached]


def _style() -> Style:
    """The picker in /fset's colours; nothing paints a background, so it sits
    on the screen around it."""
    c = {role: fset.hex_for(role) or "" for role in ("COLOR_SEPARATOR", "COLOR_ACCENT", "COLOR_OK", "COLOR_DIM",
                                                     "COLOR_PANEL")}
    return Style.from_dict(
        {
            "frame.border": c["COLOR_SEPARATOR"],
            "frame.label": f"{c['COLOR_ACCENT']} bold",
            "row.selected": f"bg:{c['COLOR_OK']} {c['COLOR_PANEL']} bold" if c["COLOR_OK"] else "reverse bold",
            "row.marked": "bold",
            "row.dim": c["COLOR_DIM"],
            "detail": c["COLOR_OK"],
            "help": c["COLOR_OK"],
        }
    )


class ModelPicker:
    """Two-pane provider/model picker: state plus the keys that drive it."""

    def __init__(
        self,
        *,
        provider_id: str | None = None,
        provider_base_url: str | None = None,
        provider_api_key: str | None = None,
        provider_headers: dict[str, str] | None = None,
        model: str | None = None,
    ) -> None:
        self.provider_rows = _provider_rows()
        self.model_rows: list[ModelRow] = []
        self.provider_index = 0
        self.model_index = 0
        self.focus = "providers"
        self.detail = ""
        self._initial_model = model
        self._override_provider_id = (
            providers.normalize_provider_id(provider_id) if provider_id else None
        )
        self._override_base_url = provider_base_url
        self._override_api_key = provider_api_key
        # The route of a chat that runs on no saved login (`js -u`).
        self._route: ProviderRow | None = None
        for idx, row in enumerate(self.provider_rows):
            if row.id == self._override_provider_id:
                self.provider_index = idx
                break
        else:
            if provider_id or provider_base_url:
                route_id = self._override_provider_id or provider_id or ""
                self._route = ProviderRow(route_id, provider_base_url or route_id, "route", provider_base_url,
                                          provider_api_key, dict(provider_headers or {}))
                self.provider_rows.insert(0, self._route)
        self._load_models()

    # -- state -------------------------------------------------------------

    def _load_models(self, model: str | None = None) -> None:
        self.model_index = 0
        if not self.provider_rows:
            self.model_rows = []
            self.detail = msgs.PICK_NO_LOGINS.text()
            return
        provider = self.provider_rows[self.provider_index]
        self.model_rows = _model_rows(provider.id)
        if provider is self._route and self._initial_model and all(
                row.id != self._initial_model for row in self.model_rows):
            self.model_rows.insert(0, ModelRow(self._initial_model, provider.id))
        if not self.model_rows:
            self.detail = msgs.PICK_NO_CACHED.text(provider=provider.id)
            return
        wanted = model if model is not None else self._initial_model
        if wanted:
            for idx, row in enumerate(self.model_rows):
                if row.id == wanted:
                    self.model_index = idx
                    break
        self.detail = msgs.PICK_PROVIDER_DETAIL.text(provider=provider.id, source=provider.source,
                                                     models=msgs.plural(len(self.model_rows), "model"))

    def current_provider(self) -> ProviderRow | None:
        if not self.provider_rows:
            return None
        return self.provider_rows[self.provider_index]

    def _provider_selection_values(self, provider: ProviderRow) -> tuple[str | None, str | None]:
        if provider.id == self._override_provider_id:
            base_url = self._override_base_url if self._override_base_url is not None else provider.provider_base_url
            api_key = self._override_api_key if self._override_api_key is not None else provider.provider_api_key
            return base_url, api_key
        return provider.provider_base_url, provider.provider_api_key

    def move(self, delta: int) -> None:
        if self.focus == "providers":
            if not self.provider_rows:
                return
            index = max(0, min(len(self.provider_rows) - 1, self.provider_index + delta))
            if index != self.provider_index:
                self.provider_index = index
                self._load_models()
        elif self.model_rows:
            self.model_index = max(0, min(len(self.model_rows) - 1, self.model_index + delta))

    def toggle_focus(self) -> None:
        self.focus = "models" if self.focus == "providers" else "providers"

    def selection(self) -> dict[str, Any] | None:
        """The chosen route, or None when there is no model to choose."""
        provider = self.current_provider()
        if provider is None or not self.model_rows:
            return None
        model = self.model_rows[self.model_index]
        base_url, api_key = self._provider_selection_values(provider)
        return {
            "provider_id": provider.id or None,
            "provider_base_url": base_url,
            "provider_api_key": api_key,
            "provider_headers": dict(provider.provider_headers or {}),
            "model": model.id,
        }

    async def fetch(self) -> None:
        """Refresh the current provider's model list from its API into the cache."""
        provider = self.current_provider()
        if provider is None:
            return
        login = logins.load_logins().get(provider.id)
        if login is None:
            self.detail = msgs.PICK_NOT_LOGGED_IN.text(provider=provider.id)
            return
        base_url, api_key = self._provider_selection_values(provider)
        if base_url is not None or api_key is not None:
            login = replace(
                login,
                provider_base_url=base_url if base_url is not None else login.provider_base_url,
                provider_api_key=api_key if api_key is not None else login.provider_api_key,
            )
        try:
            models = await logins.fetch_models(login)
            logins.cache_models(provider.id, models)
            if self.current_provider() is provider:
                selected = self.selection()
                self._load_models(selected["model"] if selected is not None else None)
        except Exception as exc:  # noqa: BLE001
            self.detail = msgs.PICK_FETCH_FAILED.text(error=f"{type(exc).__name__}: {exc}")

    # -- view --------------------------------------------------------------

    def _rows_text(self, pane: str) -> StyleAndTextTuples:
        if pane == "providers":
            labels = [msgs.PICK_PROVIDER_ROW.text(provider=row.id, name=row.name) for row in self.provider_rows]
            index = self.provider_index
        else:
            labels = [row.id for row in self.model_rows]
            index = self.model_index
            if not labels:
                empty = (msgs.PICK_NO_MODELS if self.provider_rows else msgs.PICK_NO_LOGINS).text()
                return [("class:row.dim", empty)]
        focused = self.focus == pane
        out: StyleAndTextTuples = []
        for idx, label in enumerate(labels):
            if idx == index:
                style = "class:row.selected" if focused else "class:row.marked"
                out.append((style, f"{'▸' if not focused else ' '} {label} "))
            else:
                out.append(("", f"  {label}"))
            out.append(("", "\n"))
        return out

    def _pane(self, pane: str, title: str, width: Dimension | None) -> Frame:
        control = FormattedTextControl(
            lambda: self._rows_text(pane),
            get_cursor_position=lambda: Point(
                0, self.provider_index if pane == "providers" else self.model_index
            ),
            show_cursor=False,
        )
        return Frame(Window(control, always_hide_cursor=True), title=title, width=width)

    def application(
        self, *, input: Input | None = None, output: Output | None = None,
        keymap: keys.Keymap | None = None, handlers: dict | None = None,
    ) -> Application[dict[str, Any] | None]:
        kb = KeyBindings()
        keymap = MODEL_KEYMAP if keymap is None else keymap

        def _choose(event: KeyPressEvent) -> None:
            if self.focus == "providers":
                if self.model_rows:
                    self.focus = "models"
                return
            chosen = self.selection()
            if chosen is not None:
                event.app.exit(result=chosen)

        def _quit(event: KeyPressEvent) -> None:
            event.app.exit(result=None)

        def _fetch(event: KeyPressEvent) -> None:
            self.detail = msgs.PICK_FETCHING.text()

            async def run() -> None:
                await self.fetch()
                event.app.invalidate()

            event.app.create_background_task(run())

        actions: dict[str, Callable[[KeyPressEvent], None]] = {
            name: lambda _event, delta=delta: self.move(delta) for name, delta in MOVES.items()}
        actions |= {"focus": lambda _event: self.toggle_focus(), "choose": _choose, "quit": _quit, "fetch": _fetch}
        if handlers is not None:
            actions.update(handlers)
        for action, sequences in keymap.items():
            for sequence in sequences:
                kb.add(*sequence, eager=sequence == ("escape",))(actions[action])

        body = VSplit(
            [
                self._pane("providers", msgs.PICK_PROVIDERS.text(), Dimension.exact(38)),
                self._pane("models", msgs.PICK_MODELS.text(), None),
            ],
            padding=1,
        )
        root = HSplit(
            [
                body,
                Window(FormattedTextControl(lambda: [("class:detail", self.detail)]), height=1),
                Window(FormattedTextControl([("class:help", msgs.PICK_HELP.with_keymap(keymap, MODEL_KEYMAP).text())]), height=1),
            ]
        )
        app: Application[dict[str, Any] | None] = Application(
            layout=Layout(root),
            key_bindings=kb,
            style=_style(),
            full_screen=True,
            input=input,
            output=output,
        )
        app.key_processor = KeyProcessor(frames.Bindings(app))
        return app


def pick_model(
    *,
    provider_id: str | None = None,
    provider_base_url: str | None = None,
    provider_api_key: str | None = None,
    provider_headers: dict[str, str] | None = None,
    model: str | None = None,
    input=None,
    output=None,
) -> dict[str, Any] | None:
    """Run the interactive picker and return the selection, or None on cancel.
    See `run_modal` for how it shares the terminal with the REPL."""
    state = ModelPicker(
        provider_id=provider_id,
        provider_base_url=provider_base_url,
        provider_api_key=provider_api_key,
        provider_headers=provider_headers,
        model=model,
    )
    app = state.application(
        input=create_input(sys.__stdin__) if input is None else input,
        output=create_output(sys.__stdout__) if output is None else output,
    )
    return run_modal(app)


def run_modal(app: Application[Any]) -> Any:
    """Run a full-screen picker app to its result, blocking."""
    return with_terminal(app.run, app.run_async)


def with_terminal(alone: Callable[[], Any], nested: Callable[[], Awaitable[Any]]) -> Any:
    """Run a program that takes the whole terminal to its result, blocking.

    Under the REPL this is called from an executor thread while
    the REPL's own prompt_toolkit app runs on the loop; ``nested`` then runs on
    that loop inside ``in_terminal()``, which detaches the REPL's input and
    redraws it after, so the two never read the terminal at once. The keys a
    nested app read but did not use, prompt_toolkit keeps for the next app on
    the terminal; the REPL is running already, so they are handed to it here.
    With no REPL running, ``alone`` is called.
    """
    host = get_app_or_none()
    host_loop = getattr(host, "loop", None) if host is not None and host.is_running else None
    if host_loop is None:
        return alone()
    try:
        on_host_loop = asyncio.get_running_loop() is host_loop
    except RuntimeError:
        on_host_loop = False
    if on_host_loop:
        raise RuntimeError("with_terminal() blocks; call it off the REPL's event loop thread")

    async def run() -> Any:
        try:
            async with in_terminal():
                return await nested()
        finally:
            host.key_processor.feed_multiple(get_typeahead(host.input))
            host.key_processor.process_keys()

    return asyncio.run_coroutine_threadsafe(run(), host_loop).result()


if __name__ == "__main__":
    result = pick_model()
    print(result)
