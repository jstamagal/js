"""The config layers over `defaults/settings.json`, and their collection
(`collect_settings`).

Each layer has a settings file, `settings.json` (`js.settings_file`), and a
jsrc: a *script* of the commands js runs as it starts (`on`, `alias`,
`exec`, ...; see `js.setcmd`), in the `rc` lineage (`.ircrc`, `bitchtearc`).
A `set` or `fset` line in a jsrc still sets what it names, over the
settings file beside it.

Precedence, lowest to highest:
    defaults/settings.json < ~/.js/settings.json < ~/.js/jsrc
        < each project .js/ from the repository root down to the working
          directory (its settings.json, jsrc, settings.local.json, jsrc.local)
        < presets (settings.NAME.json, jsrc.NAME) < env vars < --extra CLI flag

`set -KEY` in a jsrc puts KEY back to what the layers below that file set.
"""

from __future__ import annotations

import contextlib
import copy
import os
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import (
    endpoint_uri,
    fset,
    jsrc_line,
    messages as msgs,
    model_roles,
    output,
    paths as _paths,
    setcmd,
    settings_file,
    spelling,
)
from .setting_values import coerce_at, coerce_value, setting_at
from .settings import (
    REGISTRY,
    SPEC_BY_FOLDED,
    SettingSpec,
    env_names_for,
    knob,
    seed_defaults,
    set_dotted,
)

if TYPE_CHECKING:
    from . import routing

# ---------------------------------------------------------------------------
# CLI --extra one-shots
# ---------------------------------------------------------------------------

def parse_extra_arg(arg: str, settings: dict | None = None) -> tuple[tuple[str, ...], Any]:
    """Parse one ``--extra KEY=VALUE`` argument into (path, value), checked as
    `set` checks it. An entry of a map (`EXTRA_PARAMS.x`) is checked with the
    others ``settings`` holds."""
    if "=" not in arg:
        raise ValueError(msgs.EXTRA_NOT_KEY_VALUE.said(arg=arg))
    raw_key, raw_value = arg.split("=", 1)
    key = raw_key.strip()
    if not key:
        raise ValueError(msgs.EXTRA_EMPTY_KEY.said(arg=arg))
    if raw_value == "":
        raise ValueError(msgs.EXTRA_EMPTY_VALUE.said(arg=arg))
    spec, path = setting_at(key)
    key = ".".join(path)
    if spec is None:
        raise ValueError(msgs.EXTRA_UNKNOWN_SETTING.said(key=key))
    value, error = coerce_at(spec, settings or {}, path, raw_value)
    if error is not None:
        raise ValueError(msgs.EXTRA_BAD_VALUE.said(key=key, error=error))
    return path, value


def apply_cli_extras(settings: dict, extras: list[str]) -> dict:
    for arg in extras:
        path, value = parse_extra_arg(arg, settings)
        set_dotted(settings, path, value)
    return settings


# ---------------------------------------------------------------------------
# Env layer
# ---------------------------------------------------------------------------

# What each `.env` file says that the environment was filled from
# (`js.dotenv.load`), the nearest first.
FROM_DOTENV: list[dict[str, str]] = []
KEY_VARIABLE = "JS_API_KEY"
# What says where that key goes.
_SERVER_VARIABLES = "JS_MODEL", "JS_MODEL_ROLES", "JS_PROVIDER", "JS_BASE_URL"


def shell_value(env: Mapping[str, str], name: str) -> str | None:
    """What ``env`` has for ``name`` when no `.env` gave it."""
    value = env.get(name)
    return None if any(file.get(name) == value for file in FROM_DOTENV) else value


def environment() -> Mapping[str, str]:
    """`os.environ`, with the key of the nearest `.env` that has one when it has none."""
    if KEY_VARIABLE not in os.environ:
        for file in FROM_DOTENV:
            if KEY_VARIABLE in file:
                return {**os.environ, KEY_VARIABLE: file[KEY_VARIABLE]}
    return os.environ


