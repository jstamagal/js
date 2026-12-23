"""`js auth`: log in to a model provider from the command line, log out, list
the saved logins.

`js auth login` with flags never opens a screen: it saves the login the flags
describe to logins.toml the way the login screen does (`logins.save_login`,
`logins.cache_models` with the metadata `logins.test_login_with_metadata`
fetched), caches the models asked for, can set js's default model (MODEL in
the home's settings.json) and can check the key with one request. A piece
it still needs is asked for on the command line when stdin and stdout are a
terminal, and is an error naming its flag everywhere else, or with
--non-interactive or --json. With no flags it opens the login screen.

`js --login`, `js --logout` and `js --models-edit` are `js auth login`,
`js auth logout` and `js auth models` under their short names; `js.cli`
routes them here with the rest of the command line.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from getpass import getpass
from pathlib import Path
from typing import Any

from . import logins, messages as msgs, paths, providers

# The API shapes a login of your own takes: the custom endpoints of
# `providers` (their ids are the shape ids the login screen offers).
SHAPES = tuple(shape.id for shape in logins.API_SHAPES)
# What the test request asks.
TEST_PROMPT = "1+1="
# Words in a model id that make it something other than a chat model.
_NOT_CHAT = frozenset({
    "image", "images", "imagine", "imagen", "dall", "video", "veo", "sora", "tts", "audio", "speech",
    "transcribe", "transcription", "whisper", "embed", "embedding", "embeddings", "rerank", "moderation",
    "music", "lyria", "ocr", "realtime",
})
# How many cached ids a summary line names before "and N more".
_SHOWN_MODELS = 5
# The flags `js auth login` takes; any of them means no screen.
_LOGIN_FLAGS = ("provider", "api", "base_url", "api_key", "api_key_env", "headers", "add_models",
                "remove_models", "all_models", "default_model", "non_interactive", "offline", "test", "json")


class _Usage(Exception):
    """A command line that cannot run as written: exit 2."""


class _Failed(Exception):
    """Something asked for did not happen: exit 1."""


class _Cancelled(Exception):
    """The operator stopped a prompt: exit 1, nothing saved."""


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

def _shapes() -> str:
    return ", ".join(SHAPES)


def _help_fields() -> dict[str, str]:
    from . import settings_file

    return {
        "logins": settings_file.shown(paths.login_store_dir() / "logins.toml"),
        "cache": settings_file.shown(paths.models_cache_file()),
        "settings": settings_file.shown(paths.global_settings_file()),
        "dotenv": settings_file.shown(paths.global_env_file()),
        "shapes": _shapes(),
    }


def login_parser(prog: str = "js auth login", *, models: bool = False) -> argparse.ArgumentParser:
    """The parser of `js auth login`, `js --login`, and with ``models`` of
    `js auth models` and `js --models-edit`: one set of flags under each
    name."""
    words = _help_fields()
    description = (msgs.AUTH_MODELS_DESCRIPTION if models else msgs.AUTH_LOGIN_DESCRIPTION).words(**words)
    p = msgs.ArgumentParser(prog=prog, description=description, epilog=msgs.AUTH_LOGIN_EPILOG.words(**words),
                            formatter_class=_Formatter, usage=msgs.AUTH_LOGIN_USAGE.words(prog=prog))
    p.add_argument("target", nargs="?", metavar="NAME", help=msgs.AUTH_OPT_TARGET.words())
    where = p.add_argument_group(msgs.AUTH_GROUP_WHERE.words())
    where.add_argument("--provider", metavar="ID", help=msgs.AUTH_OPT_PROVIDER.words())
    where.add_argument("--api", metavar="SHAPE", choices=SHAPES, help=msgs.AUTH_OPT_API.words(**words))
    where.add_argument("--base-url", metavar="URL", help=msgs.AUTH_OPT_BASE_URL.words())
    where.add_argument("--header", dest="headers", action="append", default=[], metavar="NAME=VALUE",
                       help=msgs.AUTH_OPT_HEADER.words())
    key = p.add_argument_group(msgs.AUTH_GROUP_KEY.words()).add_mutually_exclusive_group()
    key.add_argument("--api-key", metavar="KEY", help=msgs.AUTH_OPT_API_KEY.words())
    key.add_argument("--api-key-env", metavar="VAR", help=msgs.AUTH_OPT_API_KEY_ENV.words(**words))
    chosen = p.add_argument_group(msgs.AUTH_GROUP_MODELS.words())
    chosen.add_argument("--all-models", action="store_true", help=msgs.AUTH_OPT_ALL_MODELS.words())
    chosen.add_argument("--add-model", dest="add_models", action="append", default=[], metavar="ID",
                        help=msgs.AUTH_OPT_ADD_MODEL.words())
    chosen.add_argument("--remove-model", dest="remove_models", action="append", default=[], metavar="ID",
                        help=msgs.AUTH_OPT_REMOVE_MODEL.words())
    chosen.add_argument("--default-model", metavar="ID", help=msgs.AUTH_OPT_DEFAULT_MODEL.words(**words))
    chosen.add_argument("--offline", action="store_true", help=msgs.AUTH_OPT_OFFLINE.words())
    run = p.add_argument_group(msgs.AUTH_GROUP_RUN.words())
    run.add_argument("--non-interactive", action="store_true", help=msgs.AUTH_OPT_NON_INTERACTIVE.words())
    run.add_argument("--test", action="store_true", help=msgs.AUTH_OPT_TEST.words())
    run.add_argument("--json", action="store_true", help=msgs.AUTH_OPT_JSON.words())
    return p


class _Formatter(msgs._HelpFormatter, argparse.RawDescriptionHelpFormatter):
    """The description and the closing sections laid out as written."""


def logout_parser(prog: str = "js auth logout") -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog=prog, description=msgs.AUTH_LOGOUT_DESCRIPTION.words(**_help_fields()),
                            formatter_class=_Formatter)
    p.add_argument("name", metavar="NAME", help=msgs.AUTH_OPT_LOGOUT_NAME.words())
    p.add_argument("--json", action="store_true", help=msgs.AUTH_OPT_JSON.words())
    return p


def list_parser(prog: str = "js auth list") -> argparse.ArgumentParser:
    p = msgs.ArgumentParser(prog=prog, description=msgs.AUTH_LIST_DESCRIPTION.words(**_help_fields()),
                            formatter_class=_Formatter)
    p.add_argument("--json", action="store_true", help=msgs.AUTH_OPT_LIST_JSON.words())
    return p


def auth_parser() -> argparse.ArgumentParser:
    """`js auth`: its commands, and what each one's own --help says more of."""
    p = msgs.ArgumentParser(prog="js auth", description=msgs.AUTH_DESCRIPTION.words(),
                            epilog=msgs.AUTH_EPILOG.words(), formatter_class=_Formatter,
                            usage=msgs.AUTH_USAGE.words())
    # The description lists the commands; the argument rows would repeat it.
    p.add_argument("command", metavar="COMMAND", choices=("login", "logout", "list", "models"),
                   help=argparse.SUPPRESS)
    p.add_argument("rest", nargs=argparse.REMAINDER, help=argparse.SUPPRESS)
    return p


