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
from urllib.parse import urlsplit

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
# The settings that make up a route, and the `Ask` field of each.
FIELDS = {"MODEL": "model", "PROVIDER": "provider_id", "BASE_URL": "base_url", "API_KEY": "api_key"}
# What goes with one of them when it is taken back.
FOLLOWS = {"provider_id": ("base_url", "api_key"), "base_url": ("api_key",)}
# Where a request goes: a provider id, and the URL asked for when that is not
# the provider's own. _NOWHERE is where the asks start.
_Address = tuple[str | None, str | None]
_NOWHERE: _Address = (None, None)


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
    with one. ``apart``: a request that is not the chat's (`js generate`): read
    from where the asks lead but for the models they name. ``beside``: a
    request beside the chat's own (a role's, the compaction summary's), which
    gets the login's key, not the general one (`_Point.general`).
    ``key_at`` is the address ``api_key`` was given for (`key_kept`): the asks
    before this one can lead elsewhere once a role, a file or a /set changes.
    ``key_bound``: a PROVIDER or BASE_URL was set there or below.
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
    key_at: _Address | None = None
    key_bound: bool = False
    headers: dict[str, str] | None = None
    whole: bool = False
    pins: bool = True
    here: bool = False
    strict: bool = False
    apart: bool = False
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
    custom_responses transport on the openai SDK; ``chat_completions`` is the
    openai SDK without it, which is also every run with no provider.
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
    anthropic: bool
    responses: bool
    chat_completions: bool
    reasoning_content: bool
    deepseek: bool
    minimax: bool


