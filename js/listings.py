"""The `--list-*` printers: sessions, agents, providers, logins and models, as text or JSON."""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import operator
import re
import sys
from collections.abc import Callable, Iterator
from dataclasses import asdict

from . import (
    logins,
    messages as msgs,
    model_metadata,
    model_roles,
    paranoid,
    providers,
    routing,
)
from .config import (
    Config,
)


def run(args: argparse.Namespace, config: Callable[[], Config]) -> int:
    """The listing `args` names. `config()` is the run's Config."""
    if args.list_agents is not None:
        from . import agents_cli

        return agents_cli.print_list(args.list_agents, config, as_json=args.json)
    if args.list_providers:
        return print_json(providers_json())
    if args.list_logins:
        return print_json(logins_json())
    return run_list_models(args.list_models, args.json, config)


def run_list_sessions(args: argparse.Namespace) -> int:
    """`js --list-sessions --json`. It names no session and runs nothing, so a
    prompt, session, agent or other mode beside it exits 2."""
    ambiguous = any(
        (
            args.prompt is not None,
            args.session is not None,
            args.session_key is not None,
            args.agent is not None,
            args.commit,
            args.compact is not None,
            args.bench is not None,
            args.target is not None,
        )
    )
    if ambiguous:
        msgs.warn(msgs.LIST_EXCLUSIVE)
        return 2
    return print_session_list()


def print_session_list() -> int:
    """Every session as one JSON array, newest file first."""
    from . import session_cli

    sys.stdout.write(session_cli.catalog())
    return 0


def run_list_models(words: str, as_json: bool, config: Callable[[], Config]) -> int:
    """`js --list-models [TERM...]`. The listing covers every saved login and the
    provider of `config()`, the run's Config. The words keep only the lines
    that match them all (`search_models`), and it exits 1 when none does. `names`
    alone lists the short names instead. A failure prints as an error, a JSON
    object ``as_json``, and exits 1."""
    term = words.strip() or None
    if term == "names":
        try:
            asks = routing.asks_of(config())
        except Exception:  # noqa: BLE001 - with no settled run a name still means what the logins have
            asks = ()
        return _names(asks, as_json=as_json)
    try:
        try:
            cfg = config()
        except Exception:  # noqa: BLE001 - a search with no settled run still searches the logins
            if term is None:
                raise
            cfg = None
        if term is not None and as_json:
            found, skipped = search_models(term, cfg)
            print_json({"models": found})
            return _no_match(term, found, skipped)
        return print_json(models_json(cfg)) if as_json else print_model_list(term, cfg)
    except Exception as e:  # noqa: BLE001
        refused = isinstance(e, PriceFilterError)
        error = str(e) if refused else f"{type(e).__name__}: {e}"
        if as_json:
            print_json({"error": error})
        else:
            msgs.warn(msgs.FAILED, error=error)
        return 2 if refused else 1


def _models_cached_or_live(provider_id: str, cfg: Config | None) -> list[str]:
    """Models for one provider, cache first (offline-friendly, fast), live on
    miss; a saved login's live list is cached."""
    cached = logins.load_model_cache().get(provider_id)
    if cached is not None:
        return cached
    here = cfg is not None and provider_id == cfg.provider_id
    login = logins.login_for_provider(provider_id, *((cfg.provider_base_url, cfg.provider_api_key) if here else (None, None)))
    found, metadata = logins.test_login_with_metadata(login)
    if provider_id in logins.load_logins():
        # Kept for what reads the lists offline: the model roles, `--verify`, the pickers.
        with contextlib.suppress(OSError, RuntimeError):
            logins.cache_models(provider_id, found, metadata)
    return found


def _listed_provider_ids(term: str | None, cfg: Config | None) -> list[str]:
    """Which providers `js --list-models` covers: every provider the operator has
    a stake in — saved logins plus the active provider — and the provider a
    search term names, if it names one (`opencode-go`, or `^opencode-go/` as a
    line starts)."""
    ids = set(logins.load_logins())
    if cfg is not None and cfg.provider_id:
        ids.add(cfg.provider_id)
    if term:
        known = {provider_id.lower(): provider_id for provider_id in providers.known_provider_ids()}
        for word in term.split():
            if (named := known.get(word.removeprefix("^").partition("/")[0].lower())) is not None:
                ids.add(providers.normalize_provider_id(named))
    return sorted(ids)