def parser() -> argparse.ArgumentParser:
    """The options `js auth` takes, for tools that list every command's
    options (jsmark): its login's, the command with the most."""
    return login_parser()


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    """`js auth COMMAND ...`."""
    args = auth_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    if args.command == "logout":
        return logout_main(args.rest)
    if args.command == "list":
        return list_main(args.rest)
    if args.command == "models":
        return login_main(args.rest, prog="js auth models", models=True)
    return login_main(args.rest)


def short_name(command: str, argv: list[str]) -> int:
    """`js --login`, `js --logout`, `js --models-edit` (``command`` "login",
    "logout", "models-edit") with the words after it."""
    if command == "logout":
        return logout_main(argv, prog="js --logout")
    if command == "models-edit":
        return login_main(argv, prog="js --models-edit", models=True)
    return login_main(argv, prog="js --login")


def login_main(argv: list[str], *, prog: str = "js auth login", models: bool = False) -> int:
    """`js auth login [NAME] [flags]`: the login screen with no flags, else a
    login saved from the flags with no screen. With ``models`` the same
    command for a saved login's models (`js auth models`)."""
    wants_json = "--json" in argv[: argv.index("--") if "--" in argv else len(argv)]
    out = _Out(json_mode=wants_json)
    parser = login_parser(prog, models=models)
    parser.on_error = lambda p, message: _refuse(out, p, message)
    try:
        args = parser.parse_args(argv)
    except _Usage as exc:
        return out.done(2, error=str(exc))
    if not any(getattr(args, name) not in (None, False, []) for name in _LOGIN_FLAGS):
        return open_screen(args.target, models=models)
    try:
        return _login(args, out, models=models)
    except _Usage as exc:
        out.error(exc)
        return out.done(2, error=msgs.of_error(exc))
    except _Cancelled:
        out.error(msgs.AUTH_CANCELLED.said())
        return out.done(1, error=msgs.AUTH_CANCELLED.text())
    except _Failed as exc:
        out.error(exc)
        return out.done(1, error=msgs.of_error(exc))


