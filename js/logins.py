"""Multi-provider login state and cached model lists.

Logins live in ~/.js/etc/auth, the model lists they report in ~/.js/var/cache.  Provider ids
are user-facing js ids; the registry decides the SDK/API shape used at runtime.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import time
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import ai
import tomli_w
from ai.providers.openai import errors as openai_errors
from ai.providers.openai.provider import OpenAICompatibleProvider

from . import (
    atomic,
    login_defaults,
    messages as msgs,
    oslock,
    output,
    paths,
    providers,
    served_limits,
)

_CONFIG_DIR_OVERRIDE: Path | None = None
_LOGINS_FILE = "logins.toml"
_CACHE_FILE = "models-cache.json"
# How long a caller waits for the store lock.
_LOCK_TIMEOUT_S = 30.0
_LOCK_POLL_S = 0.05
# The unreadable stores and key links already told about: (which, why).
_told: set[tuple[str, str]] = set()


class KeyLinkError(ValueError):
    """A linked file could not supply a key."""


def is_key_link(text: str | None) -> bool:
    return text is not None and text.startswith("file:")


def read_key_link(text: str) -> str:
    """Read file:PATH or the last assignment to VAR in file:PATH:VAR."""
    target = text.removeprefix("file:")
    filename, sep, var = target.rpartition(":")
    if not sep or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var):
        filename, var = target, ""
    path = Path(filename)
    try:
        path = path.expanduser()
        contents = path.read_text(encoding="utf-8")
    except (OSError, ValueError, RuntimeError) as exc:
        error = exc.strerror if isinstance(exc, OSError) and exc.strerror else str(exc)
        raise KeyLinkError(msgs.KEY_LINK_UNREADABLE.said(path=path, error=error)) from exc
    if not var:
        key = contents.strip()
        if not key:
            raise KeyLinkError(msgs.KEY_LINK_EMPTY.said(path=path))
        return key

    assignment = re.compile(rf"\s*(?:export\s+)?{var}\s*=\s*(.*?)\s*")
    for line in reversed(contents.splitlines()):
        if match := assignment.fullmatch(line):
            key = match[1]
            if len(key) >= 2 and key[0] in "'\"" and key[-1] == key[0]:
                key = key[1:-1]
            if key:
                return key
            break
    raise KeyLinkError(msgs.KEY_LINK_NO_VAR.said(var=var, path=path))


class LoginStoreBusyError(RuntimeError):
    """The login store lock was not acquired within the timeout."""


class LoginsCorruptError(RuntimeError):
    """logins.toml exists but failed to parse.

    Raised only by the write path (save_login/remove_login): rewriting the
    file from a load that silently swallowed a parse error would truncate
    every other saved login down to whatever this one call knows about.
    load_logins() itself stays lenient (returns {}) for plain reads, since
    those run on every route/picker call and must never crash a turn.
    """


def set_config_dir(path: Path | None) -> None:
    """Override the directory used for logins/cache. Tests use this."""
    global _CONFIG_DIR_OVERRIDE
    _CONFIG_DIR_OVERRIDE = path


def _config_dir() -> Path:
    return _CONFIG_DIR_OVERRIDE or paths.login_store_dir()


def _logins_path() -> Path:
    return _config_dir() / _LOGINS_FILE


def _cache_path() -> Path:
    """The model-list cache: `var/cache/models-cache.json`, or beside the
    logins in a directory `set_config_dir` named."""
    return _CONFIG_DIR_OVERRIDE / _CACHE_FILE if _CONFIG_DIR_OVERRIDE else paths.models_cache_file()


def lock_path() -> Path:
    """What the store lock is taken on: the directory holding ``logins.toml``.

    flock belongs to an open file description, and ``logins.toml`` itself is
    replaced by ``os.replace`` on every save, so a lock on the data file would
    be lost with the old inode. The directory is never replaced.
    """
    return _config_dir()


@contextlib.contextmanager
def hold_login_lock(timeout_s: float = _LOCK_TIMEOUT_S) -> Iterator[None]:
    """Hold the cross-process store lock for the block. It does not nest.

    Non-blocking flock in a sleep loop, never a blocking flock: a blocking
    flock has no timeout, and a caller must not hang forever behind a
    stuck holder. Raises LoginStoreBusyError on timeout.
    """
    _ensure_config_dir()
    store = lock_path()
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            fd = oslock.take(store, oslock.EXCLUSIVE, wait=False)
            break
        except oslock.Busy:
            if time.monotonic() >= deadline:
                raise LoginStoreBusyError(msgs.LOGIN_STORE_HELD_BY_ANOTHER_PROCESS_FOR_S.format(
                    store=store, timeout_s=timeout_s)) from None
        time.sleep(_LOCK_POLL_S)
    try:
        yield
    finally:
        os.close(fd)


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


def is_name(text: str) -> bool:
    """Whether ``text`` can be a login's name."""
    return re.fullmatch(r"[A-Za-z0-9_.-]+", text) is not None


