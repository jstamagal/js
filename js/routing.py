"""The route a model request takes: model id, provider, base URL, key, headers.

A run's route is never edited. Each source that has a say (the configuration,
an agent.yaml, a session's stamp, -m, a typed /set or /model) adds one `Ask`
to a list, and `resolve` folds the list into a `ModelRoute` whenever the route
is needed. Taking an ask back out gives the route there was without it. The
login's and the provider's own URL, key and headers fill in last and are
never stored among the asks, so they cannot follow the run to another provider.

A model id that is a role's name (`js.model_roles`) is read here and nowhere
else: the route is that of the role's first entry that is here and has not
failed in this run, and says so in `ModelRoute.pick`. So is a short name
(`opus`, `model_roles.SHORT_NAMES`): the route is that of the newest model of
that name, and `ModelRoute.short` says it. What a short name or a family meant
when it was asked for is kept on its `Ask`, so a chat stays on that model until
one is asked for again.

``model_client.resolve_model`` stays the final ``ai`` provider factory and
nothing more: all routing decisions live here.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from . import endpoint_uri, logins as _logins, messages as msgs, model_roles, providers


@dataclass(frozen=True)
class ModelRoute:
    """A resolved route. ``unlogged`` names the provider the model id starts
    with when that provider has no login and nothing else to go by: the route
    then has no provider, and `require` refuses it by name. ``sources`` says
    which `Ask.source` decided MODEL, PROVIDER, BASE_URL and API_KEY; one the
    login or the provider filled in is not in it. ``pick`` is the role the
    model was asked for by, None for a model named itself; a role with no
    entry to run on has no ``model``, and `require` refuses it too, as it does
    a short name no login has a model for. ``short`` is the short name
    ``model`` was asked for by; ``unread`` says that a login's list not read
    yet could still change what it means (`resolve` with ``fetch``). ``asks``
    are what it was resolved from."""

    model: str
    provider_id: str | None
    base_url: str | None
    api_key: str | None
    headers: dict[str, str] = field(default_factory=dict)
    unlogged: str | None = field(default=None, compare=False)
    sources: dict[str, str] = field(default_factory=dict, compare=False)
    pick: model_roles.Pick | None = field(default=None, compare=False)
    short: str | None = field(default=None, compare=False)
    unread: bool = field(default=False, compare=False)
    asks: tuple[Ask, ...] = field(default=(), compare=False, repr=False)


# `Ask.source` of what a run's settings files, environment and --extra flags
# ask, by where MODEL came from: a file or the stock value, a JS_* variable, a flag.
CONFIG, ENV, FLAG = "config", "env", "flag"
# How an agent.yaml's `model:` starts (`agent NAME`), and the route a Config
# built in code was given.
AGENT, GIVEN = "agent", "given"
# The run's -m, a typed /model NAME and /set, a resumed session's last stamp, a
# row of the /model picker.
MODEL_FLAG, MODEL_COMMAND, SET, RESUME, PICK = "--model flag", "/model command", "set", "resume", "/model picker"
# Whose bare model name can mean one of a maker's own paid API (`model_roles.billed`).
_BY_HAND = MODEL_FLAG, MODEL_COMMAND, SET
# What the line of a run typed in the REPL names, over the asks of the chat it
# is typed in. Not FLAG, which that chat's own can be: a key of the chat's and
# a URL of the line's were not asked for together.
TYPED = "command line"
# The settings that make up a route, and the `Ask` field of each.
FIELDS = {"MODEL": "model", "PROVIDER": "provider_id", "BASE_URL": "base_url", "API_KEY": "api_key"}


@dataclass(frozen=True)
class Found:
    """What a short name or a family turned out to mean: ``model`` ("" for
    none) of ``provider_id``; with ``at_url`` on the URL that was asked for,
    not on that provider's own login. ``unread``: the lists that could not be
    read, with why."""

    model: str = ""
    provider_id: str | None = None
    at_url: bool = False
    unread: tuple[tuple[str, str], ...] = ()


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
    ``stand_in`` is the key for a URL named without one (ENDPOINT_DEFAULT_KEY).
    ``roles`` is the MODEL_ROLES table (`model_roles.table`) this ask and the
    ones after it name roles of. ``role`` is the role a stamp's ``model`` was
    running for: its other entries take over from that model. ``found`` is
    what each family and short name this ask led to means, by the name and the
    provider and URL that were chosen themselves (`_Point.own`). A copy of the
    ask shares it."""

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
    roles: Mapping[str, Any] | None = None
    role: str | None = None
    found: dict[tuple[str, str | None, str | None], Found] = field(default_factory=dict, compare=False, repr=False)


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
    openai SDK id off the Responses API, which is also every run with no provider.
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
    return msgs.MODEL_UNCONFIGURED.said(model=model, names=model_roles.short_names_line())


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
    whichever provider a model id names. ``own`` is where the asks lead but for
    the models they name: a default model that changes does not move it."""

    model: str = ""
    provider_id: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    chosen: bool = False
    pinned: bool = False
    general: str | None = None
    stand_in: str = endpoint_uri.DUMMY_KEY
    unlogged: str | None = None
    roles: Mapping[str, Any] | None = None
    pick: model_roles.Pick | None = None
    short: str | None = None
    own: _Point | None = None


def changed[Value: (Ask, _Point)](value: Value, **fields: Any) -> Value:
    """`dataclasses.replace`, which takes eight times as long: a route takes some
    twenty of these, and the status bar asks for it once a second."""
    copy = object.__new__(type(value))
    object.__setattr__(copy, "__dict__", value.__dict__ | fields)
    return copy


def _moved(at: _Point, provider_id: str | None, **changes: Any) -> _Point:
    """``at`` on another provider: the URL, key and headers stay behind."""
    return changed(at, **{"provider_id": provider_id, "base_url": None, "api_key": None, "headers": {}, "short": None,
                          **changes})


@dataclass
class _Lookup:
    """How `_fold` finds what a short name means: whether it may ``fetch`` the
    model lists that are not cached, and whether the ask it is at is the
    ``last`` to name a model. ``unread`` is set when one it did not fetch
    could change the route."""

    env: Mapping[str, str]
    fetch: bool = False
    last: bool = True
    unread: bool = False


def _step(at: _Point, ask: Ask, lookup: _Lookup, sources: Mapping[str, str]) -> _Point:
    """``at``, which ``sources`` led to, with ``ask`` applied, a role by its
    first entry that leads to a provider here and has not failed."""
    env = lookup.env
    if ask.roles is not None:
        at = changed(at, roles=ask.roles)
    role = ask.role or (None if ask.whole else model_roles.role_name(ask.model, at.roles))
    if role is None:
        if ask.whole or model_roles.short_name(ask.model) is None or _server_named(at):
            return _named(at, ask, env, sources)
        to, unread = _meant(at, ask, None, lookup, sources, typed=ask.source in _BY_HAND)
        if not to.model:
            return changed(to, pick=model_roles.Pick(model_roles.short_name(ask.model), passed=unread, short=True))
        return to
    written = model_roles.lookup(role, at.roles)
    models = model_roles.entries(role, at.roles)
    login = (providers.normalize_provider_id(ask.provider_id) or at.provider_id or _first_login(models, env)
             or ("" if at.base_url else None))
    # Each entry as written, and what is asked for it: a stamp's own model
    # first, then the role's. `here` would send a provider/model with no login
    # to the provider in use.
    lead = providers.qualified_model_id(ask.provider_id, ask.model) if ask.role else None
    ways = [(lead, ask)] if lead else []
    if ask.role:
        ask = changed(ask, provider_id=None, whole=False, role=None)
    ways += [(entry, changed(ask, model=entry, here=False)) for entry in models if entry != lead]
    effort, passed = written.effort if written is not None else None, []
    for entry, asked in ways:
        why = model_roles.why_failed(role, entry)
        if why is None:
            to, why = _entry(at, asked, login, lookup, sources)
            if to is not None:
                if lead and entry != lead and providers.qualified_model_id(to.provider_id, to.model) == lead:
                    continue
                return changed(to, pick=model_roles.Pick(role, entry, effort, tuple(passed)))
        passed.append((entry, why))
    at = _named(at, changed(ask, model=None), env, sources)
    if not passed and role == model_roles.DEFAULT and (provider := providers.get_provider(at.provider_id)) is not None:
        # PROVIDER with its own model variable (OLLAMA_MODEL) names a model too.
        model = providers.first_env(provider.model_env, env)
        if model:
            return changed(at, model=model, unlogged=None, pick=None, short=None)
    return changed(at, model="", unlogged=None, short=None, pick=model_roles.Pick(role, "", effort, tuple(passed)))


def _entry(at: _Point, ask: Ask, login: str | None, lookup: _Lookup,
           sources: Mapping[str, str]) -> tuple[_Point | None, str]:
    """``at`` on the role's entry ``ask`` names, or None and why it cannot be."""
    stray = False
    if not ask.role and (model_roles.family_from(ask.model)
                         or model_roles.short_name(ask.model) and not _server_named(at)):
        to, unread = _meant(at, ask, login, lookup, sources)
        if not to.model:
            return None, (msgs.ROLE_ENTRY_UNREAD.format(unread=model_roles.reasons(unread)) if unread
                          else msgs.ROLE_ENTRY_UNLISTED)
    else:
        to = _named(at, ask, lookup.env, sources)
        stray = not ask.role and _stray(at, ask.model, sources)
    if to.unlogged is None and not stray and (to.provider_id or to.base_url):
        return to, ""
    return None, msgs.ROLE_ENTRY_NO_LOGIN


