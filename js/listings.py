"""The `--list-*` printers: sessions, providers, logins and models, as text or JSON."""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import json
import operator
import re
import sys
from collections.abc import Callable
from dataclasses import asdict

from . import (
    agent_catalog,
    logins,
    messages as msgs,
    model_metadata,
    paranoid,
    paths as _paths,
    providers,
    session_binary,
    session_index,
)
from .config import (
    Config,
)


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


def run_list_agents(args: argparse.Namespace, config: Callable[[], Config] | None = None) -> int:
    """`js --list-agents [FILTER]`: the agent catalog (`js.agent_catalog`)
    as a table grouped by namespace, each unhealthy agent's problems under
    it, or with --json one {agents: [...]} object. `config()`, the run's
    Config, names the provider a pinned model without a prefix goes to. A
    FILTER no agent matches warns and exits 1."""
    provider = settings = None
    if config is not None:
        with contextlib.suppress(Exception):  # a listing with no settled provider still lists
            cfg = config()
            provider, settings = cfg.provider_id, cfg.settings
    terms = agent_catalog.parse_filter(args.list_agents)
    entries = [entry for entry in agent_catalog.entries(provider=provider, settings=settings) if agent_catalog.matches(entry, terms)]
    if args.json:
        print_json({"agents": [entry.as_json() for entry in entries]})
    elif entries:
        print_agent_catalog(entries)
    if terms and not entries:
        msgs.warn(msgs.CATALOG_NO_MATCH, filter=args.list_agents)
        return 1
    return 0


def _kind_cell(entry: agent_catalog.Entry) -> str:
    if not entry.kind:
        return "-"
    return entry.kind if entry.kind_declared else f"({entry.kind})"


def print_agent_catalog(entries: list[agent_catalog.Entry]) -> None:
    """The catalog as a table: the top-level agents, then each namespace's
    under a heading. A kind in parentheses comes from the agent's files, not
    its agent.yaml. Under an unhealthy agent each problem is a `!` line;
    what could not be checked is a `?` line."""
    headings = tuple(msgs.CATALOG_HEADINGS.text().split())
    rows = [(entry.name, _kind_cell(entry), entry.layer,
             (msgs.CATALOG_HEALTHY if entry.healthy else msgs.CATALOG_UNHEALTHY).text(),
             entry.description or "-") for entry in entries]
    widths = [max(len(value) for value in column) for column in zip(headings, *rows, strict=False)]

    def line(values) -> str:
        cells = [value.ljust(width) for value, width in zip(values[:-1], widths, strict=False)]
        return "  ".join([*cells, values[-1]])

    families: dict[str, list[tuple[agent_catalog.Entry, tuple]]] = {}
    for entry, row in zip(entries, rows, strict=True):
        families.setdefault(entry.name.partition(_paths.AGENT_SEP)[0] if entry.namespace else "", []).append((entry, row))
    print(line(headings))
    for family in sorted(families):
        if family:
            print()
            print(msgs.CATALOG_NAMESPACE.text(namespace=family, count=len(families[family])))
        for entry, row in families[family]:
            print(line(row))
            for problem in entry.problems:
                print(f"    ! {problem.detail}")
            for note in entry.notes:
                print(f"    ? {note}")
    print()
    print(msgs.CATALOG_SUMMARY.text(
        count=len(entries), healthy=sum(entry.healthy for entry in entries),
        unhealthy=sum(not entry.healthy for entry in entries),
        undescribed=sum(not entry.description for entry in entries)))


def run_list_models(args: argparse.Namespace, config: Callable[[], Config]) -> int:
    """`js --list-models [TERM...]`. The listing covers every saved login and the
    provider of `config()`, the run's Config. TERM's words keep only the lines
    that match them all (`search_models`) and exits 1 when none does. A failure prints as
    an error, a JSON object under --json, and exits 1."""
    try:
        term = (args.list_models or "").strip() or None
        if term is None:
            cfg = config()
        else:
            try:
                cfg = config()
            except Exception:  # noqa: BLE001 - a search with no settled run still searches the logins
                cfg = None
        if term is not None and args.json:
            found, skipped = search_models(term, cfg)
            print_json({"models": found})
            return _no_match(term, found, skipped)
        return print_json(models_json(term, cfg)) if args.json else print_model_list(term, cfg)
    except PriceFilterError as e:
        if args.json:
            print_json({"error": str(e)})
        else:
            msgs.warn(msgs.FAILED, error=str(e))
        return 2
    except Exception as e:  # noqa: BLE001
        if args.json:
            print_json({"error": f"{type(e).__name__}: {e}"})
        else:
            msgs.warn(msgs.FAILED, error=f"{type(e).__name__}: {e}")
        return 1