def known_provider(provider_id: str) -> providers.ProviderDef | None:
    """The provider js itself knows under ``provider_id``, or None: a saved
    login of your own is not one."""
    wanted = _normalize_provider_id(provider_id)
    return next((provider for provider in providers.login_providers() if provider.id == wanted), None)


def keyless(provider: providers.ProviderDef) -> bool:
    """Whether a login to ``provider`` can do without a key."""
    return not provider.requires_api_key or provider.local or not provider.established


def env_key(provider: providers.ProviderDef) -> tuple[str, str] | None:
    """The first of ``provider``'s key variables the environment sets, and
    its value."""
    for name in provider.api_key_env:
        if os.environ.get(name):
            return name, os.environ[name]
    return None


def get_login(provider_id: str) -> Login | None:
    """The stored login for ``provider_id``, or None."""
    return _current_store().logins.get(_normalize_provider_id(provider_id))


@dataclass
class Login:
    # User-facing saved provider name, e.g. "deepseek", "mimo", "my-proxy".
    provider_id: str
    # SDK/API shape used to talk to it. None means the provider registry decides.
    sdk_provider_id: str | None = None
    # Exact login shape selected by the operator, e.g. openai-responses vs
    # openai-completions. None means legacy stores use sdk_provider_id mapping.
    shape_provider_id: str | None = None
    provider_base_url: str | None = None
    provider_api_key: str | None = None
    provider_headers: dict[str, str] = field(default_factory=dict)
    # Setting values a run routed here takes (js.login_defaults): for the
    # server, and per model id on top of those. None (a login built by a
    # login flow) keeps what the saved login has; {} clears it.
    defaults: dict[str, Any] | None = None
    model_defaults: dict[str, dict[str, Any]] | None = None
    # Stored instead of provider_api_key; resolved only on load.
    provider_api_key_link: str | None = None

    @property
    def effective_provider_id(self) -> str:
        if self.sdk_provider_id:
            return self.sdk_provider_id
        provider = providers.get_provider(self.provider_id)
        if provider is not None and provider.effective_sdk_provider_id:
            return provider.effective_sdk_provider_id
        return self.provider_id


@dataclass(frozen=True)
class ModelCacheMetadata:
    # Served context/window limit from the endpoint. This intentionally excludes
    # training-only hints such as n_ctx_train.
    context_window: int | None = None
    max_output_tokens: int | None = None
    max_input_tokens: int | None = None
    # Training/context ceiling hint. Useful to cap an external fallback, but not
    # a served hard limit by itself.
    training_context_window: int | None = None


_TRAINING_CONTEXT_KEYS = {"n_ctx_train", "training_context_window", "train_context_window"}
_MAX_OUTPUT_KEYS = {
    "max_output_tokens",
    "max_completion_tokens",
    "output_token_limit",
    "max_new_tokens",
    "max_tokens",
}
_MAX_INPUT_KEYS = {"max_input_tokens", "input_token_limit"}

