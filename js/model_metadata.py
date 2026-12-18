"""Dynamic model capability lookup backed by models.dev data.

js keeps its own writable mirror of the models.dev catalog under ~/.js/var/cache.
The bundled DB from the installed package is only the seed. A lookup uses the
catalog there is. When that one is older than MODEL_CATALOG_AGE_MAX (8 hours
by default) and MODEL_CATALOG_AUTO_REFRESH is on, a detached process
(`js.catalog_refresh`) downloads a new one, and lookups read it once it is
in place. A forced refresh is available from js CLI/REPL commands.
"""

from __future__ import annotations

import argparse
import fcntl
import ipaddress
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from contextvars import ContextVar
from dataclasses import astuple, dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache, wraps
from pathlib import Path
from threading import RLock
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import httpx
import modelsdotdev
from modelsdotdev._internal import data as modelsdotdev_data, sync as modelsdotdev_sync

from . import (
    messages as msgs,
    model_matching,
    oslock,
    paths,
    providers,
    served_limits,
    settings as _settings,
)

_policy_settings: ContextVar[dict | None] = ContextVar("js_metadata_settings", default=None)


def bind_settings(settings: dict | None) -> None:
    """Use this invocation or turn's live store for metadata policy."""
    _policy_settings.set(settings)
    _settings.bind_live_settings(settings)


def _policy(key: str):
    return _settings.knob(_policy_settings.get(), key)

_STATUS_VERSION = 1
# A local server that has not answered in this many seconds is not up.
_LOCAL_PROBE_MAX_S = 3.0
_LOCAL_PROBE_TRANSPORTS = {"ollama", "llama.cpp", "openai_compatible", "custom_openai", "openai"}
_OPENAI_PROBE_TRANSPORTS = {"openai_compatible", "custom_openai", "openai"}
@dataclass(frozen=True)
class ModelLimits:
    provider_id: str | None
    model_id: str
    context_window: int | None
    max_output_tokens: int | None
    max_input_tokens: int | None
    release_date: str | None = None
    match_method: str = "exact"


@dataclass(frozen=True)
class CatalogStatus:
    db_path: Path
    generated_at: datetime | None
    refreshed_at: datetime | None
    source: str | None
    provider_count: int | None
    model_count: int | None

    @property
    def checked_at(self) -> datetime | None:
        return self.refreshed_at or self.generated_at


@dataclass(frozen=True)
class _ModelRow:
    provider_id: str
    model_id: str
    context_window: int | None
    max_output_tokens: int | None
    max_input_tokens: int | None
    family: str | None = None
    release_date: str | None = None
    image_input: bool = False


def _takes_image(model: Any) -> bool:
    modalities = getattr(model, "modalities", None)
    return any(
        str(getattr(modality, "value", modality)).lower() == "image"
        for modality in getattr(modalities, "input", ()) or ()
    )


_catalog_lock = RLock()
_catalog_generation = 0


def _catalog_cache(maxsize: int):
    """Keep a lookup that spans a refresh in the generation it started in."""
    def decorate(read):
        @lru_cache(maxsize=maxsize)
        def cached(generation, *args, **kwargs):
            return read(*args, **kwargs)

        @wraps(read)
        def lookup(*args, **kwargs):
            with _catalog_lock:
                generation = _catalog_generation
            return cached(generation, *args, **kwargs)

        lookup.cache_clear = cached.cache_clear
        return lookup
    return decorate


def reset_caches() -> None:
    """Drop every catalog lookup and probe answer held; the next lookup reads again."""
    global _catalog_generation
    with _catalog_lock:
        _catalog_generation += 1
        _all_models.cache_clear()
        lookup_limits.cache_clear()
        _model_prices.cache_clear()
        _rows_by_name.cache_clear()
        _accepts_image_input.cache_clear()
        _image_inputs.cache_clear()
        _probe_answers.clear()
        _served_pages.clear()
        _checked.clear()


_ROWS_VERSION = 1


def _rows_stamp() -> list:
    """What `_all_models` reads: the catalog database in use and the release
    dates beside it, each by path, size and modification time."""
    stamp: list = [_ROWS_VERSION]
    for path in (modelsdotdev_data._database_path(), _custom_db_path()):
        try:
            stat = path.stat()
            stamp.append([str(path), stat.st_size, stat.st_mtime_ns])
        except OSError:
            stamp.append([str(path), None, None])
    return stamp


def _rows_file() -> Path:
    return paths.model_catalog_dir() / "rows.json"