def _line_matches(words: list[str], line: str) -> bool:
    """Whether a `js --list-models` line matches every search word, the way
    `grep -i` would: a word matches anywhere in the line, a leading `^`
    anchors it to the line's start, and `*`, `?` and `[...]` glob."""
    line = line.casefold()
    return all(fnmatch.fnmatchcase(line, ("" if word.startswith("^") else "*") + word.removeprefix("^").casefold() + "*")
               for word in words)


class PriceFilterError(ValueError):
    """A search word that starts like a price filter (`<`, `>`) but is not one."""


_PRICE_FILTER = r"(<=|>=|<|>)\$?(\d+(?:\.\d*)?|\.\d+)"
_COMPARE = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge}
PriceFilter = Callable[[float], bool]


def _split_price_filters(words: list[str]) -> tuple[list[str], list[PriceFilter]]:
    """The search words that match text, and the price filters among them:
    `<1.00`, `<=0.5`, `>5`, `>=5` (a `$` before the number is allowed). A
    word starting with `<` or `>` that is not one is refused."""
    text: list[str] = []
    filters: list[PriceFilter] = []
    for word in words:
        if not word.startswith(("<", ">")):
            text.append(word)
            continue
        match = re.fullmatch(_PRICE_FILTER, word)
        if match is None:
            raise PriceFilterError(msgs.MODEL_PRICE_FILTER_BAD.text(word=word))
        compare, limit = _COMPARE[match[1]], float(match[2])
        filters.append(lambda price, compare=compare, limit=limit: compare(price, limit))
    return text, filters


def blended_price(provider_id: str | None, model_id: str) -> float | None:
    """The model's blended price in dollars per million tokens, (3 x input +
    output) / 4, at its lowest-context tier (`model_metadata.model_prices`,
    priced by the model, not the route); None when it is unpriced."""
    try:
        tiers = model_metadata.model_prices(model_id, provider_id)
    except Exception:  # noqa: BLE001 - a catalog failure leaves the model unpriced
        return None
    if not tiers:
        return None
    return (3 * tiers[0].input + tiers[0].output) / 4


_KEY_MISSING = (msgs.PROVIDER_NEEDS_KEY, msgs.PROVIDER_NO_AUTH_METHOD)


def _not_searched(provider_id: str, error: Exception) -> str:
    """Why `provider_id` was left out of a search: it needs a key, or its
    list could not be fetched."""
    said = error.args[0] if error.args else None
    key_missing = isinstance(said, msgs.Said) and said.message in _KEY_MISSING
    return (msgs.MODEL_SEARCH_NEEDS_KEY if key_missing else msgs.MODEL_SEARCH_UNREACHABLE).text(provider=provider_id)


def search_models(term: str, cfg: Config | None) -> tuple[list[str], list[str]]:
    """The `js --list-models` lines that match every word of `term`
    (`_line_matches`), in listing order and format, and one note per provider
    that could not be searched (`deepseek needs a key`). A word that names a
    provider brings that provider into the search; a provider that cannot be
    listed is skipped quietly. A price word (`<1.00`, `>=5`) keeps the models
    whose `blended_price` it holds for; an unpriced model drops out."""
    words, price_filters = _split_price_filters(term.split())
    found: list[str] = []
    skipped: list[str] = []
    for pid in _listed_provider_ids(term, cfg):
        try:
            model_ids = _models_cached_or_live(pid, cfg)
        except Exception as e:  # noqa: BLE001 - one unlistable provider does not stop a search
            skipped.append(_not_searched(pid, e))
            continue
        for model_id in model_ids:
            line = f"{pid}/{model_id}" if pid else model_id
            if not _line_matches(words, line):
                continue
            if price_filters:
                price = blended_price(pid or None, model_id)
                if price is None or not all(holds(price) for holds in price_filters):
                    continue
            found.append(line)
    return found, skipped


def _no_match(term: str, found: list[str], skipped: list[str]) -> int:
    """0 when a search found something; else one line on stderr saying
    nothing matched `term`, naming the providers not searched, and 1."""
    if found:
        return 0
    if skipped:
        msgs.warn(msgs.MODEL_NO_MATCH_SKIPPED, term=term, skipped=", ".join(skipped))
    else:
        msgs.warn(msgs.MODEL_NO_MATCH, term=term)
    return 1


