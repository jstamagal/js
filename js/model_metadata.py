"""A stale catalog serves lookups while a detached process fetches its replacement."""

from __future__ import annotations

import argparse
import ipaddress
import json
import re
import time
from dataclasses import dataclass, replace
from functools import lru_cache, wraps
from threading import RLock
from typing import Any
from urllib.parse import quote, urlsplit

import httpx2
import modelsdotdev

from . import (
    chat_completions,
    messages as msgs,
    model_catalog,
    model_matching,
    paths,
    providers,
    served_limits,
    settings as _settings,
)
from .model_catalog import CatalogStatus, ModelRow

_LOCAL_PROBE_MAX_S = 3.0
_OPENAI_PROBE_TRANSPORTS = {"openai_compatible", "custom_openai", "openai"}
_LOCAL_PROBE_TRANSPORTS = {"ollama", "llama.cpp", *_OPENAI_PROBE_TRANSPORTS}


@dataclass(frozen=True)
class ModelLimits:
    provider_id: str | None
    model_id: str
    context_window: int | None
    max_output_tokens: int | None
    max_input_tokens: int | None


_catalog_lock = RLock()
_catalog_generation = 0


def _catalog_cache(maxsize: int):
    def decorate(read):
        @lru_cache(maxsize=maxsize)
        def cached(generation, *args, **kwargs):
            return read(*args, **kwargs)

        @wraps(read)
        def lookup(*args, **kwargs):
            with _catalog_lock:
                generation = _catalog_generation
            return cached(generation, *args, **kwargs)

        return lookup
    return decorate


def reset_caches() -> None:
    global _catalog_generation
    with _catalog_lock:
        _catalog_generation += 1
        _probe_answers.clear()
        _served_pages.clear()
        _checked.clear()


@_catalog_cache(maxsize=4)
def _rows(word: str) -> tuple[ModelRow, ...]:
    return model_catalog.rows(word)


def _rows_for(request: str) -> tuple[ModelRow, ...]:
    return _rows(model_matching.search_word(request))


def release_date(model_id: str) -> str:
    return model_matching.released(model_id, _rows_for(model_id))


def _provider_candidates(provider_id: str | None, *, include_sdk: bool = True) -> tuple[str, ...]:
    candidates: list[str] = []
    normalized = providers.normalize_provider_id(provider_id) if provider_id else None
    if normalized:
        provider = providers.get_provider(normalized)
        if include_sdk and provider is not None and provider.effective_sdk_provider_id:
            candidates.append(provider.effective_sdk_provider_id)
        candidates.append(normalized)
        # A login that is another key to a catalog provider has its models.
        if provider is not None and provider.kind:
            candidates.append(provider.kind)
    return tuple(dict.fromkeys(candidates))


def _normalize_request(model_id: str, provider_id: str | None) -> tuple[str, str | None]:
    parsed_provider, parsed_model = providers.parse_model_prefix(model_id)
    if parsed_provider is not None and parsed_model is not None and (
        provider_id is None
        or providers.normalize_provider_id(provider_id) == parsed_provider
    ):
        return parsed_model, parsed_provider
    return model_id, provider_id


def accepts_image_input(model_id: str) -> bool | None:
    """Keyed on the model, not the route; None when the catalog does not know it."""
    ensure_fresh_catalog()
    return _accepts_image_input(model_id)


@_catalog_cache(maxsize=256)
def _accepts_image_input(model_id: str) -> bool | None:
    wanted = _letters(model_id)
    if not wanted:
        return None
    rows = _rows_for(model_id)
    matched = model_matching.match_routed(model_id, rows)
    if matched is None:
        known = [row.image_input for row in rows if _letters(row.model_id) == wanted]
        if known:
            return any(known)
        matched = model_matching.match_family(model_id, rows)
    return None if matched is None else _row_takes_image(matched, rows)


def _letters(model_id: str) -> str:
    return re.sub(r"[-:]", "", model_matching.name_key(model_id))


def _row_takes_image(row: ModelRow, rows: tuple[ModelRow, ...]) -> bool:
    """A maker's row answers alone; a reseller's yields to any same-model row taking image: an image
    sent in vain is refused once and remembered (`config.mark_text_only`)."""
    if row.image_input or model_matching.issuer_rank(row) == 1:
        return bool(row.image_input)
    key = model_matching.name_key(row.model_id)
    return any(other.image_input for other in rows if model_matching.name_key(other.model_id) == key)


