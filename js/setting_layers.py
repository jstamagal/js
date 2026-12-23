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

import copy
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import (
    endpoint_uri,
    fset,
    jail,
    jsrc_line,
    messages as msgs,
    output,
    paths as _paths,
    setcmd,
    settings_file,
)
from .setting_values import coerce_map_entry, coerce_value, map_spec
from .settings import (
    REGISTRY,
    SettingSpec,
    child_key,
    env_names_for,
    get_dotted,
    package_settings,
    seed_defaults,
    set_dotted,
    spec_for,
)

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
    spec = spec_for(key)
    if spec is not None:
        value, error = coerce_value(spec, raw_value)
        if error is not None:
            raise ValueError(msgs.EXTRA_BAD_VALUE.said(key=spec.key, error=error))
        return spec.path, value
    key = child_key(key)
    spec = map_spec(key)
    if spec is None:
        raise ValueError(msgs.EXTRA_UNKNOWN_SETTING.said(key=key))
    value, error = coerce_map_entry(spec, settings or {}, key, raw_value)
    if error is not None:
        raise ValueError(msgs.EXTRA_BAD_VALUE.said(key=key, error=error))
    return tuple(key.split(".")), value


def apply_cli_extras(settings: dict, extras: list[str]) -> dict:
    for arg in extras:
        path, value = parse_extra_arg(arg, settings)
        set_dotted(settings, path, value)
    return settings


# ---------------------------------------------------------------------------
# Env layer
# ---------------------------------------------------------------------------

def apply_env_overrides(settings: dict, env: dict[str, str] | None = None) -> dict:
    """Overlay env vars onto ``settings``: each setting's ``JS_<KEY>``, or
    its ``spec.env`` name when ``JS_<KEY>`` is not set."""
    source = env if env is not None else os.environ
    endpoint = _env_endpoint(source)
    for spec in REGISTRY:
        if endpoint is not None and spec.key in endpoint:
            if endpoint[spec.key] is not _SKIP_ENV:
                set_dotted(settings, spec.path, endpoint[spec.key])
            continue
        missing = object()
        value = env_value(spec, source, missing, warn=True)
        if value is not missing:
            set_dotted(settings, spec.path, value)
    return settings


_SKIP_ENV = object()


def _env_endpoint(env: Mapping[str, str]) -> dict[str, Any] | None:
    """MODEL, PROVIDER, BASE_URL and API_KEY from a ``JS_BASE_URL`` written in
    the ``-u`` form; None for a plain base URL, or one js cannot read (named)."""
    try:
        spec = endpoint_uri.from_env(env)
    except endpoint_uri.EndpointSpecError as exc:
        output.notice(msgs.ENV_SETTING_IGNORED, name="JS_BASE_URL", error=exc)
        return {"BASE_URL": _SKIP_ENV}
    if spec is None:
        return None
    return {"MODEL": spec.model, "PROVIDER": spec.provider_id,
            "BASE_URL": spec.base_url, "API_KEY": spec.api_key}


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
                output.notice(msgs.ENV_SETTING_IGNORED, name=name, error=error)
            continue
        return value
    return missing


# ---------------------------------------------------------------------------
# Collect: defaults/settings.json < settings files and jsrc files < env < CLI extras
# ---------------------------------------------------------------------------


# A line of a jsrc file the settings layer does not own: (file, line number, text).
JsrcCommand = tuple[Path, int, str]


def apply_jsrc(path: Path, settings: dict, stack: list[Path], warnings: list[str],
                lines: list[str] | None = None, commands: list[JsrcCommand] | None = None,
                baseline: dict | None = None) -> str | None:
    """Apply the settings lines of the jsrc at ``path`` (or ``lines``, read
    as that file) onto ``settings``, the files it loads with it, in order.
    `set -KEY` takes the ``baseline`` value (default: the stock settings),
    the layers below this file. A
    loaded file stops at its first bad setting, as `/load` stops it, and so
    does every loaded file containing it; the top-level jsrc warns once, with
    the chain of files, and goes on. Every
    other line is the REPL's, which runs the whole file again in one pass
    (`repl_commands.run_rc_commands`); ``commands`` collects those lines.
    Returns why a loaded file stopped, or None."""

    if lines is None:
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError) as exc:
            return msgs.LOAD_UNREADABLE.said(path=path, error=f"{type(exc).__name__}: {exc}")
    loaded = bool(stack)
    stack.append(path)
    try:
        for lineno, raw in enumerate(lines, 1):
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
            if parsed is not None and parsed[0] in setcmd.LOAD_VERBS:
                # A loaded file's lines sit in the jsrc layer too, resolved
                # against the containing file, at the point the load stands.
                target, error = setcmd.load_path(parsed[1], path.parent)
                if error is None and len(stack) >= setcmd.MAX_LOAD_DEPTH:
                    error = msgs.LOAD_TOO_DEEP.said(max=setcmd.MAX_LOAD_DEPTH)
                elif error is None and target in stack:
                    error = msgs.LOAD_CYCLE.said(path=target)
                elif error is None and not target.is_file():
                    error = msgs.LOAD_NOT_FOUND.said(path=target)
                if error is None:
                    error = apply_jsrc(target, settings, stack, warnings, commands=commands, baseline=baseline)
                if error is not None:
                    error = msgs.SCRIPT_LINE_FAILED.said(path=path, lineno=lineno, error=error)
            else:
                result = setcmd.apply_config_line(
                    settings, raw, baseline=package_settings() if baseline is None else baseline)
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