def _meant(at: _Point, ask: Ask, login: str | None, lookup: _Lookup,
           sources: Mapping[str, str], *, typed: bool = False) -> tuple[_Point, tuple[tuple[str, str], ...]]:
    """`_step` for an ask that names its model by a short name or a family:
    the one it meant when it was asked for (`Ask.found`), as long as its login
    is here, else the newest one on the provider in use, or on ``login`` with
    none in use, else on the other logins (`model_roles._by_login`, which
    reads ``typed``). With no such model the point has none, and the lists that
    js could not read come with it."""
    at = _named(at, changed(ask, model=None), lookup.env, sources)
    at = changed(at, model="", unlogged=None, pick=None, short=None)
    key = ask.model, at.own.provider_id, at.own.base_url
    known = ask.found.get(key)
    if known is not None and known.model:
        if (to := _on_found(at, ask, known, lookup.env, sources)) is not None:
            return to, ()
        known = None
    if known is not None and not lookup.last:
        return at, known.unread
    if model_roles.short_name(ask.model):
        models, left = _short_models(at, at.provider_id or login, [ask.model],
                                     fetch=lookup.fetch and lookup.last and known is None, typed=typed)
        provider_id, _, bare = next(iter(models[ask.model]), "").partition("/")
        at_url = False
    else:
        left = []
        provider_id, _, bare = (model_roles.model_of(ask.model, login) or "").partition("/")
        at_url = _other_url(at) and provider_id == at.provider_id
    found = Found(bare, at.provider_id if at_url else provider_id, at_url, tuple(
        (name, dict(known.unread if known is not None else ()).get(name, why)) for name, why in left))
    if known is None and left and not (lookup.fetch and lookup.last):
        lookup.unread = lookup.unread or lookup.last
    elif bare or key not in ask.found:  # a login that is gone can come back
        ask.found[key] = found
    if not bare:
        paid = set() if typed else model_roles.billed(at.provider_id or login) & _logins.load_logins().keys()
        return at, (*found.unread, *((name, msgs.LOGIN_BILLED.format(name=name)) for name in sorted(paid)))
    return _on_found(at, ask, found, lookup.env, sources) or at, ()


