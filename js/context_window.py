"""A model's context window: the operator's overrides first, then what a local server reports, then models.dev."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from . import (
    compaction_settings,
    context_budget,
    model_metadata,
    providers,
    settings as _settings,
)
from .config import Config

_CONTEXT_WINDOW_OVERRIDES: ContextVar[dict[str, int] | None] = ContextVar(
    "context_window_overrides", default=None,
)


def set_context_window_overrides(raw: Any) -> None:
    """Install CONTEXT_SIZE_PER_MODEL, a map of model key -> window.

    models.dev carries one row per model id, not per *surface*. A subscription
    or proxy endpoint and the public API can serve the same model id with
    different usable windows, and the catalog has no row for the former — so
    there is no upstream truth to fetch, only a local fact the operator knows.
    Keys are matched most specific first: "provider/model", then "model".
    """
    overrides: dict[str, int] = {}
    if not isinstance(raw, dict):
        _CONTEXT_WINDOW_OVERRIDES.set(overrides)
        return

    def walk(node: Any, prefix: str) -> None:
        # `set a.b.c 1` splits the key on every dot, so a model id like
        # gpt-5.6-sol arrives as nested dicts ({"gpt-5": {"6-sol": ...}}).
        # Rejoining with "." puts the id back together.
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

    walk(raw, "")
    _CONTEXT_WINDOW_OVERRIDES.set(overrides)


def install_context_window_overrides(cfg: Config) -> None:
    """Install both override forms for this turn.

    CONTEXT_SIZE is the single-model form, symmetric with
    OUTPUT_TOKENS_MAX, and wins — it names the model actually running.
    CONTEXT_SIZE_PER_MODEL is the multi-model map.
    """
    overrides = dict(compaction_settings.get(cfg, "CONTEXT_SIZE_PER_MODEL", None) or {})
    explicit = getattr(cfg, "model_context_window", None)
    if explicit:
        key = f"{cfg.provider_id}/{cfg.model}" if cfg.provider_id else cfg.model
        overrides[key] = explicit
    set_context_window_overrides(overrides)


def _context_window_override(model: str, provider_id: str | None) -> int | None:
    overrides = _CONTEXT_WINDOW_OVERRIDES.get()
    if not overrides:
        return None
    name = (model or "").strip().lower()
    keys = []
    if provider_id:
        keys.append(f"{provider_id.strip().lower()}/{name}")
    keys.append(name)
    for key in keys:
        hit = overrides.get(key)
        if hit is not None:
            return hit
    return None


def resolve_context_window(
    model: str,
    provider_id: str | None,
    provider_base_url: str | None = None,
) -> int | None:
    """Use explicit overrides, local runtime allocation, then models.dev."""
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
        cached = model_metadata.cached_server_limits(model, provider_id)
        if cached is not None and cached.context_window is not None:
            return cached.context_window
    catalog = model_metadata.context_window(model, provider_id)
    ceiling = model_metadata.cached_server_context_ceiling(model, provider_id) if local_runtime else None
    return min(catalog, ceiling) if catalog is not None and ceiling is not None else catalog


def thresholds(cfg: Config) -> tuple[float, float, float]:
    notify_at = compaction_settings.get_float(cfg, "COMPACTION_WARN_AT", max_value=1.0)
    trigger_at = compaction_settings.get_float(cfg, "COMPACTION_START_AT", max_value=1.0)
    force_at = compaction_settings.get_float(cfg, "COMPACTION_FORCE_AT", max_value=1.0)
    if not (notify_at <= trigger_at <= force_at):
        return (
            _settings.default_value("COMPACTION_WARN_AT"),
            _settings.default_value("COMPACTION_START_AT"),
            _settings.default_value("COMPACTION_FORCE_AT"),
        )
    return notify_at, trigger_at, force_at


def configured_context_window(cfg: Config, resolve_window: Any) -> int:
    """One configured window for the banner and both compaction triggers:
    CONTEXT_SIZE, else the resolved window, else CONTEXT_SIZE_UNKNOWN."""
    window = compaction_settings.get_int(cfg, "CONTEXT_SIZE", 0) or int(resolve_window() or 0)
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
    # Never let the reserve eat the whole window on a model with a huge declared
    # output cap; keep at least half the window addressable for input.
    return max(context_window // 2, context_window - reserve - buffer_tokens)


@dataclass(frozen=True)
class AttachmentRoom:
    """What one user message may still add to a request. ``limit`` is the
    tokens the request may hold: the window after the reply reserve and the
    headroom (`effective_context_window`), the line past which a turn's budget
    check compacts. ``used`` is what the system prompt, the tool specs and the
    chat already take there, counted at ``chars_per_token`` the way that check
    counts them."""

    limit: int
    used: int
    chars_per_token: float = 4.0

    @property
    def tokens(self) -> int:
        """Tokens left for the message."""
        return max(0, self.limit - self.used)

    @property
    def bytes(self) -> int:
        """``tokens`` as characters of plain text."""
        return int(self.tokens * self.chars_per_token)


def attachment_room(cfg: Config, system: str = "", messages: list[dict] | None = None, *,
                    context: Any = None, registry: Any = None) -> AttachmentRoom:
    """The room a user message has in the next request after ``system`` and
    ``messages``. Measured as the turn's budget check measures: against the
    provider's count of the last request when ``context`` holds one, with the
    tool specs of ``context``'s last turn, else of ``registry``. Whatever
    fits in it is sent without a compaction."""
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
    """The token count of ``context``'s conversation, which lasts across its
    turns, counting at COMPACTION_CHARS_PER_TOKEN. Without a ``context``, a
    count of its own."""
    state = getattr(context, "context_budget_state", None) or context_budget.TokenState()
    state.chars_per_token = compaction_settings.get_float(cfg, "COMPACTION_CHARS_PER_TOKEN")
    if context is not None:
        context.context_budget_state = state
    return state