def _saved_rows(stamp: list) -> tuple[_ModelRow, ...] | None:
    """The rows `_all_models` saved for the databases ``stamp`` names, or None."""
    try:
        saved = json.loads(_rows_file().read_text(encoding="utf-8"))
        if saved["stamp"] != stamp:
            return None
        return tuple(_ModelRow(*row) for row in saved["rows"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_rows(stamp: list, rows: tuple[_ModelRow, ...]) -> None:
    target = _rows_file()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", dir=target.parent, prefix=f".{target.name}.", suffix=".tmp",
                                         delete=False, encoding="utf-8") as staged:
            json.dump({"stamp": stamp, "rows": [astuple(row) for row in rows]}, staged)
        os.replace(staged.name, target)
    except OSError:
        pass


@_catalog_cache(maxsize=1)
def _all_models() -> tuple[_ModelRow, ...]:
    """Every catalog model as the row js matches against. Reading the catalog
    builds an object a model, so the rows are kept in the cache directory and
    read back while the databases they came from are unchanged."""
    stamp = _rows_stamp()
    saved = _saved_rows(stamp)
    if saved is not None:
        return saved
    rows: list[_ModelRow] = []
    dates = _release_dates()
    for model in modelsdotdev.iter_models():
        limits = getattr(model, "limits", None)
        rows.append(
            _ModelRow(
                provider_id=model.provider_id,
                model_id=model.id,
                context_window=None if limits is None else limits.context,
                max_output_tokens=None if limits is None else limits.output,
                max_input_tokens=None if limits is None else limits.input,
                family=getattr(model, "family", None),
                release_date=dates.get(f"{model.provider_id}:{model.id}"),
                image_input=_takes_image(model),
            )
        )
    _save_rows(stamp, tuple(rows))
    return tuple(rows)


def _release_dates() -> dict[str, str]:
    path = _custom_db_path()
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path)) as connection:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_release_dates'"
        ).fetchone()
        if not exists:
            return {}
        return dict(connection.execute("SELECT full_id, release_date FROM model_release_dates"))


def _generate_database(*, output: Path) -> None:
    """Keep release dates from the same upstream payload as the limits."""
    payload = modelsdotdev_sync._load_providers(modelsdotdev_sync.API_URL)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent, prefix=f".{output.name}.") as staging_dir:
        staged = Path(staging_dir) / output.name
        modelsdotdev_sync._write_database(payload, staged, modelsdotdev_sync.API_URL)
        with closing(sqlite3.connect(staged)) as connection:
            connection.execute(
                "CREATE TABLE model_release_dates (full_id TEXT PRIMARY KEY, release_date TEXT NOT NULL)"
            )
            connection.executemany(
                "INSERT INTO model_release_dates VALUES (?, ?)",
                [(f"{provider}:{model}", data["release_date"])
                 for provider, info in payload.items()
                 for model, data in info["models"].items()
                 if data.get("release_date")],
            )
            connection.commit()
        os.replace(staged, output)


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
    seen: set[str] = set()
    ordered: list[str] = []
    for item in candidates:
        if item and item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


def _normalize_request(model_id: str, provider_id: str | None) -> tuple[str, str | None]:
    parsed_provider, parsed_model = providers.parse_model_prefix(model_id)
    if parsed_provider is not None and parsed_model is not None and (
        provider_id is None
        or providers.normalize_provider_id(provider_id) == parsed_provider
    ):
        return parsed_model, parsed_provider
    return model_id, provider_id


def accepts_image_input(model_id: str, *, refresh=None) -> bool | None:
    """Whether models.dev records image as an input modality for ``model_id``.

    Keyed on the MODEL, not the provider: the same model reached through a proxy,
    a router prefix, or a local server has the same input modalities. The row
    that answers is the one routed limits come from (maker first, an effort
    suffix like ``-high`` dropped); with none, any catalog model of that bare
    name taking image says yes; with none, the model it derives from or the
    one family it is short for (`model_matching.match_family`:
    ``qwen4-35b-unbound`` and ``qwen4-35b`` answer as ``qwen4-35b-a3b``).
    Returns None when the catalog has never heard of the model, so the caller
    can fall back.
    """
    (ensure_fresh_catalog if refresh is None else refresh)()
    return _accepts_image_input(model_id)


@_catalog_cache(maxsize=256)
def _accepts_image_input(model_id: str) -> bool | None:
    wanted = _bare_model_name(model_id)
    if not wanted:
        return None
    rows = _all_models()
    matched, _method = model_matching.match_routed(model_id, rows)
    if matched is not None:
        return _row_takes_image(matched, rows)
    known = _image_inputs().get(wanted)
    if known is not None:
        return known
    derived, _method = model_matching.match_family(model_id, rows)
    return None if derived is None else _row_takes_image(derived, rows)


def _row_takes_image(row: _ModelRow, rows: tuple[_ModelRow, ...]) -> bool:
    """``row``'s image input. A maker's row answers alone. A reseller's row
    (picked for its limits, when the maker has none) is outvoted by any row of
    the same model that takes image: resellers disagree, and an image sent to
    a model that cannot take it is refused once and remembered
    (`config.mark_text_only`), while one withheld is dropped without a word."""
    if row.image_input or model_matching.issuer_rank(row) == 1:
        return row.image_input
    key = model_matching.name_key(row.model_id)
    return any(other.image_input for other in rows if model_matching.name_key(other.model_id) == key)


@_catalog_cache(maxsize=1)
def _image_inputs() -> dict[str, bool]:
    """Every catalog model's bare name, and whether any model by that name
    takes image input."""
    found: dict[str, bool] = {}
    for row in _all_models():
        name = _bare_model_name(row.model_id)
        found[name] = found.get(name, False) or row.image_input
    return found