def _served_context_window(payload: Any) -> int | None:
    return served_limits.find_positive_int(payload, served_limits.SERVED_CONTEXT_KEYS)


def _join_url(base_url: str, suffix: str) -> str:
    """The query stays at the end, so a base URL's own query survives the join."""
    base, _mark, query = base_url.partition("?")
    url = f"{base.rstrip('/')}/{suffix.lstrip('/')}"
    return f"{url}{'&' if '?' in url else '?'}{query}" if query else url


def _server_root_url(base_url: str) -> str:
    base, mark, query = base_url.partition("?")
    return base.rstrip("/").removesuffix("/v1").rstrip("/") + mark + query


def _request_json(method: str, url: str, *, json_body: dict[str, Any] | None = None) -> Any:
    timeout = min(float(_settings.default_value("FETCH_TIMEOUT")), _LOCAL_PROBE_MAX_S)
    with httpx2.Client(timeout=timeout, verify=chat_completions.TLS) as client:
        response = client.request(method, url, json=json_body)
        response.raise_for_status()
        return response.json()


class _NoAnswer(Exception):
    pass


# An answer is kept until reset_caches; a failed request is retried after SERVED_RETRY_S.
_served_pages: dict[tuple[str, str, str], tuple[float, Any]] = {}
SERVED_RETRY_S = 60.0


def _served_json(method: str, url: str, *, json_body: dict[str, Any] | None = None) -> Any:
    key = (method, url, json.dumps(json_body, sort_keys=True))
    held = _served_pages.get(key)
    if held is not None:
        when, page = held
        if not isinstance(page, _NoAnswer):
            return page
        if time.monotonic() - when < SERVED_RETRY_S:
            raise page
    try:
        page = _request_json(method, url, json_body=json_body)
    except Exception as e:  # noqa: BLE001 - what a server says about itself is best-effort
        page = _NoAnswer(f"{method} {url}: {type(e).__name__}: {e}")
    _served_pages[key] = (time.monotonic(), page)
    if isinstance(page, _NoAnswer):
        raise page
    return page


def _listing_entries(payload: Any) -> list[dict] | None:
    """OpenAI lists models under `data`; LM Studio under `models`."""
    if isinstance(payload, dict):
        payload = next((payload[key] for key in ("data", "models") if isinstance(payload.get(key), list)), None)
    if not isinstance(payload, list):
        return None
    return [entry for entry in payload if isinstance(entry, dict)]


def _entry_names(entry: dict) -> list[str]:
    """Server-specific keys: `aliases` (llama.cpp) and `loaded_instances` (LM Studio)."""
    names = [entry.get(key) for key in ("id", "key", "name", "model")]
    aliases = entry.get("aliases")
    names += aliases if isinstance(aliases, list) else []
    instances = entry.get("loaded_instances")
    names += [item.get("id") for item in instances if isinstance(item, dict)] if isinstance(instances, list) else []
    return [name for name in names if isinstance(name, str) and name]


def _listed_entry(payload: Any, model_id: str) -> dict | None:
    """Falls back to the only listed model, guessing a single-model server serves it."""
    entries = _listing_entries(payload)
    if not entries:
        return None

    def spelled(name: str) -> str:
        return model_matching.name_key(name).removesuffix("-latest")

    wanted = spelled(model_id)
    for same in (lambda name: name == model_id, lambda name: spelled(name) == wanted):
        for entry in entries:
            if any(same(name) for name in _entry_names(entry)):
                return entry
    return entries[0] if len(entries) == 1 else None


def _probe_openai_context_window(base_url: str, model_id: str) -> int | None:
    payload = _served_json("GET", _join_url(base_url, "models"))
    listed = payload if _listing_entries(payload) is None else _listed_entry(payload, model_id)
    parsed = _served_context_window(listed)
    if parsed is not None:
        return parsed

    model_path = quote(model_id, safe="")
    payload = _served_json("GET", _join_url(base_url, f"models/{model_path}"))
    return _served_context_window(payload)


def _ollama_show(base_url: str, model_id: str) -> Any:
    return _served_json("POST", _join_url(_server_root_url(base_url), "api/show"), json_body={"model": model_id})


def _llamacpp_props(base_url: str, model_id: str) -> Any:
    return _served_json("GET", _join_url(_server_root_url(base_url), f"props?model={quote(model_id, safe='')}"))


