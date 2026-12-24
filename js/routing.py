"""The route a model request takes: model id, provider, base URL, key, headers.

A run's route is never edited. Each source that has a say (the configuration,
an agent.yaml, a session's stamp, -m, a typed /set or /model) adds one `Ask`
to a list, and `resolve` folds the list into a `ModelRoute` whenever the route
is needed. Taking an ask back out gives the route there was without it. The
login's and the provider's own URL, key and headers fill in last and are
never stored among the asks, so they cannot follow the run to another provider.

``model_client.resolve_model`` stays the final ``ai`` provider factory and
nothing more: all routing decisions live here.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from . import endpoint_uri, logins as _logins, messages as msgs, providers


@dataclass(frozen=True)
class ModelRoute:
    """A resolved route. ``unlogged`` names the provider the model id starts
    with when that provider has no login and nothing else to go by: the route
    then has no provider, and `require` refuses it by name. ``sources`` says
    which `Ask.source` decided MODEL, PROVIDER, BASE_URL and API_KEY; one the
    login or the provider filled in is not in it."""

    model: str
    provider_id: str | None
    base_url: str | None
    api_key: str | None
    headers: dict[str, str] = field(default_factory=dict)
    unlogged: str | None = field(default=None, compare=False)
    sources: dict[str, str] = field(default_factory=dict, compare=False)


# `Ask.source` of what a run's settings files, environment and --extra flags
# ask, by where MODEL came from: the stock value, a file, a JS_* variable, a flag.
STOCK, CONFIG, ENV, FLAG = "stock", "config", "env", "flag"
# A typed /set, a resumed session's last stamp, a row of the /model picker.
SET, RESUME, PICK = "set", "resume", "/model picker"
# The settings that make up a route, and the `Ask` field of each.
FIELDS = {"MODEL": "model", "PROVIDER": "provider_id", "BASE_URL": "base_url", "API_KEY": "api_key"}


@dataclass(frozen=True)
class Ask:
    """What one source asks of the route; None is no say.

    ``whole``: ``model`` is the endpoint's own id (a -u URL's, a stamp's, a
    picked row's) and is never read as `provider/model`. ``pins``:
    ``provider_id`` is the PROVIDER setting, so a gateway's id that starts
    with another provider's name goes to it whole. ``here``: the same without
    a pin, for a model named while a route is in use; ``strict``: not even
    with one. ``beside``: a request beside the chat's own (a role's, the
    compaction summary's), which gets the login's key, not the general one.
    ``stand_in`` is the key for a URL named without one (ENDPOINT_DEFAULT_KEY)."""

    source: str
    model: str | None = None
    provider_id: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    headers: dict[str, str] | None = None
    whole: bool = False
    pins: bool = True
    here: bool = False
    strict: bool = False
    beside: bool = False
    stand_in: str | None = None


@dataclass(frozen=True)
class Wire:
    """Which wire requests on one provider route go out on.

    ``provider_id`` is the id as ``providers.normalize_provider_id`` leaves it
    (None with no provider) and ``provider`` its definition, None when nothing
    registers it. ``sdk`` is the SDK provider id requests are built with: the
    provider's, else ``provider_id``, and openai with no provider. ``name`` is
    the wire in the ``-u`` wire names: openai (chat completions), responses,
    anthropic, or the SDK id. ``responses`` is the OpenAI Responses API: the
    custom_responses transport on the openai SDK.

    ``provider_name`` and ``sdk_provider_name`` are ``provider_id`` and
    ``sdk``, "" with no provider; ``explicit_provider`` is whether a provider id
    was given at all. ``chat_completions`` is OpenAI chat completions: the
    openai SDK off the Responses API, which is also every run with no provider.
    ``reasoning_content`` is whether an OpenAI chat-completions request goes
    through js's ``reasoning_content`` adapter: an operator-run endpoint, the
    custom_openai transport, or a base URL other than the provider's default.
    ``deepseek`` is whether the endpoint takes DeepSeek's extras, and
    ``minimax`` whether it is MiniMax's."""

    provider: providers.ProviderDef | None
    provider_id: str | None
    sdk: str
    transport: str | None
    name: str
    explicit_provider: bool
    provider_name: str
    sdk_provider_name: str
    anthropic: bool
    responses: bool
    chat_completions: bool
    reasoning_content: bool
    deepseek: bool
    minimax: bool