def _bare_model_name(model_id: str) -> str:
    """Strip provider/router prefixes and punctuation so ``openai/qwen3.8:27B``,
    ``9router/cx/gpt-5.6-sol`` and ``Qwen/Qwen3.8-27B`` compare equal to their
    catalog rows."""
    name = (model_id or "").strip().lower()
    name = name.rsplit("/", 1)[-1]
    return name.replace(":", "-").replace("_", "-").replace(".", "")


def _served_context_window(payload: Any) -> int | None:
    """The context window a server's model payload states, wherever in it."""
    return served_limits.find_positive_int(payload, served_limits.SERVED_CONTEXT_KEYS)


def _join_url(base_url: str, suffix: str) -> str:
    return f"{base_url.rstrip('/')}/{suffix.lstrip('/')}"


def _server_root_url(base_url: str) -> str:
    split = urlsplit(base_url.rstrip("/"))
    path = split.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3].rstrip("/")
    return urlunsplit((split.scheme, split.netloc, path, "", ""))


def _request_json(method: str, url: str, *, json_body: dict[str, Any] | None = None) -> Any:
    timeout = min(float(_settings.default_value("FETCH_TIMEOUT")), _LOCAL_PROBE_MAX_S)
    with httpx.Client(timeout=timeout) as client:
        response = client.request(method, url, json=json_body)
        response.raise_for_status()
        return response.json()


class _NoAnswer(Exception):
    """A server did not answer a request (`_served_json`)."""


# What servers answered, by request: one fetch of a page per process, shared
# by every probe that reads it (a model listing answers both the context window
# and image input). A failed request raises `_NoAnswer` and is tried again
# after SERVED_RETRY_S: a server still starting is asked again, a dead one
# costs one timeout a minute rather than one per lookup.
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
    """The model entries of a server's model listing: OpenAI's `data`, or the
    `models` of LM Studio's /api/v1/models; None when ``payload`` is no listing."""
    if isinstance(payload, dict):
        payload = next((payload[key] for key in ("data", "models") if isinstance(payload.get(key), list)), None)
    if not isinstance(payload, list):
        return None
    return [entry for entry in payload if isinstance(entry, dict)]


def _entry_names(entry: dict) -> list[str]:
    """Every name a listing entry answers to: its id (OpenAI), key (LM Studio),
    name or model (ollama), llama.cpp's aliases and LM Studio's loaded
    instance ids."""
    names = [entry.get(key) for key in ("id", "key", "name", "model")]
    aliases = entry.get("aliases")
    names += aliases if isinstance(aliases, list) else []
    instances = entry.get("loaded_instances")
    names += [item.get("id") for item in instances if isinstance(item, dict)] if isinstance(instances, list) else []
    return [name for name in names if isinstance(name, str) and name]


def _listed_entry(payload: Any, model_id: str) -> dict | None:
    """``model_id``'s entry in a server's model listing: by a name it answers
    to, then by the same name spelled another way (`moondream` for ollama's
    `moondream:latest`), then the one model a server lists, which is the one
    it serves whatever it is called."""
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


def _models_payload_for_model(payload: Any, model_id: str) -> Any:
    if _listing_entries(payload) is None:
        return payload
    return _listed_entry(payload, model_id)


def _probe_openai_context_window(base_url: str, model_id: str) -> int | None:
    payload = _served_json("GET", _join_url(base_url, "models"))
    parsed = _served_context_window(_models_payload_for_model(payload, model_id))
    if parsed is not None:
        return parsed

    model_path = quote(model_id, safe="")
    payload = _served_json("GET", _join_url(base_url, f"models/{model_path}"))
    return _served_context_window(payload)


def _ollama_show(base_url: str, model_id: str) -> Any:
    return _served_json("POST", _join_url(_server_root_url(base_url), "api/show"), json_body={"model": model_id})


def _llamacpp_props(base_url: str, model_id: str) -> Any:
    return _served_json("GET", _join_url(_server_root_url(base_url), f"props?model={quote(model_id, safe='')}"))


def _probe_ollama_context_window(base_url: str, model_id: str) -> int | None:
    return _served_context_window(_ollama_show(base_url, model_id))


def _probe_llamacpp_context_window(base_url: str, model_id: str) -> int | None:
    return _served_context_window(_llamacpp_props(base_url, model_id))


_PROBES = {
    "ollama": lambda base_url, model_id: _probe_ollama_context_window(base_url, model_id),
    "llama.cpp": lambda base_url, model_id: _probe_llamacpp_context_window(base_url, model_id),
    "openai": lambda base_url, model_id: _probe_openai_context_window(base_url, model_id),
}
# What each server answered, keyed by (probe kind, base URL, model). A probe
# that failed is not kept: a server still loading is asked again next time.
_probe_answers: dict[tuple[str, str, str], int | None] = {}


def _probe_local_context_window_cached(probe_kind: str, base_url: str, model_id: str) -> int | None:
    key = (probe_kind, base_url, model_id)
    if key in _probe_answers:
        return _probe_answers[key]
    probe = _PROBES.get(probe_kind)
    if probe is None:
        return None
    try:
        window = probe(base_url, model_id)
    except Exception:  # noqa: BLE001 - local metadata probes are strictly best-effort
        return None
    _probe_answers[key] = window
    return window


