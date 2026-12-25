"""JS_INSTALL_YES, which install.sh --yes sets, asks nothing and saves environment keys to the env
file."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping, MutableMapping
from getpass import getpass
from pathlib import Path
from typing import Any

from . import (
    auth_cli,
    config,
    dotenv,
    logins,
    messages as msgs,
    paranoid,
    paths,
    routing,
)

KEYS: tuple[tuple[str, str], ...] = (
    ("TYPESAFE_API_KEY", "jev"),
    ("SERPER_API_KEY", "serper_search"),
    ("CONTEXT7_API_KEY", "context7, which also runs without one at a lower rate limit"),
)

Ask = Callable[[str], "str | None"]


def missing_keys(environ: Mapping[str, str], env_file: Path) -> list[tuple[str, str]]:
    try:
        saved = dotenv.parse(env_file.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        saved = {}
    return [(name, use) for name, use in KEYS
            if not environ.get(name, "").strip() and not saved.get(name, "").strip()]


class Cancelled(Exception):
    pass


def ask_keys(environ: Mapping[str, str], env_file: Path, ask: Ask) -> list[str]:
    """ask returns None on EOF or Ctrl-C, which raises Cancelled; an empty answer skips."""
    saved: list[str] = []
    for name, use in missing_keys(environ, env_file):
        answer = ask(msgs.INSTALL_ASK_KEY.words(name=name, use=use))
        if answer is None:
            raise Cancelled
        value = answer.strip()
        if not value:
            continue
        dotenv.set_value(env_file, name, value)
        msgs.say(msgs.INSTALL_KEY_SAVED, name=name, path=env_file)
        saved.append(name)
    return saved


def default_model(environ: Mapping[str, str]) -> tuple[str | None, bool]:
    """The model js starts with outside a project (`MODEL`, or the entry the
    role it names is on, by the home's config files under the environment;
    None when nothing sets one), and whether it routes to a provider. Settings
    that do not load are named, and leave nothing to ask."""
    try:
        _settings, asks = config.layered(paths.home_config_files(), dict(environ))
    except (ValueError, OSError) as exc:
        msgs.say(msgs.FAILED_WARN, error=exc)
        return None, True
    named = routing.settings_model(asks).model
    try:
        route = routing.resolve(asks, environ, fetch=True)
    except ValueError:  # `@cf/model`: no provider can have that name
        return named, False
    if (pick := route.pick) is not None:
        passed = pick.role if pick.short else pick.passed[0][0] if pick.passed else None
        return pick.entry or passed, bool(pick.entry)
    return route.model and named, route.unlogged is None and bool(route.provider_id or route.base_url)


def _say_unrouted(model_id: str | None) -> None:
    if model_id:
        msgs.say(msgs.INSTALL_MODEL_UNROUTED, model=model_id)
    else:
        msgs.say(msgs.INSTALL_MODEL_UNSET)


def ask_model(environ: Mapping[str, str], ask: Ask, *, add_provider: Callable[[], Any]) -> None:
    model_id, routes = default_model(environ)
    if routes:
        return
    _say_unrouted(model_id)
    while True:
        saved = logins.load_logins()
        if saved:
            cache = logins.load_model_cache()
            rows = ", ".join(msgs.INSTALL_LOGIN_ROW.words(provider=provider_id,
                                                         models=msgs.plural(len(cache.get(provider_id, [])), "model"))
                             for provider_id in sorted(saved))
            msgs.say(msgs.INSTALL_LOGINS, logins=rows)
        choice = (ask(msgs.INSTALL_ASK_PROVIDER.words()) or "").strip().lower()
        if not choice:
            return
        if choice == "a":
            add_provider()
            if default_model(environ)[1]:
                return


def _asker(read: Callable[[str], str]) -> Ask:
    def ask(prompt: str) -> str | None:
        try:
            return read(f"{prompt}: ")
        except (EOFError, KeyboardInterrupt):
            print()
            return None
    return ask


def main(argv: list[str] | None = None, environ: MutableMapping[str, str] | None = None) -> int:
    env = os.environ if environ is None else environ
    paths.ensure_home()
    env_file = paths.global_env_file()
    yes = bool(env.get("JS_INSTALL_YES"))
    asks = not yes and sys.stdin.isatty() and sys.stdout.isatty()
    try:
        if asks:
            ask_keys(env, env_file, _asker(getpass if paranoid.masks(paranoid.mode()) else input))
        else:
            # install.sh --yes: a key handed in through the environment is saved,
            # so `TYPESAFE_API_KEY=... install.sh --yes` keeps it for later runs.
            for name, _use in missing_keys({}, env_file) if yes else ():
                if env.get(name, "").strip():
                    dotenv.set_value(env_file, name, env[name].strip())
            if missing := missing_keys(env, env_file):
                msgs.say(msgs.INSTALL_KEYS_MISSING, names=", ".join(name for name, _use in missing), path=env_file)
    except Cancelled:
        return 130
    except OSError as exc:  # js runs without the file, and `just release` gives up the new js when this fails
        msgs.say(msgs.FAILED_WARN, error=exc)
    if asks:
        ask_model(env, _asker(input), add_provider=auth_cli.open_screen)
    elif not (default := default_model(env))[1]:
        _say_unrouted(default[0])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
