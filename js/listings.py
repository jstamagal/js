"""The `--list-*` printers: sessions, providers, logins and models, as text or JSON."""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable
from dataclasses import asdict

from . import (
    agent_catalog,
    logins,
    messages as msgs,
    paranoid,
    paths as _paths,
    providers,
    session_query,
)
from .config import (
    Config,
)
from .session_catalog import (
    catalog_sessions,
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
    return print_session_list(as_json=args.json)


def run_list_agents(args: argparse.Namespace, config: Callable[[], Config] | None = None) -> int:
    """`js --list-agents [FILTER]`: the agent catalog (`js.agent_catalog`)
    as a table grouped by namespace, each unhealthy agent's problems under
    it, or with --json one {agents: [...]} object. `config()`, the run's
    Config, names the provider a pinned model without a prefix goes to. A
    FILTER no agent matches warns and exits 1."""
    provider = None
    if config is not None:
        try:
            provider = config().provider_id
        except Exception:  # noqa: BLE001 - a listing with no settled provider still lists
            provider = None
    terms = agent_catalog.parse_filter(args.list_agents)
    entries = [entry for entry in agent_catalog.entries(provider=provider) if agent_catalog.matches(entry, terms)]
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
    """`js --list-models [PROVIDER]`. With no PROVIDER the listing covers every
    saved login and the provider of `config()`, the run's Config. A failure
    prints as an error, a JSON object under --json, and exits 1."""
    try:
        cfg = None
        provider_arg = args.list_models or None
        if provider_arg is None:
            cfg = config()
        return print_json(models_json(provider_arg, cfg)) if args.json else print_model_list(provider_arg, cfg)
    except Exception as e:  # noqa: BLE001
        if args.json:
            print_json({"error": f"{type(e).__name__}: {e}"})
        else:
            msgs.warn(msgs.FAILED, error=f"{type(e).__name__}: {e}")
        return 1


def print_session_list(*, as_json: bool) -> int:
    """Every session, newest first; the table shows times in local time as the
    picker does."""
    records = sorted(catalog_sessions(_paths.sessions_root()), key=lambda record: -record["mtime"])
    if as_json:
        print(json.dumps(records, separators=(",", ":"), ensure_ascii=True))
        return 0

    headings = tuple(msgs.LIST_HEADINGS.words().split())
    now = time.time()
    rows = []
    for record in records:
        identity = record["caller_key"]
        if record["job_id"] is not None:
            identity = str(record["job_id"]) if identity is None else f"{identity}/{record['job_id']}"
        rows.append(
            (
                record["agent"] or "-",
                record["name"],
                session_query.when_text(record["mtime"], now),
                str(record["size"]),
                str(record["user_turns"]),
                (msgs.LIST_YES if record["in_flight"] else msgs.LIST_NO).words(),
                record["cwd"] or "-",
                identity or "-",
            )
        )
    widths = [len(value) for value in headings]
    for row in rows:
        widths = [max(width, len(value)) for width, value in zip(widths, row, strict=True)]
    print("  ".join(value.ljust(width) for value, width in zip(headings, widths, strict=True)))
    for row in rows:
        print("  ".join(value.ljust(width) for value, width in zip(row, widths, strict=True)))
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
        rows.append(item)
    return rows


def _models_cached_or_live(provider_id: str, cfg: Config | None) -> list[str]:
    """Models for one provider, cache first (offline-friendly, fast), live on miss."""
    cached = logins.load_model_cache().get(provider_id)
    if cached is not None:
        return cached
    if cfg is not None and provider_id == cfg.provider_id:
        return logins.models_for_provider(provider_id, cfg.provider_base_url, cfg.provider_api_key)
    return logins.models_for_provider(provider_id, None, None)


def _list_models_provider_ids(provider_arg: str | None, cfg: Config | None) -> list[str]:
    """Which providers `--list-models` covers: the named one, else every provider
    the operator has a stake in — saved logins plus the active provider."""
    if provider_arg:
        return [providers.normalize_provider_id(provider_arg) or provider_arg]
    ids = set(logins.load_logins())
    if cfg is not None and cfg.provider_id:
        ids.add(cfg.provider_id)
    return sorted(ids)


def print_model_list(provider_arg: str | None, cfg: Config | None) -> int:
    """Print one `provider/model` line per model of `provider_arg`, or of
    every saved login when it is None. A provider whose models cannot be
    listed gets a `#` line on stderr and the rest still print."""
    provider_ids = _list_models_provider_ids(provider_arg, cfg)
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


def models_json(provider_id: str | None, cfg: Config | None = None) -> dict:
    models = []
    for provider in _list_models_provider_ids(provider_id, cfg):
        models.extend(f"{provider}/{model}" if provider else model
                      for model in _models_cached_or_live(provider, cfg))
    return {"models": models}


def print_json(value: object) -> int:
    print(json.dumps(value, ensure_ascii=False))
    return 0