def hand_on_key(files: list[Path]) -> None:
    """Put the key `environment` has from a `.env` into `os.environ`, for the
    programs js starts. A js among them that finds no `.env` takes it for the
    server the variables name: where PROVIDER or BASE_URL is set and that is
    another one than the key is for here, with the settings ``files``, it stays out."""
    env = environment()
    if env is os.environ:
        return
    given = next(file for file in FROM_DOTENV if KEY_VARIABLE in file)
    if any(env.get(name) != given.get(name) for name in _SERVER_VARIABLES):
        here = _key_server(files, env, FROM_DOTENV)
        if here is None or here != _key_server(files, env, []):
            return
    os.environ[KEY_VARIABLE] = env[KEY_VARIABLE]


def _key_server(files: list[Path], env: Mapping[str, str], dotenvs: list[dict[str, str]]) -> Any:
    """The address the key in ``env`` is for (`routing.Ask.key_at`), "" with no
    server set: a key goes with any model then."""
    from . import routing

    asks: list[routing.Ask] = []
    env = {name: env[name] for name in (KEY_VARIABLE, *_SERVER_VARIABLES) if name in env}
    with aside():
        apply_env_overrides(collect_files(files, asks=asks), env, asks, dotenvs)
    if not any(map(routing.sets_server, asks)):
        return ""
    key = next((ask for ask in reversed(asks) if ask.api_key), None)
    if key and not key.key_bound and asks[-1].whole:  # JS_BASE_URL in the -u form takes it
        key = routing.key_kept([*asks[:-1], routing.changed(asks[-1], api_key=key.api_key)], {})
    return key and key.key_at


def apply_env_overrides(settings: dict, env: Mapping[str, str] | None = None,
                        asks: list[routing.Ask] | None = None, dotenvs: list[dict[str, str]] | None = None) -> dict:
    """Overlay env vars onto ``settings``: each setting's ``JS_<KEY>``, or
    its ``spec.env`` name when ``JS_<KEY>`` is not set. A ``JS_BASE_URL`` in
    the ``-u`` form gives MODEL, PROVIDER, BASE_URL and its API_KEY together.
    Each `.env` file (``dotenvs``, FROM_DOTENV) is a layer of its own under the
    environment, and its key is for the server it names itself, also when that
    name is overridden."""
    source = env if env is not None else environment()
    dotenvs = FROM_DOTENV if dotenvs is None else dotenvs
    missing = object()
    together: dict[str, str] = {}
    in_url = endpoint_uri.is_endpoint_form(source.get("JS_BASE_URL", ""))
    values = {spec.key: value for spec in env_specs(source) if not (in_url and spec.key == "BASE_URL")
              and (value := env_value(spec, source, missing, warn=True)) is not missing}
    if in_url:
        try:
            together = endpoint_uri.from_env(source) or {}
        except endpoint_uri.EndpointSpecError as exc:
            output.notice_once(f"JS_BASE_URL: {exc}", msgs.ENV_SETTING_IGNORED, name="JS_BASE_URL", error=exc)
    values |= together
    far = {}
    for key in values:
        name = "JS_BASE_URL" if key in together else f"JS_{key}"
        # A js started by js has the names its parent filled already: equal is from the file.
        far[key] = next((at for at, file in enumerate(dotenvs) if name in file and file[name] == source.get(name)), -1)
    said: list[dict[str, Any]] = []
    for place in range(len(dotenvs) - 1, -2, -1):  # -1: the environment itself
        part = {key: value for key, value in values.items() if far[key] == place}
        file = dotenvs[place] if place >= 0 else {}
        whole = bool(together) and "BASE_URL" in part
        said.append({"whole": whole, "model": part.get("MODEL", file.get("JS_MODEL")),
                     "provider_id": part.get("PROVIDER", file.get("JS_PROVIDER")),
                     "base_url": part.get("BASE_URL", file.get("JS_BASE_URL"))})
        if part:
            with asking(settings, asks, "env", whole=whole, said=said):
                settings.update(part)
    return settings


# The settings an env var without the JS_<KEY> name also feeds.
_OTHER_NAMES = [spec for spec in REGISTRY if spec.env]


