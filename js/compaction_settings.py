"""The compaction settings a run reads, each with its jsrc default when the value is unset or out of range."""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from . import settings as _settings
from .config import Config
from .setting_values import parse_bool


def get(cfg: Config, key: str) -> Any:
    """Setting ``key`` (`COMPACTION_AUTO`) from ``cfg.settings``."""
    return _settings.knob(getattr(cfg, "settings", None), key)


def get_bool(cfg: Config, key: str) -> bool:
    """A boolean knob; garbage reads as the default."""
    value = get(cfg, key)
    if isinstance(value, str):
        value = parse_bool(value)
    return value if isinstance(value, bool) else _settings.default_value(key)


def _number(cfg: Config, key: str, kind: type, usable: Callable[[Any], bool]) -> Any:
    raw = get(cfg, key)
    try:
        if not isinstance(raw, bool) and usable(value := kind(raw)):
            return value
    except (TypeError, ValueError):
        pass
    return _settings.default_value(key)


def get_int(cfg: Config, key: str) -> int:
    return _number(cfg, key, int, lambda value: value > 0)


def get_nonnegative_int(cfg: Config, key: str) -> int:
    """Like get_int but 0 is a legal value, not a request for the default —
    a buffer of 0 is a real choice."""
    return _number(cfg, key, int, lambda value: value >= 0)


def get_float(cfg: Config, key: str, *, max_value: float = math.inf, allow_zero: bool = False) -> float:
    return _number(cfg, key, float, lambda value: 0 < value <= max_value or (allow_zero and value == 0))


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
    model = raw.strip() if isinstance(raw, str) else ""
    return cfg.model if model.lower() in ("", "same") else model
