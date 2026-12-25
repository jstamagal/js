"""Provider registry and runtime resolution for js.

This is the one place that knows user-facing provider ids, aliases, default
endpoints, environment variables, API shapes, and model prefix parsing.
"""

from __future__ import annotations

import contextlib
import os
import re
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import modelsdotdev

from . import logins as _logins, messages as msgs, paths

Transport = str

_OPENCODE_GO_ANTHROPIC_BASE_URL = "https://opencode.ai/zen/go"
_MODELSDEV_TRANSPORTS: dict[str, Transport] = {
    "@ai-sdk/anthropic": "anthropic",
    "@ai-sdk/openai": "openai",
    "@ai-sdk/openai-compatible": "openai_compatible",
    "@ai-sdk/gateway": "gateway",
    "vercel": "gateway",
}
# The provider ids and packages `ai` has a client for, as its own registry
# names them: reading that registry loads every client.
_SDK_HANDLES = frozenset({
    "anthropic", "openai", "typesafe", "vercel", "xai",
    "@ai-sdk/anthropic", "@ai-sdk/gateway", "@ai-sdk/openai", "@ai-sdk/openai-compatible", "@ai-sdk/xai",
})


@dataclass(frozen=True)
class ProviderDef:
    id: str
    display_name: str
    transport: Transport
    sdk_provider_id: str | None = None
    default_base_url: str | None = None
    default_api_key: str | None = None
    api_key_env: tuple[str, ...] = ()
    base_url_env: tuple[str, ...] = ()
    model_env: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    requires_api_key: bool = True
    established: bool = True
    models_list_validates_auth: bool = True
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


