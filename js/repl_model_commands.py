"""The REPL's model, provider and login commands: /model, /pick-model,
/provider, /baseurl, /apikey, /login, /logout, /models and
/refresh-model-catalog."""

from __future__ import annotations

import os
from pathlib import Path

from . import (
    logins,
    memory as M,
    messages as msgs,
    model_metadata,
    picker,
    providers,
    repl_state,
    routing,
    settings,
)
from .config import Config
from .repl_state import Command, ReplState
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


def _pick_model_into_state(state: ReplState) -> bool:
    selected = picker.pick_model(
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


def select_model(arg: str, state: ReplState) -> bool:
    """Select a model on this chat's route, or open its picker for an empty argument."""
    if not arg:
        return _pick_model_into_state(state)
    _set_model_via_route(state, arg)
    return True


def _cmd_models(arg: str, state: ReplState, cfg: Config) -> str | None:
    max_models = 50
    if arg:
        try:
            max_models = int(arg.split()[0])
        except ValueError:
            return msgs.MODELS_LIMIT_NOT_A_NUMBER.said(value=arg.split()[0])
    provider_id = state.provider_id
    provider_base_url = state.provider_base_url
    provider_api_key = state.provider_api_key
    if not provider_id:
        return msgs.NO_PROVIDER.said()
    try:
        model_ids = logins.models_for_provider(provider_id, provider_base_url, provider_api_key)
    except Exception as e:  # noqa: BLE001
        return msgs.MODELS_NOT_LISTED.said(error=f"{type(e).__name__}: {e}")
    for mid in model_ids[:max_models]:
        msgs.say(msgs.MODEL_ROW, model=mid)
    if len(model_ids) > max_models:
        msgs.say(msgs.MORE_ROWS, count=len(model_ids) - max_models)
    return None


def _cmd_provider(arg: str, state: ReplState, cfg: Config) -> str | None:
    if not arg:
        cur = state.provider_id
        if cur:
            msgs.say(msgs.PROVIDER_IS, provider=cur)
        else:
            msgs.say(msgs.PROVIDER_UNSET)
        return None
    name = arg.split()[0]
    repl_state.set_provider_state(state, name)
    msgs.say(msgs.PROVIDER_SET, provider=providers.normalize_provider_id(name) or name)
    return None


def _cmd_baseurl(arg: str, state: ReplState, cfg: Config) -> str | None:
    state.has_unscoped_api_key = False
    if arg:
        state.route_overrides.add("BASE_URL")
    else:
        state.route_overrides.discard("BASE_URL")
    state.provider_base_url = arg.split()[0] if arg else None
    msgs.say(msgs.BASE_URL_SET if arg else msgs.BASE_URL_CLEARED)
    return None


def _cmd_apikey(arg: str, state: ReplState, cfg: Config) -> str | None:
    state.has_unscoped_api_key = False
    state.provider_api_key = arg.split()[0] if arg else None
    msgs.say(msgs.API_KEY_SET if arg else msgs.API_KEY_CLEARED)
    return None


def _cmd_login(arg: str, state: ReplState, cfg: Config) -> str | None:
    parts = arg.split()
    if not parts:
        return msgs.USAGE.said(usage="/login <name> [apikey] [baseurl] [provider]")
    name = parts[0]
    key, url, ptype = (parts[1:] + [None, None, None])[:3]
    if key is None and url is None and ptype is None:
        # bare `/login <name>`: load a saved login (or fall back to provider defaults)
        repl_state.set_provider_state(state, name)
        msgs.say(msgs.PROVIDER_SET, provider=providers.normalize_provider_id(name) or name)
        return None
    # explicit creds: build + persist a login under <name>, then activate it.
    # provider type = explicit 4th arg, else inferred when <name> is itself a known provider.
    prov = providers.get_provider(ptype or name)
    if ptype is None and prov is None:
        return msgs.LOGIN_UNKNOWN_PROVIDER.said(name=name)
    sdk = prov.effective_sdk_provider_id if prov is not None else ptype
    canonical = providers.normalize_provider_id(name) or name
    try:
        logins.save_login(logins.Login(
            provider_id=canonical,
            sdk_provider_id=sdk,
            provider_base_url=url,
            provider_api_key=key,
        ))
    except (logins.LoginsCorruptError, logins.LoginStoreBusyError, OSError) as exc:
        return msgs.LOGIN_NOT_SAVED.said(error=f"{type(exc).__name__}: {exc}")
    repl_state.apply_saved_login_to_state(state, canonical)
    msgs.say(msgs.LOGIN_SAVED, provider=canonical)
    return None


def _cmd_logout(arg: str, state: ReplState, cfg: Config) -> str | None:
    state.route_overrides.clear()
    state.has_unscoped_api_key = False
    state.provider_id = None
    state.provider_base_url = None
    state.provider_api_key = None
    state.provider_headers = {}
    msgs.say(msgs.PROVIDER_CLEARED)
    return None


def _cmd_model(arg: str, state: ReplState, cfg: Config) -> str | None:
    from .repl_window_commands import window_model

    if state.windows is not None:
        return window_model(arg, state, cfg, state.windows.windows.main, pick=not arg)
    return main_model(arg, state, cfg)


def main_model(arg: str, state: ReplState, cfg: Config, *, number: int | None = None,
               pick: bool = True) -> None:
    previous = live_stamp(cfg, state)
    changing = bool(arg) or pick
    if changing and not select_model(arg, state):
        return
    stamp = live_stamp(cfg, state) if changing else previous
    if stamp != previous and cfg.session_file != Path(os.devnull):
        # A resume comes back on the switched-to model before any turn ran on it.
        record_model_switch(cfg.session_file, stamp=stamp, previous=previous)
    model = providers.qualified_model_id(stamp.get("provider"), stamp["model"])
    if number is None:
        msgs.say(msgs.MODEL_SET, model=model)
    else:
        say_window_model(number, model)


def say_window_model(number: int, model: str) -> None:
    msgs.say(msgs.WINDOW_MODEL, number=number, selection=msgs.MODEL_SET.words(model=model))


def _cmd_refresh_model_catalog(arg: str, state: ReplState | None, cfg: Config) -> str | None:
    model_metadata.force_refresh_model_catalog()
    return None


COMMANDS: dict[str, Command] = {
    "model": Command(_cmd_model, "model [name]", msgs.CMD_MODEL),
    "pick-model": Command(lambda arg, state, cfg: _cmd_model("", state, cfg), "pick-model", msgs.CMD_PICK_MODEL),
    "provider": Command(_cmd_provider, "provider [id]", msgs.CMD_PROVIDER,
                        complete="names"),
    "baseurl": Command(_cmd_baseurl, "baseurl [url]", msgs.CMD_BASEURL),
    "apikey": Command(_cmd_apikey, "apikey [key]", msgs.CMD_APIKEY),
    "login": Command(_cmd_login, "login <name> [apikey] [baseurl] [provider]", msgs.CMD_LOGIN,
                     complete="names"),
    "logout": Command(_cmd_logout, "logout", msgs.CMD_LOGOUT),
    "models": Command(_cmd_models, "models [limit]", msgs.CMD_MODELS),
    "refresh-model-catalog": Command(_cmd_refresh_model_catalog, "refresh-model-catalog",
                                     msgs.CMD_REFRESH_MODEL_CATALOG, stands_alone=True),
}
