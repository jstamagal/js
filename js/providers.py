"""Provider registry and runtime resolution for js.

This is the one place that knows user-facing provider ids, aliases, default
endpoints, environment variables, API shapes, append-only behavior, and model
prefix parsing.
"""

from __future__ import annotations

import os
import re
import time
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any

import modelsdotdev
from ai.providers.base import _PROVIDER_REGISTRY

from . import logins as _logins, messages as msgs

Transport = str

_OPENCODE_GO_ANTHROPIC_BASE_URL = "https://opencode.ai/zen/go"
_MODELSDEV_TRANSPORTS: dict[str, Transport] = {
    "@ai-sdk/anthropic": "anthropic",
    "@ai-sdk/openai": "openai",
    "@ai-sdk/openai-compatible": "openai_compatible",
    "@ai-sdk/gateway": "gateway",
    "vercel": "gateway",
}


@dataclass(frozen=True)
class ProviderDef:
    id: str
    display_name: str
    transport: Transport
    sdk_provider_id: str | None = None
    default_base_url: str | None = None
    default_api_key: str | None = None
    default_model: str | None = None
    api_key_env: tuple[str, ...] = ()
    base_url_env: tuple[str, ...] = ()
    model_env: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    requires_api_key: bool = True
    established: bool = True
    append_only: bool = False
    reasoning_effort: str | None = None
    models_list_validates_auth: bool = True
    headers: Mapping[str, str] = field(default_factory=dict)
    # A locally-run endpoint (llama.cpp, ollama, a local proxy) whose real
    # address varies per box. Any ``default_base_url`` on one of these is only
    # ever a seed for the login prompt, never a value to route on unasked —
    # skipping the prompt here is the catch-22 that silently aims a fresh
    # login at 127.0.0.1 on a box where nothing is listening there.
    local: bool = False
    env_key_routes_prefix: bool = False
    # The provider this one is another login to, under its own name: `go01`
    # and `go02` for two opencode-go keys. None for a provider that is itself.
    kind: str | None = None

    @property
    def effective_sdk_provider_id(self) -> str | None:
        return self.sdk_provider_id or self.id

    @property
    def kind_id(self) -> str:
        """The provider this really is, whatever the login is called. Behavior
        that belongs to a provider keys on this, not on `id`."""
        return self.kind or self.id

    def default_effort(self, settings: dict | None = None) -> str | None:
        """The provider default when the run supplies no EFFORT."""
        return self.reasoning_effort


def _p(
    id: str,
    display_name: str,
    transport: Transport,
    *,
    sdk: str | None = None,
    base: str | None = None,
    key: str | None = None,
    model: str | None = None,
    key_env: tuple[str, ...] = (),
    base_env: tuple[str, ...] = (),
    model_env: tuple[str, ...] = (),
    aliases: tuple[str, ...] = (),
    requires_api_key: bool = True,
    established: bool = True,
    append_only: bool = False,
    models_list_validates_auth: bool = True,
    local: bool = False,
    env_key_routes_prefix: bool = False,
) -> ProviderDef:
    return ProviderDef(
        id=id,
        display_name=display_name,
        transport=transport,
        sdk_provider_id=sdk,
        default_base_url=base,
        default_api_key=key,
        default_model=model,
        api_key_env=key_env,
        base_url_env=base_env,
        model_env=model_env,
        aliases=aliases,
        requires_api_key=requires_api_key,
        established=established,
        append_only=append_only,
        models_list_validates_auth=models_list_validates_auth,
        local=local,
        env_key_routes_prefix=env_key_routes_prefix,
    )


