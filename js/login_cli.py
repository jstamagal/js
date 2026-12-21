"""`js --login`, `js --logout` and `js --models-edit`, and the pieces of a
login that are not on the screen.

`main` reads the command line: `--logout NAME` removes a login right here;
`--login`, `--login NAME` and `--models-edit NAME` open the login screen
(`js.login_tui.run`), which needs a terminal. What the screen and other
callers share lives here: masking a key for the screen (`mask`), the API
shapes a custom endpoint can speak (`API_SHAPES`), every provider one can
log in to (`provider_choices`), the wire dialect of each model a gateway
lists (`dialect_map`), and the one-line test request that proves a key can
generate (`test_call`).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace

import ai

from . import (
    config,
    messages as msgs,
    model_client,
    paranoid,
    providers,
    retry,
    turn_settings,
)
from .logins import Login, LoginsCorruptError, load_logins, remove_login


@dataclass(frozen=True)
class ApiShape:
    """A wire a custom endpoint can speak: its id, the SDK that speaks it and
    what it is."""

    id: str
    sdk: str
    description: str


API_SHAPES: tuple[ApiShape, ...] = (
    ApiShape("openai-completions", "openai", msgs.LOGIN_SHAPE_CHAT_COMPLETIONS),
    ApiShape("openai-responses", "openai", msgs.LOGIN_SHAPE_RESPONSES),
    ApiShape("anthropic-custom", "anthropic", msgs.LOGIN_SHAPE_ANTHROPIC),
    ApiShape("cliproxyapi", "openai", msgs.LOGIN_SHAPE_PROXY),
)
API_SHAPE_IDS = frozenset(shape.id for shape in API_SHAPES)
# What the test request asks.
TEST_PROMPT = "1+1="


def mask(value: str) -> str:
    """``value`` as the screen shows a key: whole with PARANOID_MODE off, else
    its ends only, and all stars when it is too short for ends to hide
    anything."""
    if not paranoid.masks(paranoid.mode()):
        return value
    # An 8-char prefix and a 4-char suffix hide something only when the key
    # is longer than the two together.
    if len(value) <= 12:
        return "*" * len(value)
    return f"{value[:8]}*******{value[-4:]}"


@dataclass(frozen=True)
class ProviderChoice:
    """A provider one can log in to: its id, its name, and why it is offered:
    `saved` (a login already), `environment` (its key or URL is set there)
    or `registry` (js knows it)."""

    id: str
    name: str
    source: str


def provider_choices() -> list[ProviderChoice]:
    """Every provider one can log in to: the saved logins by id, then the
    ones the environment configures and then the rest js knows, each by
    name. The bare API shapes are left out: a custom endpoint names its own."""
    saved = load_logins()
    rows: list[ProviderChoice] = []
    for provider_id in sorted(saved):
        provider = providers.get_provider(provider_id)
        rows.append(ProviderChoice(provider_id, provider.display_name if provider else provider_id, "saved"))
    seen = set(saved)
    env_rows: list[ProviderChoice] = []
    registry_rows: list[ProviderChoice] = []
    for provider in providers.login_providers():
        if provider.id in seen or provider.id in ("openai-completions", "openai-responses"):
            continue
        configured = providers.first_env(provider.api_key_env + provider.base_url_env + provider.model_env) is not None
        (env_rows if configured else registry_rows).append(
            ProviderChoice(provider.id, provider.display_name, "environment" if configured else "registry"))
        seen.add(provider.id)
    env_rows.sort(key=lambda row: row.name.lower())
    registry_rows.sort(key=lambda row: row.name.lower())
    return rows + env_rows + registry_rows


def _login_provider_rows() -> list[tuple[str, str, str]]:
    """`provider_choices` as (id, name, source word) rows."""
    words = {"saved": msgs.LOGIN_SOURCE_SAVED, "environment": msgs.LOGIN_SOURCE_ENVIRONMENT,
             "registry": msgs.LOGIN_SOURCE_REGISTRY}
    return [(row.id, row.name, words[row.source].words()) for row in provider_choices()]


def env_key(provider: providers.ProviderDef, env=None) -> tuple[str, str] | None:
    """The first of ``provider``'s key variables the environment sets, and
    its value."""
    source = os.environ if env is None else env
    for name in provider.api_key_env:
        if source.get(name):
            return name, source[name]
    return None


_NPM_DIALECT = {
    "@ai-sdk/anthropic": "anthropic",
    "@ai-sdk/google": "google",
}


def dialect_map(provider_id: str) -> dict[str, str]:
    """Model id -> wire dialect tag from models.dev ``provider_config.npm``.

    A multi-endpoint gateway (opencode-go) lists its anthropic-endpoint models
    on the openai endpoint too, so the tag tells which models actually belong to
    *this* login's wire. Best-effort: an empty/failed lookup just yields no tags.
    """
    try:
        import modelsdotdev

        from . import model_metadata

        model_metadata.ensure_fresh_catalog()
    except Exception:  # noqa: BLE001 - annotation is cosmetic; never block login
        return {}
    canonical = providers.normalize_provider_id(provider_id) or provider_id
    provider = providers.get_provider(canonical)
    canonical = provider.kind_id if provider is not None else canonical
    candidates = {canonical}
    if canonical.startswith("opencode"):
        candidates |= {"opencode", "opencode-go"}
    out: dict[str, str] = {}
    for model in modelsdotdev.iter_models():
        if model.provider_id not in candidates:
            continue
        provider_config = getattr(model, "provider_config", None)
        npm = getattr(provider_config, "npm", None) if provider_config is not None else None
        tag = _NPM_DIALECT.get(npm, "openai") if npm else "openai"
        # Prefer an explicit non-openai dialect if any entry carries one.
        if model.id not in out or (tag != "openai" and out[model.id] == "openai"):
            out[model.id] = tag
    return out


def test_call(login: Login, model_id: str, on_text: Callable[[str], None] = lambda _text: None) -> str:
    """Send `TEST_PROMPT` to ``model_id`` through ``login`` and return the
    answer; each piece of it goes to ``on_text`` as it arrives. The request
    carries the headers a turn would (EXTRA_HEADERS, the scrub header).
    Provider errors raise."""
    settings = config.run_settings()
    run = SimpleNamespace(**turn_settings.project(settings))
    # A custom endpoint not saved yet is no provider js knows: its API shape
    # says how to talk to it.
    provider_id = login.provider_id
    if providers.get_provider(provider_id) is None:
        provider_id = login.shape_provider_id or login.sdk_provider_id or provider_id
    provider = providers.provider_for_login(provider_id)
    chunks: list[str] = []

    def text(chunk: str) -> None:
        chunks.append(chunk)
        on_text(chunk)

    result = model_client.stream_model(
        model_id=model_id,
        provider_id=provider_id,
        provider_base_url=login.provider_base_url,
        provider_api_key=login.provider_api_key,
        provider_headers=model_client.turn_headers(login.provider_headers, run),
        messages=[ai.user_message(TEST_PROMPT)],
        tools=None,
        max_output_tokens=None,
        reasoning_effort=provider.default_effort(settings),
        on_text=text,
        retry_budget=retry.Budget.from_settings(None),
        stream_limits=retry.StreamLimits.from_settings(None),
        settings=settings,
    )
    return (result.text or "").strip() or "".join(chunks).strip()


def _interactive() -> bool:
    """The screen needs a terminal on both ends."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def _screen(**where) -> int:
    if not _interactive():
        msgs.warn(msgs.LOGIN_FAILED, error=msgs.LOGIN_SCREEN_NEEDS_A_TERMINAL.said())
        return 2
    from . import login_tui

    return login_tui.run(**where)