def _on_found(at: _Point, ask: Ask, found: Found, env: Mapping[str, str],
              sources: Mapping[str, str]) -> _Point | None:
    """``at`` on the model ``found`` for ``ask``, wherever the models named
    before it lead now; None when its login is not here."""
    place = next((place for place in (at, at.own) if place.provider_id == found.provider_id and not _other_url(place)), None)
    if found.at_url:
        place = changed(at if at.base_url else at.own, provider_id=found.provider_id)
    if place is not None:
        place = changed(place, model=found.model, roles=at.roles, own=at.own)
    elif not _routed(found.provider_id, env):
        return None
    else:
        model = providers.qualified_model_id(found.provider_id, found.model)
        place = _named(_moved(at, None), Ask(ask.source, model=model, strict=True, beside=ask.beside), env, sources)
    return changed(place, short=model_roles.short_name(ask.model))


def _other_url(at: _Point) -> bool:
    """Whether ``at`` is at a URL that is not its provider's login's, so that
    the login's list says nothing of it."""
    saved = _saved_login(at.provider_id)
    return bool(at.base_url) and (saved is None or saved.provider_base_url != at.base_url)


def _server_named(at: _Point) -> bool:
    """Whether somebody named the server the run is at (PROVIDER, BASE_URL, -u):
    a word then goes to it as it is, for only that server knows its models."""
    return bool(at.own.provider_id or at.own.base_url) or _other_url(at)