def probe_local_context_window(
    model_id: str,
    provider_id: str | None = None,
    *,
    base_url: str | None = None,
) -> int | None:
    """Best-effort context-window probe for the server that will serve the model.

    An explicit ``provider_id`` is the route's provider and wins over a
    provider-like prefix in the model name: ``Alibaba/Qwen3.8-27B`` behind a
    local openai-compatible server is probed at that server, not at Alibaba."""
    if not _policy("MODEL_CONTEXT_PROBE"):
        return None
    target = _probe_target(model_id, provider_id, base_url)
    if target is None:
        return None
    provider, resolved_base_url, model_id = target
    probe_kind = "openai" if provider.transport in _OPENAI_PROBE_TRANSPORTS else provider.transport
    return _probe_local_context_window_cached(probe_kind, resolved_base_url, model_id)


def _probe_target(
    model_id: str, provider_id: str | None, base_url: str | None,
) -> tuple[providers.ProviderDef, str, str] | None:
    """The route's provider, its server's base URL and the model name that
    server knows, for a probe; None when the route has no server to ask.

    An explicit ``provider_id`` is the route's provider and wins over a
    provider-like prefix in the model name."""
    parsed_provider, parsed_model = providers.parse_model_prefix(model_id)
    if parsed_provider is not None and parsed_model is not None and (
        provider_id is None
        or providers.normalize_provider_id(provider_id) == parsed_provider
    ):
        model_id = parsed_model
        if provider_id is None:
            provider_id = parsed_provider
    provider = providers.get_provider(provider_id)
    if provider is None or provider.transport not in _LOCAL_PROBE_TRANSPORTS:
        return None
    # OpenAI's default endpoint has no context metadata; explicit custom bases
    # can report their own allocation through the same transport.
    if provider.transport == "openai" and (
        not base_url
        or (provider.id == "openai" and not providers.is_custom_base_url(provider, base_url))
    ):
        return None
    resolved_base_url = providers.provider_base_url(provider, base_url)
    if not resolved_base_url:
        return None
    return provider, resolved_base_url.rstrip("/"), model_id


def _self_hosted(provider: providers.ProviderDef, base_url: str) -> bool:
    """Whether the route goes to a server of the user's own: a local server
    provider, an endpoint he named, or a loopback, private or bare host name
    (`localhost`, `192.168.x.x`, `vader`)."""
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
    """What a model's own server says about it: whether it takes image input
    (None when the server does not say) and the other names it gives the
    model (`root`, `parent`, its model path) for a catalog lookup."""

    image_input: bool | None = None
    names: tuple[str, ...] = ()


def _reported_image(payload: Any) -> bool | None:
    """Whether a server's own description of one model says it takes image
    input, read in that server's words; None when it does not say. Only the
    model's own fields are read, never a neighbour's."""
    if not isinstance(payload, dict):
        return None
    capabilities = payload.get("capabilities")
    if isinstance(capabilities, dict):
        # Radiance GET /v1/models data[].capabilities.image: core/server/admin.cpp
        # (caps["image"]), core/server/oai.cpp model_card (github.com/opengfx1030/radiance).
        # LM Studio GET /api/v1/models models[].capabilities.vision:
        # https://lmstudio.ai/docs/developer/rest/list
        for key in ("image", "vision"):
            if isinstance(capabilities.get(key), bool):
                return capabilities[key]
    if isinstance(capabilities, list) and capabilities and all(isinstance(item, str) for item in capabilities):
        # Ollama POST /api/show and GET /api/tags capabilities ("vision"):
        # api/types.go ShowResponse.Capabilities, types/model/capability.go
        # CapabilityVision (github.com/ollama/ollama). llama.cpp's
        # Ollama-style models[] ("multimodal"): tools/server/server-context.cpp
        # get_res_models (github.com/ggml-org/llama.cpp).
        return "vision" in capabilities or "multimodal" in capabilities
    architecture = payload.get("architecture")
    if isinstance(architecture, dict) and isinstance(architecture.get("input_modalities"), list):
        # llama.cpp GET /v1/models data[].architecture.input_modalities:
        # tools/server/server-common.cpp server_model_architecture_json; the
        # same field OpenRouter lists (https://openrouter.ai/docs/api/reference/list-available-models).
        return "image" in architecture["input_modalities"]
    modalities = payload.get("modalities")
    if isinstance(modalities, dict) and isinstance(modalities.get("vision"), bool):
        # llama.cpp GET /props modalities.vision: tools/server/server-context.cpp get_res_props.
        return modalities["vision"]
    if isinstance(payload.get("has_image_understanding"), bool):
        # SGLang GET /model_info (and the older /get_model_info):
        # python/sglang/srt/entrypoints/server_utils.py build_model_info_fields
        # (github.com/sgl-project/sglang).
        return payload["has_image_understanding"]
    if payload.get("type") in {"vlm", "llm", "embeddings"}:
        # LM Studio GET /api/v0/models data[].type:
        # https://lmstudio.ai/docs/developer/rest/endpoints
        return payload["type"] == "vlm"
    return None


_WEIGHTS_FILE = re.compile(r"\.(gguf|rad|safetensors|bin|pt|pth|onnx)$", re.IGNORECASE)
_SNAPSHOT = re.compile(r"[0-9a-f]{40}")