def env_specs(env: Mapping[str, str]) -> list[SettingSpec]:
    """The settings ``env`` may hold a value of (`env_value` reads it), in the
    registry's order: found from its JS_ names, which are few."""
    named = [SPEC_BY_FOLDED.get(spelling.fold(name.removeprefix("JS_"))) for name in env if name.startswith("JS_")]
    keys = {spec.key for spec in named if spec} | {spec.key for spec in _OTHER_NAMES if spec.env in env}
    return [spec for spec in REGISTRY if spec.key in keys]


def env_value(spec: SettingSpec, env: Mapping[str, str], missing: Any = None, *, warn: bool = False) -> Any:
    """The value the environment gives ``spec``: its first env name, JS_<KEY>
    then the older one, that holds a value `set` takes. An invalid one is
    passed over (and named, with ``warn``) and the next name is tried.
    ``missing`` when none gives one."""
    for name in env_names_for(spec):
        if name not in env:
            continue
        value, error = coerce_value(spec, env[name])
        if error is not None:
            # garbage in the env: skip rather than clobber a working value,
            # but say so — a silently dropped JS_BASE_URL costs an evening
            if warn:
                output.notice_once(f"{name}: {error}", msgs.ENV_SETTING_IGNORED, name=name, error=error)
            continue
        return value
    return missing


# ---------------------------------------------------------------------------
# Collect: defaults/settings.json < settings files and jsrc files < env < CLI extras
# ---------------------------------------------------------------------------


# A command of a jsrc file the settings layer does not own: (file, line number, text).
JsrcCommand = tuple[Path, int, str]


def apply_jsrc(path: Path, settings: dict, stack: list[Path], warnings: list[str],
               *, commands: list[JsrcCommand] | None, baseline: dict) -> str | None:
    """Apply the settings lines of the jsrc at ``path`` onto ``settings``,
    the files it loads with it, in order. `set -KEY` takes the value of
    ``baseline``, the layers below this file. A
    loaded file stops at its first bad setting, as `/load` stops it, and so
    does every loaded file containing it; the top-level jsrc warns once, with
    the chain of files, and goes on. Every
    other line is the REPL's, which runs the whole file again in one pass
    (`repl_commands.run_rc_commands`); ``commands`` collects those lines.
    Returns why a loaded file stopped, or None."""

    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        return msgs.LOAD_UNREADABLE.said(path=path, error=f"{type(exc).__name__}: {exc}")
    loaded = bool(stack)
    stack.append(path)
    try:
        for lineno, raw in jsrc_line.commands_in(text):
            # $NAMEs expand once, before the line is read as any command.
            raw = setcmd.expand_line(raw, settings)
            parsed = jsrc_line.split_command(raw)
            if parsed is not None and parsed[0] == "fset":
                name, value = jsrc_line.first_word(parsed[1])
                if name.upper() == "THEME" and value:
                    theme = jsrc_line.from_line_literal(value)
                    if theme and fset.theme_path(theme) is None:
                        raise FileNotFoundError(f"{path}:{lineno}: {fset.theme_error(theme)}")
            error = None
            if parsed is not None and parsed[0] == "load":
                # A loaded file's lines sit in the jsrc layer too, resolved
                # against the containing file, at the point the load stands.
                target, error = setcmd.load_path(parsed[1], path.parent, stack)
                if error is None:
                    error = apply_jsrc(target, settings, stack, warnings, commands=commands, baseline=baseline)
                if error is not None:
                    error = msgs.SCRIPT_LINE_FAILED.said(path=path, lineno=lineno, error=error)
            else:
                result = setcmd.apply_config_line(settings, raw, baseline=baseline)
                if result.handled and result.error:
                    error = msgs.SCRIPT_LINE_FAILED.said(path=path, lineno=lineno, error=result.error)
                elif not result.handled and commands is not None:
                    commands.append((path, lineno, raw))
            # A loaded file's failure goes up to the top-level jsrc, which
            # warns once, naming each file on the way, and goes on.
            if error is not None:
                if loaded:
                    return error
                warnings.append(error)
    finally:
        stack.pop()
    return None


