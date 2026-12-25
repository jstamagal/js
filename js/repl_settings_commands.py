"""The REPL's settings commands: /set, /fset and /save, the effective /set
view, and live state following a changed setting (`apply_settings_result`)."""

from __future__ import annotations

import copy
import functools
import os
from collections.abc import Callable
from dataclasses import replace

from . import (
    context_window,
    display,
    events,
    fset,
    login_defaults,
    logins,
    messages as msgs,
    model_roles,
    paths as _paths,
    providers,
    repl_model_commands,
    repl_state,
    routing,
    sampling as sampling_mod,
    setcmd,
    settings,
    settings_file,
    settings_save,
    text_layout,
)
from .config import Config
from .repl_state import Outcome, ReplState
from .subagent_windows import SubagentWindow
from .toolkit import subagents

# ---------------------------------------------------------------------------
# Effective /set view — annotate knobs whose live value bypasses the store
# ---------------------------------------------------------------------------

def _route_overlay(store: dict, route: routing.ModelRoute, live: Callable) -> dict[str, setcmd.LiveValue]:
    """The route settings whose value the next turn takes from somewhere else
    than the store: another source asked for it, or the login or the provider
    filled it in."""
    login = routing._saved_login(route.provider_id)
    provider = providers.get_provider(route.provider_id)
    session = msgs.SETTING_SOURCE_SESSION.words()
    overlay = {}
    for key, name in routing.FIELDS.items():
        value, stored = getattr(route, name), store.get(key) or None
        if value == stored:
            continue
        source = session
        if key == "MODEL":
            if providers.parse_model_prefix(stored or "") == (route.provider_id, value):
                continue
            source = (msgs.SETTING_SOURCE_ROLE.words(role=route.pick.role) if route.pick is not None
                      else route.sources.get(key, session))
        elif login is not None and value == getattr(login, name if key == "PROVIDER" else f"provider_{name}"):
            source = msgs.SETTING_SOURCE_LOGIN.words(provider_id=route.provider_id)
        elif key == "BASE_URL" and provider is not None and value == providers.provider_base_url(provider, None, os.environ):
            source = msgs.SETTING_SOURCE_PROVIDER_DEFAULT.words()
        overlay[key] = live(key, value, source)
    return overlay


def _sampling_overlay(store: dict, turn: Config, live: Callable) -> dict[str, setcmd.LiveValue]:
    """The sampling settings a JS_* variable or the agent sets for the next turn."""
    sent = login_defaults.sampling(turn)
    env = sampling_mod.Sampling.from_settings(turn.layer_env)
    agent = sampling_mod.Sampling.from_settings(turn.layer_agent)
    overlay = {}
    for field in sampling_mod.SAMPLING_FIELDS:
        value = getattr(sent, field)
        if value is None or _same_number(store.get(field.upper()), value):
            continue
        if _same_number(getattr(env, field), value):
            env_var = f"JS_{field.upper()}"
            source = (msgs.SETTING_SOURCE_ENVIRONMENT_VARIABLE.words(env_var=env_var) if os.environ.get(env_var)
                      else msgs.SETTING_SOURCE_ENVIRONMENT.words())
        elif _same_number(getattr(agent, field), value):
            source = msgs.SETTING_SOURCE_AGENT_SAMPLING.words()
        else:
            source = msgs.SETTING_SOURCE_SESSION.words()
        overlay[field.upper()] = live(field.upper(), value, source)
    return overlay


def _same_number(a, b) -> bool:
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return a == b


def _live_overlay(cfg: Config, state: ReplState) -> dict[str, setcmd.LiveValue]:
    """Each setting whose value in the next turn is not the store's, with
    that value and where it comes from."""
    turn_cfg = state.config_for_turn(cfg)
    masked = setcmd.masks_secrets(state.settings)

    def live(key: str, value, source: str) -> setcmd.LiveValue:
        return setcmd.LiveValue(display=setcmd.render_value(settings.SPEC_BY_KEY[key], value, masked=masked),
                                source=source)

    overlay = (_route_overlay(state.settings, state.route(cfg), live)
               | _sampling_overlay(state.settings, turn_cfg, live))
    # The login-default settings show their resolved value and its layer.
    login = login_defaults.login_for(turn_cfg.provider_id, turn_cfg.provider_base_url)
    values, sources = login_defaults.resolve(login_defaults.layers_of(turn_cfg))
    for key in login_defaults.KEYS:
        source = sources.get(key)
        if key in overlay and source in (None, "env", "flag"):
            continue  # the overlay already names the env var or flag
        if source in (None, "jsrc") and values.get(key) == settings.get_dotted(state.settings, (key,)):
            continue
        label = (msgs.SETTING_SOURCE_LOGIN_LAYER.words(provider_id=login.provider_id, source=source) if source in ("server", "model") and login is not None
                 else msgs.SETTING_SOURCE_ROLE.words(role=turn_cfg.pick.role) if source in ("role", "asked")
                 else source or msgs.SETTING_SOURCE_UNSET.words())
        overlay[key] = live(key, values.get(key), label)
    return overlay