def _short_models(at: _Point, here: str | None, names: Sequence[str],
                  *, fetch: bool, typed: bool) -> tuple[dict[str, list[str]], list[tuple[str, str]]]:
    """What each of the short ``names`` can mean at ``at``, the one it means
    first (`model_roles.short_models`), by the lists of the logins and of the
    provider in use, ``here``. And the lists still missing, with why: the one
    in use, and with a name that is on none of the others, each. ``fetch``
    fetches them."""
    lists = model_roles.cached_lists(here)

    def found() -> dict[str, list[str]]:
        return {name: model_roles.short_models(name, lists, here, typed=typed) for name in names}

    models = found()
    missing = sorted({*_logins.load_logins(), *([] if here is None else [here])} - lists.keys()
                     - (set() if typed else model_roles.billed(here)))
    if all(models.values()):
        missing = [provider_id for provider_id in missing if provider_id == here]
    if not fetch or not missing:
        return models, [(provider_id, msgs.LIST_NOT_READ) for provider_id in missing]
    asked, unread = [], []
    for provider_id in missing:
        try:
            asked.append(_logins.login_for_provider(provider_id, None, at.api_key if provider_id == here else None))
        except ValueError as exc:
            unread.append((provider_id, str(exc)))
    read, failed = model_roles.fetch_lists(asked)
    lists |= read
    return found(), unread + failed


def short_names(asks: Iterable[Ask], names: Sequence[str]) -> dict[str, list[str]]:
    """The `provider/model`s each of the short ``names`` can mean for a run
    on ``asks``, in the order js takes them. Lists not cached are fetched."""
    at = _fold(tuple(asks), _Lookup(os.environ))[0]
    if _server_named(at):
        return {name: [providers.qualified_model_id(at.provider_id, name)] for name in names}
    return _short_models(at, at.provider_id, names, fetch=True, typed=True)[0]


def _stray(at: _Point, model: str, sources: Mapping[str, str]) -> bool:
    """Whether a role's entry ``model`` starts with the name of a login that
    is not here. With PROVIDER or BASE_URL set it is that server's own id."""
    return ("/" in model and providers.parse_model_prefix(model)[0] is None and not at.pinned
            and sources.get("BASE_URL") not in (CONFIG, ENV, FLAG, SET, TYPED))


def _routed(provider_id: str | None, env: Mapping[str, str]) -> bool:
    """Whether a model id led by ``provider_id`` goes there without a general key."""
    return _saved_login(provider_id) is not None or has_prefix_env_key(providers.get_provider(provider_id), env)


def _first_login(models: Sequence[str], env: Mapping[str, str]) -> str | None:
    """The first provider with a login that one of ``models`` names, but for
    those where no role goes by itself (`model_roles.billed`)."""
    paid = model_roles.billed(None)
    for model in models:
        named = None if model_roles.family_from(model) else providers.parse_model_prefix(model)[0]
        if named not in paid and _routed(named, env):
            return named
    return None