def _loaded_names(value: Any) -> list[str]:
    """Model names in what a server says it loaded: a repo id
    (`Qwen/Qwen4-35B-A3B`), a directory, a weights file, a Hugging Face cache
    path (`models--org--Name/snapshots/<sha>/name.gguf` gives `name` and
    `Name`). vLLM and SGLang `root`/`parent`
    (vllm/entrypoints/openai/models/serving.py, sglang .../http_server.py
    ModelCard), Radiance `root`, llama.cpp's `id` and `model_path` when no
    alias is set."""
    if not isinstance(value, str):
        return []
    parts = [part for part in re.split(r"[\\/]+", value.strip()) if part]
    names = []
    if parts and _WEIGHTS_FILE.search(parts[-1]):
        names.append(_WEIGHTS_FILE.sub("", parts.pop()))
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


# A server's own capability endpoints, for when its model listing does not say.
_SERVER_ASK = {"llama.cpp": _ask_llamacpp, "ollama": _ask_ollama, "sglang": _ask_sglang, "lmstudio": _ask_lmstudio}
# What `owned_by` in a /v1/models entry says about the server behind it:
# llama.cpp "llamacpp" (server-context.cpp get_res_model_info), SGLang
# "sglang" (protocol.py ModelCard), ollama the model's namespace, "library"
# for its own models (openai/openai.go ListCompletion).
_OWNED_BY = {"llamacpp": "llama.cpp", "sglang": "sglang", "library": "ollama"}


def served_model(model_id: str, provider_id: str | None = None, *, base_url: str | None = None) -> ServedModel:
    """What the route's own server reports about ``model_id``.

    Only a server of the user's own is asked (`_self_hosted`): an OpenAI-shaped
    local server or an endpoint he named. Its model listing (GET /models,
    fetched once per process and shared with the context-window probe) is read
    first; when it does not say whether the model takes images, the server's
    own capability endpoint is, picked by the provider (ollama, llama.cpp, LM
    Studio, SGLang) or by the listing's `owned_by`. A server that does not
    answer says nothing.
    """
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


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)

def _status_file_path() -> Path:
    return paths.model_catalog_status_path()


def _custom_db_path() -> Path:
    return paths.model_catalog_db_path()


def bundled_db_path() -> Path:
    return modelsdotdev_data.DB_PATH


def _activate_database(path: Path) -> None:
    os.environ[modelsdotdev_data.DATABASE_PATH_ENV] = str(path)


def _read_db_metadata(path: Path) -> dict[str, str] | None:
    if not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute("SELECT key, value FROM metadata").fetchall()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    return {str(key): str(value) for key, value in rows}


def _status_from_db(path: Path, *, refreshed_at: datetime | None = None) -> CatalogStatus | None:
    metadata = _read_db_metadata(path)
    if metadata is None:
        return None
    try:
        provider_count = int(metadata["provider_count"]) if metadata.get("provider_count") else None
        model_count = int(metadata["model_count"]) if metadata.get("model_count") else None
    except ValueError:
        return None
    return CatalogStatus(
        db_path=path,
        generated_at=_parse_dt(metadata.get("generated_at")),
        refreshed_at=refreshed_at,
        source=metadata.get("source"),
        provider_count=provider_count,
        model_count=model_count,
    )


def _read_status_file() -> CatalogStatus | None:
    path = _status_file_path()
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict) or data.get("version") != _STATUS_VERSION:
        return None
    db_path_raw = data.get("db_path")
    if not isinstance(db_path_raw, str):
        return None
    db_path = Path(db_path_raw)
    if not db_path.is_file():
        return None
    return CatalogStatus(
        db_path=db_path,
        generated_at=_parse_dt(data.get("generated_at") if isinstance(data.get("generated_at"), str) else None),
        refreshed_at=_parse_dt(data.get("refreshed_at") if isinstance(data.get("refreshed_at"), str) else None),
        source=data.get("source") if isinstance(data.get("source"), str) else None,
        provider_count=int(data["provider_count"]) if isinstance(data.get("provider_count"), int) else None,
        model_count=int(data["model_count"]) if isinstance(data.get("model_count"), int) else None,
    )


def _write_status_file(status: CatalogStatus) -> None:
    path = _status_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": _STATUS_VERSION,
        "db_path": str(status.db_path),
        "generated_at": None if status.generated_at is None else status.generated_at.isoformat(),
        "refreshed_at": None if status.refreshed_at is None else status.refreshed_at.isoformat(),
        "source": status.source,
        "provider_count": status.provider_count,
        "model_count": status.model_count,
    }
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def current_catalog_status() -> CatalogStatus | None:
    custom = _custom_db_path()
    if custom.is_file():
        status = _read_status_file()
        if status is not None and status.db_path == custom:
            return status
        return _status_from_db(custom)
    return _status_from_db(bundled_db_path())


