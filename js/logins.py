"""Multi-provider login state and cached model lists.

Logins live in ~/.js/etc/auth, the model lists they report in ~/.js/var/cache.  Provider ids
are user-facing js ids; the registry decides the SDK/API shape used at runtime.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import os
import re
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import Any

import ai
import httpx
import tomli_w

from . import login_defaults, messages as msgs, output, paths, providers, served_limits

_CONFIG_DIR_OVERRIDE: Path | None = None
_LOGINS_FILE = "logins.toml"
_CACHE_FILE = "models-cache.json"
# How long a caller waits for the store lock.
_LOCK_TIMEOUT_S = 30.0
_LOCK_POLL_S = 0.05
_broken_links: set[tuple[str, str]] = set()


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


def _open_lock_fd() -> int:
    _ensure_config_dir()
    return os.open(lock_path(), os.O_RDONLY | os.O_DIRECTORY)


def _try_flock(fd: int) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


class _Owner:
    """Who holds a store's lock in this process, for re-entrancy.

    Identity is the running asyncio task when there is one, else the
    thread: every task shares the loop's thread, so a per-thread depth
    would let task B walk in under task A's flock. One record per store
    path: a lock held on store A is not a lock on store B after a
    config-dir switch.
    """

    def __init__(self) -> None:
        self.guard = threading.Lock()
        self.holders: dict[Path, tuple[tuple[str, int], int]] = {}


_owner = _Owner()


def _identity() -> tuple[str, int]:
    try:
        task = asyncio.current_task()
    except RuntimeError:
        task = None
    if task is not None:
        return ("task", id(task))
    return ("thread", threading.get_ident())


def _reenter(store: Path) -> bool:
    """Bump the depth if the caller already holds this store's lock."""
    with _owner.guard:
        held = _owner.holders.get(store)
        if held is not None and held[0] == _identity():
            _owner.holders[store] = (held[0], held[1] + 1)
            return True
    return False


def _become_owner(store: Path) -> None:
    with _owner.guard:
        _owner.holders[store] = (_identity(), 1)


def _leave(store: Path) -> None:
    with _owner.guard:
        held = _owner.holders.get(store)
        if held is None:
            return
        if held[1] > 1:
            _owner.holders[store] = (held[0], held[1] - 1)
        else:
            del _owner.holders[store]


@contextlib.contextmanager
def hold_login_lock(timeout_s: float | None = None) -> Iterator[None]:
    """Hold the cross-process store lock for the block.

    Non-blocking flock in a sleep loop, never a blocking flock: a blocking
    flock has no timeout, and a caller must not hang forever behind a
    stuck holder. Raises LoginStoreBusyError on
    timeout. Re-entrant for the same task/thread, so save_login inside a
    held lock works; a different task or thread waits for the flock, which
    excludes separate open-file-descriptions within one process too.
    """
    store = lock_path()
    if _reenter(store):
        try:
            yield
        finally:
            _leave(store)
        return
    fd = _open_lock_fd()
    try:
        timeout_s = _LOCK_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = time.monotonic() + timeout_s
        while not _try_flock(fd):
            if time.monotonic() >= deadline:
                raise LoginStoreBusyError(msgs.LOGIN_STORE_HELD_BY_ANOTHER_PROCESS_FOR_S.format(store=store, timeout_s=timeout_s))
            time.sleep(_LOCK_POLL_S)
        _become_owner(store)
        try:
            yield
        finally:
            _leave(store)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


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
_OPENAI_MODEL_METADATA_TRANSPORTS = {
    "deepseek",
    "openai",
    "openai_compatible",
    "custom_openai",
    "custom_responses",
    "ollama",
    "llama.cpp",
    "cliproxyapi",
}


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
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            tomli_w.dump(data, f)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _refuse_if_corrupt() -> None:
    """Raise LoginsCorruptError if logins.toml exists but fails to parse.

    Called by save_login/remove_login before they load-then-rewrite, so a
    corrupt file is never silently replaced by whatever this one call knows.
    """
    path = _logins_path()
    if not path.exists():
        return
    try:
        with path.open("rb") as f:
            tomllib.load(f)
    except Exception as exc:
        raise LoginsCorruptError(
            msgs.LOGIN_STORE_EXISTS_BUT_FAILED_TO_PARSE_AS_TOML.format(path=path, exc=exc)
        ) from exc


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
    """One parse of logins.toml: the usable logins plus everything a rewrite
    must carry through verbatim. Travels as one value so a quarantined table
    can never outlive the file it came from (a config-dir switch, a deleted
    file, a fresh store)."""

    ident: tuple | None
    logins: dict[str, Login]
    quarantined: dict[str, Any]
    extra_fields: dict[str, dict[str, Any]]