def _rc_lines(state: ReplState) -> list[str]:
    """The session's `on` and `alias` lines, as a jsrc writes them."""
    return setcmd.event_lines(state.events) + [f"alias {name} {body}" for name, body in state.aliases.items()]


def _model_said(route: routing.ModelRoute | Config) -> str:
    """The model of ``route`` (a route or a Config) as MODEL takes it: its
    role's or its short name, else `provider/model`."""
    if route.pick is not None:
        return route.pick.role
    return route.short or providers.qualified_model_id(route.provider_id, route.model)


def mark_saved(state: ReplState, cfg: Config) -> None:
    """Record the settings, /fset entries, `on` and `alias` lines and model as
    they stand now: what `/save` compares against, so it writes only what
    the operator changed after this."""
    route = state.route(cfg)
    state.saved = {
        "settings": copy.deepcopy(state.settings),
        "fset": fset.overrides(),
        "lines": _rc_lines(state),
        "model": _model_said(route),
    }


def mark_brought(state: ReplState, cfg: Config, *, model: bool, effort: bool) -> None:
    """A change of agent brought the model or the effort there is now: `/save`
    compares with it, as it does with those of the agent js started on."""
    if state.saved is None:
        return
    if model:
        state.saved["model"] = _model_said(state.route(cfg))
    if effort:
        state.saved["settings"]["EFFORT"] = state.settings["EFFORT"]


def apply_settings_result(result: setcmd.CommandResult, state: ReplState, cfg: Config, *,
                          route: Callable[[], None] | None = None) -> str | None:
    """Print a settings verb's output and carry changed keys into live state.
    ``route`` carries them into the route, when one of them is a part of it."""
    keys = result.changed_keys
    if route is not None and result.error is None:
        repl_model_commands.switch(state, cfg, route)
    if "SUBAGENT_MODEL_LOCK" in keys:
        repl_state.sync_tool_registry_from_live_settings(cfg, state)
    if "BANNER" in keys:
        msgs.set_banner(str(settings.knob(state.settings, "BANNER")))
    for out in result.lines:
        print(out)
    if result.changed:
        from . import demo

        # An open demo shows what the change looks like.
        demo.redraw(state)
    if result.error:
        return result.error
    if any(key.startswith("CONTEXT_SIZE") for key in keys):
        context_window.install_context_window_overrides(state.config_for_turn(cfg))
    return None


def apply_reloaded(result: setcmd.CommandResult, state: ReplState, cfg: Config,
                   asks: list[routing.Ask]) -> None:
    """`apply_settings_result` for a change of the settings files, which now
    ask ``asks`` of the route."""
    keys = result.changed_keys
    apply_settings_result(result, state, cfg, route=(
        functools.partial(repl_state.reload_route, state, cfg, keys, asks)
        if {*routing.FIELDS, model_roles.SETTING} & set(keys) else None))


def apply_reload(reload, state: ReplState, cfg: Config) -> None:
    """Take a change of the settings files (`settings_watch.Reload`) into the
    live state: each setting and /fset entry it changed gets its new value in
    the live settings, in the values `set -KEY` goes back to and in what
    `/save` compares against, then follows as a `/set` of it does, but says
    nothing. A file js cannot use is named in one line and nothing changes."""
    if reload.error is not None:
        msgs.say_said(reload.error)
        return
    for error in reload.unknown:
        msgs.say(msgs.SETTINGS_FILE_IGNORED, error=error)
    if not reload.keys and not reload.entries:
        return
    missing = object()
    stores = [state.settings]
    if isinstance(getattr(cfg, "settings", None), dict) and cfg.settings is not state.settings:
        stores.append(cfg.settings)
    if state.saved is not None:
        stores.append(state.saved["settings"])
    for key in reload.keys:
        value = reload.settings.get(key, missing)
        for store in stores:
            if value is missing:
                store.pop(key, None)
            else:
                store[key] = copy.deepcopy(value)
    for name, value in reload.entries.items():
        if value is None:
            fset.unset_entry(name)
        else:
            fset.set_entry(name, value)
        if state.saved is not None:
            if value is None:
                state.saved["fset"].pop(name, None)
            else:
                state.saved["fset"][name] = value
    apply_reloaded(setcmd.CommandResult(handled=True, changed=True, changed_keys=list(reload.keys)), state, cfg,
                   reload.asks)