def resolve_wire(provider_id: str | None, *, base_url: str | None = None, model_id: str = "") -> Wire:
    """The `Wire` requests to ``model_id`` on ``provider_id`` at ``base_url``
    go out on. Only ``reasoning_content`` reads ``base_url``, and only
    ``deepseek`` reads ``model_id``."""
    provider = providers.get_provider(provider_id)
    canonical_id = None if provider_id is None else providers.normalize_provider_id(provider_id) or provider_id
    transport = provider.transport if provider is not None else None
    if provider_id is None:
        sdk = "openai"
    else:
        sdk = (provider.effective_sdk_provider_id if provider is not None else None) or canonical_id
    responses = sdk == "openai" and transport == "custom_responses"
    name = "responses" if responses else sdk
    provider_name = canonical_id or ""
    sdk_provider_name = sdk if provider_id is not None else ""
    explicit_provider = provider_id is not None
    # A login that is another key to a known provider behaves as that provider.
    kind = provider.kind_id if provider is not None else provider_name
    operator_endpoint = provider is not None and (provider.local or not provider.established)
    return Wire(
        provider=provider,
        provider_id=canonical_id,
        sdk=sdk,
        transport=transport,
        name=name,
        explicit_provider=explicit_provider,
        provider_name=provider_name,
        sdk_provider_name=sdk_provider_name,
        anthropic=sdk_provider_name == "anthropic" or kind == "anthropic",
        responses=responses,
        chat_completions=sdk == "openai" and not responses,
        reasoning_content=(operator_endpoint or transport == "custom_openai"
                           or providers.is_custom_base_url(provider, base_url)),
        # Whether the ENDPOINT takes DeepSeek's extras, which is not whether the
        # model is a DeepSeek model: `nvidia/deepseek-ai/deepseek-v4-pro-0813`
        # is one hosted elsewhere, and DeepSeek's private extras there are a 400.
        # With no provider the model id is the only signal there is.
        deepseek=kind == "deepseek" or sdk_provider_name == "deepseek" or (
            not explicit_provider and "deepseek" in model_id.lower()),
        minimax=kind == "minimax",
    )


class ProviderNotLoggedInError(ValueError):
    """A model id names a known provider the operator has not logged into.

    Subclasses ``ValueError`` so the friendly one-line error handling that already
    wraps route/config resolution (one line, never a traceback) catches it
    everywhere those failures already surface.
    """


def not_logged_in_message(provider_id: str) -> str:
    return msgs.PROVIDER_NOT_LOGGED_IN.said(provider=provider_id)


def unconfigured_model_message(model: str) -> str:
    # A known-provider prefix (deferred here from config resolution) names exactly
    # which login is missing — say so, don't fall back to the generic hint.
    prefix_provider, _ = providers.parse_model_prefix(str(model))
    if prefix_provider is not None:
        return not_logged_in_message(prefix_provider)
    return msgs.MODEL_UNCONFIGURED.said(model=model)


def _saved_login(provider_id: str | None):
    """Return the saved Login for ``provider_id`` (normalized), or None.

    A missing, unreadable or malformed login store reads as no logins
    (``logins.load_logins``), so it means no login-driven override or
    credential fill.
    """
    if not provider_id:
        return None
    logins = _logins.load_logins()
    return logins.get(provider_id) or logins.get(providers.normalize_provider_id(provider_id))


def provider_extra_params(cfg) -> dict | None:
    """The operator's ``EXTRA_PARAMS`` settings table, as a plain dict."""
    extra = (getattr(cfg, "settings", {}) or {}).get("EXTRA_PARAMS")
    return dict(extra) if isinstance(extra, dict) else None


def has_prefix_env_key(provider: providers.ProviderDef | None, env: Mapping[str, str]) -> bool:
    """Whether this provider authorizes a model prefix via a dedicated env key."""
    return (provider is not None and provider.env_key_routes_prefix
            and providers.first_env(provider.api_key_env, env) is not None)


@dataclass(frozen=True)
class _Point:
    """Where the asks read so far lead, before the login fills in. ``chosen``:
    an ask so far named a URL, or a provider itself and not in front of a
    model id; ``pinned``: the PROVIDER setting did.
    ``general``: the key asked for before anything was chosen, which goes to
    whichever provider a model id names. ``exact``: ``model`` was said
    with its provider, or as the endpoint's own id."""

    model: str = ""
    provider_id: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    chosen: bool = False
    pinned: bool = False
    general: str | None = None
    exact: bool = False
    stand_in: str = endpoint_uri.DUMMY_KEY
    unlogged: str | None = None


def _moved(at: _Point, provider_id: str, **changes: Any) -> _Point:
    """``at`` on another provider: the URL, key and headers stay behind."""
    return replace(at, **{"provider_id": provider_id, "base_url": None, "api_key": None, "headers": {},
                          **changes})