def print_model_list(term: str | None, cfg: Config | None) -> int:
    """Print one `provider/model` line per model of every saved login and the
    active provider. With a search `term`, only the lines that match it
    (`search_models`), a provider that cannot be listed skipped quietly."""
    if term:
        found, skipped = search_models(term, cfg)
        for line in found:
            print(line)
        return _no_match(term, found, skipped)
    if not _listed_provider_ids(None, cfg):
        msgs.warn(msgs.NO_LOGINS)
    for line in _every_model(cfg, []):
        print(line)
    return 0


def _every_model(cfg: Config | None, failed: list[Exception]) -> Iterator[str]:
    """Every line of the whole listing. A provider whose models cannot be
    listed gets a line on stderr, its error is added to ``failed``, and the
    rest still come."""
    for pid in _listed_provider_ids(None, cfg):
        try:
            model_ids = _models_cached_or_live(pid, cfg)
        except Exception as e:  # noqa: BLE001
            msgs.warn(msgs.MODEL_LIST_FAILED, provider=pid, error=f"{type(e).__name__}: {e}")
            failed.append(e)
            continue
        for model_id in model_ids:
            yield f"{pid}/{model_id}" if pid else model_id


def models_json(cfg: Config | None = None) -> dict:
    """`{"models": [...]}`: the lines `print_model_list` prints. Raises when
    no provider can be listed."""
    failed: list[Exception] = []
    lines = list(_every_model(cfg, failed))
    if failed and len(failed) == len(_listed_provider_ids(None, cfg)):
        raise failed[0]
    return {"models": lines}


def print_json(value: object) -> int:
    print(json.dumps(value, ensure_ascii=False))
    return 0


def _names(asks: tuple[routing.Ask, ...], *, as_json: bool) -> int:
    """Each short name with the model a run started now takes for it, and the
    next two it would take without that one."""
    roles = asks[0].roles if asks else None
    models = routing.short_names(asks, tuple(model_roles.SHORT_NAMES))
    for name in models:
        if model_roles.is_role(name, roles):
            models[name] = _pinned(name, asks)
    rows = [{"name": name, "model": found[0] if found else None, "next": found[1:3]} for name, found in models.items()]
    if as_json:
        return print_json({"names": rows})
    width = max(map(len, models))
    for row in rows:
        line = msgs.MODELS_NAME if row["next"] else msgs.MODELS_NAME_ONLY if row["model"] else msgs.MODELS_NAME_NOWHERE
        print(line.text(name=row["name"].ljust(width), model=row["model"], next=", ".join(row["next"])))
    return 0


def _pinned(name: str, asks: tuple[routing.Ask, ...]) -> list[str]:
    """The model a short name runs on that MODEL_ROLES sets, then the entries
    that would take over from it, as written."""
    route = routing.resolve((*asks, routing.Ask("--model flag", model=name)))
    if not route.model:
        return []
    after = model_roles.entries(name, asks[0].roles)
    return [providers.qualified_model_id(route.provider_id, route.model), *after[after.index(route.pick.entry) + 1:]]


def providers_json() -> list[dict]:
    saved = logins.load_logins()
    known_ids = {p.id for p in providers.login_providers()}
    rows: list[dict] = []
    for provider in providers.login_providers():
        env_configured = providers.first_env(provider.api_key_env + provider.base_url_env + provider.model_env) is not None
        source = "login" if provider.id in saved else ("env" if env_configured else "registry")
        rows.append({"id": provider.id, "name": provider.display_name, "source": source})
    for provider_id in sorted(set(saved) - known_ids):
        rows.append({"id": provider_id, "name": provider_id, "source": "custom"})
    return rows


def logins_json() -> list[dict]:
    rows: list[dict] = []
    masked = paranoid.masks(paranoid.mode())
    for provider_id, login in sorted(logins.load_logins().items()):
        item = asdict(login)
        item["provider_id"] = provider_id
        item["has_api_key"] = bool(item.get("provider_api_key"))
        if masked:
            item["provider_api_key"] = None
            item["provider_headers"] = {}
        if item.get("provider_api_key_link"):
            item["provider_api_key"] = item["provider_api_key_link"]
        rows.append(item)
    return rows