def resolve_wire(provider_id: str | None, *, base_url: str | None = None, model_id: str = "") -> Wire:
    """The `Wire` requests to ``model_id`` on ``provider_id`` at ``base_url``
    go out on. Only ``reasoning_content`` and ``deepseek`` read ``base_url``,
    and only ``deepseek`` reads ``model_id``."""
    provider = providers.get_provider(provider_id)
    canonical_id = None if provider_id is None else providers.normalize_provider_id(provider_id) or provider_id
    transport = provider.transport if provider is not None else None
    sdk = "openai" if provider_id is None else (provider and provider.effective_sdk_provider_id) or canonical_id
    responses = sdk == "openai" and transport == "custom_responses"
    # A login that is another key to a known provider behaves as that provider.
    kinds = sdk, provider.kind_id if provider is not None else canonical_id
    operator_endpoint = provider is not None and (provider.local or not provider.established)
    return Wire(
        provider=provider,
        provider_id=canonical_id,
        sdk=sdk,
        transport=transport,
        name="responses" if responses else sdk,
        anthropic="anthropic" in kinds,
        responses=responses,
        chat_completions=sdk == "openai" and not responses,
        reasoning_content=(operator_endpoint or transport == "custom_openai"
                           or providers.is_custom_base_url(provider, base_url)),
        # Whether the ENDPOINT takes DeepSeek's extras, which is not whether the
        # model is a DeepSeek model: `nvidia/deepseek-ai/deepseek-v4-pro-0813`
        # is one hosted elsewhere, and DeepSeek's private extras there are a 400.
        # With no provider the model id and DeepSeek's own address are the only signals there are.
        deepseek="deepseek" in kinds or (provider_id is None and (
            "deepseek" in model_id.lower() or urlsplit(base_url or "").hostname == "api.deepseek.com")),
        minimax=kinds[1] == "minimax",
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
    """The saved login ``provider_id`` names, with the key its link reads, or None."""
    return _logins.load_logins().get(providers.normalize_provider_id(provider_id)) if provider_id else None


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
    """Where the asks read so far lead, before the login fills in. ``base_url``
    is None at the provider's own URL, asked for or not. ``pinned``: the
    PROVIDER setting chose the provider. ``keys`` holds each key asked for, and
    who asked, under the address it was asked for at; one asked for nowhere
    is the first address's. ``own`` is where the asks lead but for the models
    they name: a default model that changes does not move it. ``server`` is
    the address the last PROVIDER or BASE_URL set led to. ``follows``: nobody
    set PROVIDER or BASE_URL (`sets_server`), so that a key is general and goes
    along with each model named: ``general``, None once the picker has chosen a
    provider. ``keys`` then holds the one in use alone. ``through``: the
    provider was named together with this URL, so its login's key goes there;
    ``formed``: the URL was given in the -u form; ``loose``: the settings' key
    while they set no PROVIDER or BASE_URL, which a -u URL without one takes."""

    model: str = ""
    provider_id: str | None = None
    base_url: str | None = None
    keys: Mapping[_Address, tuple[str, str]] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    pinned: bool = False
    stand_in: str = endpoint_uri.DUMMY_KEY
    unlogged: str | None = None
    roles: Mapping[str, Any] | None = None
    pick: model_roles.Pick | None = None
    short: str | None = None
    own: _Point | None = None
    server: _Address | None = None
    through: bool = False
    formed: bool = False
    follows: bool = False
    general: tuple[str, str] | None = None
    loose: tuple[str, str] | None = None

    @property
    def address(self) -> _Address:
        return self.provider_id, self.base_url and self.base_url.rstrip("/")

    @property
    def api_key(self) -> str | None:
        return self.keys.get(self.address, (None, ""))[0]


def changed[Value: (Ask, _Point)](value: Value, **fields: Any) -> Value:
    """`dataclasses.replace`, which takes eight times as long: a route takes some
    twenty of these, and the status bar asks for it once a second."""
    copy = object.__new__(type(value))
    object.__setattr__(copy, "__dict__", value.__dict__ | fields)
    return copy


def _claimed(at: _Point) -> _Point:
    """``at`` with the key that waited for an address, at the one it has."""
    if at.address == _NOWHERE or _NOWHERE not in at.keys:
        return at
    # `keys` is in the order they were asked for: of two for one address the later counts.
    return changed(at, keys={at.address if address == _NOWHERE else address: key for address, key in at.keys.items()})


def _moved(at: _Point, provider_id: str | None, base_url: str | None = None) -> _Point:
    """``at`` at another address: the key and headers stay behind."""
    at = changed(at, provider_id=provider_id, base_url=base_url, headers={}, short=None, through=False)
    return changed(at, keys={}) if at.follows else _claimed(at)


def _elsewhere(provider_id: str | None, base_url: str, env: Mapping[str, str]) -> str | None:
    """``base_url``, or None when it is ``provider_id``'s own URL."""
    provider, saved = providers.get_provider(provider_id), _saved_login(provider_id)
    own = (saved and saved.provider_base_url) or (provider and providers.provider_base_url(provider, None, env))
    return None if own and providers.same_url(own, base_url) else base_url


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


def _step(at: _Point, ask: Ask, lookup: _Lookup) -> _Point:
    """``at`` with ``ask`` applied, a role by its first entry that leads to a
    provider here and has not failed."""
    env = lookup.env
    if ask.apart:
        keys = {at.own.address: at.general} if at.general else {} if at.follows else at.keys
        at = changed(at.own, keys=keys, general=at.general, roles=at.roles, own=at.own)
    if ask.roles is not None:
        at = changed(at, roles=ask.roles)
    role = ask.role or (None if ask.whole else model_roles.role_name(ask.model, at.roles))
    if role is None:
        if ask.whole or model_roles.short_name(ask.model) is None or _server_named(at):
            return _named(at, ask, env)
        to, unread = _meant(at, ask, None, lookup, typed=ask.source in _BY_HAND)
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
    begin = _placed(at, ask, env)
    ask = changed(ask, provider_id=None, base_url=None, api_key=None, headers=None, stand_in=None, here=False)
    ways += [(entry, changed(ask, model=entry)) for entry in models if entry != lead]
    effort, passed = written.effort if written is not None else None, []
    for entry, asked in ways:
        why = model_roles.why_failed(role, entry)
        # A key asked for with a role is its first entry's here, also once that has failed.
        if why is None or _NOWHERE in begin.keys and not begin.follows:
            to, missing = _entry(at if asked.role else begin, asked, login, lookup)
            if to is not None and why is None:
                if lead and entry != lead and providers.qualified_model_id(to.provider_id, to.model) == lead:
                    continue
                return changed(to, pick=model_roles.Pick(role, entry, effort, tuple(passed)))
            if to is not None:
                begin = changed(begin, keys=to.keys)
            why = why or missing
        passed.append((entry, why))
    at = begin
    if not passed and role == model_roles.DEFAULT and (provider := providers.get_provider(at.provider_id)) is not None:
        # PROVIDER with its own model variable (OLLAMA_MODEL) names a model too.
        model = providers.first_env(provider.model_env, env)
        if model:
            return changed(_claimed(at), model=model, unlogged=None, pick=None, short=None)
    return changed(at, model="", unlogged=None, short=None, pick=model_roles.Pick(role, "", effort, tuple(passed)))


def _entry(at: _Point, ask: Ask, login: str | None, lookup: _Lookup) -> tuple[_Point | None, str]:
    """``at`` on the role's entry ``ask`` names, or None and why it cannot be."""
    stray = False
    if not ask.role and (model_roles.family_from(ask.model)
                         or model_roles.short_name(ask.model) and not _server_named(at)):
        to, unread = _meant(at, ask, login, lookup)
        if not to.model:
            return None, (msgs.ROLE_ENTRY_UNREAD.format(unread=model_roles.reasons(unread)) if unread
                          else msgs.ROLE_ENTRY_UNLISTED)
    else:
        to = _named(at, ask, lookup.env)
        # With PROVIDER or BASE_URL set, a name no login here has is that server's own id.
        stray = (not ask.role and "/" in ask.model and providers.parse_model_prefix(ask.model)[0] is None
                 and not (at.pinned or at.base_url))
    if to.unlogged is None and not stray and (to.provider_id or to.base_url):
        return to, ""
    return None, msgs.ROLE_ENTRY_NO_LOGIN


def _meant(at: _Point, ask: Ask, login: str | None, lookup: _Lookup, *,
           typed: bool = False) -> tuple[_Point, tuple[tuple[str, str], ...]]:
    """`_step` for an ask that names its model by a short name or a family:
    the one it meant when it was asked for (`Ask.found`), as long as its login
    is here, else the newest one on the provider in use, or on ``login`` with
    none in use, else on the other logins (`model_roles._by_login`, which
    reads ``typed``). With no such model the point has none, and the lists that
    js could not read come with it."""
    at = changed(_placed(at, ask, lookup.env), model="", unlogged=None, pick=None, short=None)
    key = ask.model, at.own.provider_id, at.own.base_url
    known = ask.found.get(key)
    if known is not None and known.model:
        if (to := _on_found(at, ask, known, lookup.env)) is not None:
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
        at_url = bool(at.base_url) and provider_id == at.provider_id
    found = Found(bare, at.provider_id if at_url else provider_id, at_url, tuple(
        (name, dict(known.unread if known is not None else ()).get(name, why)) for name, why in left))
    if known is None and left and not (lookup.fetch and lookup.last):
        lookup.unread = lookup.unread or lookup.last
    elif bare or key not in ask.found:  # a login that is gone can come back
        ask.found[key] = found
    if not bare:
        paid = set() if typed else model_roles.billed(at.provider_id or login) & _logins.load_logins().keys()
        return at, (*found.unread, *((name, msgs.LOGIN_BILLED.format(name=name)) for name in sorted(paid)))
    return _on_found(at, ask, found, lookup.env) or at, ()


def _on_found(at: _Point, ask: Ask, found: Found, env: Mapping[str, str]) -> _Point | None:
    """``at`` on the model ``found`` for ``ask``, wherever the models named
    before it lead now; None when its login is not here."""
    place = next((place for place in (at, at.own) if place.provider_id == found.provider_id and not place.base_url), None)
    if found.at_url:
        place = at if at.base_url else at.own
        if place.provider_id != found.provider_id:
            place = _moved(place, found.provider_id, place.base_url)
    if place is not None:
        place = changed(place, model=found.model, keys=at.keys, roles=at.roles, own=at.own, server=at.server)
    elif not _routed(found.provider_id, env):
        return None
    else:
        model = providers.qualified_model_id(found.provider_id, found.model)
        place = _named(_moved(at, None), Ask(ask.source, model=model, strict=True, beside=ask.beside), env)
    return _claimed(changed(place, short=model_roles.short_name(ask.model)))


def _server_named(at: _Point) -> bool:
    """Whether somebody named the server the run is at (PROVIDER, BASE_URL, -u):
    a word then goes to it as it is, for only that server knows its models."""
    return bool(at.own.provider_id or at.own.base_url or at.base_url)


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


def _routed(provider_id: str | None, env: Mapping[str, str]) -> bool:
    """Whether a model id led by ``provider_id`` goes there with no key asked for."""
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


def _placed(at: _Point, ask: Ask, env: Mapping[str, str]) -> _Point:
    """``at`` at the provider and URL ``ask`` names, with its key and headers.
    A key in the settings is for the server they set by PROVIDER or BASE_URL,
    whatever their model; where they set none, one that comes with a model
    waits at _NOWHERE for the address the model leads to. One for a model whose
    provider lacked a login is that provider's, and takes the route there."""
    if ask.stand_in:
        at = changed(at, stand_in=ask.stand_in)
    provider_id = providers.normalize_provider_id(ask.provider_id) or at.provider_id
    base_url = _elsewhere(provider_id, ask.base_url, env) if ask.base_url else None
    if provider_id != at.provider_id or (ask.base_url and base_url != at.base_url):
        at = _moved(at, provider_id, base_url)
    if ask.provider_id:
        named, bare = providers.parse_model_prefix(at.model)
        at = changed(at, model=bare if named == provider_id else at.model, unlogged=None, pinned=at.pinned or ask.pins)
    if ask.base_url:
        formed = ask.whole and ask.source in (ENV, FLAG)
        at = changed(at, formed=formed, through=at.through or bool(ask.provider_id) and not formed)
    if sets_server(ask):
        if at.loose and at.formed and not ask.api_key:
            keys = {address: key for address, key in at.keys.items() if key is not at.loose}
            at = changed(at, keys=keys | {at.address: at.loose})
        at = changed(at, server=at.address, loose=None)
    if ask.api_key:
        address = at.address
        if not at.follows:
            if ask.source in (CONFIG, ENV, FLAG) and not ask.apart:
                address = at.server or (_NOWHERE if ask.model else address)
            address = ask.key_at or address
        if at.unlogged and not at.follows and not ask.model and address in (_NOWHERE, (at.unlogged, None)):
            at = changed(_moved(at, at.unlogged), model=providers.parse_model_prefix(at.model)[1], unlogged=None)
            address = at.address
        keys = dict(at.keys)
        keys.pop(address, None)
        key = ask.api_key, ask.source
        if ask.source in (CONFIG, ENV, FLAG) and not ask.apart:
            at = changed(at, loose=None if at.server or ask.key_bound else key)
        at = changed(at, keys=keys | {address: key}, general=key if at.follows and at.own.address == _NOWHERE else None)
    return changed(at, headers=dict(ask.headers)) if ask.headers else at


def _named(at: _Point, ask: Ask, env: Mapping[str, str]) -> _Point:
    """`_step` for an ask that names a model, or none: where it is placed,
    then its model, whose prefix can name another provider still."""
    at = _placed(at, ask, env)
    if not ask.model:
        return at
    named, bare = (None, None) if ask.whole else providers.parse_model_prefix(ask.model)
    at = changed(at, model=ask.model, unlogged=None, pick=None, short=None)
    if named is not None and named == at.provider_id:
        at = changed(at, model=bare)
    elif named is not None:
        general = None if ask.beside else at.general
        if (_saved_login(named) is not None or general or (named, None) in at.keys
                or (_NOWHERE in at.keys and not (at.pinned or at.base_url))
                or ((ask.strict or not at.pinned) and has_prefix_env_key(providers.get_provider(named), env))):
            at = changed(_moved(at, named), model=bare)
            if general:
                at = changed(at, keys={at.address: general})
        elif ask.strict or not (at.pinned or ask.here) or not (at.provider_id or at.base_url):
            at = changed(at, unlogged=named)
    return _claimed(at)


def resolve(asks: Iterable[Ask], env: Mapping[str, str] | None = None, *, fetch: bool = False) -> ModelRoute:
    """The route ``asks`` lead to, read in order, each from where the ones
    before it lead.

    - With no PROVIDER and no BASE_URL set, a key is general: it goes along
      with each model named, in place of its login's.
    - With one of them set, a key is for the address in use once its ask is
      read, and goes to no other; back at that address, it counts again. One
      asked for before any address is the first one's.
    - A `provider/model` id moves to that provider when it has a login, when
      a key was asked for it, or, with no PROVIDER set, when its own
      environment key may route it. Otherwise, with PROVIDER set, it goes
      whole to the provider in use, as a gateway's own id, unless the ask says
      otherwise (`Ask.here`, `strict`); or the route is `ModelRoute.unlogged`.
    - A short name goes as it is to a server somebody named (`_server_named`),
      else to the newest model it means (`_meant`). ``fetch``: a model list it
      needs that is not cached is asked for, which can take seconds. What only
      shows a route, or runs on the REPL's loop, leaves it out and has
      `ModelRoute.unread`.
    """
    asks = tuple(asks)
    at, sources = _fold(asks, lookup := _Lookup(os.environ if env is None else env, fetch))
    if at.unlogged is not None or (at.pick is not None and not at.pick.entry):
        # The model id goes on as it was asked for, with no provider.
        return ModelRoute(at.model, None, at.base_url, at.api_key, at.headers, unlogged=at.unlogged, sources=sources,
                          pick=at.pick, unread=lookup.unread, asks=asks)
    return ModelRoute(at.model, at.provider_id, *_filled(at, lookup.env), sources=sources, pick=at.pick, short=at.short,
                      unread=lookup.unread, asks=asks)


def sets_server(ask: Ask) -> bool:
    """Whether ``ask`` is the PROVIDER or BASE_URL setting's."""
    return bool(ask.provider_id or ask.base_url) and ask.source not in (RESUME, PICK) and not ask.apart


def _merged(asks: Sequence[Ask]) -> tuple[Ask, ...]:
    """``asks`` with those of the settings as one: the last model, and the last key."""
    given, rest = of_settings(asks)
    key = next((ask.api_key for ask in reversed(given) if ask.api_key), None)
    return (changed(settings_model(given), api_key=key, roles=given[0].roles, stand_in=given[0].stand_in), *rest)


def _fold(asks: Sequence[Ask], lookup: _Lookup, *, follows: bool = True) -> tuple[_Point, dict[str, str]]:
    """Where ``asks`` lead to, and which `Ask.source` decided each of FIELDS.
    ``follows`` False reads each key as one for the address it was asked for at."""
    if follows := follows and not any(map(sets_server, of_settings(asks)[0])):
        asks = _merged(asks)
        if asks[-1].apart:  # what the picker chose is the chat's own
            asks = [ask for ask in asks if ask.source != PICK]
    at = _Point(own=_Point(), follows=follows)
    sources: dict[str, str] = {}
    typed = None  # the provider of the last /set PROVIDER
    last = max((index for index, ask in enumerate(asks) if ask.model), default=0)
    for index, ask in enumerate(asks):
        lookup.last = index == last
        general = at.general
        if sets_server(ask):
            at = changed(at, follows=False, general=None)
        # A stamp says where the chat was, as a model id would.
        if (ask.provider_id or ask.base_url or ask.headers or ask.stand_in) and ask.source != RESUME and not ask.apart:
            at = changed(at, own=_named(at.own, changed(ask, model=None, api_key=None), lookup.env))
            if at.own.address != _NOWHERE:
                at = changed(at, general=None)
        before, at = at, _step(at, ask, lookup)
        if ask.source == SET and ask.provider_id:
            typed = at.provider_id
        elif ask.source == SET and ask.base_url:
            # A general key goes along to the first URL typed, and so does one typed before it.
            key = before.keys.get(before.address)
            if key and (general or key[1] == SET != sources.get("BASE_URL")):
                keys = {address: held for address, held in at.keys.items() if address != before.address}
                at = changed(at, keys=keys | {at.address: key})
            at = changed(at, through=typed is not None and typed == at.provider_id)
        if at.address != _NOWHERE and _NOWHERE in at.keys:  # the model it came with is nowhere here
            at = changed(at, keys={address: key for address, key in at.keys.items() if address != _NOWHERE})
        for key, name in FIELDS.items():
            value = getattr(at, name)
            if not value:
                sources.pop(key, None)
            elif name == "api_key":
                sources[key] = at.keys[at.address][1]
            elif getattr(ask, name) or value != getattr(before, name):
                sources[key] = ask.source
    return at, sources


def key_kept(asks: Sequence[Ask], roles: Mapping[str, Any], *, fetch: bool = False) -> Ask:
    """The last of ``asks`` with the address its key is for now, under the
    MODEL_ROLES table ``roles``. ``fetch`` as in `resolve`."""
    mark = "\0"  # another ask may hold the same key
    marked = [*asks[:-1], changed(asks[-1], api_key=mark), Ask(CONFIG, model=None if any(
        ask.model for ask in asks) else model_roles.DEFAULT)]
    marked[0] = changed(marked[0], roles=roles)
    keys = _fold(marked, _Lookup(os.environ, fetch), follows=False)[0].keys
    return changed(asks[-1], key_at=next((at for at, (key, _) in keys.items() if key == mark and at != _NOWHERE), None))


def _filled(at: _Point, env: Mapping[str, str]) -> tuple[str | None, str | None, dict[str, str]]:
    """The URL, key and headers of ``at``, those nobody asked for from the
    provider's login, then its environment and defaults. The login's key and
    headers go to the login's server or to the URL named together with the
    provider, and an environment key also to the server the environment gives
    that provider. Where one stayed behind, `Ask.stand_in` takes its place, as
    at a -u URL named without a key: with none the SDK would look for one itself."""
    provider, saved = providers.get_provider(at.provider_id), _saved_login(at.provider_id)
    base_url, api_key, headers = at.base_url, at.api_key, at.headers
    if base_url is None and saved is not None:
        base_url = saved.provider_base_url
    if provider is not None:
        base_url = providers.provider_base_url(provider, base_url, env)
    left = bool(at.base_url and (at.keys or at.formed))
    if saved is not None and (saved.provider_api_key or saved.provider_headers):
        if at.through or providers.at_home(provider, base_url, saved.provider_base_url):
            api_key, headers = api_key or saved.provider_api_key, headers or dict(saved.provider_headers)
        else:
            left = True
    if not api_key and provider is not None and (key := providers.first_env(provider.api_key_env, env)):
        if at.through or providers.at_home(provider, base_url, providers.first_env(provider.base_url_env, env)):
            api_key = key
        else:
            left = True
    return base_url, api_key or (at.stand_in if left else provider and provider.default_api_key), headers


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
    from . import failures, prompt_limit, provider_errors

    verdict = provider_errors.verdict(provider_errors.judged(error))
    stop = isinstance(error, prompt_limit.PromptOverLimitError) or verdict is not None and verdict.answer == failures.STOP
    if pick is None or not pick.entry or stop:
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


def without(asks: Iterable[Ask], name: str) -> list[Ask]:
    """``asks`` with nothing asked of the field ``name``, nor of what was
    asked with it: a provider's URL and key, a URL's key."""
    left, gone = [], False
    for ask in asks:
        gone = bool(getattr(ask, name)) or gone and not ask.provider_id
        left.append(changed(ask, **dict.fromkeys((name, *FOLLOWS.get(name, ())))) if gone else ask)
    return left


def of_settings(asks: Sequence[Ask]) -> tuple[tuple[Ask, ...], tuple[Ask, ...]]:
    """``asks`` as what the settings a run started with ask, and the rest."""
    end = next((index for index, ask in enumerate(asks) if index and ask.source not in (CONFIG, ENV, FLAG)), len(asks))
    return tuple(asks[:end]), tuple(asks[end:])


def settings_model(asks: Sequence[Ask]) -> Ask:
    """The one of ``asks`` that names the model the settings do."""
    head, _rest = of_settings(asks)
    return next((ask for ask in reversed(head) if ask.model), head[0])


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