def load_config_files(paths: list[Path], settings: dict, commands: list[JsrcCommand] | None = None) -> list[str]:
    """Lay each existing config file over ``settings`` in order: a settings
    file whole (`settings_file.apply_file`), a jsrc's settings lines, while
    ``commands`` collects its other lines. Returns human-readable warnings:
    a settings file js cannot use, a bad jsrc line. A jsrc naming a missing
    theme raises FileNotFoundError with the directories searched. Each jsrc
    is a layer: its `set -KEY` falls back to the value the files before it
    left. Of a file in the DIR of a `js -C DIR` run (`jail.agents_own`) the
    settings that shape the jail or start a program are put back and a jsrc's
    other lines are left out, with one warning."""
    warnings: list[str] = []
    for path in paths:
        if not path.exists():
            continue
        untrusted, plain = jail.agents_own(path), settings_file.is_settings_file(path)
        below = copy.deepcopy(settings) if untrusted or not plain else {}
        lines: list[JsrcCommand] | None = [] if untrusted else commands
        if plain:
            settings_file.apply_file(path, settings, warnings)
        else:
            apply_jsrc(path.resolve(strict=False), settings, [], warnings, commands=lines, baseline=below)
        if untrusted:
            ignored = [spec for spec in REGISTRY if jail.operator_setting(spec.key)
                       and get_dotted(settings, spec.path) != get_dotted(below, spec.path)]
            for spec in ignored:
                set_dotted(settings, spec.path, get_dotted(below, spec.path))
            names = [spec.key for spec in ignored] + [jsrc_line.first_word(line)[0] for _path, _number, line in lines]
            if names:
                warnings.append(msgs.JAILED_LAYER_IGNORED.said(names=", ".join(dict.fromkeys(names)), path=path))
    return warnings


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
_COLLECTED: dict[tuple[Path, ...], tuple[dict[str, str] | None, list[str] | None]] = {}


def collect_settings(
    config_paths: list[Path] | None = None,
    env: dict[str, str] | None = None,
    extras: list[str] | None = None,
    *,
    warnings: list[str] | None = None,
) -> dict:
    """Run precedence: defaults/settings.json < config files (in order) < env
    < CLI extras.

    ``config_paths`` defaults to the home's ``settings.json`` and ``jsrc``.
    ``js.config.from_env`` passes every layer's files explicitly
    (`js.config.config_files`). If supplied, ``warnings`` receives the
    loader's diagnostics.
    """
    settings = seed_defaults()

    # The /fset entries the config files set are rebuilt with the settings.
    fset.reset()

    paths = config_paths if config_paths is not None else _paths.home_config_files()
    diagnostics = load_config_files(paths, settings)
    if warnings is not None:
        warnings.extend(diagnostics)

    apply_env_overrides(settings, env=env)
    if extras:
        apply_cli_extras(settings, extras)
    _COLLECTED[tuple(paths)] = (env, list(extras) if extras else None)
    return settings


def collect_again(paths: list[Path]) -> dict:
    """The settings ``paths`` give under the env and CLI layers they were last
    collected with (`collect_settings`); the config files alone when they
    were never collected."""
    if tuple(paths) not in _COLLECTED:
        settings = seed_defaults()
        load_config_files(paths, settings)
        return settings
    env, extras = _COLLECTED[tuple(paths)]
    return collect_settings(paths, env=env, extras=extras)


def over_jsrc_layer(paths: list[Path], layer: dict) -> dict:
    """``layer``, the settings the config files ``paths`` set, under the env and
    CLI layers they were last collected with."""
    settings = copy.deepcopy(layer)
    env, extras = _COLLECTED.get(tuple(paths), ({}, None))
    apply_env_overrides(settings, env=env)
    if extras:
        apply_cli_extras(settings, extras)
    return settings