def load_config_files(paths: list[Path], settings: dict, commands: list[JsrcCommand] | None = None,
                      asks: list[routing.Ask] | None = None) -> list[str]:
    """Lay each existing config file over ``settings`` in order: a settings
    file whole (`settings_file.apply_file`), a jsrc's settings lines, while
    ``commands`` collects its other lines. Returns human-readable warnings:
    a settings file js cannot use, a bad jsrc line. A jsrc naming a missing
    theme raises FileNotFoundError with the directories searched. Each jsrc
    is a layer: its `set -KEY` falls back to the value the files before it
    left. ``asks`` receives what each asks of the route."""
    warnings: list[str] = []
    for path in paths:
        if not path.exists():
            continue
        if settings_file.is_settings_file(path):
            with asking(settings, asks):
                settings_file.apply_file(path, settings, warnings)
        else:
            with asking(settings, asks):
                baseline = copy.deepcopy(settings)
                apply_jsrc(path.resolve(strict=False), settings, [], warnings, commands=commands, baseline=baseline)
    return warnings


@contextlib.contextmanager
def aside() -> Iterator[None]:
    """A block that loads config files to see what they give, and leaves the
    live /fset entries and banner as they were (a BANNER line speaks the
    banner as it loads)."""
    banner = msgs.BANNER
    try:
        with fset.held():
            yield
    finally:
        msgs.set_banner(banner)


class _Below(str):
    """A value the layers below left, while the next one is laid over them."""


@contextlib.contextmanager
def one_layer(settings: dict, whole: bool = False) -> Iterator[None]:
    """The body lays one layer over ``settings``. A key belongs to the endpoint
    it was set with, so a layer that names another provider than the layers
    below it does not take their URL or key, and one that names another URL
    gets ENDPOINT_DEFAULT_KEY in place of their key, as a -u URL without a key
    does: no login's or environment's key follows it there. A key set with
    neither is the general one and stays. A layer that is a -u URL (``whole``)
    gets ENDPOINT_DEFAULT_KEY when there is no key at all."""
    provider, url = settings.get("PROVIDER"), settings.get("BASE_URL")
    settings.update({key: _Below(settings[key]) for key in ("BASE_URL", "API_KEY") if settings.get(key)})
    try:
        yield
    finally:
        below = [key for key in ("BASE_URL", "API_KEY") if isinstance(settings.get(key), _Below)]
        moved = bool(provider) and settings.get("PROVIDER") != provider
        for key in below:
            if moved:
                del settings[key]
            else:
                settings[key] = str(settings[key])
        if not moved and "API_KEY" in below and url and settings.get("BASE_URL") != url:
            if settings.get("BASE_URL"):
                settings["API_KEY"] = knob(settings, "ENDPOINT_DEFAULT_KEY")
            else:
                del settings["API_KEY"]
        if whole and not settings.get("API_KEY"):
            settings["API_KEY"] = knob(settings, "ENDPOINT_DEFAULT_KEY")


@contextlib.contextmanager
def asking(settings: dict, asks: list[routing.Ask] | None, source: str = "config", *,
           whole: bool = False, said: Iterable[dict[str, Any]] = ()) -> Iterator[None]:
    """The body lays one layer over ``settings``. What it sets of the route is
    one more of ``asks``, also a value equal to the one below: which provider,
    URL and key belong together is read off that. A value it empties goes out
    of the asks before it. A layer that changes what the role in MODEL stands
    for names that role again, in place of the layers below. ``said`` is what
    the `.env` files up to this one say of the route, also what a nearer one or
    the environment overrides: the layer's key is for the server they lead to.
    ``settings`` themselves keep a value from below as `one_layer` says."""
    with one_layer(settings, whole):
        if asks is None:
            yield
            return
        from . import routing  # a command that asks for no route starts without it

        below, roles = {key: settings.get(key) for key in routing.FIELDS}, copy.deepcopy(settings.get("MODEL_ROLES"))
        settings.update({key: _Below(value) for key, value in below.items() if value})
        try:
            yield
        finally:
            fields = {}
            for key, name in routing.FIELDS.items():
                value = settings.get(key)
                if isinstance(value, _Below):
                    settings[key] = below[key]
                elif value:
                    fields[name] = value
                elif below[key] or key in settings:
                    asks[:] = routing.without(asks, name)
            model, now = settings.get("MODEL"), settings.get("MODEL_ROLES")
            if "model" not in fields and model_roles.changed_role(model, roles, now):
                fields["model"] = model
                asks[:] = [routing.changed(ask, model=None) if ask.model == model else ask for ask in asks]
            if fields:
                asks.append(routing.Ask(source, whole=whole, **fields))
                if "api_key" in fields:
                    *farther, here = [routing.Ask(source, **one) for one in said] or asks[-1:]
                    given = [*asks[:-1], *farther, routing.changed(here, api_key=fields["api_key"])]
                    asks[-1] = routing.changed(asks[-1], key_at=routing.key_kept(given, model_roles.table(settings)).key_at,
                                               key_bound=any(map(routing.sets_server, given)))