_OPENCODE_GO_OPENAI_BASE_URL = "https://opencode.ai/zen/go/v1"
_BUILTINS: tuple[ProviderDef, ...] = (
    ProviderDef(
        "deepseek",
        "DeepSeek",
        "deepseek",
        sdk_provider_id="deepseek",
        default_base_url="https://api.deepseek.com",
        api_key_env=("DEEPSEEK_API_KEY",),
        base_url_env=("DEEPSEEK_BASE_URL",),
        model_env=("DEEPSEEK_MODEL",),
    ),
    ProviderDef(
        "ollama",
        "Ollama Local",
        "ollama",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:11434/v1",
        default_api_key="ollama",
        api_key_env=("OLLAMA_API_KEY", "OLLAMA_LOCAL_API_KEY"),
        base_url_env=("OLLAMA_BASE_URL", "OLLAMA_LOCAL_BASE_URL"),
        model_env=("OLLAMA_MODEL", "OLLAMA_LOCAL_MODEL"),
        aliases=("ollama-local",),
        requires_api_key=False,
        local=True,
    ),
    ProviderDef(
        "ollama-cloud",
        "Ollama Cloud",
        "ollama",
        sdk_provider_id="openai",
        default_base_url="https://ollama.com/v1",
        api_key_env=("OLLAMA_CLOUD_API_KEY",),
        base_url_env=("OLLAMA_CLOUD_BASE_URL",),
        model_env=("OLLAMA_CLOUD_MODEL",),
    ),
    ProviderDef(
        "llama.cpp",
        "llama.cpp",
        "llama.cpp",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:8080/v1",
        default_api_key="x",
        api_key_env=("LLAMACPP_API_KEY", "LLAMA_CPP_API_KEY"),
        base_url_env=("LLAMACPP_BASE_URL", "LLAMA_CPP_BASE_URL"),
        model_env=("LLAMACPP_MODEL", "LLAMA_CPP_MODEL"),
        aliases=("llamacpp", "llama-cpp"),
        requires_api_key=False,
        local=True,
    ),
    ProviderDef(
        "vllm",
        "vLLM",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:8000/v1",
        api_key_env=("VLLM_API_KEY",),
        base_url_env=("VLLM_BASE_URL",),
        model_env=("VLLM_MODEL",),
        aliases=("vllm-openai",),
        established=False,
    ),
    ProviderDef(
        "lmstudio",
        "LM Studio",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:1234/v1",
        api_key_env=("LMSTUDIO_API_KEY", "LM_STUDIO_API_KEY"),
        base_url_env=("LMSTUDIO_BASE_URL", "LM_STUDIO_BASE_URL"),
        model_env=("LMSTUDIO_MODEL", "LM_STUDIO_MODEL"),
        aliases=("lm-studio",),
        established=False,
    ),
    ProviderDef(
        "koboldcpp",
        "KoboldCpp",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:5001/v1",
        api_key_env=("KOBOLDCPP_API_KEY", "KOBOLD_API_KEY"),
        base_url_env=("KOBOLDCPP_BASE_URL", "KOBOLD_BASE_URL"),
        model_env=("KOBOLDCPP_MODEL", "KOBOLD_MODEL"),
        aliases=("kobold-cpp",),
        established=False,
    ),
    ProviderDef(
        "text-generation-webui",
        "text-generation-webui",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:5000/v1",
        api_key_env=("TEXT_GENERATION_WEBUI_API_KEY", "OOBABOOGA_API_KEY"),
        base_url_env=("TEXT_GENERATION_WEBUI_BASE_URL", "OOBABOOGA_BASE_URL"),
        model_env=("TEXT_GENERATION_WEBUI_MODEL", "OOBABOOGA_MODEL"),
        aliases=("oobabooga", "textgen-webui", "text-generation-ui"),
        established=False,
    ),
    ProviderDef(
        "localai",
        "LocalAI",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:8080/v1",
        api_key_env=("LOCALAI_API_KEY", "LOCAL_AI_API_KEY"),
        base_url_env=("LOCALAI_BASE_URL", "LOCAL_AI_BASE_URL"),
        model_env=("LOCALAI_MODEL", "LOCAL_AI_MODEL"),
        aliases=("local-ai",),
        established=False,
    ),
    ProviderDef(
        "tabbyapi",
        "TabbyAPI",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:5000/v1",
        api_key_env=("TABBYAPI_API_KEY", "TABBY_API_KEY"),
        base_url_env=("TABBYAPI_BASE_URL", "TABBY_BASE_URL"),
        model_env=("TABBYAPI_MODEL", "TABBY_MODEL"),
        aliases=("tabby-api",),
        established=False,
    ),
    ProviderDef(
        "tgi",
        "TGI",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:8080/v1",
        api_key_env=("TGI_API_KEY", "TEXT_GENERATION_INFERENCE_API_KEY"),
        base_url_env=("TGI_BASE_URL", "TEXT_GENERATION_INFERENCE_BASE_URL"),
        model_env=("TGI_MODEL", "TEXT_GENERATION_INFERENCE_MODEL"),
        aliases=("text-generation-inference",),
        established=False,
    ),
    ProviderDef(
        "sglang",
        "SGLang",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:30000/v1",
        api_key_env=("SGLANG_API_KEY",),
        base_url_env=("SGLANG_BASE_URL",),
        model_env=("SGLANG_MODEL",),
        aliases=("sgl",),
        established=False,
    ),
    ProviderDef(
        "llamafile",
        "llamafile",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:8080/v1",
        api_key_env=("LLAMAFILE_API_KEY",),
        base_url_env=("LLAMAFILE_BASE_URL",),
        model_env=("LLAMAFILE_MODEL",),
        established=False,
    ),
    ProviderDef(
        "jan",
        "Jan",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:1337/v1",
        api_key_env=("JAN_API_KEY",),
        base_url_env=("JAN_BASE_URL",),
        model_env=("JAN_MODEL",),
        established=False,
    ),
    ProviderDef(
        "xinference",
        "Xinference",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="http://127.0.0.1:9997/v1",
        api_key_env=("XINFERENCE_API_KEY",),
        base_url_env=("XINFERENCE_BASE_URL",),
        model_env=("XINFERENCE_MODEL",),
        aliases=("xinference-local",),
        established=False,
    ),
    ProviderDef(
        "openrouter",
        "OpenRouter",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="https://openrouter.ai/api/v1",
        api_key_env=("OPENROUTER_API_KEY",),
        base_url_env=("OPENROUTER_BASE_URL",),
        model_env=("OPENROUTER_MODEL",),
        env_key_routes_prefix=True,
    ),
    ProviderDef(
        "opencode-go",
        "opencode-go OpenAI-compatible",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url=_OPENCODE_GO_OPENAI_BASE_URL,
        api_key_env=("OPENCODE_GO_API_KEY",),
        base_url_env=("OPENCODE_GO_BASE_URL",),
        model_env=("OPENCODE_GO_MODEL",),
        models_list_validates_auth=False,
    ),
    ProviderDef(
        "opencode-go-anthropic",
        "opencode-go Anthropic-compatible",
        "anthropic",
        sdk_provider_id="anthropic",
        default_base_url=_OPENCODE_GO_ANTHROPIC_BASE_URL,
        api_key_env=("OPENCODE_GO_API_KEY",),
        base_url_env=("OPENCODE_GO_ANTHROPIC_BASE_URL",),
        model_env=("OPENCODE_GO_ANTHROPIC_MODEL",),
        models_list_validates_auth=False,
    ),
    ProviderDef(
        "mimo",
        "Xiaomi MiMo API",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="https://api.xiaomimimo.com/v1",
        api_key_env=("XIAOMI_API_KEY", "MIMO_API_KEY"),
        base_url_env=("XIAOMI_API_BASE_URL", "MIMO_API_BASE_URL"),
        model_env=("XIAOMI_API_MODEL", "MIMO_API_MODEL"),
        aliases=("xiaomi", "xiaomi-api"),
    ),
    ProviderDef(
        "mimo-token-plan",
        "Xiaomi MiMo Token Plan",
        "openai_compatible",
        sdk_provider_id="openai",
        default_base_url="https://token-plan-sgp.xiaomimimo.com/v1",
        api_key_env=("XIAOMI_TP_KEY", "MIMO_TP_KEY"),
        base_url_env=("XIAOMI_TP_BASE_URL", "MIMO_TP_BASE_URL"),
        model_env=("XIAOMI_TP_MODEL", "MIMO_TP_MODEL"),
        aliases=("mimo-tp", "xiaomi-token-plan"),
    ),
    ProviderDef(
        "minimax",
        "MiniMax",
        "anthropic",
        sdk_provider_id="anthropic",
        default_base_url="https://api.minimax.io/anthropic/v1",
        api_key_env=("MINIMAX_API_KEY",),
        base_url_env=("MINIMAX_BASE_URL",),
        model_env=("MINIMAX_MODEL",),
    ),
    ProviderDef(
        "xai",
        "xAI API",
        "openai",
        sdk_provider_id="openai",
        default_base_url="https://api.x.ai/v1",
        api_key_env=("XAI_API_KEY",),
        base_url_env=("XAI_BASE_URL",),
        model_env=("XAI_MODEL",),
        aliases=("grok",),
    ),
    ProviderDef(
        "openai",
        "OpenAI API",
        "openai",
        sdk_provider_id="openai",
        api_key_env=("OPENAI_API_KEY",),
        base_url_env=("OPENAI_BASE_URL", "OPENAI_API_BASE"),
        model_env=("OPENAI_MODEL",),
    ),
    ProviderDef(
        "openai-completions",
        "Custom OpenAI-compatible endpoint",
        "custom_openai",
        sdk_provider_id="openai",
        api_key_env=("OPENAI_API_KEY",),
        base_url_env=("OPENAI_BASE_URL",),
        model_env=("OPENAI_MODEL",),
        established=False,
    ),
    ProviderDef(
        "openai-responses",
        "Custom OpenAI Responses endpoint",
        "custom_responses",
        sdk_provider_id="openai",
        api_key_env=("OPENAI_API_KEY",),
        base_url_env=("OPENAI_BASE_URL",),
        model_env=("OPENAI_MODEL",),
        established=False,
    ),
    ProviderDef(
        "anthropic",
        "Anthropic API",
        "anthropic",
        sdk_provider_id="anthropic",
        api_key_env=("ANTHROPIC_API_KEY",),
        base_url_env=("ANTHROPIC_BASE_URL",),
        model_env=("ANTHROPIC_MODEL",),
    ),
    ProviderDef(
        "anthropic-custom",
        "Custom Anthropic-compatible endpoint",
        "custom_anthropic",
        sdk_provider_id="anthropic",
        api_key_env=("ANTHROPIC_API_KEY",),
        base_url_env=("ANTHROPIC_BASE_URL",),
        model_env=("ANTHROPIC_MODEL",),
        established=False,
    ),
    ProviderDef(
        "omp",
        "Oh My Pi gateway",
        "openai_compatible",
        sdk_provider_id="openai",
        api_key_env=("OMP_API_KEY", "OMP_GATEWAY_API_KEY"),
        base_url_env=("OMP_BASE_URL", "OMP_GATEWAY_BASE_URL"),
        model_env=("OMP_MODEL", "OMP_GATEWAY_MODEL"),
        requires_api_key=False,
    ),
    ProviderDef(
        "cliproxyapi",
        "CLIProxyAPI",
        "cliproxyapi",
        sdk_provider_id="openai",
        api_key_env=("CLIPROXYAPI_API_KEY", "CLIPROXY_API_KEY"),
        base_url_env=("CLIPROXYAPI_BASE_URL", "CLIPROXY_BASE_URL"),
        model_env=("CLIPROXYAPI_MODEL", "CLIPROXY_MODEL"),
        established=False,
        local=True,
    ),
)