_OPENCODE_GO_OPENAI_BASE_URL = "https://opencode.ai/zen/go/v1"
_BUILTINS: tuple[ProviderDef, ...] = (
    _p(
        "deepseek",
        "DeepSeek",
        "deepseek",
        sdk="deepseek",
        base="https://api.deepseek.com",
        model="deepseek-flash",
        key_env=("DEEPSEEK_API_KEY",),
        base_env=("DEEPSEEK_BASE_URL",),
        model_env=("DEEPSEEK_MODEL",),
        append_only=True,
    ),
    _p(
        "ollama",
        "Ollama Local",
        "ollama",
        sdk="openai",
        base="http://127.0.0.1:11434/v1",
        key="ollama",
        key_env=("OLLAMA_API_KEY", "OLLAMA_LOCAL_API_KEY"),
        base_env=("OLLAMA_BASE_URL", "OLLAMA_LOCAL_BASE_URL"),
        model_env=("OLLAMA_MODEL", "OLLAMA_LOCAL_MODEL"),
        aliases=("ollama-local",),
        requires_api_key=False,
        local=True,
    ),
    _p(
        "ollama-cloud",
        "Ollama Cloud",
        "ollama",
        sdk="openai",
        base="https://ollama.com/v1",
        key_env=("OLLAMA_CLOUD_API_KEY",),
        base_env=("OLLAMA_CLOUD_BASE_URL",),
        model_env=("OLLAMA_CLOUD_MODEL",),
    ),
    _p(
        "llama.cpp",
        "llama.cpp",
        "llama.cpp",
        sdk="openai",
        base="http://127.0.0.1:8080/v1",
        key="x",
        key_env=("LLAMACPP_API_KEY", "LLAMA_CPP_API_KEY"),
        base_env=("LLAMACPP_BASE_URL", "LLAMA_CPP_BASE_URL"),
        model_env=("LLAMACPP_MODEL", "LLAMA_CPP_MODEL"),
        aliases=("llamacpp", "llama-cpp"),
        requires_api_key=False,
        local=True,
    ),
    _p(
        "vllm",
        "vLLM",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:8000/v1",
        key_env=("VLLM_API_KEY",),
        base_env=("VLLM_BASE_URL",),
        model_env=("VLLM_MODEL",),
        aliases=("vllm-openai",),
        established=False,
    ),
    _p(
        "lmstudio",
        "LM Studio",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:1234/v1",
        key_env=("LMSTUDIO_API_KEY", "LM_STUDIO_API_KEY"),
        base_env=("LMSTUDIO_BASE_URL", "LM_STUDIO_BASE_URL"),
        model_env=("LMSTUDIO_MODEL", "LM_STUDIO_MODEL"),
        aliases=("lm-studio",),
        established=False,
    ),
    _p(
        "koboldcpp",
        "KoboldCpp",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:5001/v1",
        key_env=("KOBOLDCPP_API_KEY", "KOBOLD_API_KEY"),
        base_env=("KOBOLDCPP_BASE_URL", "KOBOLD_BASE_URL"),
        model_env=("KOBOLDCPP_MODEL", "KOBOLD_MODEL"),
        aliases=("kobold-cpp",),
        established=False,
    ),
    _p(
        "text-generation-webui",
        "text-generation-webui",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:5000/v1",
        key_env=("TEXT_GENERATION_WEBUI_API_KEY", "OOBABOOGA_API_KEY"),
        base_env=("TEXT_GENERATION_WEBUI_BASE_URL", "OOBABOOGA_BASE_URL"),
        model_env=("TEXT_GENERATION_WEBUI_MODEL", "OOBABOOGA_MODEL"),
        aliases=("oobabooga", "textgen-webui", "text-generation-ui"),
        established=False,
    ),
    _p(
        "localai",
        "LocalAI",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:8080/v1",
        key_env=("LOCALAI_API_KEY", "LOCAL_AI_API_KEY"),
        base_env=("LOCALAI_BASE_URL", "LOCAL_AI_BASE_URL"),
        model_env=("LOCALAI_MODEL", "LOCAL_AI_MODEL"),
        aliases=("local-ai",),
        established=False,
    ),
    _p(
        "tabbyapi",
        "TabbyAPI",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:5000/v1",
        key_env=("TABBYAPI_API_KEY", "TABBY_API_KEY"),
        base_env=("TABBYAPI_BASE_URL", "TABBY_BASE_URL"),
        model_env=("TABBYAPI_MODEL", "TABBY_MODEL"),
        aliases=("tabby-api",),
        established=False,
    ),
    _p(
        "tgi",
        "TGI",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:8080/v1",
        key_env=("TGI_API_KEY", "TEXT_GENERATION_INFERENCE_API_KEY"),
        base_env=("TGI_BASE_URL", "TEXT_GENERATION_INFERENCE_BASE_URL"),
        model_env=("TGI_MODEL", "TEXT_GENERATION_INFERENCE_MODEL"),
        aliases=("text-generation-inference",),
        established=False,
    ),
    _p(
        "sglang",
        "SGLang",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:30000/v1",
        key_env=("SGLANG_API_KEY",),
        base_env=("SGLANG_BASE_URL",),
        model_env=("SGLANG_MODEL",),
        aliases=("sgl",),
        established=False,
    ),
    _p(
        "llamafile",
        "llamafile",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:8080/v1",
        key_env=("LLAMAFILE_API_KEY",),
        base_env=("LLAMAFILE_BASE_URL",),
        model_env=("LLAMAFILE_MODEL",),
        established=False,
    ),
    _p(
        "jan",
        "Jan",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:1337/v1",
        key_env=("JAN_API_KEY",),
        base_env=("JAN_BASE_URL",),
        model_env=("JAN_MODEL",),
        established=False,
    ),
    _p(
        "xinference",
        "Xinference",
        "openai_compatible",
        sdk="openai",
        base="http://127.0.0.1:9997/v1",
        key_env=("XINFERENCE_API_KEY",),
        base_env=("XINFERENCE_BASE_URL",),
        model_env=("XINFERENCE_MODEL",),
        aliases=("xinference-local",),
        established=False,
    ),
    _p(
        "openrouter",
        "OpenRouter",
        "openai_compatible",
        sdk="openai",
        base="https://openrouter.ai/api/v1",
        key_env=("OPENROUTER_API_KEY",),
        base_env=("OPENROUTER_BASE_URL",),
        model_env=("OPENROUTER_MODEL",),
        env_key_routes_prefix=True,
    ),
    _p(
        "opencode-go",
        "opencode-go OpenAI-compatible",
        "openai_compatible",
        sdk="openai",
        base=_OPENCODE_GO_OPENAI_BASE_URL,
        key_env=("OPENCODE_GO_API_KEY",),
        base_env=("OPENCODE_GO_BASE_URL",),
        model_env=("OPENCODE_GO_MODEL",),
        models_list_validates_auth=False,
    ),
    _p(
        "opencode-go-anthropic",
        "opencode-go Anthropic-compatible",
        "anthropic",
        sdk="anthropic",
        base=_OPENCODE_GO_ANTHROPIC_BASE_URL,
        model="qwen3.7-plus",
        key_env=("OPENCODE_GO_API_KEY",),
        base_env=("OPENCODE_GO_ANTHROPIC_BASE_URL",),
        model_env=("OPENCODE_GO_ANTHROPIC_MODEL",),
        models_list_validates_auth=False,
    ),
    _p(
        "mimo",
        "Xiaomi MiMo API",
        "openai_compatible",
        sdk="openai",
        base="https://api.xiaomimimo.com/v1",
        model="mimo-v2.5-pro",
        key_env=("XIAOMI_API_KEY", "MIMO_API_KEY"),
        base_env=("XIAOMI_API_BASE_URL", "MIMO_API_BASE_URL"),
        model_env=("XIAOMI_API_MODEL", "MIMO_API_MODEL"),
        aliases=("xiaomi", "xiaomi-api"),
        append_only=True,
    ),
    _p(
        "mimo-token-plan",
        "Xiaomi MiMo Token Plan",
        "openai_compatible",
        sdk="openai",
        base="https://token-plan-sgp.xiaomimimo.com/v1",
        model="mimo-v2.5",
        key_env=("XIAOMI_TP_KEY", "MIMO_TP_KEY"),
        base_env=("XIAOMI_TP_BASE_URL", "MIMO_TP_BASE_URL"),
        model_env=("XIAOMI_TP_MODEL", "MIMO_TP_MODEL"),
        aliases=("mimo-tp", "xiaomi-token-plan"),
        append_only=True,
    ),
    _p(
        "minimax",
        "MiniMax",
        "anthropic",
        sdk="anthropic",
        base="https://api.minimax.io/anthropic/v1",
        key_env=("MINIMAX_API_KEY",),
        base_env=("MINIMAX_BASE_URL",),
        model_env=("MINIMAX_MODEL",),
    ),
    _p(
        "xai",
        "xAI API",
        "openai",
        sdk="openai",
        base="https://api.x.ai/v1",
        key_env=("XAI_API_KEY",),
        base_env=("XAI_BASE_URL",),
        model_env=("XAI_MODEL",),
        aliases=("grok",),
    ),
    _p(
        "openai",
        "OpenAI API",
        "openai",
        sdk="openai",
        key_env=("OPENAI_API_KEY",),
        base_env=("OPENAI_BASE_URL", "OPENAI_API_BASE"),
        model_env=("OPENAI_MODEL",),
    ),
    _p(
        "openai-completions",
        "Custom OpenAI-compatible endpoint",
        "custom_openai",
        sdk="openai",
        key_env=("OPENAI_API_KEY",),
        base_env=("OPENAI_BASE_URL",),
        model_env=("OPENAI_MODEL",),
        established=False,
    ),
    _p(
        "openai-responses",
        "Custom OpenAI Responses endpoint",
        "custom_responses",
        sdk="openai",
        key_env=("OPENAI_API_KEY",),
        base_env=("OPENAI_BASE_URL",),
        model_env=("OPENAI_MODEL",),
        established=False,
    ),
    _p(
        "anthropic",
        "Anthropic API",
        "anthropic",
        sdk="anthropic",
        key_env=("ANTHROPIC_API_KEY",),
        base_env=("ANTHROPIC_BASE_URL",),
        model_env=("ANTHROPIC_MODEL",),
    ),
    _p(
        "anthropic-custom",
        "Custom Anthropic-compatible endpoint",
        "custom_anthropic",
        sdk="anthropic",
        key_env=("ANTHROPIC_API_KEY",),
        base_env=("ANTHROPIC_BASE_URL",),
        model_env=("ANTHROPIC_MODEL",),
        established=False,
    ),
    _p(
        "omp",
        "Oh My Pi gateway",
        "openai_compatible",
        sdk="openai",
        key_env=("OMP_API_KEY", "OMP_GATEWAY_API_KEY"),
        base_env=("OMP_BASE_URL", "OMP_GATEWAY_BASE_URL"),
        model_env=("OMP_MODEL", "OMP_GATEWAY_MODEL"),
        requires_api_key=False,
    ),
    _p(
        "cliproxyapi",
        "CLIProxyAPI",
        "cliproxyapi",
        sdk="openai",
        key_env=("CLIPROXYAPI_API_KEY", "CLIPROXY_API_KEY"),
        base_env=("CLIPROXYAPI_BASE_URL", "CLIPROXY_BASE_URL"),
        model_env=("CLIPROXYAPI_MODEL", "CLIPROXY_MODEL"),
        established=False,
        local=True,
    ),
)