def print_session_list() -> int:
    """Every session as one JSON array, newest file first: the index caught
    up, then `js-sessions list` (its README names the fields)."""
    session_index.catch_up()
    sys.stdout.write(session_binary.run_text(["list", "--home", str(_paths.home())]))
    return 0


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


def _models_cached_or_live(provider_id: str, cfg: Config | None) -> list[str]:
    """Models for one provider, cache first (offline-friendly, fast), live on
    miss; a saved login's live list is cached."""
    cached = logins.load_model_cache().get(provider_id)
    if cached is not None:
        return cached
    here = cfg is not None and provider_id == cfg.provider_id
    found = logins.models_for_provider(provider_id, *((cfg.provider_base_url, cfg.provider_api_key) if here else (None, None)))
    if provider_id in logins.load_logins():
        # Kept for what reads the lists offline: the model roles, `--verify`, the pickers.
        with contextlib.suppress(OSError, RuntimeError):
            logins.cache_models(provider_id, found)
    return found


def _list_models_provider_ids(term: str | None, cfg: Config | None) -> list[str]:
    """Which providers `--list-models` covers: every provider the operator has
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
                ids.add(providers.normalize_provider_id(named) or named)
    return sorted(ids)


def _line_matches(words: list[str], line: str) -> bool:
    """Whether a `--list-models` line matches every search word, the way
    `grep -i` would: a word matches anywhere in the line, a leading `^`
    anchors it to the line's start, and `*`, `?` and `[...]` glob."""
    line = line.casefold()
    for word in words:
        anchored = word.startswith("^")
        pattern = word.removeprefix("^").casefold()
        if not fnmatch.fnmatchcase(line, ("" if anchored else "*") + pattern + "*"):
            return False
    return True


class PriceFilterError(ValueError):
    """A search word that starts like a price filter (`<`, `>`) but is not one."""


_PRICE_FILTER = re.compile(r"(<=|>=|<|>)\$?(\d+(?:\.\d*)?|\.\d+)")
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
        match = _PRICE_FILTER.fullmatch(word)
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
    """The `--list-models` lines that match every word of `term`
    (`_line_matches`), in listing order and format, and one note per provider
    that could not be searched (`deepseek needs a key`). A word that names a
    provider brings that provider into the search; a provider that cannot be
    listed is skipped quietly. A price word (`<1.00`, `>=5`) keeps the models
    whose `blended_price` it holds for; an unpriced model drops out."""
    words, price_filters = _split_price_filters(term.split())
    found: list[str] = []
    skipped: list[str] = []
    for pid in _list_models_provider_ids(term, cfg):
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
    (`search_models`). A provider whose models cannot be listed gets a `#`
    line on stderr and the rest still print; a search skips it quietly."""
    if term:
        found, skipped = search_models(term, cfg)
        for line in found:
            print(line)
        return _no_match(term, found, skipped)
    provider_ids = _list_models_provider_ids(None, cfg)
    if not provider_ids:
        msgs.warn(msgs.NO_LOGINS)
        return 0
    for pid in provider_ids:
        try:
            model_ids = _models_cached_or_live(pid, cfg)
        except Exception as e:  # noqa: BLE001
            msgs.warn(msgs.MODEL_LIST_FAILED, provider=pid, error=f"{type(e).__name__}: {e}")
            continue
        for model_id in model_ids:
            print(f"{pid}/{model_id}" if pid else model_id)
    return 0


def models_json(term: str | None, cfg: Config | None = None) -> dict:
    """`{"models": [...]}`: the lines `print_model_list` prints."""
    if term:
        return {"models": search_models(term, cfg)[0]}
    models = []
    for provider in _list_models_provider_ids(None, cfg):
        models.extend(f"{provider}/{model}" if provider else model
                      for model in _models_cached_or_live(provider, cfg))
    return {"models": models}


def print_json(value: object) -> int:
    print(json.dumps(value, ensure_ascii=False))
    return 0