def _run_logout(provider_id: str) -> int:
    target = providers.normalize_provider_id(provider_id) or provider_id
    try:
        removed = remove_login(target)
    except LoginsCorruptError as exc:
        msgs.warn(msgs.LOGOUT_FAILED, error=exc)
        return 1
    if removed:
        msgs.say(msgs.LOGGED_OUT, provider=target)
        return 0
    msgs.warn(msgs.NOT_LOGGED_IN, provider=target)
    return 1


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        return _screen()
    if args[0] in ("--login", "login"):
        if len(args) > 2:
            msgs.warn(msgs.USAGE, usage="js --login [<provider-id>]")
            return 2
        return _screen(provider=args[1]) if len(args) > 1 else _screen()
    if args[0] in ("--logout", "logout"):
        if len(args) != 2:
            msgs.warn(msgs.USAGE, usage="js --logout <provider-id>")
            return 2
        return _run_logout(args[1])
    if args[0] in ("--models-edit", "models-edit"):
        if len(args) != 2:
            msgs.warn(msgs.USAGE, usage="js --models-edit <provider-id>")
            return 2
        return _screen(provider=args[1], models=True)
    if len(args) == 1:
        return _screen(provider=args[0])
    msgs.warn(msgs.USAGE, usage="js --login [<provider-id>] | js --logout <provider-id> | js --models-edit <provider-id>")
    return 2


if __name__ == "__main__":
    sys.exit(main())
