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
import json
import os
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
        _accepts_image_input.cache_clear()
        _image_inputs.cache_clear()
        _probe_answers.clear()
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
    name taking image says yes. Returns None when the catalog has never heard
    of the model, so the caller can fall back.
    """
    (ensure_fresh_catalog if refresh is None else refresh)()
    return _accepts_image_input(model_id)


@_catalog_cache(maxsize=256)
def _accepts_image_input(model_id: str) -> bool | None:
    wanted = _bare_model_name(model_id)
    if not wanted:
        return None
    matched, _method = model_matching.match_routed(model_id, _all_models())
    if matched is not None:
        return matched.image_input
    return _image_inputs().get(wanted)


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


def _models_payload_for_model(payload: Any, model_id: str) -> Any:
    entries = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return payload
    for entry in entries:
        if isinstance(entry, dict) and entry.get("id") == model_id:
            return entry
    return entries[0] if len(entries) == 1 else None


def _probe_openai_context_window(base_url: str, model_id: str) -> int | None:
    payload = _request_json("GET", _join_url(base_url, "models"))
    parsed = _served_context_window(_models_payload_for_model(payload, model_id))
    if parsed is not None:
        return parsed

    model_path = quote(model_id, safe="")
    payload = _request_json("GET", _join_url(base_url, f"models/{model_path}"))
    return _served_context_window(payload)


def _probe_ollama_context_window(base_url: str, model_id: str) -> int | None:
    payload = _request_json(
        "POST",
        _join_url(_server_root_url(base_url), "api/show"),
        json_body={"model": model_id},
    )
    return _served_context_window(payload)


def _probe_llamacpp_context_window(base_url: str, model_id: str) -> int | None:
    url = _join_url(_server_root_url(base_url), f"props?model={quote(model_id, safe='')}")
    payload = _request_json("GET", url)
    return _served_context_window(payload)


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
    probe_kind = "openai" if provider.transport in _OPENAI_PROBE_TRANSPORTS else provider.transport
    return _probe_local_context_window_cached(probe_kind, resolved_base_url.rstrip("/"), model_id)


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


def model_prices(model_id: str, provider_id: str | None = None) -> tuple[Any, ...] | None:
    """The models.dev price tiers of the model a call ran on, in dollars per
    million tokens, lowest ``min_context`` first; None when the catalog has no
    price for it.

    A call with a provider is priced only by that provider's own catalog row,
    so a local server running a model that some
    API sells is not charged that API's price. A call with no
    provider goes through the gateway and is priced by the routed row. A stale
    catalog is refreshed in the background when auto-refresh is enabled.
    """
    ensure_fresh_catalog()
    return _model_prices(model_id, provider_id)


@_catalog_cache(maxsize=256)
def _model_prices(model_id: str, provider_id: str | None) -> tuple[Any, ...] | None:
    names = [f"{candidate}:{model_id}" for candidate in _provider_candidates(provider_id, include_sdk=False)]
    bare_model, bare_provider = _normalize_request(model_id, provider_id)
    if bare_provider:
        names += [f"{candidate}:{bare_model}" for candidate in _provider_candidates(bare_provider, include_sdk=False)]
    else:
        limits = lookup_limits(bare_model, None)
        if limits is not None and limits.provider_id is not None:
            names.append(f"{limits.provider_id}:{limits.model_id}")
    for name in names:
        model = modelsdotdev.get_model_by_id(name)
        tiers = getattr(model, "cost", None) if model is not None else None
        if tiers:
            return tuple(sorted(tiers, key=lambda tier: tier.min_context or 0))
    return None