def _ensure_config_dir() -> None:
    _config_dir().mkdir(parents=True, exist_ok=True)


def _write_logins_toml(data: dict[str, dict[str, Any]]) -> None:
    """Write logins.toml atomically: temp file in the same dir, then rename.

    The old O_TRUNC-in-place write left a window where a crash/Ctrl-C mid-dump
    truncated the real file; os.replace() is atomic on the same filesystem so
    readers only ever see the old file or the fully-written new one.
    """
    _ensure_config_dir()
    path = _logins_path()
    atomic.write(path, tomli_w.dumps(data).encode("utf-8"), mode=0o600)


_STR_FIELDS = (
    "sdk_provider_id",
    "shape_provider_id",
    "provider_base_url",
    "provider_api_key",
    "provider_api_key_link",
)
_KNOWN_FIELDS = frozenset(f.name for f in fields(Login))


class _BadSection(ValueError):
    """A logins.toml section whose values have the wrong shape."""


def _optional_str(raw: dict[str, Any], name: str) -> str | None:
    value = raw.get(name)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise _BadSection(msgs.LOGIN_STORE_MUST_BE_A_STRING_NOT.format(name=name, __name__=type(value).__name__))
    return value


def _login_from_section(provider_id: str, raw: dict[str, Any]) -> Login:
    """Build a Login from one TOML table; raises _BadSection on wrong types."""
    stored_id = raw.get("provider_id", provider_id)
    if not isinstance(stored_id, str) or not stored_id.strip():
        raise _BadSection(msgs.LOGIN_STORE_PROVIDER_ID_MUST_BE_A_NON_EMPTY.format(stored_id=stored_id))
    headers_raw = raw.get("provider_headers")
    if headers_raw is None:
        headers_raw = {}
    if not isinstance(headers_raw, dict):
        raise _BadSection(msgs.LOGIN_STORE_PROVIDER_HEADERS_MUST_BE_A_TABLE.format())
    strings = {name: _optional_str(raw, name) for name in _STR_FIELDS}
    defaults_raw = raw.get("defaults") or {}
    model_defaults_raw = raw.get("model_defaults") or {}
    if not isinstance(defaults_raw, dict):
        raise _BadSection(msgs.LOGIN_STORE_DEFAULTS_MUST_BE_A_TABLE.format())
    if not isinstance(model_defaults_raw, dict) or not all(
            isinstance(v, dict) for v in model_defaults_raw.values()):
        raise _BadSection(msgs.LOGIN_STORE_MODEL_DEFAULTS_MUST_BE_A_TABLE_OF.format())

    model_defaults = {str(model): login_defaults.checked(values) for model, values in model_defaults_raw.items()}
    return Login(
        provider_id=providers.normalize_provider_id(stored_id) or stored_id,
        provider_headers={str(k): str(v) for k, v in headers_raw.items()},
        defaults=login_defaults.checked(defaults_raw),
        model_defaults={model: values for model, values in model_defaults.items() if values},
        **strings,
    )


@dataclass(frozen=True)
class _Store:
    """One parse of logins.toml: the usable logins, and the file's tables, a
    usable login's under its id. A write changes one of those tables and
    writes them all back, so what js cannot read there survives it."""

    ident: tuple | None
    logins: dict[str, Login]
    tables: dict[str, Any]


_EMPTY_STORE = _Store(None, {}, {})


def _parse_store(ident: tuple, data: dict[str, Any]) -> _Store:
    """The usable logins of a parsed logins.toml. A section whose values have
    the wrong shape (a hand edit, ``provider_id = 5``) is named and left out."""
    logins: dict[str, Login] = {}
    tables: dict[str, Any] = {}
    unusable: dict[str, Any] = {}
    for provider_id, raw in data.items():
        try:
            if not isinstance(raw, dict):
                raise _BadSection("not a table")
            login = _login_from_section(provider_id, raw)
        except _BadSection as exc:
            unusable[provider_id] = raw
            output.notice(msgs.ENV_SETTING_IGNORED, name=f"logins.toml [{provider_id}]", error=exc)
            continue
        key = _normalize_provider_id(provider_id)
        logins[key], tables[key] = login, raw
    return _Store(ident, logins, unusable | tables)