def catalog_is_stale(
    status: CatalogStatus | None, *, now: datetime | None = None, age_max: float | None = None,
) -> bool:
    if status is None:
        return True
    checked_at = status.checked_at
    if checked_at is None:
        return True
    current = datetime.now(tz=UTC) if now is None else now.astimezone(UTC)
    if age_max is None:
        age_max = float(_policy("MODEL_CATALOG_AGE_MAX"))
    if current - checked_at >= timedelta(seconds=age_max):
        return True
    try:
        with closing(sqlite3.connect(status.db_path.resolve().as_uri() + "?mode=ro", uri=True)) as connection:
            return connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_release_dates'"
            ).fetchone() is None
    except sqlite3.Error:
        return True


def refresh_catalog(*, force: bool = False) -> CatalogStatus:
    current = current_catalog_status()
    if not force and not catalog_is_stale(current):
        assert current is not None
        _activate_database(current.db_path)
        return current

    output = _custom_db_path()
    output.parent.mkdir(parents=True, exist_ok=True)
    _generate_database(output=output)
    with _catalog_lock:
        _activate_database(output)
        status = record_refreshed(output)
        reset_caches()
    return status


def record_refreshed(db_path: Path, *, refreshed_at: datetime | None = None) -> CatalogStatus:
    """Write the status file that records the catalog at ``db_path`` as
    refreshed at ``refreshed_at`` (now by default), and return that status."""
    status = _status_from_db(db_path, refreshed_at=refreshed_at or datetime.now(tz=UTC))
    if status is None:
        raise RuntimeError(f"refreshed models.dev catalog missing metadata: {db_path}")
    _write_status_file(status)
    return status


# The catalog database the lookups held were read from: when another process
# replaces it, they are dropped.
_seen_db: list = []

# The last catalog check, by what decided it: the catalog and status files as
# they stood and the refresh settings. Every model call asks several times;
# for CATALOG_CHECK_S the answer is reused instead of opening the database
# again.
_checked: dict[tuple, tuple[float, CatalogStatus | None]] = {}
CATALOG_CHECK_S = 60.0

# Seconds a background refresh has to itself before another may be started.
REFRESH_CLAIM_S = 300.0


def ensure_fresh_catalog(*, force: bool = False) -> CatalogStatus | None:
    """The catalog to look models up in, without waiting on models.dev: a
    stale one is used as it is while a process of its own refreshes it, and
    the lookups read the new one once it lands. ``force`` refreshes here and
    raises when that fails."""
    if force:
        return _ensure_fresh_catalog(force=True)
    with _catalog_lock:
        path = _custom_db_path()
        db = (path, paths.file_stamp(path))
        key = (db, paths.file_stamp(_status_file_path()),
               _policy("MODEL_CATALOG_AUTO_REFRESH"), _policy("MODEL_CATALOG_AGE_MAX"))
        checked = _checked.get(key)
        if checked is not None and time.monotonic() - checked[0] < CATALOG_CHECK_S:
            return checked[1]
        status = _ensure_fresh_catalog(force=False)
        if _seen_db != [db]:
            if _seen_db:
                reset_caches()
            _seen_db[:] = [db]
        _checked.clear()
        _checked[key] = (time.monotonic(), status)
        return status


def _ensure_fresh_catalog(*, force: bool) -> CatalogStatus | None:
    if force:
        return refresh_catalog(force=True)
    current = current_catalog_status()
    if current is not None:
        _activate_database(current.db_path)
    if _policy("MODEL_CATALOG_AUTO_REFRESH") and catalog_is_stale(current):
        refresh_in_background()
    return current


def _refresh_claim_path() -> Path:
    return paths.model_catalog_dir() / "refresh.claim"


def refresh_in_background() -> bool:
    """Start `python -m js.catalog_refresh` detached from this process, unless
    one was started in the last REFRESH_CLAIM_S. It outlives a short run, and
    says nothing. True when it started one."""
    claim = _refresh_claim_path()
    try:
        claim.parent.mkdir(parents=True, exist_ok=True)
        # Launchers arbitrate on the directory. The worker can acquire its
        # download lock on the claim file as soon as it starts.
        with oslock.held(claim.parent, oslock.EXCLUSIVE, wait=False):
            try:
                if time.time() - claim.stat().st_mtime < REFRESH_CLAIM_S:
                    return False
            except FileNotFoundError:
                pass
            claim.touch()
            _start_refresher(float(_policy("MODEL_CATALOG_AGE_MAX")))
    except OSError:
        return False
    return True


def _start_refresher(age_max: float) -> None:
    subprocess.Popen(
        [sys.executable, "-m", "js.catalog_refresh", str(age_max)],
        env={**os.environ, "JS_HOME": str(paths.home())}, cwd=str(paths.home()),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True)


def refresh_if_older(age_max: float) -> bool:
    """Refresh the catalog unless it was checked within ``age_max`` seconds or
    another process is refreshing it now. True when it refreshed."""
    claim = _refresh_claim_path()
    claim.parent.mkdir(parents=True, exist_ok=True)
    with open(claim, "a") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        current = current_catalog_status()
        if current is not None and current.db_path == _custom_db_path() and not catalog_is_stale(
            current, age_max=age_max,
        ):
            return False
        refresh_catalog(force=True)
        return True


def run_refresh_model_catalog(args: argparse.Namespace) -> int | None:
    """`js --refresh-model-catalog`: refresh the catalog now. Exits 1 when the
    refresh fails and 0 when it is the only mode on the command line; None lets
    the mode beside it run."""
    if not force_refresh_model_catalog():
        return 1
    if (
        args.prompt is None
        and not args.commit
        and args.compact is None
        and args.target is None
        and args.bench is None
        and not args.migrate_config
    ):
        return 0
    return None