_EMPTY_STORE = _Store(None, {}, {}, {})


def _parse_store(ident: tuple | None, data: dict[str, Any]) -> _Store:
    """Split a parsed logins.toml into usable logins and quarantined tables.

    A section whose values have the wrong shape (a hand edit, ``provider_id
    = 5``) is kept verbatim in ``quarantined``, so a later save writes it
    back unchanged instead of deleting it. Unknown keys inside a good
    section are kept the same way (``extra_fields``), so a newer js writing
    a field this checkout does not know survives a save from here.
    """
    logins: dict[str, Login] = {}
    quarantined: dict[str, Any] = {}
    extra_fields: dict[str, dict[str, Any]] = {}
    for provider_id, raw in data.items():
        if not isinstance(raw, dict):
            quarantined[provider_id] = raw
            output.notice(msgs.ENV_SETTING_IGNORED, name=f"logins.toml [{provider_id}]", error="not a table")
            continue
        try:
            login = _login_from_section(provider_id, raw)
        except _BadSection as exc:
            quarantined[provider_id] = raw
            output.notice(msgs.ENV_SETTING_IGNORED, name=f"logins.toml [{provider_id}]", error=exc)
            continue
        key = providers.normalize_provider_id(provider_id) or provider_id
        logins[key] = login
        extra = {k: v for k, v in raw.items() if k not in _KNOWN_FIELDS}
        if extra:
            extra_fields[key] = extra
    return _Store(ident, logins, quarantined, extra_fields)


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
    """Parse logins.toml now, bypassing the identity cache, and cache the
    result. An empty store when the file is missing, unreadable or not
    TOML. Writers use ``strict`` to propagate read failures and refuse
    malformed TOML."""
    global _loaded
    path = _logins_path()
    try:
        ident = _file_ident(path)
    except OSError:
        _loaded = _EMPTY_STORE
        if strict:
            raise
        return _loaded
    if ident is None:
        _loaded = _EMPTY_STORE
        return _loaded
    try:
        with path.open("rb") as f:
            data = tomllib.load(f)
    except Exception as exc:  # noqa: BLE001
        _loaded = _EMPTY_STORE
        if strict:
            if isinstance(exc, OSError):
                raise
            raise LoginsCorruptError(msgs.LOGIN_STORE_.format(path=path, exc=exc)) from exc
        return _loaded
    _loaded = _parse_store(ident, data)
    return _loaded


def _current_store() -> _Store:
    """The cached parse while the file is unchanged, else a fresh one."""
    try:
        ident = _file_ident(_logins_path())
    except OSError:
        return _read_store()
    if ident is None:
        return _read_store()
    if _loaded.ident == ident:
        return _loaded
    return _read_store()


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
            problem = (name, str(exc))
            if problem not in _broken_links:
                _broken_links.add(problem)
                output.notice(msgs.KEY_LINK_BROKEN, name=name, link=link, error=str(exc))
        loaded[name] = replace(login, provider_api_key=key)
    return loaded


def load_logins_fresh() -> dict[str, Login]:
    """load_logins() that always re-reads the file."""
    return _resolved_logins(_read_store())