def _show_settings(state: ReplState, cfg: Config, key: str | None) -> str | None:
    """Render the values the NEXT turn uses, annotating knobs whose live source
    bypasses the store."""
    overlay = _live_overlay(cfg, state)
    result = setcmd.show_lines(state.settings, key, overlay, columns=text_layout.block_width())
    for out in result.lines:
        print(out)
    return result.error


def cmd_set(arg: str, state: ReplState, cfg: Config) -> Outcome:
    parts = arg.split(maxsplit=1)
    spec = settings.spec_for(parts[0].removeprefix("-")) if parts else None
    model_scope = spec is not None and spec.key == "MODEL" and state.windows is not None
    if len(parts) < 2 and not (parts and parts[0].startswith("-") and len(parts[0]) > 1):
        error = _show_settings(state, cfg, parts[0] if parts else None)
        if error is None and model_scope:
            _say_model_scope(state, cfg)
        return error
    # `set -key` goes back to the value the session started with; in a jsrc
    # replay, to what the layers below the running file set.
    if state.rc_replay and state.rc_baseline is not None:
        baseline = state.rc_baseline
    else:
        baseline = cfg.settings if isinstance(getattr(cfg, "settings", None), dict) else None
    columns = None if state.rc_replay else text_layout.block_width()
    result = setcmd.set_command(state.settings, arg, baseline, columns=columns)
    if state.rc_replay:
        return _replayed(result)
    unset = parts[0].startswith("-")
    if result.error is None:
        _note_live_set(state, parts[0][1:] if unset else parts[0], unset=unset)
    error = apply_settings_result(result, state, cfg, route=(
        functools.partial(repl_state.set_route, state, cfg, spec.key, unset=unset)
        if spec is not None and spec.key in routing.FIELDS else None))

    def say() -> None:
        if model_scope:
            _say_model_scope(state, cfg)
        else:
            _say_reach(result.changed_keys)

    async def read() -> None:
        await state.read_lists(cfg)
        say()

    if error is not None:
        return error
    # A handler sets the setting alone, whatever window is on screen.
    typed = state.windows is not None and events.current_call() is None
    shown = state.windows.on_screen() if typed else None
    if spec is not None and spec.key == "EFFORT" and isinstance(shown, SubagentWindow):
        shown.set_effort(state.config_for_turn(cfg).reasoning_effort)
    names_model = any(key.partition(".")[0] in ("MODEL", model_roles.SETTING) for key in result.changed_keys)
    if names_model and state.route(cfg).unread:
        return read()
    say()
    return None


def _say_model_scope(state: ReplState, cfg: Config) -> None:
    model = repl_model_commands.live_stamp(cfg, state)
    msgs.say(msgs.MODEL_SETTING_SCOPE, number=state.windows.windows.main.number,
             model=providers.qualified_model_id(model["provider"], model["model"]))


def _say_reach(keys: list[str]) -> None:
    """Say how each changed setting reaches the subagents running now, when
    it does not reach them at once (`settings.reach`)."""
    running = subagents.running_count()
    for key in keys:
        if running and settings.reach(key) == settings.REACH_LATER_AGENTS:
            msgs.say(msgs.SETTING_LATER_AGENTS, key=key, count=running)


def _note_live_set(state: ReplState, name: str, *, unset: bool) -> None:
    """Record one `set` (a typed `/set`, a script or `on` handler line) in the
    `/set` layer of the login-default settings, as it runs: a new dict per
    change. `set -KEY` takes the key out of the layer; any value, even one
    equal to what the session already has, goes in."""
    spec = settings.spec_for(name)
    if spec is None or spec.key not in login_defaults.KEYS:
        return
    live = dict(state.live_set)
    value = None if unset else state.settings.get(spec.key)
    if value is None:
        live.pop(spec.key, None)
    else:
        live[spec.key] = value
    state.live_set = live
    # A set or unset of the key ends a resumed session's value for it.
    if spec.key in state.live_resume:
        state.live_resume = {k: v for k, v in state.live_resume.items() if k != spec.key}


def _replayed(result: setcmd.CommandResult) -> str | None:
    """A settings verb's output in the startup run of the jsrc files: printed,
    its keys left in the jsrc layer. `run_rc_commands` carries what the run
    changed into live state when it ends."""
    for out in result.lines:
        print(out)
    return result.error