def _file_ident(path: Path) -> tuple | None:
    """(path, dev, ino, size, mtime_ns) or None when the file is absent.
    Any other OSError (EACCES on the parent, say) propagates: unreadable is
    not the same as missing."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    return (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _read_store(*, strict: bool = False) -> _Store:
    """Parse logins.toml now and keep the result. An empty store when the
    file is missing, unreadable or not TOML. Writers use ``strict``, which
    raises for the last two instead: rewriting a file that could not be read
    would drop every login in it."""
    global _loaded
    _loaded = _EMPTY_STORE
    path = _logins_path()
    try:
        ident = _file_ident(path)
        if ident is None:
            return _loaded
        with path.open("rb") as f:
            tables = tomllib.load(f)
    except (OSError, ValueError) as exc:
        if strict:
            raise LoginsCorruptError(
                msgs.LOGIN_STORE_EXISTS_BUT_FAILED_TO_PARSE_AS_TOML.format(path=path, exc=exc)) from exc
        _tell_once(str(path), exc, msgs.LOGINS_UNREADABLE, path=path)
        return _loaded
    _loaded = _parse_store(ident, tables)
    return _loaded


def _current_store() -> _Store:
    """The kept parse while the file is unchanged, else a fresh one."""
    try:
        ident = _file_ident(_logins_path())
    except OSError:
        ident = None
    if ident is None:
        return _EMPTY_STORE
    return _loaded if _loaded.ident == ident else _read_store()


def _tell_once(which: str, exc: Exception, message: msgs.Message, **fields: Any) -> None:
    problem = (which, str(exc))
    if problem not in _told:
        _told.add(problem)
        output.notice(message, error=str(exc), **fields)


def _resolved_logins(store: _Store) -> dict[str, Login]:
    """Read key files on every load, never keeping their values in the store."""
    loaded = dict(store.logins)
    for name, login in store.logins.items():
        link = login.provider_api_key_link
        if not link:
            continue
        try:
            key = read_key_link(link)
        except KeyLinkError as exc:
            key = None
            _tell_once(name, exc, msgs.KEY_LINK_BROKEN, name=name, link=link)
        loaded[name] = replace(login, provider_api_key=key)
    return loaded


def load_logins() -> dict[str, Login]:
    """Return map provider_id -> Login.

    A malformed file is named once and degrades to {} here — this runs on
    every routing/picker call and must never crash a turn; the write path
    raises instead (`_read_store`).
    A single section with wrong-typed values (valid TOML, bad shape) is
    skipped with one warning and quarantined: the other logins load, and a
    later save writes the bad section back untouched.

    The file is parsed once per version of it: the result is kept with the
    file's identity (path, device, inode, size, mtime) and returned again,
    as a copy, while the file is unchanged. A write from this process or
    another one changes that identity and the next call parses again.
    """
    return _resolved_logins(_current_store())


_loaded: _Store = _EMPTY_STORE


def _login_row(login: Login) -> dict[str, Any]:
    row = {k: v for k, v in asdict(login).items() if v not in (None, {}, [])}
    if login.provider_api_key_link:
        row.pop("provider_api_key", None)
    return row


def _with_login(store: _Store, login: Login) -> dict[str, Any]:
    """``store``'s tables with ``login``'s in it; the keys the login's table
    had that this js does not know are kept."""
    pid = login.provider_id
    had = store.tables[pid] if pid in store.logins else {}
    unknown = {key: value for key, value in had.items() if key not in _KNOWN_FIELDS}
    return store.tables | {pid: _login_row(login) | unknown}


def save_login(login: Login) -> None:
    """Add or update a provider login and persist.

    Load-modify-write under the store lock, so two processes saving at once
    cannot drop each other's change. Raises LoginsCorruptError instead of
    proceeding if the existing file fails to parse.
    """
    with hold_login_lock():
        _save_into(_read_store(strict=True), login)


def _save_into(store: _Store, login: Login) -> None:
    """Write ``store`` back with ``login`` in it, under the caller's store lock."""
    login = replace(login, provider_id=_normalize_provider_id(login.provider_id))
    previous = store.logins.get(login.provider_id)
    if previous is not None:
        login = replace(
            login,
            defaults=previous.defaults if login.defaults is None else login.defaults,
            model_defaults=previous.model_defaults if login.model_defaults is None else login.model_defaults,
        )
    _write_logins_toml(_with_login(store, login))