def load_logins() -> dict[str, Login]:
    """Return map provider_id -> Login.

    A malformed file degrades to {} here — this runs on every routing/picker
    call and must never crash a turn. The write path (save_login/
    remove_login) calls _refuse_if_corrupt() first instead, since silently
    treating a corrupt file as empty there would truncate every stored login.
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


def _serialize(store: _Store, loaded: dict[str, Login]) -> dict[str, dict[str, Any]]:
    """The TOML tables for ``loaded``, plus what ``store`` says must be
    carried through unchanged: unknown keys of good sections and whole
    quarantined sections."""
    data: dict[str, dict[str, Any]] = {}
    for lid, item in loaded.items():
        row = _login_row(item)
        for k, v in store.extra_fields.get(lid, {}).items():
            row.setdefault(k, v)
        data[lid] = row
    for lid, raw in store.quarantined.items():
        data.setdefault(lid, raw)
    return data


def save_login(login: Login) -> None:
    """Add or update a provider login and persist.

    Load-modify-write under the store lock, so two processes saving at once
    cannot drop each other's change. Raises LoginsCorruptError instead of
    proceeding if the existing file fails to parse (see _refuse_if_corrupt).
    """
    _ensure_config_dir()
    canonical_id = providers.normalize_provider_id(login.provider_id) or login.provider_id
    login = replace(login, provider_id=canonical_id)
    with hold_login_lock():
        _refuse_if_corrupt()
        store = _read_store(strict=True)
        loaded = dict(store.logins)
        previous = loaded.get(canonical_id)
        login = replace(
            login,
            defaults=login.defaults if login.defaults is not None else dict(getattr(previous, "defaults", None) or {}),
            model_defaults=(login.model_defaults if login.model_defaults is not None
                            else dict(getattr(previous, "model_defaults", None) or {})),
        )
        loaded[canonical_id] = login
        _write_logins_toml(_serialize(store, loaded))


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


def update_login(provider_id: str, update: Callable[[Login], Login]) -> Login | None:
    """Apply a config edit to the current login under the store lock."""
    with hold_login_lock():
        _refuse_if_corrupt()
        current = get_login(provider_id)
        if current is None:
            return None
        updated = update(current)
        save_login(updated)
        return updated


def _normalize_provider_id(provider_id: str) -> str:
    return providers.normalize_provider_id(provider_id) or provider_id


def rename_login(provider_id: str, new_provider_id: str) -> bool:
    """Move a saved login and its cache under the store lock, refusing collisions."""
    provider_id = _normalize_provider_id(provider_id)
    new_provider_id = new_provider_id.strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", new_provider_id):
        raise ValueError("Provider names must use letters, digits, '.', '_' or '-'.")
    new_provider_id = _normalize_provider_id(new_provider_id)
    with hold_login_lock():
        store = _read_store(strict=True)
        login = get_login(provider_id)
        if login is None:
            return False
        if provider_id == new_provider_id:
            return True
        with _cache_path().open("r", encoding="utf-8") if _cache_path().exists() else contextlib.nullcontext() as f:
            cache = json.load(f) if f is not None else {}
        if not isinstance(cache, dict):
            raise ValueError("Model cache must be an object; provider unchanged.")
        data = _serialize(store, store.logins)
        occupied = {*data, *cache, *(p.id for p in providers.login_providers())}
        if any(name.casefold() == new_provider_id.casefold() for name in occupied):
            raise ValueError(f"Provider name {new_provider_id!r} is already in use.")
        provider = next((p for p in providers.login_providers() if p.id == provider_id), None)
        renamed = replace(login, provider_id=new_provider_id,
                          sdk_provider_id=login.sdk_provider_id or (provider.effective_sdk_provider_id if provider else None),
                          shape_provider_id=login.shape_provider_id or (provider.id if provider else None),
                          provider_base_url=login.provider_base_url or (provider.default_base_url if provider else None))
        row = data.pop(provider_id)
        row.update(_login_row(renamed))
        data[new_provider_id] = row
        # Publish credentials before moving cache: a failed cache write can roll
        # back the login file without removing the source cache.
        original = _serialize(store, store.logins)
        _write_logins_toml(data)
        try:
            if provider_id in cache:
                cache[new_provider_id] = cache.pop(provider_id)
                _write_raw_model_cache(cache)
        except BaseException:
            _write_logins_toml(original)
            raise
    return True


def remove_login(provider_id: str) -> bool:
    """Remove a provider login. Returns True if it existed.

    Raises LoginsCorruptError instead of proceeding if the existing file
    fails to parse (see _refuse_if_corrupt).
    """
    provider_id = _normalize_provider_id(provider_id)
    with hold_login_lock():
        _refuse_if_corrupt()
        store = _read_store(strict=True)
        loaded = dict(store.logins)
        existed = provider_id in loaded
        if existed:
            del loaded[provider_id]
            _ensure_config_dir()
            _write_logins_toml(_serialize(store, loaded))
        # Also drop its cached models.
        cache = load_model_cache()
        if provider_id in cache:
            del cache[provider_id]
            save_model_cache(cache)
    return existed


_positive_int = served_limits.positive_int
_find_positive_int = served_limits.find_positive_int


def _coerce_metadata(raw: Any) -> ModelCacheMetadata | None:
    if not isinstance(raw, dict):
        return None
    metadata = ModelCacheMetadata(
        context_window=_positive_int(raw.get("context_window")),
        max_output_tokens=_positive_int(raw.get("max_output_tokens")),
        max_input_tokens=_positive_int(raw.get("max_input_tokens")),
        training_context_window=_positive_int(raw.get("training_context_window")),
    )
    return metadata if any(asdict(metadata).values()) else None


def _metadata_payload(metadata: ModelCacheMetadata) -> dict[str, int]:
    return {k: v for k, v in asdict(metadata).items() if isinstance(v, int) and v > 0}


def _metadata_from_model_payload(entry: Any) -> ModelCacheMetadata | None:
    if not isinstance(entry, dict):
        return None
    metadata = ModelCacheMetadata(
        context_window=_find_positive_int(entry, served_limits.SERVED_CONTEXT_KEYS),
        max_output_tokens=_find_positive_int(entry, _MAX_OUTPUT_KEYS),
        max_input_tokens=_find_positive_int(entry, _MAX_INPUT_KEYS),
        training_context_window=_find_positive_int(entry, _TRAINING_CONTEXT_KEYS),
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


def _read_model_cache_records() -> dict[str, dict[str, Any]]:
    """Parse the cache; raises _CacheUnreadable instead of pretending it is
    empty, so a writer never replaces a file it could not read."""
    if not _cache_path().exists():
        return {}
    try:
        with _cache_path().open("r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        raise _CacheUnreadable(msgs.LOGIN_STORE__911.format(value=_cache_path(), exc=exc)) from exc
    return _coerce_model_cache_records(data)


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
    _ensure_config_dir()
    payload: dict[str, Any] = {}
    for provider_id, record in records.items():
        models = [str(model_id) for model_id in record.get("models", []) if str(model_id)]
        model_set = set(models)
        metadata_raw = record.get("metadata")
        metadata = metadata_raw if isinstance(metadata_raw, dict) else {}
        filtered_metadata = {
            str(model_id): _metadata_payload(item)
            for model_id, item in metadata.items()
            if str(model_id) in model_set and isinstance(item, ModelCacheMetadata)
        }
        if filtered_metadata:
            payload[provider_id] = {"models": models, "metadata": filtered_metadata}
        else:
            payload[provider_id] = models
    _write_raw_model_cache(payload)


def _write_raw_model_cache(payload: dict[str, Any]) -> None:
    _ensure_config_dir()
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def load_model_cache() -> dict[str, list[str]]:
    records = _load_model_cache_records()
    return {provider_id: list(record["models"]) for provider_id, record in records.items()}


def load_model_cache_metadata() -> dict[str, dict[str, ModelCacheMetadata]]:
    records = _load_model_cache_records()
    out: dict[str, dict[str, ModelCacheMetadata]] = {}
    for provider_id, record in records.items():
        metadata = record.get("metadata")
        if isinstance(metadata, dict):
            out[provider_id] = {
                str(model_id): item
                for model_id, item in metadata.items()
                if isinstance(item, ModelCacheMetadata)
            }
    return out


def save_model_cache(cache: dict[str, list[str]]) -> None:
    """Replace the cached model lists with ``cache`` (metadata kept per provider).

    Load-merge-write under the store lock: two processes caching different
    providers at once must not drop each other's list. A cache file that
    cannot be parsed is not overwritten.
    """
    with hold_login_lock():
        current = _read_model_cache_records()
        records: dict[str, dict[str, Any]] = {}
        for provider_id, models in cache.items():
            metadata = current.get(provider_id, {}).get("metadata", {})
            records[provider_id] = {"models": [str(m) for m in models], "metadata": metadata}
        _write_model_cache_records(records)


def cache_models(
    provider_id: str,
    models: list[str],
    metadata: dict[str, ModelCacheMetadata] | None = None,
) -> None:
    with hold_login_lock():
        records = _read_model_cache_records()
        current_metadata = records.get(provider_id, {}).get("metadata", {})
        merged_metadata = dict(current_metadata) if isinstance(current_metadata, dict) else {}
        if metadata:
            merged_metadata.update(metadata)
        records[provider_id] = {"models": [str(m) for m in models], "metadata": merged_metadata}
        _write_model_cache_records(records)


def _models_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/models"


def _is_openai_models_metadata_candidate(provider_def: providers.ProviderDef | None, login: Login) -> bool:
    if provider_def is None:
        return False
    base_url = login.provider_base_url or provider_def.default_base_url
    if not base_url:
        return False
    return (
        provider_def.transport in _OPENAI_MODEL_METADATA_TRANSPORTS
        or provider_def.effective_sdk_provider_id == "openai"
    )


async def _fetch_openai_model_metadata(
    login: Login,
    provider_def: providers.ProviderDef | None,
) -> dict[str, ModelCacheMetadata]:
    if not _is_openai_models_metadata_candidate(provider_def, login):
        return {}
    assert provider_def is not None
    base_url = login.provider_base_url or provider_def.default_base_url
    if not base_url:
        return {}
    headers = dict(login.provider_headers or {})
    if login.provider_api_key and not any(key.lower() == "authorization" for key in headers):
        headers["Authorization"] = f"Bearer {login.provider_api_key}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(_models_url(base_url), headers=headers or None)
            response.raise_for_status()
            payload = response.json()
    except Exception:  # noqa: BLE001 - metadata is best-effort; model listing already succeeded
        return {}
    return metadata_from_openai_models_payload(payload)


async def _fetch_model_ids(login: Login) -> list[str]:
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
    try:
        omissions = providers.sdk_keyless_headers(sdk, login.provider_headers) if api_key == "" else {}
        if omissions:
            page = await provider.sdk_client.models.list(extra_headers=omissions)
            model_ids = sorted(model.id for model in page.data)
        else:
            model_ids = await provider.list_models()
    finally:
        aclose = getattr(provider, "aclose", None)
        if callable(aclose):
            await aclose()
    # No client-side allowlist: the live API list is the source of truth, so the
    # login picker shows exactly what the endpoint serves (e.g. opencode-go's
    # glm-5.2) instead of a curated tuple that goes stale the moment a model ships.
    return [str(mid) for mid in model_ids]


async def fetch_models(login: Login) -> list[str]:
    """Fetch model ids from a provider; raises on failure."""
    return await _fetch_model_ids(login)


async def fetch_models_with_metadata(login: Login) -> tuple[list[str], dict[str, ModelCacheMetadata]]:
    """Fetch model ids plus best-effort server-advertised per-model limits."""
    models = await _fetch_model_ids(login)
    provider_def = providers.get_provider(login.provider_id)
    shape_provider_def = providers.get_provider(login.shape_provider_id) if login.shape_provider_id else None
    metadata_provider_def = provider_def or shape_provider_def
    metadata = await _fetch_openai_model_metadata(login, metadata_provider_def)
    return models, metadata


def test_login(login: Login) -> list[str]:
    """Validate a login by fetching its model list. Returns models or raises."""
    return asyncio.run(fetch_models(login))


def test_login_with_metadata(login: Login) -> tuple[list[str], dict[str, ModelCacheMetadata]]:
    """Validate a login and return fetched models plus best-effort metadata."""
    return asyncio.run(fetch_models_with_metadata(login))


def mask_key(value: str, *, always: bool = False) -> str:
    """A key as js shows it: whole with PARANOID_MODE off, else (or with
    ``always``) its first 8 and last 4 characters around stars, or all stars
    when it is too short for that to hide anything."""
    from . import paranoid

    if not always and not paranoid.masks(paranoid.mode()):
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