_BUILTIN_BY_ID: dict[str, ProviderDef] = {p.id: p for p in _BUILTINS}
_ALIAS: dict[str, str] = {}
for _provider in _BUILTINS:
    _ALIAS[_provider.id.lower()] = _provider.id
    for _alias in _provider.aliases:
        _ALIAS[_alias.lower()] = _provider.id


_PROVIDERS: ContextVar[tuple[ProviderDef, ...] | None] = ContextVar("js_providers", default=None)


@contextmanager
def using_providers(definitions):
    """Resolve providers against this assembly's builtin definitions."""
    token = _PROVIDERS.set(tuple(definitions))
    try:
        yield
    finally:
        _PROVIDERS.reset(token)


def _builtin_by_id() -> dict[str, ProviderDef]:
    definitions = _PROVIDERS.get()
    return _BUILTIN_BY_ID if definitions is None else {p.id: p for p in definitions}


def _aliases() -> dict[str, str]:
    definitions = _PROVIDERS.get()
    if definitions is None:
        return _ALIAS
    return {name.lower(): p.id for p in definitions for name in (p.id, *p.aliases)}


def _modelsdev_provider_supported(provider: modelsdotdev.Provider) -> bool:
    return provider.id in _PROVIDER_REGISTRY or provider.npm in _PROVIDER_REGISTRY