_PROBES = {
    "ollama": lambda base_url, model_id: _served_context_window(_ollama_show(base_url, model_id)),
    "llama.cpp": lambda base_url, model_id: _served_context_window(_llamacpp_props(base_url, model_id)),
    "openai": _probe_openai_context_window,
}
# What each server answered, keyed by (probe kind, base URL, model). A probe
# that failed is not kept: a server still loading is asked again next time.
_probe_answers: dict[tuple[str, str, str], int | None] = {}


def probe_local_context_window(
    model_id: str,
    provider_id: str | None = None,
    *,
    base_url: str | None = None,
) -> int | None:
    """An explicit provider_id wins over a provider-like prefix in the model name."""
    if not _settings.live_value("MODEL_CONTEXT_PROBE"):
        return None
    target = _probe_target(model_id, provider_id, base_url)
    if target is None:
        return None
    provider, resolved_base_url, model_id = target
    probe_kind = "openai" if provider.transport in _OPENAI_PROBE_TRANSPORTS else provider.transport
    key = (probe_kind, resolved_base_url, model_id)
    if key not in _probe_answers:
        try:
            _probe_answers[key] = _PROBES[probe_kind](resolved_base_url, model_id)
        except Exception:  # noqa: BLE001 - local metadata probes are strictly best-effort
            return None
    return _probe_answers[key]


def _probe_target(
    model_id: str, provider_id: str | None, base_url: str | None,
) -> tuple[providers.ProviderDef, str, str] | None:
    model_id, provider_id = _normalize_request(model_id, provider_id)
    provider = providers.get_provider(provider_id)
    if provider is None or provider.transport not in _LOCAL_PROBE_TRANSPORTS:
        return None
    # OpenAI's default endpoint has no context metadata; explicit custom bases
    # can report their own allocation through the same transport.
    if provider.transport == "openai" and not providers.is_custom_base_url(providers.get_provider("openai"), base_url):
        return None
    resolved_base_url = providers.provider_base_url(provider, base_url)
    if not resolved_base_url:
        return None
    return provider, resolved_base_url.rstrip("/"), model_id


def _self_hosted(provider: providers.ProviderDef, base_url: str) -> bool:
    if provider.local or provider.transport in {"ollama", "llama.cpp"}:
        return True
    if providers.is_custom_base_url(provider, base_url):
        return True
    host = urlsplit(base_url).hostname or ""
    if host == "localhost" or "." not in host:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback


@dataclass(frozen=True)
class ServedModel:
    image_input: bool | None = None
    names: tuple[str, ...] = ()


def _reported_image(payload: Any) -> bool | None:
    if not isinstance(payload, dict):
        return None
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, dict):
        # Radiance names the flag `image`, LM Studio `vision`.
        for key in ("image", "vision"):
            if isinstance(capabilities.get(key), bool):
                return capabilities[key]
    if isinstance(capabilities, list) and capabilities and all(isinstance(item, str) for item in capabilities):
        # Ollama's /api/show names it `vision`.
        return "vision" in capabilities or "multimodal" in capabilities
    architecture = payload.get("architecture")
    if isinstance(architecture, dict) and isinstance(architecture.get("input_modalities"), list):
        # llama.cpp's /v1/models lists image in architecture.input_modalities.
        return "image" in architecture["input_modalities"]
    modalities = payload.get("modalities")
    if isinstance(modalities, dict) and isinstance(modalities.get("vision"), bool):
        # llama.cpp's /props reports this as modalities.vision.
        return modalities["vision"]
    if isinstance(payload.get("has_image_understanding"), bool):
        # SGLang's /model_info reports has_image_understanding; /get_model_info is its deprecated
        # name.
        return payload["has_image_understanding"]
    if payload.get("type") in {"vlm", "llm", "embeddings"}:
        # LM Studio GET /api/v0/models data[].type:
        # https://lmstudio.ai/docs/developer/rest/endpoints
        return payload["type"] == "vlm"
    return None


_WEIGHTS_FILE = r"(?i)\.(gguf|rad|safetensors|bin|pt|pth|onnx)$"
_SNAPSHOT = re.compile(r"[0-9a-f]{40}")