_BUILTIN_BY_ID: dict[str, ProviderDef] = {p.id: p for p in _BUILTINS}
_ALIAS: dict[str, str] = {name.lower(): p.id for p in _BUILTINS for name in (p.id, *p.aliases)}


def _modelsdev_provider_def(provider: modelsdotdev.Provider) -> ProviderDef:
    return ProviderDef(
        provider.id,
        provider.name,
        _MODELSDEV_TRANSPORTS.get(provider.npm, "modelsdev"),
        sdk_provider_id=provider.id,
        default_base_url=provider.api,
        api_key_env=tuple(str(name) for name in provider.env),
        requires_api_key=bool(provider.env),
    )


def _catalog_providers() -> dict[str, ProviderDef]:
    """The models.dev providers js can log in to, by lower-case id, read from
    the catalog once per version of it.

    This runs on every routing lookup, several times per model call, and the
    catalog is a SQLite file that only changes when a refresh replaces it. The
    rows are kept with the file's identity (path, size, mtime) and
    returned again while it is unchanged; the full read, including the
    staleness check that can refresh the catalog, runs again when it changes
    or after `_CATALOG_RECHECK_S`.
    """
    global _dynamic
    key = _catalog_identity()
    now = time.monotonic()
    if _dynamic is not None and _dynamic[0] == key and now - _dynamic[1] < _CATALOG_RECHECK_S:
        return _dynamic[2]
    try:
        from . import model_metadata

        model_metadata.ensure_fresh_catalog()
        rows: dict[str, ProviderDef] = {}
        for provider in modelsdotdev.iter_providers():
            if provider.id in _BUILTIN_BY_ID or provider.id.lower() in _ALIAS:
                continue
            if provider.id not in _SDK_HANDLES and provider.npm not in _SDK_HANDLES:
                continue
            rows[provider.id.lower()] = _modelsdev_provider_def(provider)
    except Exception:  # noqa: BLE001 - routing works without a catalog
        # No catalog to read (broken catalog path): routing must still work for builtins and saved logins. Nothing
        # is cached, so the next lookup tries the catalog again.
        return {}
    _dynamic = (_catalog_identity(), now, rows)
    return _dynamic[2]


