"""The console's session usage figures."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .usage import UsageTotals


# --- display -----------------------------------------------------------------------

def format_dollars(value: float) -> str:
    # 0.99995 and up would round to "$1.0000".
    return f"${value:.4f}" if value < 0.99995 else f"${value:.2f}"


def cache_percent(cached: int, prompt: int) -> int | None:
    """The whole percents of a prompt that came from the cache."""
    return 100 * cached // prompt if prompt else None


def format_tokens(n: int | None) -> str:
    if n is None:
        return "—"
    # 999_500 and up would round to "1000k".
    if n >= 999_500:
        return f"{n / 1_000_000:.1f}M"
    if n >= 10_000:
        return f"{n / 1000:.0f}k"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def status_text(live: UsageTotals) -> str | None:
    """The status bar's session figure: the dollar total when any call was
    priced (with `+` when some were not), else the token total, else None
    before the first call and when no call said its tokens."""
    if live.calls == 0:
        return None
    if live.priced:
        return format_dollars(live.cost) + ("+" if live.unpriced_calls else "")
    tokens = (live.input_tokens or 0) + (live.output_tokens or 0)
    return f"{format_tokens(tokens)} tok" if tokens else None
