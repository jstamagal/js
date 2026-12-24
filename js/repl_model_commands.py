"""The REPL's model command, /model: the picker, a switch by name, `list` of
the provider's models and `refresh` of the model catalog."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from . import (
    jsrc_line,
    logins,
    memory as M,
    messages as msgs,
    model_metadata,
    model_roles,
    picker,
    providers,
    routing,
)
from .config import Config
from .repl_state import Outcome, ReplState, ask_route
from .session_catalog import record_model_switch

if TYPE_CHECKING:
    from .subagent_windows import SubagentWindow


def live_stamp(cfg: Config, state: ReplState) -> dict:
    """The stamp a turn started now would write: its model and the effort that
    model resolves to."""
    turn = state.config_for_turn(cfg)
    return M.config_stamp(turn)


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


async def _picked_model(route: routing.ModelRoute) -> routing.Ask | None:
    """The row chosen in the picker, opened on ``route``; None when it is left
    without one."""
    selected = await asyncio.to_thread(
        picker.pick_model,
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


def with_asked_model(arg: str, asks: Callable[[], tuple[routing.Ask, ...]], chat: ReplState | SubagentWindow,
                     use: Callable[[routing.Ask], str | None]) -> Outcome:
    """What ``use`` returns for what `/model ARG` asks of ``chat``, which is on
    ``asks``. With no argument that is the row chosen in the picker, and
    nothing follows a picker left without one. A name whose model list must
    be read first means what it does on the ``asks`` there are then, and is
    dropped for a model chosen meanwhile."""
    if arg:
        # A role named again starts at its main model.
        model_roles.forget(model_roles.short_name(arg) or arg)

        def asked() -> routing.Ask:
            return routing.Ask("/model command", model=arg, here=True)

        def named(route: routing.ModelRoute) -> str | None:
            chat.asking = None
            if route.pick is not None and not route.pick.entry:
                return route.pick.refusal()
            return use(route.asks[-1])

        async def read() -> str | None:
            on = None
            while chat.asking is waiting and on != (now := asks()):
                on = now
                route = await asyncio.to_thread(routing.resolve, (*on, asked()), fetch=True)
            return named(route) if chat.asking is waiting else msgs.MODEL_DROPPED.said(name=arg)

        route = routing.resolve((*asks(), waiting := asked()))
        if not route.unread:
            return named(route)
        chat.asking = waiting
        return read()

    async def pick() -> str | None:
        ask = await _picked_model(routing.resolve(asks()))
        if ask is None:
            return None
        chat.asking = None
        return use(ask)

    return pick()


async def _list_models(arg: str, route: routing.ModelRoute) -> str | None:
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
        model_ids = await asyncio.to_thread(logins.models_for_provider, route.provider_id, route.base_url,
                                            route.api_key)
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


def _cmd_model(arg: str, state: ReplState, cfg: Config, window=None) -> Outcome:
    from .repl_window_commands import window_model

    verb, rest = jsrc_line.first_word(arg)
    if verb == "list":
        return _list_models(rest, state.route(cfg))
    if verb == "refresh":
        return _refresh_model_catalog(rest)
    if state.windows is not None:
        view = window.view if window is not None else state.windows.windows.main
        return window_model(arg, state, cfg, view, pick=not arg)
    return main_model(arg, state, cfg)


def main_model(arg: str, state: ReplState, cfg: Config, *, number: int | None = None,
               pick: bool = True) -> Outcome:
    def say_model(stamp: dict, cfg: Config) -> None:
        model = routing.shown_model(state.route(cfg), providers.qualified_model_id(stamp.get("provider"), stamp["model"]))
        if number is None:
            msgs.say(msgs.MODEL_SET, model=model)
        else:
            say_window_model(number, model)

    def use(ask: routing.Ask) -> None:
        if ask.source == routing.PICK:
            # The store holds a pick, so /save writes it.
            state.settings["MODEL"] = providers.qualified_model_id(ask.provider_id, ask.model)
        now = state.config_now(cfg)
        say_model(switch(state, now, lambda: ask_route(state, now, (*state.typed, ask))), now)

    if arg or pick:
        return with_asked_model(arg, lambda: state.asks(state.config_now(cfg)), state, use)
    say_model(live_stamp(cfg, state), cfg)
    return None


def say_window_model(number: int, model: str) -> None:
    msgs.say(msgs.WINDOW_MODEL, number=number, selection=msgs.MODEL_SET.words(model=model))