def logout_main(argv: list[str], *, prog: str = "js auth logout") -> int:
    """`js auth logout NAME`: the login and its cached models removed."""
    wants_json = "--json" in argv
    out = _Out(json_mode=wants_json)
    parser = logout_parser(prog)
    parser.on_error = lambda p, message: _refuse(out, p, message)
    try:
        args = parser.parse_args(argv)
    except _Usage as exc:
        return out.done(2, error=str(exc))
    name = providers.normalize_provider_id(args.name) or args.name
    cached = len(logins.load_model_cache().get(name, []))
    try:
        removed = logins.remove_login(name)
    except (RuntimeError, OSError) as exc:
        out.error(msgs.LOGOUT_FAILED.said(error=exc))
        return out.done(1, name=name, error=msgs.LOGOUT_FAILED.text(error=exc))
    if not removed:
        out.error(msgs.NOT_LOGGED_IN.said(provider=name))
        return out.done(1, name=name, error=msgs.NOT_LOGGED_IN.text(provider=name))
    out.say(msgs.AUTH_LOGGED_OUT, name=name, models=msgs.plural(cached, "cached model"),
            path=_shown(logins.login_path()))
    model = _home_model()
    if model and model.split("/", 1)[0] == name:
        out.warn(msgs.AUTH_LOGOUT_DEFAULT_LEFT, model=model, path=_shown(paths.global_settings_file()))
    return out.done(0, name=name, removed_models=cached)