def _loaded_names(value: Any) -> list[str]:
    """Hugging Face cache dirs (`models--org--Name`) give `Name`; a weights file gives stem and
    directory."""
    if not isinstance(value, str):
        return []
    parts = [part for part in re.split(r"[\\/]+", value.strip()) if part]
    names = []
    if parts and re.search(_WEIGHTS_FILE, parts[-1]):
        names.append(re.sub(_WEIGHTS_FILE, "", parts.pop()))
    cached = [part.split("--", 2)[-1] for part in parts if part.startswith("models--")]
    names += cached
    if parts and not cached and not _SNAPSHOT.fullmatch(parts[-1]):
        names.append(parts[-1])
    return names


def _ask_llamacpp(base_url: str, model_id: str) -> tuple[bool | None, list[str]]:
    page = _llamacpp_props(base_url, model_id)
    return _reported_image(page), _loaded_names(page.get("model_path") if isinstance(page, dict) else None)


def _ask_ollama(base_url: str, model_id: str) -> tuple[bool | None, list[str]]:
    return _reported_image(_ollama_show(base_url, model_id)), []


def _ask_sglang(base_url: str, model_id: str) -> tuple[bool | None, list[str]]:
    root = _server_root_url(base_url)
    try:
        page = _served_json("GET", _join_url(root, "model_info"))
    except _NoAnswer:
        page = _served_json("GET", _join_url(root, "get_model_info"))
    return _reported_image(page), _loaded_names(page.get("model_path") if isinstance(page, dict) else None)


def _ask_lmstudio(base_url: str, model_id: str) -> tuple[bool | None, list[str]]:
    root = _server_root_url(base_url)
    for path in ("api/v1/models", "api/v0/models"):
        try:
            image = _reported_image(_listed_entry(_served_json("GET", _join_url(root, path)), model_id))
        except _NoAnswer:
            continue
        if image is not None:
            return image, []
    return None, []


_SERVER_ASK = {"llama.cpp": _ask_llamacpp, "ollama": _ask_ollama, "sglang": _ask_sglang, "lmstudio": _ask_lmstudio}
# Ollama's owned_by is the model's namespace; only its own models (`library`) are recognised here.
_OWNED_BY = {"llamacpp": "llama.cpp", "sglang": "sglang", "library": "ollama"}


def served_model(model_id: str, provider_id: str | None = None, *, base_url: str | None = None) -> ServedModel:
    """Asks only a self-hosted server; one that does not answer gives an empty ServedModel."""
    target = _probe_target(model_id, provider_id, base_url)
    if target is None or not _self_hosted(target[0], target[1]):
        return ServedModel()
    provider, resolved_base_url, model_id = target
    try:
        entry = _listed_entry(_served_json("GET", _join_url(resolved_base_url, "models")), model_id)
    except _NoAnswer:
        entry = None
    image = _reported_image(entry)
    names: list[str] = []
    if entry is not None:
        names += [name for key in ("id", "root", "parent") for name in _loaded_names(entry.get(key))]
    if image is None:
        server = provider.transport if provider.transport in _SERVER_ASK else provider.kind_id
        if server not in _SERVER_ASK and entry is not None:
            server = _OWNED_BY.get(entry.get("owned_by"))
        if server in _SERVER_ASK:
            try:
                image, more = _SERVER_ASK[server](resolved_base_url, model_id)
            except _NoAnswer:
                more = []
            names += more
    return ServedModel(image, tuple(name for name in dict.fromkeys(names) if name != model_id))


def refresh_catalog() -> CatalogStatus:
    status = model_catalog.download()
    with _catalog_lock:
        model_catalog.activate(status.db_path)
        reset_caches()
    return status


# The catalog database the lookups held were read from: when another process
# replaces it, they are dropped.
_seen_db: list = []

# Checks are reused for CATALOG_CHECK_S, keyed by the files and refresh settings they came from.
_checked: dict[tuple, tuple[float, CatalogStatus | None]] = {}
CATALOG_CHECK_S = 60.0

def ensure_fresh_catalog() -> CatalogStatus | None:
    """A stale catalog is used while a detached process refreshes it."""
    with _catalog_lock:
        path = paths.model_catalog_db_path()
        db = (path, paths.file_stamp(path))
        auto, age_max = _settings.live_value("MODEL_CATALOG_AUTO_REFRESH"), float(_settings.live_value("MODEL_CATALOG_AGE_MAX"))
        key = (db, paths.file_stamp(paths.model_catalog_status_path()), auto, age_max)
        checked = _checked.get(key)
        if checked is not None and time.monotonic() - checked[0] < CATALOG_CHECK_S:
            return checked[1]
        status = model_catalog.current_catalog_status()
        # A damaged copy has no status: the bundled one serves until it is replaced.
        model_catalog.activate(model_catalog.bundled_db_path() if status is None else status.db_path)
        if auto and model_catalog.catalog_is_stale(status, age_max):
            model_catalog.refresh_in_background(age_max)
        if _seen_db != [db]:
            if _seen_db:
                reset_caches()
            _seen_db[:] = [db]
        _checked.clear()
        _checked[key] = (time.monotonic(), status)
        return status