def jsrc_commands(paths: list[Path]) -> list[JsrcCommand]:
    """The lines of the jsrc files among ``paths`` the settings layer does not own
    (`on`, `alias`, any other command), in the order config load meets them
    inside the files it loads. The /fset entries in force stay as they are."""

    commands: list[JsrcCommand] = []
    with fset.held():
        load_config_files(paths, seed_defaults(), commands)
    return commands


# The layers each list of config files was last collected with, to collect it
# again (`collect_again`) or to lay over a config layer the REPL ran
# (`over_jsrc_layer`).
_COLLECTED: dict[tuple[Path, ...], tuple[Mapping[str, str] | None, tuple[str, ...], bool]] = {}


def collect_files(paths: list[Path], warnings: list[str] | None = None,
                  asks: list[routing.Ask] | None = None) -> dict:
    """defaults/settings.json < the config files ``paths``, in order. The
    /fset entries they set are rebuilt with the settings. ``warnings``
    receives the loader's diagnostics and ``asks`` what each file asks of the
    route."""
    settings = seed_defaults()
    fset.reset()
    diagnostics = load_config_files(paths, settings, asks=asks)
    if warnings is not None:
        warnings.extend(diagnostics)
    return settings


def overlay(settings: dict, paths: list[Path], env: Mapping[str, str] | None = None,
            extras: Iterable[str] | None = None, asks: list[routing.Ask] | None = None, *, whole: bool = False) -> dict:
    """Lay the environment, then the --extra arguments, over ``settings``,
    what the config files ``paths`` gave; and remember both for ``paths``.
    ``whole``: a -u URL is among the arguments."""
    extras = tuple(extras or ())
    apply_env_overrides(settings, env, asks)
    with asking(settings, asks, "flag", whole=whole):
        apply_cli_extras(settings, extras)
    _COLLECTED[tuple(paths)] = (env, extras, whole)
    return settings


def collect_settings(config_paths: list[Path] | None = None, env: Mapping[str, str] | None = None,
                     extras: Iterable[str] | None = None, asks: list[routing.Ask] | None = None, *,
                     whole: bool = False) -> dict:
    """Run precedence: defaults/settings.json < config files (in order) < env
    < CLI extras. ``config_paths`` defaults to the home's ``settings.json``
    and ``jsrc``; a run passes every layer's (`js.config.config_files`)."""
    paths = config_paths if config_paths is not None else _paths.home_config_files()
    return overlay(collect_files(paths, asks=asks), paths, env, extras, asks, whole=whole)


def collect_again(paths: list[Path], asks: list[routing.Ask] | None = None) -> dict:
    """The settings ``paths`` give under the env and CLI layers they were last
    collected with (`overlay`); the config files alone when they were never
    collected."""
    return over_jsrc_layer(paths, collect_files(paths, asks=asks), asks)


def over_jsrc_layer(paths: list[Path], layer: dict, asks: list[routing.Ask] | None = None) -> dict:
    """``layer``, the settings the config files ``paths`` set, under the env and
    CLI layers they were last collected with."""
    env, extras, whole = _COLLECTED.get(tuple(paths), ({}, (), False))
    return overlay(copy.deepcopy(layer), paths, env, extras, asks, whole=whole)