def _modelsdev_transport(provider: modelsdotdev.Provider) -> Transport:
    return _MODELSDEV_TRANSPORTS.get(provider.npm, "modelsdev")


def _modelsdev_provider_def(provider: modelsdotdev.Provider) -> ProviderDef:
    return _p(
        provider.id,
        provider.name,
        _modelsdev_transport(provider),
        sdk=provider.id,
        base=provider.api,
        key_env=tuple(str(name) for name in provider.env),
        requires_api_key=bool(provider.env),
    )


def _dynamic_login_providers() -> tuple[ProviderDef, ...]:
    """The models.dev providers js can log in to, read from the catalog once
    per version of it.

    This runs on every routing lookup, several times per model call, and the
    catalog is a SQLite file that only changes when a refresh replaces it. The
    rows are kept with the identity (path, inode, size, mtime) of the catalog
    and its status file and returned again while both are unchanged; the full
    read, including the staleness check that can refresh the catalog, runs
    again when either changes or after `_CATALOG_RECHECK_S`.
    """
    global _dynamic
    from . import model_metadata

    key = (*_catalog_identity(), _PROVIDERS.get())
    now = time.monotonic()
    if _dynamic is not None and _dynamic[0] == key and now - _dynamic[1] < _CATALOG_RECHECK_S:
        return _dynamic[2]
    try:
        model_metadata.ensure_fresh_catalog()
        rows: list[ProviderDef] = []
        for provider in modelsdotdev.iter_providers():
            if provider.id in _builtin_by_id() or provider.id.lower() in _aliases():
                continue
            if not _modelsdev_provider_supported(provider):
                continue
            rows.append(_modelsdev_provider_def(provider))
    except Exception:  # noqa: BLE001 - ensure_fresh_catalog re-raises any refresh failure
        # No catalog and none to fetch (offline fresh install, broken catalog
        # path): routing must still work for builtins and saved logins. Nothing
        # is cached, so the next lookup tries the catalog again.
        return ()
    _dynamic = ((*_catalog_identity(), _PROVIDERS.get()), now, tuple(rows))
    return _dynamic[2]