def run_refresh_model_catalog(args: argparse.Namespace) -> int | None:
    """Returns None when the refresh worked and another mode is on the command line."""
    if not force_refresh_model_catalog():
        return 1
    alone = (args.prompt is None and not args.commit and args.compact is None and args.bench is None
             and args.target is None)
    return 0 if alone else None


def force_refresh_model_catalog() -> bool:
    try:
        status = refresh_catalog()
    except Exception as e:  # noqa: BLE001
        msgs.say(msgs.CATALOG_REFRESH_FAILED, error=f"{type(e).__name__}: {e}")
        return False
    stamp = status.checked_at.isoformat(timespec="seconds") if status.checked_at else "unknown"
    models = "?" if status.model_count is None else str(status.model_count)
    providers_count = "?" if status.provider_count is None else str(status.provider_count)
    msgs.say(msgs.CATALOG_REFRESHED, stamp=stamp, providers=providers_count, models=models, path=status.db_path)
    return _refresh_opencode_go_prices()


def _refresh_opencode_go_prices() -> bool:
    """With MODEL_CATALOG_AUTO_REFRESH off, a stale opencode-go price list is renewed here."""
    from . import opencode_go_prices

    if not opencode_go_prices.in_use():
        return True
    try:
        count = opencode_go_prices.refresh()
    except Exception as e:  # noqa: BLE001
        msgs.say(msgs.OPENCODE_GO_PRICES_FAILED, error=f"{type(e).__name__}: {e}")
        return False
    msgs.say(msgs.OPENCODE_GO_PRICES_REFRESHED, models=count, path=opencode_go_prices.cache_path())
    return True


@_catalog_cache(maxsize=512)
def lookup_limits(model_id: str, provider_id: str | None = None) -> ModelLimits | None:
    """Routed names prefer the model's maker; `-latest` aliases compare release dates."""

    model_id, provider_id = _normalize_request(model_id, provider_id)
    candidates = _provider_candidates(provider_id)

    # OpenAI and Google ship real ids ending in `-latest` with their own limits.
    for candidate in candidates:
        model = modelsdotdev.get_model_by_id(f"{candidate}:{model_id}")
        if model is not None:
            limits = getattr(model, "limits", None)
            return ModelLimits(model.provider_id, model.id,
                               *(getattr(limits, name, None) for name in ("context", "output", "input")))

    row = model_matching.match_routed(model_id, _rows_for(model_id))
    if row is None:
        return None
    return ModelLimits(row.provider_id, row.model_id, row.context_window, row.max_output_tokens, row.max_input_tokens)


def _cached_server_metadata(model_id: str, provider_id: str | None):
    model_id, provider_id = _normalize_request(model_id, provider_id)
    if provider_id is None:
        return None, model_id, None
    provider_id = providers.normalize_provider_id(provider_id) or provider_id
    try:
        from . import logins

        provider_metadata = logins.cached_metadata(provider_id)
    except Exception:  # noqa: BLE001 - cache lookup must never break model resolution
        return None, model_id, provider_id
    return provider_metadata.get(model_id), model_id, provider_id


def cached_server_limits(model_id: str, provider_id: str | None = None) -> ModelLimits | None:
    metadata, normalized_model_id, normalized_provider_id = _cached_server_metadata(model_id, provider_id)
    if metadata is None:
        return None
    return ModelLimits(
        provider_id=normalized_provider_id,
        model_id=normalized_model_id,
        context_window=metadata.context_window,
        max_output_tokens=metadata.max_output_tokens,
        max_input_tokens=metadata.max_input_tokens,
    )


def cached_server_context_ceiling(model_id: str, provider_id: str | None = None) -> int | None:
    metadata, _normalized_model_id, _normalized_provider_id = _cached_server_metadata(model_id, provider_id)
    return None if metadata is None else metadata.training_context_window