_CATALOG_RECHECK_S = 60.0
_dynamic: tuple[tuple, float, dict[str, ProviderDef]] | None = None


def _catalog_identity() -> tuple:
    """What a change to the catalog changes."""
    path = str(paths.model_catalog_db_path())
    return path, paths.file_stamp(path)


def login_providers() -> tuple[ProviderDef, ...]:
    return (*_BUILTINS, *_catalog_providers().values())


def normalize_provider_id(provider_id: str | None) -> str | None:
    """``provider_id`` as the provider it names spells it; an unknown one as given."""
    name = (provider_id or "").strip()
    return _known_id(name) or name or None


def _known_id(name: str) -> str | None:
    """The id of the built-in or catalog provider ``name`` is, in any case or
    by an alias."""
    lowered = name.lower()
    if lowered in _ALIAS:
        return _ALIAS[lowered]
    listed = _catalog_providers().get(lowered) if name else None
    return listed.id if listed is not None else None


def _saved_login_provider_def(provider_id: str) -> ProviderDef | None:
    """Synthesize a ProviderDef for a provider that exists only as a saved
    login — a custom ``js --login`` endpoint like a local llama.cpp box.

    Without this, a custom login is visible to ``/model`` and ``js --list-models``
    but invisible to routing: its ``provider/model`` prefix never splits and
    model_client hands the raw js id to the SDK, which rejects it. The stored
    SDK shape picks the transport; the stored base URL and key are defaults, so
    explicit /set or env values still win. A missing or corrupt login store
    reads as no logins (``logins.load_logins``).

    A login that is another key to a known provider (its stored shape names
    one, or its base URL is that provider's own endpoint) is that provider
    under the login's name: same request behavior,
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
    return ProviderDef(
        provider_id,
        provider_id,
        transport,
        sdk_provider_id=sdk,
        default_base_url=login.provider_base_url,
        default_api_key=login.provider_api_key,
        established=False,
        requires_api_key=False,
    )


def _login_shape(login: Any, sdk: str) -> ProviderDef | None:
    """The known provider a saved login is another key to: the shape it was
    stored with, else the one provider whose own endpoint its base URL is."""
    builtin = _BUILTIN_BY_ID
    catalog = _catalog_providers()
    shape_id = getattr(login, "shape_provider_id", None)
    if shape_id:
        shape_id = normalize_provider_id(shape_id) or shape_id
        return builtin.get(shape_id) or catalog.get(shape_id.lower())
    base = (login.provider_base_url or "").rstrip("/")
    if not base:
        return None
    # js's own providers first, so a catalog entry on the same URL cannot make
    # a login ambiguous.
    spelled = (base, base + "/")
    for known in (builtin.values(), catalog.values()):
        matches = [p for p in known
                   if p.default_base_url in spelled and not p.local
                   and (p.effective_sdk_provider_id or "openai") == sdk]
        if matches:
            return matches[0] if len(matches) == 1 else None
    return None


def get_provider(provider_id: str | None) -> ProviderDef | None:
    """The provider ``provider_id`` names, in any case or by an alias: a
    built-in one, one of the catalog's, or a saved login's own."""
    name = (provider_id or "").strip()
    if not name:
        return None
    lowered = name.lower()
    return (_BUILTIN_BY_ID.get(_ALIAS.get(lowered, "")) or _catalog_providers().get(lowered)
            or _saved_login_provider_def(name))


def known_provider_ids() -> set[str]:
    return {*_ALIAS, *(provider.id for provider in login_providers()), *_logins.load_logins()}


def parse_model_prefix(model: str | None) -> tuple[str | None, str | None]:
    """Return (provider_id, model_id) when model starts with a known provider id.

    Only the first slash segment is validated as a provider name and considered.
    Unknown slashy model ids are left untouched because OpenRouter, Hugging Face,
    and Ollama model ids commonly contain slashes that are part of the real model name.
    """

    if not model or "/" not in model:
        return None, model
    first, rest = model.split("/", 1)
    if first and re.fullmatch(r"[A-Za-z0-9_.@-]+", first) is None:
        raise ValueError(f"Invalid provider name: {first!r}; use letters, digits, '.', '_' or '-'.")
    provider_id = _known_id(first) or (first if first in _logins.load_logins() else None)
    return (provider_id, rest) if provider_id and rest else (None, model)


def qualified_model_id(provider_id: str | None, model: str) -> str:
    """`provider/model`, the form `MODEL` takes; `model` alone without a
    provider, and unchanged when it already carries that provider's prefix."""
    if not provider_id:
        return model
    with contextlib.suppress(ValueError):  # `(new)/model` carries no provider's prefix
        if parse_model_prefix(model)[0] == provider_id:
            return model
    return f"{provider_id}/{model}"