_CATALOG_RECHECK_S = 60.0
_dynamic: tuple[tuple, float, tuple[ProviderDef, ...]] | None = None


def reset_catalog_cache() -> None:
    """Drop the providers read from the catalog; the next lookup reads it again."""
    global _dynamic
    _dynamic = None


def _catalog_identity() -> tuple:
    """What a change to the catalog or its status file changes."""
    from . import model_metadata

    parts: list[tuple] = []
    for path in (model_metadata._custom_db_path(), model_metadata._status_file_path()):
        try:
            info = os.stat(path)
        except OSError:
            parts.append((str(path), None))
        else:
            parts.append((str(path), info.st_ino, info.st_size, info.st_mtime_ns))
    return tuple(parts)


def all_providers() -> tuple[ProviderDef, ...]:
    definitions = _PROVIDERS.get()
    return _BUILTINS if definitions is None else definitions


def login_providers() -> tuple[ProviderDef, ...]:
    return all_providers() + _dynamic_login_providers()


def normalize_provider_id(provider_id: str | None) -> str | None:
    if provider_id is None:
        return None
    key = provider_id.strip()
    if not key:
        return None
    lowered = key.lower()
    aliases = _aliases()
    if lowered in aliases:
        return aliases[lowered]
    for provider in _dynamic_login_providers():
        if lowered == provider.id.lower():
            return provider.id
    return key