def context_window(model_id: str, provider_id: str | None = None) -> int | None:
    ensure_fresh_catalog()
    limits = lookup_limits(model_id, provider_id)
    return None if limits is None else limits.context_window


def max_output_tokens(model_id: str, provider_id: str | None = None) -> int | None:
    ensure_fresh_catalog()
    limits = lookup_limits(model_id, provider_id)
    return None if limits is None else limits.max_output_tokens


def resolve_max_output(model_id: str, provider_id: str | None = None) -> int | None:
    cached = cached_server_limits(model_id, provider_id)
    if cached is not None and cached.max_output_tokens is not None:
        return cached.max_output_tokens
    return max_output_tokens(model_id, provider_id)


# Priced at $0; a provider marked `local` counts too, which includes the cliproxyapi proxy.
OWN_HARDWARE_PROVIDERS = frozenset({"local"})
FREE_TIERS = (modelsdotdev.Cost(input=0.0, output=0.0, min_context=0, cache_read=0.0, cache_write=0.0),)
PRICE_FALLBACK_PROVIDERS = ("opencode", "openrouter")


def model_prices(model_id: str, provider_id: str | None = None) -> tuple[Any, ...] | None:
    """Dollars per million tokens: the maker's price if its row has one, else the route's."""
    ensure_fresh_catalog()
    return _model_prices(model_id, provider_id)


def own_hardware(provider_id: str | None) -> bool:
    """Whether ``provider_id`` is the user's own hardware, priced at $0:
    not CLIProxyAPI, a local server that passes calls on."""
    name = providers.normalize_provider_id(provider_id)
    provider = providers.get_provider(name)
    return name in OWN_HARDWARE_PROVIDERS or (
        provider is not None and provider.local and provider.transport != "cliproxyapi")


def _routes(model_id: str, provider_id: str | None) -> tuple[str, ...]:
    found = list(_provider_candidates(provider_id, include_sdk=False))
    for segment in model_id.split("/")[:-1]:
        normalized = providers.normalize_provider_id(segment)
        if normalized and providers.get_provider(normalized) is not None:
            found += _provider_candidates(normalized, include_sdk=False)
    return tuple(dict.fromkeys(found))


def price_rows(model_id: str, routes: tuple[str, ...] = ()) -> list[str]:
    """Best first: the model's maker, then a route the call went through, then fallback sellers."""
    rows: list[ModelRow] = []
    for request in model_matching.spellings(model_id, _rows_for(model_id)):
        names = model_matching.same_model(request)
        rows = [row for name in names for row in _rows_for(name) if model_matching.name_key(row.model_id) == name]
        if rows:
            break
    if not rows:
        return []
    # The maker of any spelling: a misspelt name (`deepeek-v4.1-1214`) is
    # still deepseek's model.
    maker = next((found for name in names if (found := model_matching.makers(name))), ())
    fallback = PRICE_FALLBACK_PROVIDERS

    def rank(row: ModelRow) -> tuple:
        provider = row.provider_id
        return (
            maker.index(provider) if provider in maker else len(maker),
            routes.index(provider) if provider in routes else len(routes),
            fallback.index(provider) if provider in fallback else len(fallback),
            provider,
            names.index(model_matching.name_key(row.model_id)),
            row.model_id,
        )

    return [f"{row.provider_id}:{row.model_id}" for row in sorted(rows, key=rank)]


@_catalog_cache(maxsize=256)
def _model_prices(model_id: str, provider_id: str | None) -> tuple[Any, ...] | None:
    model_id, provider_id = _normalize_request(model_id, provider_id)
    if own_hardware(provider_id):
        return FREE_TIERS
    # Last, the route's own row of the id as asked: a model the catalog
    # knows by no name of its own.
    own = [f"{candidate}:{model_id}" for candidate in _provider_candidates(provider_id, include_sdk=False)]
    for name in dict.fromkeys([*price_rows(model_id, _routes(model_id, provider_id)), *own]):
        model = modelsdotdev.get_model_by_id(name)
        tiers = getattr(model, "cost", None) if model is not None else None
        if tiers:
            if name.startswith("xai:"):
                # Its higher price is for a prompt that reaches the edge, everybody else's for one over it.
                tiers = [replace(tier, min_context=tier.min_context - 1) if tier.min_context else tier for tier in tiers]
            return tuple(sorted(tiers, key=lambda tier: tier.min_context or 0))
    return None
