"""The REPL's model command, /model: the picker, a switch by name, `list` of
the provider's models and `refresh` of the model catalog."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path

from . import (
    jsrc_line,
    logins,
    memory as M,
    messages as msgs,
    model_metadata,
    picker,
    providers,
    routing,
    settings,
)
from .config import Config
from .repl_state import Command, Outcome, ReplState
from .session_catalog import record_model_switch


def live_stamp(cfg: Config, state: ReplState) -> dict:
    """The stamp a turn started now would write: its model and the effort that
    model resolves to."""
    turn = state.config_for_turn(cfg)
    return M.stamp_for(turn.model, turn.provider_id, turn.reasoning_effort)


def _set_model_via_route(state: ReplState, model_value: str) -> None:
    """A saved login or unscoped API_KEY authorizes a prefixed model switch.
    Without either, a prefixed id stays on the current route."""
    unscoped_key = state.settings.get("API_KEY") if state.has_unscoped_api_key else None
    parsed_provider_id, _parsed_model = providers.parse_model_prefix(model_value)
    prefix_login = routing._saved_login(parsed_provider_id) if parsed_provider_id is not None else None
    state.model_source = "/model command"
    if parsed_provider_id is not None and prefix_login is None and not unscoped_key:
        state.model = model_value
        return

    route = routing.resolve_model_route(
        model_value,
        configured_provider_id=state.provider_id,
        configured_base_url=state.provider_base_url,
        configured_api_key=state.provider_api_key,
        unscoped_api_key=unscoped_key,
        configured_headers=state.provider_headers,
        env=os.environ,
        explicit_model=True,
        prefix_overrides_provider=parsed_provider_id is not None,
        use_saved_login=parsed_provider_id is not None,
    )
    if (state.provider_id, state.provider_base_url) != (route.provider_id, route.base_url):
        state.route_overrides.clear()
    state.model = route.model
    state.provider_id = route.provider_id
    state.provider_base_url = route.base_url
    state.provider_api_key = route.api_key
    state.provider_headers = dict(route.headers)


async def _pick_model_into_state(state: ReplState) -> bool:
    selected = await asyncio.to_thread(
        picker.pick_model,
        provider_id=state.provider_id,
        provider_base_url=state.provider_base_url,
        provider_api_key=state.provider_api_key,
        model=state.model,
    )
    if not selected:
        return False
    if state.provider_id != selected["provider_id"]:
        state.route_overrides = {"PROVIDER"}
        state.has_unscoped_api_key = False
    state.provider_id = selected["provider_id"]
    state.provider_base_url = selected.get("provider_base_url")
    state.provider_api_key = selected.get("provider_api_key")
    state.provider_headers = dict(selected.get("provider_headers") or {})
    state.model = selected["model"]
    chosen = providers.qualified_model_id(selected.get("provider_id"), selected["model"])
    settings.set_dotted(state.settings, ("MODEL",), chosen)
    state.model_source = None  # the store now holds the pick; /save writes it
    return True


def select_model(arg: str, state: ReplState, chosen: Callable[[], None]) -> Outcome:
    """Select model ``arg`` on this chat's route, then call ``chosen``. An
    empty ``arg`` opens the picker, and nothing follows a picker closed on no model."""
    if arg:
        _set_model_via_route(state, arg)
        chosen()
        return None

    async def pick() -> None:
        if await _pick_model_into_state(state):
            chosen()

    return pick()


async def _list_models(arg: str, state: ReplState) -> str | None:
    """`/model list [N]`: the provider's models, the first 50 or N."""
    max_models = 50
    if arg:
        word = arg.split()[0]
        if not word.isdecimal() or int(word) < 1:
            return msgs.MODELS_LIMIT_NOT_A_NUMBER.said(value=word)
        max_models = int(word)
    provider_id = state.provider_id
    provider_base_url = state.provider_base_url
    provider_api_key = state.provider_api_key
    if not provider_id:
        return msgs.NO_PROVIDER.said()
    try:
        model_ids = await asyncio.to_thread(logins.models_for_provider, provider_id, provider_base_url,
                                            provider_api_key)
    except Exception as e:  # noqa: BLE001
        return msgs.MODELS_NOT_LISTED.said(error=f"{type(e).__name__}: {e}")
    for mid in model_ids[:max_models]:
        msgs.say(msgs.MODEL_ROW, model=mid)
    if len(model_ids) > max_models:
        msgs.say(msgs.MORE_ROWS, count=len(model_ids) - max_models)
    return None


async def _refresh_model_catalog(arg: str) -> str | None:
    """`/model refresh`: the models.dev catalog, downloaded now."""
    if arg:
        return msgs.USAGE.said(usage="/model refresh")
    await asyncio.to_thread(model_metadata.force_refresh_model_catalog)
    return None


def names_no_model(arg: str) -> bool:
    """Whether ``arg`` is `list` or `refresh` and what follows it, not a
    model: the same command in every window."""
    return jsrc_line.first_word(arg)[0] in ("list", "refresh")


def _cmd_model(arg: str, state: ReplState, cfg: Config) -> Outcome:
    from .repl_window_commands import window_model

    if names_no_model(arg):
        verb, rest = jsrc_line.first_word(arg)
        return _list_models(rest, state) if verb == "list" else _refresh_model_catalog(rest)
    if state.windows is not None:
        return window_model(arg, state, cfg, state.windows.windows.main, pick=not arg)
    return main_model(arg, state, cfg)


def main_model(arg: str, state: ReplState, cfg: Config, *, number: int | None = None,
               pick: bool = True) -> Outcome:
    previous = live_stamp(cfg, state)

    def say_model() -> None:
        stamp = live_stamp(cfg, state)
        if stamp != previous and cfg.session_file != Path(os.devnull):
            # A resume comes back on the switched-to model before any turn ran on it.
            record_model_switch(cfg.session_file, stamp=stamp, previous=previous)
        model = providers.qualified_model_id(stamp.get("provider"), stamp["model"])
        if number is None:
            msgs.say(msgs.MODEL_SET, model=model)
        else:
            say_window_model(number, model)

    if arg or pick:
        return select_model(arg, state, say_model)
    say_model()
    return None


def say_window_model(number: int, model: str) -> None:
    msgs.say(msgs.WINDOW_MODEL, number=number, selection=msgs.MODEL_SET.words(model=model))


COMMANDS: dict[str, Command] = {
    "model": Command(_cmd_model, "model [[provider/]name | list [N] | refresh]", msgs.CMD_MODEL),
}
