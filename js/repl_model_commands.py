"""The REPL's model command, /model: the picker, a switch by name, `list` of
the provider's models and `refresh` of the model catalog."""

from __future__ import annotations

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
)
from .config import Config
from .repl_state import Command, ReplState, ask_route
from .session_catalog import record_model_switch


def live_stamp(cfg: Config, state: ReplState) -> dict:
    """The stamp a turn started now would write: its model and the effort that
    model resolves to."""
    turn = state.config_for_turn(cfg)
    return M.stamp_for(turn.model, turn.provider_id, turn.reasoning_effort)


def switch(state: ReplState, cfg: Config, change: Callable[[], None]) -> dict:
    """Run ``change``, which may move the chat to another model, provider or
    effort. The chat records a move, so a resume comes back on it before any
    turn ran there. Returns the stamp of a turn that would start now."""
    previous = live_stamp(cfg, state)
    change()
    stamp = live_stamp(cfg, state)
    if stamp != previous and cfg.session_file != Path(os.devnull):
        record_model_switch(cfg.session_file, stamp=stamp, previous=previous)
    return stamp


def asked_model(arg: str, route: routing.ModelRoute) -> routing.Ask | None:
    """What `/model ARG` asks of a chat on ``route``; with no argument, the
    row chosen in the picker, None when it is left without one."""
    if arg:
        return routing.Ask("/model command", model=arg, here=True)
    selected = picker.pick_model(
        provider_id=route.provider_id,
        provider_base_url=route.base_url,
        provider_api_key=route.api_key,
        provider_headers=route.headers,
        model=route.model,
    )
    if not selected:
        return None
    return routing.Ask(
        routing.PICK, model=selected["model"], whole=True, pins=False, provider_id=selected["provider_id"],
        base_url=selected.get("provider_base_url"), api_key=selected.get("provider_api_key"),
        headers=dict(selected.get("provider_headers") or {}))


def _list_models(arg: str, route: routing.ModelRoute) -> str | None:
    """`/model list [N]`: the provider's models, the first 50 or N."""
    max_models = 50
    if arg:
        word = arg.split()[0]
        if not word.isdecimal() or int(word) < 1:
            return msgs.MODELS_LIMIT_NOT_A_NUMBER.said(value=word)
        max_models = int(word)
    if not route.provider_id:
        return msgs.NO_PROVIDER.said()
    try:
        model_ids = logins.models_for_provider(route.provider_id, route.base_url, route.api_key)
    except Exception as e:  # noqa: BLE001
        return msgs.MODELS_NOT_LISTED.said(error=f"{type(e).__name__}: {e}")
    for mid in model_ids[:max_models]:
        msgs.say(msgs.MODEL_ROW, model=mid)
    if len(model_ids) > max_models:
        msgs.say(msgs.MORE_ROWS, count=len(model_ids) - max_models)
    return None


def _refresh_model_catalog(arg: str) -> str | None:
    """`/model refresh`: the models.dev catalog, downloaded now."""
    if arg:
        return msgs.USAGE.said(usage="/model refresh")
    model_metadata.force_refresh_model_catalog()
    return None


def names_no_model(arg: str) -> bool:
    """Whether ``arg`` is `list` or `refresh` and what follows it, not a
    model: the same command in every window."""
    return jsrc_line.first_word(arg)[0] in ("list", "refresh")


def _cmd_model(arg: str, state: ReplState, cfg: Config) -> str | None:
    from .repl_window_commands import window_model

    if names_no_model(arg):
        verb, rest = jsrc_line.first_word(arg)
        return _list_models(rest, state.route(cfg)) if verb == "list" else _refresh_model_catalog(rest)
    if state.windows is not None:
        return window_model(arg, state, cfg, state.windows.windows.main, pick=not arg)
    return main_model(arg, state, cfg)


def main_model(arg: str, state: ReplState, cfg: Config, *, number: int | None = None,
               pick: bool = True) -> None:
    if arg or pick:
        if (ask := asked_model(arg, state.route(cfg))) is None:
            return
        if ask.source == routing.PICK:
            # The store holds a pick, so /save writes it.
            state.settings["MODEL"] = providers.qualified_model_id(ask.provider_id, ask.model)
        stamp = switch(state, cfg, lambda: ask_route(state, cfg, (*state.typed, ask)))
    else:
        stamp = live_stamp(cfg, state)
    model = providers.qualified_model_id(stamp.get("provider"), stamp["model"])
    if number is None:
        msgs.say(msgs.MODEL_SET, model=model)
    else:
        say_window_model(number, model)


def say_window_model(number: int, model: str) -> None:
    msgs.say(msgs.WINDOW_MODEL, number=number, selection=msgs.MODEL_SET.words(model=model))


COMMANDS: dict[str, Command] = {
    "model": Command(_cmd_model, "model [[provider/]name | list [N] | refresh]", msgs.CMD_MODEL),
}