def _saved_login_provider_def(provider_id: str) -> ProviderDef | None:
    """Synthesize a ProviderDef for a provider that exists only as a saved
    login — a custom ``js --login`` endpoint like a local llama.cpp box.

    Without this, a custom login is visible to ``/model`` and ``--list-models``
    but invisible to routing: its ``provider/model`` prefix never splits and
    model_client hands the raw js id to the SDK, which rejects it. The stored
    SDK shape picks the transport; the stored base URL and key are defaults, so
    explicit /set or env values still win. A missing or corrupt login store
    reads as no logins (``logins.load_logins``).

    A login that is another key to a known provider (its stored shape names
    one, or its base URL is that provider's own endpoint) is that provider
    under the login's name: same headers, effort default and request behavior,
    with the login's own URL and key and none of the provider's environment
    variables, so two keys never borrow each other's.
    """

    login = _logins.load_logins().get(provider_id)
    if login is None:
        return None
    sdk = (login.sdk_provider_id or "openai").strip().lower()
    shape = _login_shape(login, sdk)
    if shape is not None:
        return replace(
            shape,
            id=provider_id,
            display_name=provider_id,
            sdk_provider_id=sdk,
            default_base_url=login.provider_base_url or shape.default_base_url,
            default_api_key=login.provider_api_key,
            default_model=None,
            api_key_env=(),
            base_url_env=(),
            model_env=(),
            aliases=(),
            requires_api_key=False,
            env_key_routes_prefix=False,
            # Still an operator's own login: its chat history replays
            # `reasoning_content`, as every saved login's always has.
            established=False,
            kind=shape.kind_id,
        )
    transport: Transport = "custom_anthropic" if sdk == "anthropic" else "custom_openai"
    return _p(
        provider_id,
        provider_id,
        transport,
        sdk=sdk,
        base=login.provider_base_url,
        key=login.provider_api_key,
        established=False,
        requires_api_key=False,
    )


def _login_shape(login: Any, sdk: str) -> ProviderDef | None:
    """The known provider a saved login is another key to: the shape it was
    stored with, else the one provider whose own endpoint its base URL is."""
    builtin = _builtin_by_id()
    catalog = {p.id: p for p in _dynamic_login_providers()}
    shape_id = getattr(login, "shape_provider_id", None)
    if shape_id:
        shape_id = normalize_provider_id(shape_id) or shape_id
        return builtin.get(shape_id) or catalog.get(shape_id)
    base = (login.provider_base_url or "").rstrip("/")
    if not base:
        return None
    # js's own providers first, so a catalog entry on the same URL cannot make
    # a login ambiguous.
    for known in (builtin.values(), catalog.values()):
        matches = [p for p in known
                   if not p.local and p.default_base_url and p.default_base_url.rstrip("/") == base
                   and (p.effective_sdk_provider_id or "openai") == sdk]
        if matches:
            return matches[0] if len(matches) == 1 else None
    return None


def get_provider(provider_id: str | None) -> ProviderDef | None:
    normalized = normalize_provider_id(provider_id)
    if normalized is None:
        return None
    provider = _builtin_by_id().get(normalized)
    if provider is not None:
        return provider
    for candidate in _dynamic_login_providers():
        if candidate.id == normalized:
            return candidate
    return _saved_login_provider_def(normalized)


def known_provider_ids() -> set[str]:
    ids = set(_aliases())
    ids.update(provider.id for provider in login_providers())

    ids.update(_logins.load_logins())
    return ids


def parse_model_prefix(model: str | None) -> tuple[str | None, str | None]:
    """Return (provider_id, model_id) when model starts with a known provider id.

    Only the first slash segment is validated as a provider name and considered.
    Unknown slashy model ids are left untouched because OpenRouter, Hugging Face,
    and Ollama model ids commonly contain slashes that are part of the real model name.
    """

    if not model:
        return None, model
    if "/" not in model:
        return None, model
    first, rest = model.split("/", 1)
    if first and re.fullmatch(r"[A-Za-z0-9_.-]+", first) is None:
        raise ValueError(f"Invalid provider name: {first!r}; use letters, digits, '.', '_' or '-'.")
    provider_id = normalize_provider_id(first)
    if provider_id and get_provider(provider_id) is not None and rest:
        return provider_id, rest
    return None, model