def first_env(names: tuple[str, ...], env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    for name in names:
        if value := source.get(name):
            return value
    return None


def provider_base_url(provider: ProviderDef, explicit: str | None, env: Mapping[str, str] | None = None) -> str | None:
    return explicit or first_env(provider.base_url_env, env) or provider.default_base_url


_SDK_API_KEY_ENV = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}
_SDK_BASE_URL = {"openai": "https://api.openai.com/v1", "anthropic": "https://api.anthropic.com"}


def same_url(a: str | None, b: str | None) -> bool:
    return (a or "").rstrip("/") == (b or "").rstrip("/")


def _server(url: str) -> tuple[str, str, int | None] | None:
    """The scheme, host and port of ``url``; None where programs could read
    another host out of it than js does."""
    try:
        parts = urlsplit(url)
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    except ValueError:
        return None
    if not parts.hostname or "@" in parts.netloc or "\\" in url:
        return None
    return parts.scheme, "127.0.0.1" if parts.hostname == "localhost" else parts.hostname, port


def _default_url(provider: ProviderDef | None) -> str | None:
    """The provider's default endpoint; None is the one its SDK goes to by itself."""
    if provider is None:
        return None
    sdk = provider.effective_sdk_provider_id
    return provider.default_base_url or (_SDK_BASE_URL.get(sdk) if _SDK_API_KEY_ENV.get(sdk) in provider.api_key_env else None)


