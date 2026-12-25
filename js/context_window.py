from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from . import (
    compaction_settings,
    context_budget,
    model_metadata,
    providers,
    run_cap,
    settings as _settings,
)
from .config import Config

_CONTEXT_WINDOW_OVERRIDES: ContextVar[dict[str, int] | None] = ContextVar(
    "context_window_overrides", default=None,
)


def set_context_window_overrides(raw: Any) -> None:
    """Match most specific key first: 'provider/model', then 'model'. models.dev has one window per
    model id."""
    overrides: dict[str, int] = {}

    def walk(node: Any, prefix: str) -> None:
        # `set` splits the key at each dot, so a dotted model id arrives as nested dicts.
        for key, value in node.items():
            if not isinstance(key, str) or not key.strip():
                continue
            path = f"{prefix}.{key.strip()}" if prefix else key.strip()
            if isinstance(value, dict):
                walk(value, path)
                continue
            try:
                window = int(value)
            except (TypeError, ValueError):
                continue
            if window > 0:
                overrides[path.lower()] = window

    if isinstance(raw, dict):
        walk(raw, "")
    _CONTEXT_WINDOW_OVERRIDES.set(overrides)


def install_context_window_overrides(cfg: Config) -> None:
    """CONTEXT_SIZE names the running model and overrides CONTEXT_SIZE_PER_MODEL for it."""
    overrides = dict(compaction_settings.get(cfg, "CONTEXT_SIZE_PER_MODEL") or {})
    explicit = getattr(cfg, "model_context_window", None)
    if explicit:
        key = f"{cfg.provider_id}/{cfg.model}" if cfg.provider_id else cfg.model
        overrides[key] = explicit
    set_context_window_overrides(overrides)


def _context_window_override(model: str, provider_id: str | None) -> int | None:
    overrides = _CONTEXT_WINDOW_OVERRIDES.get() or {}
    name = (model or "").strip().lower()
    return overrides.get(f"{(provider_id or '').strip().lower()}/{name}") or overrides.get(name)


def resolve_context_window(
    model: str,
    provider_id: str | None,
    provider_base_url: str | None = None,
) -> int | None:
    """Use explicit overrides, local runtime allocation, the server's listing, then models.dev."""
    override = _context_window_override(model, provider_id)
    if override is not None:
        return override
    provider = providers.get_provider(provider_id)
    # An explicit non-default endpoint owns the truth about its own context
    # window, whatever transport the provider definition uses.
    custom_endpoint = provider is not None and providers.is_custom_base_url(provider, provider_base_url)
    local_runtime = provider is not None and (
        provider.transport in {"ollama", "llama.cpp"}
        or provider.id == "vllm"
        or custom_endpoint
    )
    if local_runtime:
        probed = model_metadata.probe_local_context_window(
            model, provider_id, base_url=provider_base_url,
        )
        if probed is not None:
            return probed
    # What the server's own model listing said, kept with a saved login.
    cached = model_metadata.cached_server_limits(model, provider_id)
    if cached is not None and cached.context_window is not None:
        return cached.context_window
    catalog = model_metadata.context_window(model, provider_id)
    ceiling = model_metadata.cached_server_context_ceiling(model, provider_id)
    return min(catalog, ceiling) if catalog is not None and ceiling is not None else catalog


def thresholds(cfg: Config) -> tuple[float, float, float]:
    keys = ("COMPACTION_WARN_AT", "COMPACTION_START_AT", "COMPACTION_FORCE_AT")
    warn_at, start_at, force_at = (compaction_settings.get_float(cfg, key, max_value=1.0) for key in keys)
    if warn_at <= start_at <= force_at:
        return warn_at, start_at, force_at
    return tuple(_settings.default_value(key) for key in keys)


def configured_context_window(cfg: Config, resolve_window: Any) -> int:
    window = compaction_settings.get_int(cfg, "CONTEXT_SIZE") or int(resolve_window() or 0)
    return window if window > 0 else compaction_settings.get_int(cfg, "CONTEXT_SIZE_UNKNOWN")


def effective_context_window(cfg: Config, context_window: int) -> int:
    """Window minus the room the next turn already owes: one full reply plus the
    compaction buffer. Both triggers measure against this so they agree on what
    'full' means. A fraction of the raw window does not survive a small model —
    0.8 of 32k leaves 6.4k, less than a single max-length reply, so compaction
    would arm only after the turn it needed to prevent."""
    if context_window <= 0:
        return 0
    max_out = cfg.max_output_tokens
    if max_out is None:
        max_out = model_metadata.resolve_max_output(cfg.model, cfg.provider_id)
    # Reserve what a reply plausibly costs, NOT what the model is willing to
    # emit. gpt-5.6-sol declares max_output 128000; holding all of that back
    # would hand a third of a 370k window to an outcome that essentially never
    # happens. Cap it the way Claude Code does (min(max_output, 20k)).
    reserve = min(
        max(0, int(max_out or 0)),
        compaction_settings.get_nonnegative_int(cfg, "COMPACTION_REPLY_RESERVE_TOKENS"),
    )
    buffer_tokens = compaction_settings.get_nonnegative_int(cfg, "COMPACTION_HEADROOM_TOKENS")
    # Input keeps at least half of a small window, which the reserve and the headroom would else
    # take most of.
    room = max(context_window // 2, context_window - reserve - buffer_tokens)
    # The request that asks for the summary has the last tenth of a --leg.
    return room if run_cap.leg is None else min(room, run_cap.leg * 9 // 10)


@dataclass(frozen=True)
class AttachmentRoom:
    """Room for a user message: limit is the effective window, used what the request holds."""

    limit: int
    used: int
    chars_per_token: float = 4.0

    @property
    def tokens(self) -> int:
        return max(0, self.limit - self.used)

    @property
    def bytes(self) -> int:
        """``tokens`` as characters of plain text."""
        return int(self.tokens * self.chars_per_token)


def attachment_room(cfg: Config, system: str = "", messages: list[dict] | None = None, *,
                    context: Any = None, registry: Any = None) -> AttachmentRoom:
    """Measured as the turn's budget check measures, so what fits does not set off its
    compaction."""
    token = _CONTEXT_WINDOW_OVERRIDES.set(None)
    try:
        install_context_window_overrides(cfg)
        window = configured_context_window(
            cfg, lambda: resolve_context_window(cfg.model, cfg.provider_id, getattr(cfg, "provider_base_url", None)))
    finally:
        _CONTEXT_WINDOW_OVERRIDES.reset(token)
    registry = getattr(context, "tool_registry", None) or registry
    tokens = token_state(cfg, context)
    used, _ = tokens.current_context_tokens(
        system=system, messages=messages or [], tools=registry.openai_specs() if registry is not None else None)
    return AttachmentRoom(effective_context_window(cfg, window), used, tokens.chars_per_token)


def token_state(cfg: Config, context: Any = None) -> context_budget.TokenState:
    state = getattr(context, "context_budget_state", None) or context_budget.TokenState()
    state.chars_per_token = compaction_settings.get_float(cfg, "COMPACTION_CHARS_PER_TOKEN")
    if context is not None:
        context.context_budget_state = state
    return state