def _named(at: _Point, ask: Ask, env: Mapping[str, str], sources: Mapping[str, str]) -> _Point:
    """`_step` for an ask that names a model, or none: its provider, then its
    URL and key, then its model, whose prefix can name another provider still."""
    if ask.stand_in:
        at = changed(at, stand_in=ask.stand_in)
    provider_id = providers.normalize_provider_id(ask.provider_id)
    if provider_id is not None:
        if provider_id != at.provider_id:
            at = _moved(at, provider_id)
        named, bare = providers.parse_model_prefix(at.model)
        at = changed(at, model=bare if named == provider_id else at.model, unlogged=None, pinned=at.pinned or ask.pins)
        if ask.source != RESUME:  # a stamp says where the chat was, as a model id would
            at = changed(at, chosen=True, general=None)
    if ask.base_url:
        # A key asked for together with another URL is that endpoint's, and no
        # login's or environment's key takes its place. A key typed before the
        # first URL typed is that URL's.
        paired = sources.get("API_KEY") == ask.source != sources.get("BASE_URL")
        stays = not at.api_key or at.base_url in (None, ask.base_url) or paired
        at = changed(at, base_url=ask.base_url, api_key=at.api_key if stays else at.stand_in, chosen=True)
    if ask.api_key:
        at = changed(at, api_key=ask.api_key, general=None if at.chosen else ask.api_key)
    if ask.headers:
        at = changed(at, headers=dict(ask.headers))
    if at.base_url:
        at = changed(at, general=None)
    if not ask.model:
        return at
    named, bare = (None, None) if ask.whole else providers.parse_model_prefix(ask.model)
    at = changed(at, model=ask.model, unlogged=None, pick=None, short=None)
    if named is None:
        return at
    if named == at.provider_id:
        return changed(at, model=bare)
    general = None if ask.beside else at.general
    if (_saved_login(named) is not None or general
            or ((ask.strict or not at.pinned) and has_prefix_env_key(providers.get_provider(named), env))):
        return _moved(at, named, model=bare, api_key=general)
    if not ask.strict and (at.pinned or ask.here) and (at.provider_id or at.base_url):
        return at
    return changed(at, unlogged=named)


def resolve(asks: Iterable[Ask], env: Mapping[str, str] | None = None, *, fetch: bool = False) -> ModelRoute:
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
    - A short name goes as it is to a server somebody named (`_server_named`),
      else to the newest model it means (`_meant`), or the route is one
      `require` refuses. ``fetch``: a model list it needs that is not cached is
      asked for, which can take seconds. Where a model is named to run on it,
      that is right; what only shows a route, or runs on the REPL's loop,
      leaves it out and has `ModelRoute.unread`.
    - A role goes through its entries in order (`_step`), each read as a model
      id asked for there, and stops at the first that is not `unlogged`.
    - The provider's login, then its environment and defaults, fill in the
      URL, key and headers nobody asked for.
    """
    asks = tuple(asks)
    at, sources = _fold(asks, lookup := _Lookup(os.environ if env is None else env, fetch))
    if at.unlogged is not None or (at.pick is not None and not at.pick.entry):
        # The model id goes on as it was asked for, with no provider.
        return ModelRoute(at.model, None, at.base_url, at.api_key, at.headers, unlogged=at.unlogged, sources=sources,
                          pick=at.pick, unread=lookup.unread, asks=asks)
    return ModelRoute(at.model, at.provider_id, *_filled(at, lookup.env), sources=sources, pick=at.pick, short=at.short,
                      unread=lookup.unread, asks=asks)


def _fold(asks: Sequence[Ask], lookup: _Lookup) -> tuple[_Point, dict[str, str]]:
    """Where ``asks`` lead to, and which `Ask.source` decided each of FIELDS."""
    at = _Point(own=_Point())
    sources: dict[str, str] = {}
    last = max((index for index, ask in enumerate(asks) if ask.model), default=0)
    for index, ask in enumerate(asks):
        lookup.last = index == last
        if ask.source != RESUME:  # a stamp says where the chat was, as a model id would
            at = changed(at, own=_named(at.own, changed(ask, model=None), lookup.env, sources))
        before, at = at, _step(at, ask, lookup, sources)
        for key, name in FIELDS.items():
            value = getattr(at, name)
            if not value or (key == "API_KEY" and not ask.api_key and value != before.api_key):
                sources.pop(key, None)
            elif getattr(ask, name) or value != getattr(before, name):
                sources[key] = ask.source
    return at, sources


def _filled(at: _Point, env: Mapping[str, str]) -> tuple[str | None, str | None, dict[str, str]]:
    """The URL, key and headers of ``at``, those nobody asked for from the
    provider's login, then its environment and defaults."""
    base_url, api_key, headers = at.base_url, at.api_key, at.headers
    if (saved := _saved_login(at.provider_id)) is not None:
        base_url = base_url or saved.provider_base_url
        api_key = api_key or saved.provider_api_key
        headers = headers or dict(saved.provider_headers)
    if (provider := providers.get_provider(at.provider_id)) is not None:
        base_url = providers.provider_base_url(provider, base_url, env)
        api_key = providers.provider_api_key(provider, api_key, env)
    return base_url, api_key, headers