def force_refresh_model_catalog() -> bool:
    try:
        status = ensure_fresh_catalog(force=True)
    except Exception as e:  # noqa: BLE001
        msgs.say(msgs.CATALOG_REFRESH_FAILED, error=f"{type(e).__name__}: {e}")
        return False
    checked_at = status.refreshed_at or status.generated_at
    stamp = checked_at.isoformat(timespec="seconds") if checked_at else "unknown"
    models = "?" if status.model_count is None else str(status.model_count)
    providers_count = "?" if status.provider_count is None else str(status.provider_count)
    msgs.say(msgs.CATALOG_REFRESHED, stamp=stamp, providers=providers_count, models=models, path=status.db_path)
    return _refresh_opencode_go_prices()


def _refresh_opencode_go_prices() -> bool:
    """Fetch opencode-go's price list now when one of the logins is
    opencode-go's: with MODEL_CATALOG_AUTO_REFRESH off, this is how a stale
    one is renewed. False when the fetch failed."""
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


def _is_wrapper_request(catalog_id: str, request: str) -> bool:
    """True when ``request`` is ``catalog_id`` plus a wrapper suffix, e.g. the
    catalog id ``deepseek-v4-pro`` against the request ``deepseek-v4-pro:cloud``.

    Requires an exact prefix match followed by a boundary that is not itself
    part of a bare model slug (letters, digits, ``-`` and ``.`` continue one), so a
    genuinely distinct sibling model — ``gpt-5-mini-2026`` against the catalog
    id ``gpt-5`` — is rejected: ``-`` continues the slug, it isn't a wrapper
    marker like ``:``.
    """
    if not request.startswith(catalog_id):
        return False
    tail = request[len(catalog_id):]
    return not tail or not (tail[0].isalnum() or tail[0] in "-.")


@_catalog_cache(maxsize=512)
def lookup_limits(model_id: str, provider_id: str | None = None) -> ModelLimits | None:
    """Resolve exact IDs, routed names and newest dated family aliases.

    Explicit catalog providers retain their own limits. Routed names prefer
    the model maker; latest aliases compare release dates within the family.
    """

    model_id, provider_id = _normalize_request(model_id, provider_id)
    candidates = _provider_candidates(provider_id)

    # A provider-pinned exact id answers first, `-latest` ids included: OpenAI
    # ships real ids like gpt-5.2-chat-latest with their own limits.
    for candidate in candidates:
        model = modelsdotdev.get_model_by_id(f"{candidate}:{model_id}")
        if model is not None:
            limits = getattr(model, "limits", None)
            return ModelLimits(
                provider_id=model.provider_id,
                model_id=model.id,
                context_window=None if limits is None else limits.context,
                max_output_tokens=None if limits is None else limits.output,
                max_input_tokens=None if limits is None else limits.input,
            )

    matched, method = model_matching.match_routed(model_id, _all_models())
    if matched is not None:
        return ModelLimits(
            provider_id=matched.provider_id, model_id=matched.model_id,
            context_window=matched.context_window, max_output_tokens=matched.max_output_tokens,
            max_input_tokens=matched.max_input_tokens, release_date=matched.release_date,
            match_method=method,
        )

    exact_matches = [row for row in _all_models() if row.model_id == model_id]
    if exact_matches:
        for candidate in candidates:
            for row in exact_matches:
                if row.provider_id == candidate:
                    return ModelLimits(
                        provider_id=row.provider_id,
                        model_id=row.model_id,
                        context_window=row.context_window,
                        max_output_tokens=row.max_output_tokens,
                        max_input_tokens=row.max_input_tokens,
                    )
        row = exact_matches[0]
        return ModelLimits(
            provider_id=row.provider_id,
            model_id=row.model_id,
            context_window=row.context_window,
            max_output_tokens=row.max_output_tokens,
            max_input_tokens=row.max_input_tokens,
        )

    request = model_id.lower()
    pattern_matches = [row for row in _all_models() if _is_wrapper_request(row.model_id.lower(), request)]
    if not pattern_matches:
        return None

    def _rank(row: _ModelRow) -> tuple[int, int, int, str]:
        preferred = 1 if row.provider_id in candidates else 0
        provider_hint = 1 if row.provider_id.lower() in request else 0
        return (preferred, provider_hint, len(row.model_id), row.provider_id)

    row = sorted(pattern_matches, key=_rank, reverse=True)[0]
    return ModelLimits(
        provider_id=row.provider_id,
        model_id=row.model_id,
        context_window=row.context_window,
        max_output_tokens=row.max_output_tokens,
        max_input_tokens=row.max_input_tokens,
    )


def _cached_server_metadata(model_id: str, provider_id: str | None):
    model_id, provider_id = _normalize_request(model_id, provider_id)
    if provider_id is None:
        return None, model_id, None
    provider_id = providers.normalize_provider_id(provider_id) or provider_id
    try:
        from . import logins

        provider_metadata = logins.load_model_cache_metadata().get(provider_id, {})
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