# What CLIProxyAPI's root route answers (its internal/api/server_routes.go).
CLIPROXYAPI_ROOT_MESSAGE = "CLI Proxy API Server"


def cliproxyapi_problem(base_url: str | None, timeout: float = 10) -> str:
    """"" when ``base_url`` (server root, or its /v1) is a CLIProxyAPI server,
    by what its root GET / answers; else one line saying it is not and why."""
    import urllib.request

    root = (base_url or "").strip().rstrip("/").removesuffix("/v1")
    if not root:
        return "the login has no base URL, so it is not a CLIProxyAPI endpoint"
    try:
        with urllib.request.urlopen(root + "/", timeout=timeout) as resp:
            answer = json.loads(resp.read())
    except Exception as exc:  # noqa: BLE001 - whatever failed, it was not shown to be CLIProxyAPI
        return f"{root} is not a CLIProxyAPI endpoint (GET / failed: {type(exc).__name__}: {exc})"
    if not isinstance(answer, dict) or answer.get("message") != CLIPROXYAPI_ROOT_MESSAGE:
        return f"{root} is not a CLIProxyAPI endpoint (GET / does not answer {CLIPROXYAPI_ROOT_MESSAGE!r})"
    return ""


def cpa_problem(login: Login) -> str:
    """Why a login named cpa is not CLIProxyAPI; "" when it is, and for
    every other login. It is saved all the same, with a warning."""
    return cliproxyapi_problem(login.provider_base_url) if login.provider_id == "cpa" else ""


def update_login(provider_id: str, update: Callable[[Login], Login]) -> Login | None:
    """Apply a config edit to the current login under the store lock."""
    with hold_login_lock():
        store = _read_store(strict=True)
        current = store.logins.get(_normalize_provider_id(provider_id))
        if current is None:
            return None
        updated = update(current)
        _save_into(store, updated)
        return updated


def _normalize_provider_id(provider_id: str) -> str:
    return providers.normalize_provider_id(provider_id) or provider_id


def rename_login(provider_id: str, new_provider_id: str) -> bool:
    """Move a saved login and its cache under the store lock, refusing collisions."""
    provider_id = _normalize_provider_id(provider_id)
    new_provider_id = new_provider_id.strip()
    if not is_name(new_provider_id):
        raise ValueError("Provider names must use letters, digits, '.', '_' or '-'.")
    new_provider_id = _normalize_provider_id(new_provider_id)
    with hold_login_lock():
        store = _read_store(strict=True)
        login = store.logins.get(provider_id)
        if login is None:
            return False
        if provider_id == new_provider_id:
            return True
        cache = _read_raw_model_cache()
        if not isinstance(cache, dict):
            raise ValueError("Model cache must be an object; provider unchanged.")
        occupied = {*store.tables, *cache, *(p.id for p in providers.login_providers())}
        if any(name.casefold() == new_provider_id.casefold() for name in occupied):
            raise ValueError(f"Provider name {new_provider_id!r} is already in use.")
        provider = next((p for p in providers.login_providers() if p.id == provider_id), None)
        renamed = replace(login, provider_id=new_provider_id,
                          sdk_provider_id=login.sdk_provider_id or (provider.effective_sdk_provider_id if provider else None),
                          shape_provider_id=login.shape_provider_id or (provider.id if provider else None),
                          provider_base_url=login.provider_base_url or (provider.default_base_url if provider else None))
        tables = _with_login(store, login)
        tables[new_provider_id] = tables.pop(provider_id) | _login_row(renamed)
        # Publish credentials before moving cache: a failed cache write can roll
        # back the login file without removing the source cache.
        _write_logins_toml(tables)
        try:
            if provider_id in cache:
                cache[new_provider_id] = cache.pop(provider_id)
                _write_raw_model_cache(cache)
        except BaseException:
            _write_logins_toml(store.tables)
            raise
    return True