def list_main(argv: list[str], *, prog: str = "js auth list") -> int:
    """`js auth list`: every saved login, its endpoint, key and models."""
    from . import listings

    args = list_parser(prog).parse_args(argv)
    cache = logins.load_model_cache()
    model = _home_model() or ""
    if args.json:
        rows = listings.logins_json()
        for row in rows:
            row["api_key_link"] = row.pop("provider_api_key_link")
            row["cached_models"] = len(cache.get(row["provider_id"], []))
            row["default"] = model.split("/", 1)[0] == row["provider_id"]
        return listings.print_json(rows)
    saved = logins.load_logins()
    if not saved:
        msgs.say(msgs.AUTH_LIST_EMPTY)
        return 0
    rows = [(msgs.AUTH_LIST_HEAD_NAME.words(), msgs.AUTH_LIST_HEAD_SHAPE.words(), msgs.AUTH_LIST_HEAD_URL.words(),
             msgs.AUTH_LIST_HEAD_KEY.words(), msgs.AUTH_LIST_HEAD_MODELS.words())]
    for name, login in sorted(saved.items()):
        rows.append((name + (msgs.AUTH_LIST_DEFAULT_MARK.words() if model.split("/", 1)[0] == name else ""),
                     _shape_of(login), login.provider_base_url or msgs.BUILTIN_VALUE.words(),
                     _key_shown(login, always=True), str(len(cache.get(name, [])))))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    for row in rows:
        print("  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip())
    if model and model.split("/", 1)[0] in saved:
        msgs.say(msgs.AUTH_LIST_DEFAULT, model=model)
    elif model:
        msgs.say(msgs.AUTH_LIST_DEFAULT_ELSEWHERE, model=model)
    return 0


def open_screen(provider: str | None = None, *, models: bool = False) -> int:
    """The login screen, on ``provider``'s page when named (its models with
    ``models``). It needs a terminal on stdin and stdout."""
    if not (msgs.is_terminal(sys.stdin) and msgs.is_terminal(sys.stdout)):
        msgs.warn(msgs.AUTH_NO_SCREEN)
        return 2
    from . import login_tui

    return login_tui.run(tab="providers", provider=provider, models=models)


# ---------------------------------------------------------------------------
# Output: lines for a person, one JSON object for --json
# ---------------------------------------------------------------------------

@dataclass
class _Out:
    json_mode: bool
    result: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def say(self, message: msgs.Message, **fields: Any) -> None:
        if not self.json_mode:
            msgs.say(message, flush=True, **fields)

    def warn(self, message: msgs.Message, **fields: Any) -> None:
        self.warnings.append(message.text(**fields))
        if not self.json_mode:
            msgs.warn(message, **fields)

    def error(self, error: BaseException | msgs.Said) -> None:
        said = error if isinstance(error, msgs.Said) else msgs.of_error(error)
        if self.json_mode:
            return
        if isinstance(said, msgs.Said):
            msgs.say_said(said, file=sys.stderr, flush=True)
        else:
            msgs.warn(msgs.FAILED, error=said)

    def done(self, code: int, **fields: Any) -> int:
        if self.json_mode:
            body = {"ok": code == 0, **self.result, **{k: str(v) if isinstance(v, BaseException) else v
                                                        for k, v in fields.items()}}
            body["warnings"] = self.warnings
            body["exit"] = code
            print(json.dumps(body, ensure_ascii=False), flush=True)
        return code


def _refuse(out: _Out, parser: argparse.ArgumentParser, message: str) -> None:
    """A bad command line: usage and the refusal on stderr, or the JSON
    error object; exit 2 either way."""
    if not out.json_mode:
        parser.print_usage(sys.stderr)
        msgs.warn(msgs.ARGUMENTS_REFUSED, error=message)
    raise _Usage(message)


def _shown(path: Path) -> str:
    from . import settings_file

    return settings_file.shown(path)


def _key_shown(login: Any, *, always: bool = False) -> str:
    from . import paranoid

    if login.provider_api_key_link:
        return login.provider_api_key_link
    key = login.provider_api_key
    if not key:
        return msgs.NONE_VALUE.words()
    return logins.mask_key(key, always or paranoid.masks(paranoid.mode()))


def _shape_of(login: Any) -> str:
    return login.shape_provider_id or login.sdk_provider_id or login.provider_id


def _listed(models: list[str]) -> str:
    """Up to `_SHOWN_MODELS` ids, then how many more."""
    shown = ", ".join(models[:_SHOWN_MODELS])
    if len(models) > _SHOWN_MODELS:
        return msgs.AUTH_AND_MORE.words(models=shown, count=len(models) - _SHOWN_MODELS)
    return shown


# ---------------------------------------------------------------------------
# Asking on the command line
# ---------------------------------------------------------------------------

class _Asker:
    """Plain prompts on the terminal; none when ``enabled`` is off, where a
    missing piece is an error naming its flag."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled

    def need(self, flag: str, why: msgs.Said, prompt: str, *, default: str = "", secret: bool = False) -> str:
        if not self.enabled:
            raise _Usage(msgs.AUTH_MISSING.said(flag=flag, why=why))
        return self.ask(prompt, default=default, secret=secret)

    def ask(self, prompt: str, *, default: str = "", secret: bool = False) -> str:
        from . import paranoid

        label = f"{prompt} [{default}]: " if default else f"{prompt}: "
        try:
            hidden = secret and paranoid.masks(paranoid.mode())
            value = (getpass if hidden else input)(label)
        except (EOFError, KeyboardInterrupt):
            print()
            raise _Cancelled() from None
        return (_key_input(value) if secret else value.strip()) or default


def _can_ask(args: argparse.Namespace) -> bool:
    return (not args.non_interactive and not args.json and msgs.is_terminal(sys.stdin)
            and msgs.is_terminal(sys.stdout))


# ---------------------------------------------------------------------------
# The login from flags
# ---------------------------------------------------------------------------

@dataclass
class _Target:
    name: str
    # The provider or API shape the flags or the saved login name; None for
    # a saved login whose own shape stays.
    provider: str | None
    existing: Any


def _target(args: argparse.Namespace, ask: _Asker, saved: dict) -> _Target:
    """Which login the command line saves, and on what provider."""
    name, provider = args.target, args.api
    if args.provider is not None:
        if args.api is not None:
            raise _Usage(msgs.AUTH_CONFLICT.said(first="--provider", second="--api"))
        known = logins.known_provider(args.provider)
        if known is None or known.id in SHAPES:
            raise _Usage(msgs.AUTH_UNKNOWN_PROVIDER.said(provider=args.provider, shapes=_shapes()))
        provider = known.id
        if name is None:
            name = provider
    if name is None:
        name = ask.need("NAME", msgs.AUTH_WHY_NAME.said(), msgs.AUTH_ASK_NAME.words())
    name = name.strip()
    if not logins.is_name(name):
        raise _Usage(msgs.AUTH_BAD_NAME.said(name=name))
    name = providers.normalize_provider_id(name) or name
    existing = saved.get(name)
    if provider is None and existing is None:
        known = logins.known_provider(name)
        provider = known.id if known is not None else None
        if provider is None:
            provider = ask.need("--api", msgs.AUTH_WHY_NEW_NAME.said(name=name),
                                msgs.AUTH_ASK_SHAPE.words(name=name, shapes=_shapes()), default=SHAPES[0])
            if provider not in SHAPES:
                raise _Usage(msgs.AUTH_UNKNOWN_SHAPE.said(shape=provider, shapes=_shapes()))
    return _Target(name, provider, existing)


def _headers(raw: list[str], current: dict[str, str]) -> dict[str, str]:
    headers = dict(current)
    for item in raw:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise _Usage(msgs.AUTH_BAD_HEADER.said(header=item))
        if value.strip():
            headers[key.strip()] = value.strip()
        else:
            headers.pop(key.strip(), None)
    return headers


def _key_input(text: str) -> str:
    return text if logins.is_key_link(text) else text.strip()


def _flag_key(args: argparse.Namespace) -> str | None:
    """The key --api-key or --api-key-env gives, or None for neither."""
    if args.api_key == "-":
        key = _key_input(sys.stdin.readline().rstrip("\r\n"))
        if not key:
            raise _Usage(msgs.AUTH_KEY_STDIN_EMPTY.said())
        return key
    if args.api_key is not None:
        return _key_input(args.api_key) or None
    if args.api_key_env is not None:
        key = os.environ.get(args.api_key_env, "").strip()
        if not key:
            raise _Usage(msgs.AUTH_KEY_ENV_UNSET.said(name=args.api_key_env,
                                                     dotenv=_shown(paths.global_env_file())))
        return key
    return None


def _checked_url(url: str) -> str:
    if not re.match(r"https?://\S+$", url):
        raise _Usage(msgs.AUTH_BAD_URL.said(url=url))
    return url


def _base_url(args: argparse.Namespace, existing: Any, provider: Any, sdk: str | None, ask: _Asker) -> str | None:
    """The login's base URL; None where the provider's SDK knows its own."""
    if args.base_url:
        return _checked_url(args.base_url.strip())
    if existing is not None and existing.provider_base_url:
        return existing.provider_base_url
    if provider.default_base_url and not provider.local:
        return provider.default_base_url
    if not sdk or sdk == provider.id:
        return None
    seed = providers.first_env(provider.base_url_env) or provider.default_base_url or ""
    why = (msgs.AUTH_WHY_URL_LOCAL.said(provider=provider.id, url=seed) if provider.local and seed
           else msgs.AUTH_WHY_URL.said(provider=provider.id))
    url = ask.need("--base-url", why, msgs.LOGIN_ASK_BASE_URL.words(), default=seed)
    return _checked_url(url) if url else None


def _typed_key(text: str) -> tuple[str, str | None]:
    """A key as given: itself, or what the file it links to holds, and the link."""
    if not logins.is_key_link(text):
        return text, None
    try:
        return logins.read_key_link(text), text
    except logins.KeyLinkError as exc:
        raise _Usage(msgs.of_error(exc)) from exc


def _key(args: argparse.Namespace, existing: Any, provider: Any, ask: _Asker, out: _Out) -> tuple[str | None, str | None]:
    """The login's key and the link it is read from: the flags', the saved
    one, the provider's own default, the one asked for, else a placeholder."""
    given = _flag_key(args)
    if given is not None:
        return _typed_key(given) if args.api_key_env is None else (given, None)
    if existing is not None and (existing.provider_api_key or existing.provider_api_key_link):
        return existing.provider_api_key, existing.provider_api_key_link
    if provider.default_api_key is not None or not provider.requires_api_key:
        return provider.default_api_key, None
    keyless = logins.keyless(provider)
    if ask.enabled or not keyless:
        flag = "--api-key or --api-key-env"
        in_env = logins.env_key(provider)
        why = msgs.AUTH_WHY_KEY.said(provider=provider.id,
                                     hint=msgs.AUTH_ENV_KEY_HINT.said(name=in_env[0]) if in_env else "")
        entered = ask.need(flag, why, (msgs.LOGIN_ASK_KEY_OPTIONAL if keyless else msgs.LOGIN_ASK_KEY).words(),
                           secret=True)
        if entered:
            return _typed_key(entered)
        if not keyless:
            raise _Usage(msgs.AUTH_MISSING.said(flag=flag, why=why))
    from . import config

    # The openai wire still sends some token; a local endpoint ignores it.
    placeholder = config.run_settings()["LOCAL_API_KEY_PLACEHOLDER"]
    out.warn(msgs.LOGIN_PLACEHOLDER_KEY, key=placeholder)
    return placeholder, None


def _build_login(args: argparse.Namespace, target: _Target, ask: _Asker, out: _Out) -> tuple[Any, Any]:
    """The Login to save, and the provider definition its endpoint rules
    come from."""
    existing = target.existing
    if target.provider is not None:
        provider = providers.provider_for_login(target.provider)
        sdk = provider.effective_sdk_provider_id
        # A shape, or a known provider under a name of its own (a second key),
        # is stored so routing knows what the login is.
        shape = provider.id if provider.id in SHAPES or target.name != provider.id else None
    else:
        shape = existing.shape_provider_id
        provider = providers.provider_for_login(shape or target.name)
        sdk = existing.sdk_provider_id or provider.effective_sdk_provider_id
    base_url = _base_url(args, existing, provider, sdk, ask)
    key, link = _key(args, existing, provider, ask, out)
    login = logins.Login(
        provider_id=target.name,
        sdk_provider_id=sdk,
        shape_provider_id=shape,
        provider_base_url=base_url,
        provider_api_key=key or None,
        provider_api_key_link=link,
        provider_headers=_headers(args.headers, existing.provider_headers if existing is not None else {}),
    )
    return login, provider


def is_chat_model(model_id: str) -> bool:
    """Whether a model id reads as a chat model: none of its words names an
    image, video, audio, speech or embedding model."""
    words = re.split(r"[^a-z0-9]+", model_id.lower())
    return not any(word in _NOT_CHAT for word in words)


def pick_default(name: str, cached: list[str], provider: Any, current: str | None) -> tuple[str, msgs.Said] | None:
    """The default model --non-interactive picks from ``cached``, and why:
    the current default when it is a cached model of this login, else the
    provider's own default model when cached, else the first cached chat
    model, else the first cached model. None with nothing cached."""
    if not cached:
        return None
    if current and current.startswith(name + "/") and current[len(name) + 1:] in cached:
        return current, msgs.AUTH_PICK_CURRENT.said()
    if provider is not None and provider.default_model in cached:
        return f"{name}/{provider.default_model}", msgs.AUTH_PICK_PROVIDER.said(provider=provider.id)
    chat = [model for model in cached if is_chat_model(model)]
    if chat:
        return f"{name}/{chat[0]}", msgs.AUTH_PICK_FIRST_CHAT.said(name=name)
    return f"{name}/{cached[0]}", msgs.AUTH_PICK_FIRST.said(name=name)


def resolve_default(raw: str, name: str) -> tuple[str, str | None]:
    """--default-model's value as MODEL takes it, and the id of the model on
    this login when it is one of its models (None when it names another
    provider's). A bare id is ``name``/id; an id led by a provider js knows
    is used as written; any other id is this login's own."""
    raw = raw.strip()
    if raw.startswith(name + "/"):
        return raw, raw[len(name) + 1:]
    try:
        prefix, _rest = providers.parse_model_prefix(raw)
    except ValueError:
        prefix = None
    if prefix is not None and prefix != name:
        return raw, None
    return f"{name}/{raw}", raw


def _home_model() -> str | None:
    """MODEL as the home's settings.json sets it, or None."""
    from . import settings, settings_file

    path = paths.global_settings_file()
    if not path.exists():
        return None
    try:
        layer = settings_file.read(path)
    except (OSError, ValueError):
        return None
    value = settings.get_dotted(layer.settings, settings.spec_for("MODEL").path, None)
    return value if isinstance(value, str) and value else None


def _effective_model() -> str | None:
    from . import config, settings

    try:
        return settings.knob(config.run_settings(), "MODEL")
    except ValueError:
        return None


def _fetch(login: Any, provider: Any, args: argparse.Namespace, out: _Out,
           failures: list[msgs.Said]) -> tuple[list[str] | None, dict]:
    """The endpoint's model ids and metadata; None for the ids when it was not
    asked or did not answer. The login is saved either way."""
    if args.offline:
        out.result["fetch"] = {"skipped": True}
        return None, {}
    url = login.provider_base_url or msgs.BUILTIN_VALUE.words()
    out.say(msgs.AUTH_FETCHING, url=url)
    try:
        models, metadata = logins.test_login_with_metadata(login)
    except Exception as exc:  # noqa: BLE001 - any failure is reported and the login is still saved
        error = f"{type(exc).__name__}: {exc}"
        out.result["fetch"] = {"ok": False, "models": 0, "error": error}
        failures.append(msgs.AUTH_FETCH_FAILED.said(url=url, error=error))
        out.warn(msgs.AUTH_FETCH_FAILED, url=url, error=error)
        return None, {}
    out.say(msgs.AUTH_FETCHED, url=url, models=msgs.plural(len(models), "model"))
    out.result["fetch"] = {"ok": True, "models": len(models), "error": None}
    if not provider.models_list_validates_auth and not args.test:
        out.say(msgs.AUTH_LISTING_NOT_PROOF, name=login.provider_id)
    return models, metadata


def _choose_models(args: argparse.Namespace, ask: _Asker, name: str, fetched: list[str] | None,
                   previous: list[str] | None) -> tuple[list[str] | None, str]:
    """The models to cache (None leaves the cache as it is) and how they were
    chosen: "all", "named", "kept", "asked"."""
    if fetched is None:
        base, how = (list(previous) if previous is not None else None), "kept"
    elif args.all_models:
        base, how = list(fetched), "all"
    elif args.add_models:
        base, how = [], "named"
    elif ask.enabled:
        choices = (msgs.AUTH_ASK_MODELS_KEEP.words(models=msgs.plural(len(previous), "cached model"),
                                                   count=len(fetched))
                   if previous else msgs.AUTH_ASK_MODELS_ALL.words(count=len(fetched)))
        answer = ask.ask(msgs.AUTH_ASK_MODELS.words(name=name, choices=choices))
        if not answer:
            base, how = (list(previous), "kept") if previous else (list(fetched), "all")
        elif answer.lower() == "all":
            base, how = list(fetched), "all"
        else:
            base, how = [part.strip() for part in answer.split(",") if part.strip()], "named"
    elif previous:
        base, how = list(previous), "kept"
    else:
        base, how = list(fetched), "all"
    if not (args.add_models or args.remove_models):
        return base, how
    models = list(base if base is not None else (previous or []))
    how = "edited" if how == "kept" else how
    for model in args.add_models:
        if model not in models:
            models.append(model)
    removed = set(args.remove_models)
    return [model for model in models if model not in removed], how


def _choose_default(args: argparse.Namespace, ask: _Asker, out: _Out, name: str, provider: Any,
                    to_cache: list[str] | None, current: str | None) -> tuple[str | None, msgs.Said | None, list[str] | None]:
    """The default model to set (None leaves it), why js picked it (None when
    the operator named it), and the models to cache with it among them."""
    if args.default_model:
        default, own = resolve_default(args.default_model, name)
        return default, None, _with_model(to_cache, own)
    if args.non_interactive:
        found = pick_default(name, to_cache or [], provider, current)
        if found is None:
            out.warn(msgs.AUTH_DEFAULT_NONE, name=name)
            return None, None, to_cache
        return *found, to_cache
    if not (ask.enabled and to_cache):
        return None, None, to_cache
    found = pick_default(name, to_cache, provider, current)
    answer = ask.ask(msgs.AUTH_ASK_DEFAULT.words(current=current or msgs.NONE_VALUE.words(), pick=found[0]))
    if not answer:
        return None, None, to_cache
    if answer.lower() == "auto":
        return *found, to_cache
    default, own = resolve_default(answer, name)
    return default, None, _with_model(to_cache, own)


def _with_model(models: list[str] | None, model: str | None) -> list[str] | None:
    if model is None or model in (models or []):
        return models
    return [*(models or []), model]


def _own_model(default: str | None, name: str) -> str | None:
    """The id on login ``name`` of MODEL value ``default``, or None."""
    return default[len(name) + 1:] if default and default.startswith(name + "/") else None


def _run_test(login: Any, provider: Any, default: str | None, candidates: list[str], out: _Out,
              failures: list[msgs.Said]) -> None:
    """--test: one request with the login's endpoint, key and headers to the
    default model when it is the login's own, else to the one js would pick."""
    from . import login_cli

    name = login.provider_id
    model_id = _own_model(default, name)
    if model_id is None:
        found = pick_default(name, candidates, provider, None)
        if found is None:
            raise _Usage(msgs.AUTH_TEST_NEEDS_MODEL.said(name=name))
        model_id = _own_model(found[0], name)
    tested = out.result["test"] = {"model": f"{name}/{model_id}", "ok": True}
    out.say(msgs.LOGIN_TEST_USER, prompt=login_cli.TEST_PROMPT)
    try:
        tested["answer"] = login_cli.test_call(login, model_id)
    except Exception as exc:  # noqa: BLE001 - the failure is the test's answer
        error = f"{type(exc).__name__}: {exc}"
        tested.update(ok=False, error=error)
        out.warn(msgs.LOGIN_TEST_FAILED, model=model_id, error=error)
        failures.append(msgs.LOGIN_TEST_FAILED.said(model=model_id, error=error))
        return
    out.say(msgs.LOGIN_TEST_ANSWER, answer=tested["answer"])


def _save(login: Any, to_cache: list[str] | None, metadata: dict, out: _Out) -> None:
    name = login.provider_id
    try:
        logins.save_login(login)
        if to_cache is not None:
            logins.cache_models(name, to_cache, metadata=metadata)
    except (RuntimeError, OSError) as exc:
        raise _Failed(msgs.LOGIN_NOT_SAVED.said(error=exc)) from exc
    out.result.update(saved=True, saved_to=str(logins.login_path()))
    out.say(msgs.AUTH_SAVED, name=name, path=_shown(logins.login_path()), shape=_shape_of(login),
            url=login.provider_base_url or msgs.BUILTIN_VALUE.words(), key=_key_shown(login))
    if login.provider_headers:
        out.say(msgs.AUTH_HEADERS, headers=", ".join(login.provider_headers))
    if out.result["fetch"].get("ok") is False:
        out.say(msgs.AUTH_FETCH_LATER, name=name, url=login.provider_base_url or name)


def _say_models(name: str, cached: list[str], kept: bool, out: _Out) -> None:
    if not cached:
        out.say(msgs.AUTH_CACHED_NONE, name=name)
    elif kept:
        out.say(msgs.AUTH_CACHE_KEPT, models=msgs.plural(len(cached), "cached model"), name=name,
                listed=_listed(cached))
    else:
        out.say(msgs.AUTH_CACHED, models=msgs.plural(len(cached), "model"), name=name, listed=_listed(cached))


def _set_default(model: str, picked: msgs.Said | None, current: str | None, out: _Out) -> None:
    """MODEL set to ``model`` in the home's settings.json, and what changed said."""
    from . import model_roles

    try:
        model_roles.set_role(paths.global_settings_file(), model_roles.DEFAULT, model)
    except (OSError, ValueError) as exc:
        raise _Failed(msgs.AUTH_DEFAULT_NOT_SET.said(model=model, error=exc)) from exc
    out.result["default_model"] = {"model": model, "previous": current, "changed": model != current,
                                   "picked": picked.words() if picked is not None else None}
    where = {"path": _shown(paths.global_settings_file()), "previous": current or msgs.NONE_VALUE.words()}
    if model == current and picked is not None:
        out.say(msgs.AUTH_DEFAULT_KEPT, model=model, why=picked)
    elif model == current:
        out.say(msgs.AUTH_DEFAULT_SAME, model=model)
    elif picked is not None:
        out.say(msgs.AUTH_DEFAULT_PICKED, model=model, why=picked, **where)
    else:
        out.say(msgs.AUTH_DEFAULT_SET, model=model, **where)


def _login(args: argparse.Namespace, out: _Out, *, models: bool) -> int:
    for flag, given in (("--all-models", args.all_models), ("--test", args.test)):
        if given and args.offline:
            raise _Usage(msgs.AUTH_CONFLICT.said(first=flag, second="--offline"))
    ask = _Asker(_can_ask(args))
    saved = logins.load_logins()
    if models:
        named = args.target
        if not named:
            raise _Usage(msgs.AUTH_MISSING.said(flag="NAME", why=msgs.AUTH_WHY_MODELS_NAME.said()))
        if (providers.normalize_provider_id(named) or named) not in saved:
            raise _Failed(msgs.AUTH_NOT_SAVED_YET.said(name=named))
    target = _target(args, ask, saved)
    login, provider = _build_login(args, target, ask, out)
    name = login.provider_id
    out.result.update(name=name, provider=_shape_of(login), base_url=login.provider_base_url,
                      api_key=_key_shown(login), headers=sorted(login.provider_headers))
    problem = logins.cpa_problem(login)
    if problem:
        out.warn(msgs.LOGIN_NOT_CLIPROXYAPI, problem=problem)

    failures: list[msgs.Said] = []
    previous = logins.load_model_cache().get(name)
    fetched, metadata = _fetch(login, provider, args, out, failures)
    to_cache, how = _choose_models(args, ask, name, fetched, previous)
    current = _home_model()
    default, picked, to_cache = _choose_default(args, ask, out, name, provider if target.provider else None,
                                                to_cache, current)
    if fetched is not None and to_cache is not None:
        unlisted = [model for model in to_cache if model not in fetched]
        if unlisted:
            out.warn(msgs.AUTH_NOT_LISTED, url=login.provider_base_url or name, models=", ".join(unlisted))
    cached = to_cache if to_cache is not None else (previous or [])
    if args.test:
        _run_test(login, provider, default, cached, out, failures)

    _save(login, to_cache, metadata, out)
    out.result["models"] = {"cached": cached, "count": len(cached), "chosen": how,
                            "fetched": len(fetched) if fetched is not None else None}
    _say_models(name, cached, to_cache is None or (how == "kept" and to_cache == previous), out)
    if default is not None:
        _set_default(default, picked, current, out)
        if args.default_model and default in (fetched or []) and _own_model(default, name) is None:
            out.say(msgs.AUTH_ALSO_SERVED, name=name, model=default)
        effective = _effective_model()
        if effective and effective != default:
            out.warn(msgs.AUTH_DEFAULT_OVERRIDDEN, model=effective)
    else:
        out.result["default_model"] = {"model": current, "previous": current, "changed": False, "picked": None}
    if failures:
        return out.done(1, error=" ".join(str(failure) for failure in failures))
    # A model of this login: the default when it is one, else its first.
    try_model = default if _own_model(default, name) else (f"{name}/{cached[0]}" if cached else None)
    if try_model:
        out.say(msgs.AUTH_TRY, command=f'js -m {try_model} -p "{TEST_PROMPT}"')
    return out.done(0)