def context_window(model_id: str, provider_id: str | None = None, *, refresh=None) -> int | None:
    (ensure_fresh_catalog if refresh is None else refresh)()
    limits = lookup_limits(model_id, provider_id)
    return None if limits is None else limits.context_window


def max_output_tokens(model_id: str, provider_id: str | None = None, *, refresh=None) -> int | None:
    (ensure_fresh_catalog if refresh is None else refresh)()
    limits = lookup_limits(model_id, provider_id)
    return None if limits is None else limits.max_output_tokens


def resolve_max_output(model_id: str, provider_id: str | None = None) -> int | None:
    """Per-model output cap from server cache or models.dev metadata, else unset."""
    cached = cached_server_limits(model_id, provider_id)
    if cached is not None and cached.max_output_tokens is not None:
        return cached.max_output_tokens
    return max_output_tokens(model_id, provider_id)


# Providers that are the user's own hardware: a call there costs nothing,
# whatever model it runs. The one place the route, not the model, sets the
# price. `local` is the owner's own GPU login; a registry provider marked
# `local` (ollama, llama.cpp) is a server on this box.
OWN_HARDWARE_PROVIDERS = frozenset({"local"})
FREE_TIERS = (modelsdotdev.Cost(input=0.0, output=0.0, min_context=0, cache_read=0.0, cache_write=0.0),)
# Whose row prices a model its maker does not price, after the route's own
# and before any other seller.
PRICE_FALLBACK_PROVIDERS = ("opencode", "openrouter")


def model_prices(model_id: str, provider_id: str | None = None) -> tuple[Any, ...] | None:
    """The models.dev price tiers of the model a call ran on, in dollars per
    million tokens, lowest ``min_context`` first; None when the catalog has no
    price for it.

    The price is the MODEL's, whatever route the call took: `cpa/claude-opus-5`
    costs what anthropic charges, and `cpa/exp/free/deepseek-flash-latest`
    what deepseek charges for DeepSeek V4.1 Flash (`price_rows`). A model its
    maker does not price costs what the route charges when the catalog has
    the route's row of it, else opencode's, openrouter's, any seller's. The one
    exception is the user's own hardware (`OWN_HARDWARE_PROVIDERS`), which
    costs $0. A stale catalog is refreshed in the background when
    auto-refresh is enabled.
    """
    ensure_fresh_catalog()
    return _model_prices(model_id, provider_id)


def own_hardware(provider_id: str | None) -> bool:
    """Whether ``provider_id`` is the user's own hardware, priced at $0."""
    if not provider_id:
        return False
    normalized = providers.normalize_provider_id(provider_id) or provider_id
    if normalized in OWN_HARDWARE_PROVIDERS:
        return True
    provider = providers.get_provider(normalized)
    return provider is not None and provider.local


@_catalog_cache(maxsize=1)
def _rows_by_name() -> dict[str, tuple[_ModelRow, ...]]:
    """Every catalog row under its model's `name_key`."""
    found: dict[str, list[_ModelRow]] = {}
    for row in _all_models():
        found.setdefault(model_matching.name_key(row.model_id), []).append(row)
    return {name: tuple(rows) for name, rows in found.items()}


def _routes(model_id: str, provider_id: str | None) -> tuple[str, ...]:
    """The catalog providers a call goes through: its provider, and a provider
    named by a route segment of the model id (`opencode-go` in cpa's
    `opencode-go/deepseek-v4.1-flash`)."""
    found = list(_provider_candidates(provider_id, include_sdk=False))
    for segment in model_id.split("/")[:-1]:
        normalized = providers.normalize_provider_id(segment)
        if normalized and providers.get_provider(normalized) is not None:
            found += _provider_candidates(normalized, include_sdk=False)
    return tuple(dict.fromkeys(found))


def price_rows(model_id: str, routes: tuple[str, ...] = ()) -> list[str]:
    """The catalog rows (`provider:model`) that may price ``model_id``, best
    first: the rows of every spelling of the model (`model_matching.same_model`),
    its maker's first (claude: anthropic, deepseek: deepseek, glm: zai), then
    the row of a provider in ``routes`` the call went through, which is what
    it charged (opencode-go's deepseek-v4.1-flash-fast), then
    `PRICE_FALLBACK_PROVIDERS`, then every other seller by name. A name the
    catalog does not know is retried without a `:tag` (`gpt-5:cloud`), then
    without an effort suffix (`gpt-6-luna-high`)."""
    index = _rows_by_name()
    key = model_matching.name_key(model_id)
    rows: list[_ModelRow] = []
    for request in dict.fromkeys((model_id, key.split(":", 1)[0], model_matching.without_effort(key))):
        names = model_matching.same_model(request)
        rows = [row for name in names for row in index.get(name, ())]
        if rows:
            break
    if not rows:
        return []
    # The maker of any spelling: a misspelt name (`deepeek-v4.1-1214`) is
    # still deepseek's model.
    maker = next((found for name in names if (found := model_matching.makers(name))), ())
    fallback = PRICE_FALLBACK_PROVIDERS

    def rank(row: _ModelRow) -> tuple:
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
            return tuple(sorted(tiers, key=lambda tier: tier.min_context or 0))
    return None