def remove_login(provider_id: str) -> bool:
    """Remove a provider login. Returns True if it existed.

    Raises LoginsCorruptError instead of proceeding if the existing file
    fails to parse.
    """
    provider_id = _normalize_provider_id(provider_id)
    with hold_login_lock():
        store = _read_store(strict=True)
        existed = provider_id in store.logins
        if existed:
            _write_logins_toml({name: raw for name, raw in store.tables.items() if name != provider_id})
        # Also drop its cached models.
        records = _load_model_cache_records()
        if records.pop(provider_id, None) is not None:
            _write_model_cache_records(records)
    return existed


def _coerce_metadata(raw: Any) -> ModelCacheMetadata | None:
    if not isinstance(raw, dict):
        return None
    metadata = ModelCacheMetadata(
        context_window=served_limits.positive_int(raw.get("context_window")),
        max_output_tokens=served_limits.positive_int(raw.get("max_output_tokens")),
        max_input_tokens=served_limits.positive_int(raw.get("max_input_tokens")),
        training_context_window=served_limits.positive_int(raw.get("training_context_window")),
    )
    return metadata if any(asdict(metadata).values()) else None


def _metadata_from_model_payload(entry: Any) -> ModelCacheMetadata | None:
    if not isinstance(entry, dict):
        return None
    metadata = ModelCacheMetadata(
        context_window=served_limits.find_positive_int(entry, served_limits.SERVED_CONTEXT_KEYS),
        max_output_tokens=served_limits.find_positive_int(entry, _MAX_OUTPUT_KEYS),
        max_input_tokens=served_limits.find_positive_int(entry, _MAX_INPUT_KEYS),
        training_context_window=served_limits.find_positive_int(entry, _TRAINING_CONTEXT_KEYS),
    )
    return metadata if any(asdict(metadata).values()) else None


def metadata_from_openai_models_payload(payload: Any) -> dict[str, ModelCacheMetadata]:
    entries = payload.get("data") if isinstance(payload, dict) else payload
    if not isinstance(entries, list):
        return {}
    out: dict[str, ModelCacheMetadata] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model_id = entry.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            continue
        metadata = _metadata_from_model_payload(entry)
        if metadata is not None:
            out[model_id] = metadata
    return out