def at_home(provider: ProviderDef | None, base_url: str | None, own: str | None = None) -> bool:
    """Whether ``base_url`` is on the server of ``own``, or with none of the
    provider's default endpoint: whatever the path, and localhost is 127.0.0.1."""
    default = _default_url(provider)
    there, home = base_url or default, own or default
    return same_url(there, home) or bool(there and home and (server := _server(home)) and _server(there) == server)


def is_custom_base_url(provider: ProviderDef | None, base_url: str | None) -> bool:
    """Whether an explicit endpoint differs from the provider's default."""
    return bool(base_url) and not same_url(base_url, _default_url(provider))


def sdk_api_key(sdk: str, provider: ProviderDef | None, api_key: str | None) -> str | None:
    """An empty key suppresses the SDK's default env lookup on a borrowed route."""
    env_name = _SDK_API_KEY_ENV.get(sdk)
    if env_name and (provider is None or env_name not in provider.api_key_env):
        return api_key or ""
    return api_key


def sdk_provider(sdk: str, *, base_url: str | None, **settings: Any) -> Any:
    """`ai.get_provider` with the query of ``base_url`` on every request: the
    SDK would put a request's path after it."""
    import ai

    base, _mark, query = (base_url or "").partition("?")
    provider = ai.get_provider(sdk, base_url=base or None, **settings)
    if query and (client := getattr(provider, "sdk_client", None)) is not None:
        client._custom_query = {**client._custom_query, **dict(parse_qsl(query, keep_blank_values=True))}
    return provider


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
    return explicit or first_env(provider.api_key_env, env) or provider.default_api_key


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
    return get_provider(normalized) or ProviderDef(
        normalized, normalized, "custom_openai", sdk_provider_id="openai", established=False)