def _step(at: _Point, ask: Ask, env: Mapping[str, str], sources: Mapping[str, str]) -> _Point:
    """``at``, which ``sources`` led to, with ``ask`` applied: its provider,
    then its URL and key, then its model, whose prefix can name another
    provider still."""
    if ask.stand_in:
        at = replace(at, stand_in=ask.stand_in)
    provider_id = providers.normalize_provider_id(ask.provider_id)
    if provider_id is not None:
        if provider_id != at.provider_id:
            at = _moved(at, provider_id)
        named, bare = providers.parse_model_prefix(at.model)
        at = replace(at, model=bare if named == provider_id else at.model, unlogged=None, pinned=at.pinned or ask.pins)
        if ask.source != RESUME:  # a stamp says where the chat was, as a model id would
            at = replace(at, chosen=True, general=None)
    if ask.base_url:
        # A key asked for together with another URL is that endpoint's, and no
        # login's or environment's key takes its place. A key typed before the
        # first URL typed is that URL's.
        paired = sources.get("API_KEY") == ask.source != sources.get("BASE_URL")
        stays = not at.api_key or at.base_url in (None, ask.base_url) or paired
        at = replace(at, base_url=ask.base_url, api_key=at.api_key if stays else at.stand_in, chosen=True)
    if ask.api_key:
        at = replace(at, api_key=ask.api_key, general=None if at.chosen else ask.api_key)
    if ask.headers:
        at = replace(at, headers=dict(ask.headers))
    if at.base_url:
        at = replace(at, general=None)
    if not ask.model:
        return at
    named, bare = (None, None) if ask.whole else providers.parse_model_prefix(ask.model)
    at = replace(at, model=ask.model, exact=ask.whole or named is not None, unlogged=None)
    if named is None:
        return at
    if named == at.provider_id:
        return replace(at, model=bare)
    general = None if ask.beside else at.general
    if (_saved_login(named) is not None or (general and ask.source != STOCK)
            or ((ask.strict or not at.pinned) and has_prefix_env_key(providers.get_provider(named), env))):
        return _moved(at, named, model=bare, api_key=general)
    if not ask.strict and (at.pinned or ask.here) and (at.provider_id or at.base_url):
        return at
    return replace(at, unlogged=named)


def resolve(asks: Iterable[Ask], env: Mapping[str, str] | None = None) -> ModelRoute:
    """The route ``asks`` lead to, read in order, each from where the ones
    before it lead.

    - An ask for another provider leaves the URL, key and headers behind; an
      ask for another URL leaves the key behind that went with the old one,
      and gets `Ask.stand_in` in its place.
    - A `provider/model` id moves to that provider when it has a login, when
      a general key is there for it, or, with no PROVIDER set, when its own
      environment key may route it. An environment key alone authorises
      nothing else.
    - Otherwise, with PROVIDER set, such an id goes whole to the provider in
      use, as a gateway's own id, unless the ask says otherwise (`Ask.here`,
      `strict`); or the route is `ModelRoute.unlogged`.
    - The provider's login, then its environment and defaults, fill in the
      URL, key and headers nobody asked for.
    """
    source = os.environ if env is None else env
    at = _Point()
    sources: dict[str, str] = {}
    for ask in asks:
        before, at = at, _step(at, ask, source, sources)
        for key, name in FIELDS.items():
            value = getattr(at, name)
            if not value or (key == "API_KEY" and not ask.api_key and value != before.api_key):
                sources.pop(key, None)
            elif getattr(ask, name) or value != getattr(before, name):
                sources[key] = ask.source
    if at.unlogged is not None:
        # The model id goes on as it was asked for, with no provider.
        return ModelRoute(at.model, None, at.base_url, at.api_key, at.headers, unlogged=at.unlogged, sources=sources)
    model, base_url, api_key, headers = at.model, at.base_url, at.api_key, at.headers
    stock = sources.get("MODEL") == STOCK
    if stock and at.general and at.provider_id:
        # js's own default model does not claim the general key.
        api_key = None
    if (saved := _saved_login(at.provider_id)) is not None:
        base_url = base_url or saved.provider_base_url
        api_key = api_key or saved.provider_api_key
        headers = headers or dict(saved.provider_headers)
    if (provider := providers.get_provider(at.provider_id)) is not None:
        base_url = providers.provider_base_url(provider, base_url, source)
        api_key = providers.provider_api_key(provider, api_key, source)
        if stock and not at.exact:
            model = providers.provider_model(provider, None, source) or model
    return ModelRoute(model, at.provider_id, base_url, api_key, headers, sources=sources)


def require(route: ModelRoute) -> ModelRoute:
    """``route``, or `ProviderNotLoggedInError` naming the provider it lacks a login for."""
    if route.unlogged is not None:
        raise ProviderNotLoggedInError(not_logged_in_message(route.unlogged))
    return route


def asks_of(cfg: Any) -> tuple[Ask, ...]:
    """The asks ``cfg``'s route came from; for a Config put on a settled route,
    that route as one ask."""
    asks = getattr(cfg, "asks", ())
    if asks:
        return asks
    headers = getattr(cfg, "provider_headers", None)
    return (Ask(STOCK, model=cfg.model, provider_id=getattr(cfg, "provider_id", None),
                base_url=getattr(cfg, "provider_base_url", None), api_key=getattr(cfg, "provider_api_key", None),
                headers=dict(headers) if headers else None, whole=True, pins=False),)


def whole_model(cfg: Any) -> bool:
    """Whether ``cfg.model`` was given as its endpoint's own id (`Ask.whole`):
    by a -u URL, a resumed session or the picker."""
    named = [ask for ask in getattr(cfg, "asks", ()) if ask.model]
    return bool(named) and named[-1].whole