def shown_model(route: Any, model: str, provider_id: str | None = None) -> str:
    """``model``, which ``route`` (a route or a Config) runs on, as js says it:
    as it is, or with its provider after the short name it was asked for by."""
    pick = getattr(route, "pick", None)
    name = getattr(route, "short", None) or (model_roles.short_name(pick.role) if pick is not None else None)
    if name is None:
        return model
    return msgs.SHORT_NAME_MODEL.words(name=name, model=providers.qualified_model_id(provider_id, model))


def require(route: ModelRoute) -> ModelRoute:
    """``route``, or `ProviderNotLoggedInError` naming the provider it lacks a
    login for, or saying why its role has no model."""
    if route.unlogged is not None:
        raise ProviderNotLoggedInError(not_logged_in_message(route.unlogged))
    if route.pick is not None and not route.pick.entry:
        raise ProviderNotLoggedInError(route.pick.refusal())
    return route


def after_failure(asks: Iterable[Ask], pick: model_roles.Pick | None, error: BaseException) -> ModelRoute | None:
    """The route ``asks`` lead to once the entry ``pick`` runs on failed for
    good with ``error``. None when the model was named itself, when no other
    model could answer the request (`failures.STOP`), or when its role has no
    entry left; the role then starts at its main model again. An entry on a
    limited login (`model_roles.limited`) is passed over. The next entry can
    wait for a login's model list, so this runs off the REPL's loop."""
    from . import failures, provider_errors

    verdict = provider_errors.verdict(provider_errors.judged(error))
    if pick is None or not pick.entry or verdict is not None and verdict.answer == failures.STOP:
        return None
    model_roles.fail(pick, error)
    while (route := resolve(asks, fetch=True)).pick is not None and route.pick.entry:
        limited = model_roles.limited
        login = failures.subscription(route.provider_id, route.base_url, route.model) if limited else None
        if login not in limited:
            return route
        model_roles.pass_over(route.pick, msgs.ROLE_ENTRY_SAME_LOGIN.format(login=login[0]))
    model_roles.forget(pick.role)
    return None


def asks_of(cfg: Any) -> tuple[Ask, ...]:
    """The asks ``cfg``'s route came from, with the roles its settings have
    now; for a Config put on a settled route, that route as one ask."""
    roles = model_roles.table(getattr(cfg, "settings", None))
    asks = getattr(cfg, "asks", ())
    if asks:
        return (changed(asks[0], roles=roles), *asks[1:])
    headers = getattr(cfg, "provider_headers", None)
    return (Ask(GIVEN, model=cfg.model, provider_id=getattr(cfg, "provider_id", None),
                base_url=getattr(cfg, "provider_base_url", None), api_key=getattr(cfg, "provider_api_key", None),
                headers=dict(headers) if headers else None, whole=True, pins=False,
                roles=roles),)


def whole_model(cfg: Any) -> bool:
    """Whether ``cfg.model`` was given as its endpoint's own id (`Ask.whole`):
    by a -u URL, a resumed session or the picker."""
    named = [ask for ask in getattr(cfg, "asks", ()) if ask.model]
    return bool(named) and named[-1].whole