def qualified_model_id(provider_id: str | None, model: str) -> str:
    """`provider/model`, the form `MODEL` takes; `model` alone without a
    provider, and unchanged when it already carries that provider's prefix."""
    if not provider_id:
        return model
    parsed_provider_id, parsed_model = parse_model_prefix(model)
    if parsed_provider_id == provider_id and parsed_model:
        return model
    return f"{provider_id}/{model}"


def first_env(names: tuple[str, ...], env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    for name in names:
        value = source.get(name)
        if value is not None and value != "":
            return value
    return None


def provider_base_url(provider: ProviderDef, explicit: str | None, env: Mapping[str, str] | None = None) -> str | None:
    if explicit:
        return explicit
    return first_env(provider.base_url_env, env) or provider.default_base_url


def is_custom_base_url(provider: ProviderDef | None, base_url: str | None) -> bool:
    """Whether an explicit endpoint differs from the provider's default."""
    if not base_url:
        return False
    default = provider.default_base_url if provider is not None else None
    if provider is not None and provider.id == "openai" and default is None:
        default = "https://api.openai.com/v1"
    return base_url.rstrip("/") != (default or "").rstrip("/")


_SDK_API_KEY_ENV = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


def sdk_api_key(sdk: str, provider: ProviderDef | None, api_key: str | None) -> str | None:
    """An empty key suppresses the SDK's default env lookup on a borrowed route."""
    env_name = _SDK_API_KEY_ENV.get(sdk)
    if env_name and (provider is None or env_name not in provider.api_key_env):
        return api_key or ""
    return api_key


def sdk_keyless_headers(sdk: str, configured_names: Iterable[str]) -> dict[str, Any]:
    """Tell the SDK to omit its auth header on a keyless request."""
    names = {name.lower() for name in configured_names}
    if sdk == "openai" and "authorization" not in names:
        from openai import omit

        return {"Authorization": omit}
    if sdk == "anthropic":
        from anthropic import omit

        return {name: omit for name in ("X-Api-Key", "Authorization") if name.lower() not in names}
    return {}


def provider_api_key(provider: ProviderDef, explicit: str | None, env: Mapping[str, str] | None = None) -> str | None:
    if explicit:
        return explicit
    return first_env(provider.api_key_env, env) or provider.default_api_key


def provider_model(provider: ProviderDef, explicit: str | None, env: Mapping[str, str] | None = None) -> str | None:
    if explicit:
        return explicit
    return first_env(provider.model_env, env) or provider.default_model


def assert_endpoint_configured(provider: ProviderDef, base_url: str | None) -> None:
    """Refuse to route a borrowed-SDK provider with no base URL.

    A provider whose ``effective_sdk_provider_id`` differs from its own ``id``
    (e.g. ``omp``/``cliproxyapi`` riding the OpenAI SDK, or the custom-endpoint
    providers) is only a thin shape over another vendor's SDK. With ``base_url``
    unset that SDK silently falls back to its *own* default endpoint and the
    matching environment credentials (``OPENAI_API_KEY`` against
    ``api.openai.com``, ``ANTHROPIC_API_KEY`` against ``api.anthropic.com``),
    sending the prompt — and that key — to the wrong service. Fail loudly so the
    misconfiguration is visible instead of leaking traffic.
    """
    if base_url:
        return
    sdk = provider.effective_sdk_provider_id
    if not sdk or sdk == provider.id:
        return
    hint = (
        msgs.PROVIDER_ENDPOINT_ENV_HINT.words(value=provider.base_url_env[0])
        if provider.base_url_env
        else msgs.PROVIDER_ENDPOINT_CONFIGURE_HINT.words()
    )
    raise ValueError(
        msgs.PROVIDER_ENDPOINT_PROVIDER_HAS_NO_BASE_URL_CONFIGURED_REFUSING.format(id=provider.id, sdk=sdk, id2=provider.id, hint=hint)
    )


def provider_for_login(provider_id: str) -> ProviderDef:
    normalized = normalize_provider_id(provider_id) or provider_id
    provider = get_provider(normalized)
    if provider is None:
        return _p(normalized, normalized, "custom_openai", sdk="openai", established=False)
    return provider

