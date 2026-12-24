"""The compaction settings a run reads, each with its jsrc default when the value is unset or out of range."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from . import settings as _settings
from .config import Config
from .setting_values import parse_bool

# A reader called without a default falls back to the setting's stock value.
_STOCK = object()


def _fallback(key: str, default: Any) -> Any:
    return _settings.default_value(key) if default is _STOCK else default


def get(cfg: Config, key: str, default: Any = _STOCK) -> Any:
    """Setting ``key`` (`COMPACTION_AUTO`) from ``cfg.settings``."""
    settings = getattr(cfg, "settings", None)
    return settings[key] if isinstance(settings, dict) and key in settings else _fallback(key, default)


def get_bool(cfg: Config, key: str, default: Any = _STOCK) -> bool:
    """A boolean knob. Garbage reads as the default, and a default that is not
    a bool itself (a bad jsrc value) reads as False, so the result is a bool."""
    value = get(cfg, key, default)
    if isinstance(value, str):
        value = parse_bool(value)
    if not isinstance(value, bool):
        value = _fallback(key, default)
    return value is True


def _number(cfg: Config, key: str, default: Any, kind: type, usable: Callable[[Any], bool]) -> Any:
    raw = get(cfg, key, default)
    try:
        if not isinstance(raw, bool) and usable(value := kind(raw)):
            return value
    except (TypeError, ValueError):
        pass
    return _fallback(key, default)


def get_int(cfg: Config, key: str, default: Any = _STOCK) -> int:
    return _number(cfg, key, default, int, lambda value: value > 0)


def get_nonnegative_int(cfg: Config, key: str) -> int:
    """Like get_int but 0 is a legal value, not a request for the default —
    a buffer of 0 is a real choice."""
    return _number(cfg, key, _STOCK, int, lambda value: value >= 0)


def get_float(cfg: Config, key: str, *, max_value: float = math.inf, allow_zero: bool = False) -> float:
    return _number(cfg, key, _STOCK, float, lambda value: 0 < value <= max_value or (allow_zero and value == 0))


def keep_recent_tokens(cfg: Config, window: int | None) -> int:
    """The kept tail: COMPACTION_KEEP_RECENT_TOKENS, held to
    COMPACTION_KEEP_RECENT_SHARE of the context ``window`` when one is known,
    so a small window keeps room after compacting."""
    tokens = get_int(cfg, "COMPACTION_KEEP_RECENT_TOKENS")
    share = get_float(cfg, "COMPACTION_KEEP_RECENT_SHARE", max_value=1.0, allow_zero=True)
    if share > 0 and window and window > 0:
        return max(1, min(tokens, int(window * share)))
    return tokens


def get_model(cfg: Config) -> str:
    raw = get(cfg, "COMPACTION_EXTERNAL_MODEL")
    if not isinstance(raw, str):
        return cfg.model
    model = raw.strip()
    if not model or model.lower() == "same":
        return cfg.model
    return model