def _cmd_debug(arg: str, state: ReplState, cfg: Config) -> Outcome:
    """`/debug`: DEBUG the other way, or as ``arg`` says."""
    return cmd_set(f"DEBUG {arg.strip() or ('off' if display.debugging(state.settings) else 'on')}", state, cfg)


def _cmd_fset(arg: str, state: ReplState, cfg: Config) -> str | None:
    result = setcmd.fset_command(arg, columns=None if state.rc_replay else text_layout.block_width())
    return _replayed(result) if state.rc_replay else apply_settings_result(result, state, cfg)


def _cmd_save(arg: str, state: ReplState, cfg: Config) -> str | None:
    """Write what the operator changed this session into the settings file
    of the layer `/save` writes (`paths.save_layer`), editing it in place:
    the settings `/set` changed, the model `/model` picked and the /fset
    entries changed; new `on` and `alias` lines go into that layer's jsrc.
    Nothing else goes in. `/save server` writes this session's model
    settings into the saved login as the active model's defaults."""
    if arg.strip().lower() == "server":
        return _save_server(cfg, state)
    if arg.strip():
        return msgs.USAGE.said(usage="/save [server]")
    saved = state.saved or {
        "settings": cfg.settings if isinstance(cfg.settings, dict) else {},
        "fset": {}, "lines": [], "model": _model_said(cfg),
    }
    live = copy.deepcopy(state.settings)
    keys = settings_save.changed_keys(saved["settings"], live)
    route = state.route(cfg)
    model = _model_said(route)
    asked = next((ask.source for ask in reversed(state.typed) if ask.model), None)
    if asked == routing.MODEL_COMMAND:
        # The store still holds the /set MODEL that /model NAME left.
        keys = [key for key in keys if key != "MODEL"]
    if model != saved["model"] and "MODEL" not in keys:
        live["MODEL"] = model
        keys.append("MODEL")
    fset_names = settings_save.changed_fset_names(saved["fset"])
    extra = [line for line in _rc_lines(state) if line not in saved["lines"]]
    if not (keys or fset_names or extra):
        msgs.say(msgs.SAVE_NOTHING)
        return None
    settings_path, jsrc_path = _paths.save_settings_file(), _paths.save_config_file()
    try:
        if "API_KEY" in keys and live["API_KEY"]:
            # Alone it would go to the server the files name: the server it is for goes in with it.
            live |= (server := settings_save.server_beside_key([settings_path, jsrc_path], {key: live[key] for key in keys},
                                                               route, model))
            keys += [key for key in server if key not in keys]
        result = settings_save.save_settings(settings_path, jsrc_path, live, keys=keys,
                                             fset_names=fset_names, extra_lines=extra)
    except (OSError, ValueError) as exc:
        return msgs.SAVE_FAILED.said(error=str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}: {exc}")
    if result.settings:
        msgs.say(msgs.SAVED, lines=msgs.plural(result.settings, "setting"), path=settings_file.shown(settings_path))
    if result.lines:
        msgs.say(msgs.SAVED, lines=msgs.plural(result.lines, "line"), path=settings_file.shown(jsrc_path))
    for key in result.set_back:
        msgs.say(msgs.SAVE_SET_BACK, key=key, path=settings_file.shown(jsrc_path))
    mark_saved(state, cfg)
    if state.settings_watch is not None:
        state.settings_watch.saw_own_write()
    return None


def _save_server(cfg: Config, state: ReplState) -> str | None:
    """Write the session's server and model layer values for the active
    model into the login the session routes to."""
    turn = state.config_for_turn(cfg)
    login = login_defaults.login_for(turn.provider_id, turn.provider_base_url)
    if login is None:
        return msgs.SAVE_NO_SERVER.said(provider=turn.provider_id or turn.provider_base_url or turn.model)
    values = login_defaults.saved_layer(turn)
    def change(current):
        model_defaults = dict(current.model_defaults or {})
        # Merged into what the model already has: a key another layer decides for
        # this run keeps its stored value.
        model_defaults[turn.model] = {**model_defaults.get(turn.model, {}), **values}
        return replace(current, model_defaults={k: v for k, v in model_defaults.items() if v})

    try:
        if logins.update_login(login.provider_id, change) is None:
            return msgs.SAVE_NO_SERVER.said(provider=turn.provider_id or turn.provider_base_url or turn.model)
    except logins.LoginsCorruptError as exc:
        return msgs.SAVE_FAILED.said(error=exc)
    except OSError as exc:
        return msgs.SAVE_FAILED.said(error=f"{type(exc).__name__}: {exc}")
    msgs.say(msgs.SAVED_SERVER, settings=login_defaults.render(values) or msgs.NONE_VALUE.said(),
             model=turn.model, provider=login.provider_id)
    return None