def _coerce_model_cache_records(data: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(data, dict):
        return {}
    records: dict[str, dict[str, Any]] = {}
    for provider_id, raw in data.items():
        if isinstance(raw, list):
            models = [str(m) for m in raw]
            metadata: dict[str, ModelCacheMetadata] = {}
        elif isinstance(raw, dict):
            models_raw = raw.get("models")
            if not isinstance(models_raw, list):
                continue
            models = [str(m) for m in models_raw]
            metadata = {}
            metadata_raw = raw.get("metadata")
            if isinstance(metadata_raw, dict):
                for model_id, item in metadata_raw.items():
                    parsed = _coerce_metadata(item)
                    if parsed is not None:
                        metadata[str(model_id)] = parsed
        else:
            continue
        records[str(provider_id)] = {"models": models, "metadata": metadata}
    return records


class _CacheUnreadable(RuntimeError):
    """models-cache.json exists but could not be parsed."""


def _read_raw_model_cache() -> Any:
    """What the cache file holds; {} when there is none."""
    try:
        with _cache_path().open("r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _read_model_cache_records() -> dict[str, dict[str, Any]]:
    """Parse the cache; raises _CacheUnreadable instead of pretending it is
    empty, so a writer never replaces a file it could not read."""
    try:
        return _coerce_model_cache_records(_read_raw_model_cache())
    except (OSError, ValueError) as exc:
        raise _CacheUnreadable(msgs.LOGIN_STORE__911.format(value=_cache_path(), exc=exc)) from exc


def _load_model_cache_records() -> dict[str, dict[str, Any]]:
    try:
        return _read_model_cache_records()
    except _CacheUnreadable:
        return {}


def _write_model_cache_records(records: dict[str, dict[str, Any]]) -> None:
    """Write the cache atomically (temp file + rename), like logins.toml.

    The old in-place ``open("w")`` truncated first and wrote second; a
    reader between the two saw an empty or half file, parsed it as {} and
    the next writer persisted only its own provider: every other cached
    model list gone.
    """
    payload: dict[str, Any] = {}
    for provider_id, record in records.items():
        models = [model_id for model_id in record["models"] if model_id]
        listed = set(models)
        metadata = {
            model_id: {name: value for name, value in asdict(item).items() if value}
            for model_id, item in record["metadata"].items() if model_id in listed
        }
        payload[provider_id] = {"models": models, "metadata": metadata} if metadata else models
    _write_raw_model_cache(payload)


def _write_raw_model_cache(payload: dict[str, Any]) -> None:
    _ensure_config_dir()
    path = _cache_path()
    atomic.write(path, json.dumps(payload, indent=2).encode("utf-8"), mode=0o600)


def load_model_cache() -> dict[str, list[str]]:
    return {provider_id: record["models"] for provider_id, record in _load_model_cache_records().items()}


def cached_metadata(provider_id: str) -> dict[str, ModelCacheMetadata]:
    """The metadata cached for one provider's models; the others' is not read."""
    try:
        cache = _read_raw_model_cache()
    except (OSError, ValueError):
        return {}
    if not isinstance(cache, dict) or provider_id not in cache:
        return {}
    records = _coerce_model_cache_records({provider_id: cache[provider_id]})
    return records[provider_id]["metadata"] if records else {}


def load_model_cache_metadata() -> dict[str, dict[str, ModelCacheMetadata]]:
    return {provider_id: record["metadata"] for provider_id, record in _load_model_cache_records().items()}


def save_model_cache(cache: dict[str, list[str]]) -> None:
    """Replace the cached model lists with ``cache`` (metadata kept per provider).

    Load-merge-write under the store lock: two processes caching different
    providers at once must not drop each other's list. A cache file that
    cannot be parsed is not overwritten.
    """
    with hold_login_lock():
        current = _read_model_cache_records()
        _write_model_cache_records({
            provider_id: {"models": models, "metadata": current.get(provider_id, {}).get("metadata", {})}
            for provider_id, models in cache.items()
        })


def cache_models(
    provider_id: str,
    models: list[str],
    metadata: dict[str, ModelCacheMetadata] | None = None,
) -> None:
    with hold_login_lock():
        records = _read_model_cache_records()
        known = records.get(provider_id, {}).get("metadata", {})
        records[provider_id] = {"models": models, "metadata": {**known, **(metadata or {})}}
        _write_model_cache_records(records)


async def fetch_models_with_metadata(login: Login) -> tuple[list[str], dict[str, ModelCacheMetadata]]:
    """Fetch model ids from a provider, with the per-model limits an
    OpenAI-shaped listing states; raises on failure."""
    provider_def = providers.get_provider(login.provider_id)
    shape_provider_def = providers.get_provider(login.shape_provider_id) if login.shape_provider_id else None
    endpoint_provider_def = provider_def or shape_provider_def
    if endpoint_provider_def is not None:
        providers.assert_endpoint_configured(endpoint_provider_def, login.provider_base_url)
    sdk = login.effective_provider_id
    # The shape selects a protocol for a new login. The login's own provider
    # determines which environment credentials the endpoint can use.
    api_key = providers.sdk_api_key(sdk, provider_def, login.provider_api_key)
    provider = ai.get_provider(
        sdk,
        base_url=login.provider_base_url,
        api_key=api_key,
        headers=login.provider_headers or None,
    )
    metadata: dict[str, ModelCacheMetadata] = {}
    # No client-side allowlist: the live API list is the source of truth, so the
    # login picker shows exactly what the endpoint serves (e.g. opencode-go's
    # glm-5.2) instead of a curated tuple that goes stale the moment a model ships.
    try:
        omissions = providers.sdk_keyless_headers(sdk, login.provider_headers) if api_key == "" else None
        if isinstance(provider, OpenAICompatibleProvider):
            from openai import OpenAIError

            try:
                page = await provider.sdk_client.models.list(extra_headers=omissions)
            except OpenAIError as exc:
                raise openai_errors.map_error(exc, provider=provider.name) from exc
            model_ids = sorted(str(model.id) for model in page.data)
            metadata = metadata_from_openai_models_payload(page.to_dict(warnings=False))
        elif omissions:
            page = await provider.sdk_client.models.list(extra_headers=omissions)
            model_ids = sorted(str(model.id) for model in page.data)
        else:
            model_ids = await provider.list_models()
    finally:
        await provider.aclose()
    return model_ids, metadata


async def fetch_models(login: Login) -> list[str]:
    """Fetch model ids from a provider; raises on failure."""
    models, _metadata = await fetch_models_with_metadata(login)
    return models


def test_login(login: Login) -> list[str]:
    """Validate a login by fetching its model list. Returns models or raises."""
    return asyncio.run(fetch_models(login))


def test_login_with_metadata(login: Login) -> tuple[list[str], dict[str, ModelCacheMetadata]]:
    """Validate a login and return fetched models plus best-effort metadata."""
    return asyncio.run(fetch_models_with_metadata(login))


def mask_key(value: str, hidden: bool = True) -> str:
    """A key as js shows it: whole unless it is to be ``hidden``
    (PARANOID_MODE), else its first 8 and last 4 characters around stars, or
    all stars when it is too short for that to hide anything."""
    if not hidden:
        return value
    # An 8-char prefix and a 4-char suffix cover a value of 12 or fewer
    # characters whole: that looks redacted but is not.
    if len(value) <= 12:
        return "*" * len(value)
    return f"{value[:8]}*******{value[-4:]}"


def login_path() -> Path:
    _ensure_config_dir()
    return _logins_path()


def login_for_provider(provider_id: str | None, base_url: str | None, api_key: str | None) -> Login:
    canonical_id = providers.normalize_provider_id(provider_id) or provider_id
    if not canonical_id:
        raise ValueError(msgs.NO_PROVIDER_SET.said())
    saved = load_logins().get(canonical_id)
    if saved is not None:
        return saved
    provider_def = providers.provider_for_login(canonical_id)
    resolved_api_key = providers.provider_api_key(provider_def, api_key, os.environ)
    if provider_def.requires_api_key and not resolved_api_key:
        raise ValueError(msgs.PROVIDER_NEEDS_KEY.said(provider=canonical_id))
    return Login(
        provider_id=canonical_id,
        sdk_provider_id=provider_def.effective_sdk_provider_id,
        provider_base_url=providers.provider_base_url(provider_def, base_url, os.environ),
        provider_api_key=resolved_api_key,
    )


def models_for_provider(provider_id: str | None, base_url: str | None, api_key: str | None) -> list[str]:
    return test_login(login_for_provider(provider_id, base_url, api_key))
