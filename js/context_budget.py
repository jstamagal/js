"""Canonical context-window accounting for js provider requests.

This module is intentionally independent of the runtime loop.  It knows how to
estimate model-visible request pieces, anchor estimates to the last provider
usage report, and answer the two budget questions the rest of js should ask:
"how large is the current context?" and "how many tokens remain before we must
compact?".
"""

from __future__ import annotations

import hashlib
import json
import math
import operator
import re
import threading
from dataclasses import dataclass
from typing import Any

# A word run (any script) or one punctuation/symbol character. The old first
# branch was ASCII-only and the second excluded \w, so CJK and accented letters
# matched neither and were never counted: 800 chars of Japanese estimated at the
# chars/4 floor (200). An all-ASCII run still takes the len/6 branch below, so
# English estimates do not move; a run with any non-ASCII letter takes len/2.
_TOKENISH_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)


@dataclass(frozen=True)
class TokenUsage:
    """Normalized counts; cache fields are breakdowns of total input_tokens."""

    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return max(0, self.input_tokens)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + max(0, self.output_tokens)


@dataclass(frozen=True)
class TokenEstimate:
    system_tokens: int = 0
    message_tokens: int = 0
    tool_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return max(0, self.system_tokens) + max(0, self.message_tokens) + max(0, self.tool_tokens)


@dataclass(frozen=True)
class BudgetStatus:
    current_context_tokens: int
    context_window: int | None
    output_reserve_tokens: int
    buffer_tokens: int
    effective_input_limit: int | None
    tokens_until_compaction: int | None
    should_compact: bool
    estimate: TokenEstimate
    used_provider_usage: bool


@dataclass(frozen=True)
class _UsageAnchor:
    usage: TokenUsage
    message_count: int
    system_tokens: int
    tool_tokens: int
    # The messages the usage measured, as the objects the history held then.
    prefix: tuple[Any, ...] | None = None

    def measured(self, messages: list[Any] | tuple[Any, ...]) -> bool:
        """Whether ``messages`` still starts with the messages this usage
        measured. A history that holds the same objects does; one that holds
        others in their place does when they say the same."""
        if self.prefix is None:
            return True
        current = messages[: self.message_count]
        if len(current) == len(self.prefix) and all(map(operator.is_, current, self.prefix)):
            return True
        return _messages_fingerprint(current) == _messages_fingerprint(self.prefix)


def _as_nonnegative_int(value: Any) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def usage_from_provider(usage: Any) -> TokenUsage:
    """Normalize provider/SDK usage objects without depending on their classes."""
    if usage is None:
        return TokenUsage()
    input_tokens = _as_nonnegative_int(
        getattr(usage, "input_tokens", None)
        or getattr(usage, "prompt_tokens", None)
    )
    cache_write_tokens = _as_nonnegative_int(
        getattr(usage, "cache_write_tokens", None)
        or getattr(usage, "cache_creation_input_tokens", None)
    )
    raw = getattr(usage, "raw", None)
    # Anthropic's SDK input includes cache reads but excludes cache writes.
    if isinstance(raw, dict) and "cache_creation_input_tokens" in raw:
        input_tokens += cache_write_tokens
    return TokenUsage(
        input_tokens=input_tokens,
        cache_read_tokens=_as_nonnegative_int(
            getattr(usage, "cache_read_tokens", None)
            or getattr(usage, "cache_read_input_tokens", None)
        ),
        cache_write_tokens=cache_write_tokens,
        output_tokens=_as_nonnegative_int(
            getattr(usage, "output_tokens", None)
            or getattr(usage, "completion_tokens", None)
        ),
    )


def estimate_text_tokens(text: Any, *, chars_per_token: float = 4.0) -> int:
    """A conservative no-dependency estimator.

    Character/4 alone undercounts punctuation-heavy JSON and short identifiers.
    This combines that floor with a simple lexical pass and takes the larger
    value, while remaining deterministic and offline.
    """
    if text is None:
        return 0
    s = str(text)
    if not s:
        return 0
    return _estimate_str(s, chars_per_token if chars_per_token > 0 else 4.0)


# Each model call estimates its whole history again, twice, and every agent
# running does so for its own: what was counted is kept, by the text's hash
# and length, so an entry holds no reference to the text. The oldest entry
# goes first once `_ESTIMATED_MAX` are kept.
_ESTIMATED: dict[tuple[int, int, float], int] = {}
_ESTIMATED_MAX = 65536
_ESTIMATED_LOCK = threading.Lock()


def _estimate_str(s: str, ratio: float) -> int:
    key = (hash(s), len(s), ratio)
    found = _ESTIMATED.get(key)
    if found is None:
        found = _count_str(s, ratio)
        with _ESTIMATED_LOCK:
            if len(_ESTIMATED) >= _ESTIMATED_MAX:
                del _ESTIMATED[next(iter(_ESTIMATED))]
            _ESTIMATED[key] = found
    return found


def _count_str(s: str, ratio: float) -> int:
    char_floor = math.ceil(len(s) / ratio)
    lexical = 0
    for match in _TOKENISH_RE.finditer(s):
        piece = match.group(0)
        if len(piece) == 1 and not piece.isalnum() and piece != "_":
            lexical += 1
        elif piece.isascii():
            lexical += max(1, math.ceil(len(piece) / 6))
        else:
            lexical += max(1, math.ceil(len(piece) / 2))
    return max(1, char_floor, lexical)


def _jsonish(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return str(value)


def _messages_fingerprint(messages: list[Any] | tuple[Any, ...]) -> str:
    payload = _jsonish(list(messages))
    return hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()


# What providers bill for one image as js sends it (imagefit caps the long
# edge at 2000 px): Anthropic ~1.6k after its own downscale, OpenAI high
# detail ~1.1k, Gemini ~260. The budget takes the top so compaction runs
# before a screenshot-heavy turn overflows the window. Text-only history is
# not touched by this.
IMAGE_TOKENS = 1600
# A PDF page goes in as an image plus its text.
PDF_PAGE_TOKENS = 2000
_PDF_PAGE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")
# Without the bytes a PDF's pages can't be counted; ~50 KB a page is typical.
_PDF_BYTES_PER_PAGE = 50_000


def media_tokens(mime: str, data: Any) -> int:
    """Tokens one media part costs: ``data`` is its bytes, or its size when
    only that is known."""
    mime = mime.lower()
    if mime.startswith("image/"):
        return IMAGE_TOKENS
    size = data if isinstance(data, int) else len(data) if isinstance(data, (bytes, bytearray, str)) else 0
    if mime == "application/pdf":
        if isinstance(data, (bytes, bytearray)):
            pages = len(_PDF_PAGE.findall(data))
        else:
            pages = -(-size // _PDF_BYTES_PER_PAGE)
        return PDF_PAGE_TOKENS * max(1, pages)
    return estimate_text_tokens(f"{mime} {size} bytes")


def _part_tokens(part: Any, *, chars_per_token: float) -> int:
    if isinstance(part, str):
        return estimate_text_tokens(part, chars_per_token=chars_per_token)
    kind = getattr(part, "kind", None)
    if kind == "text":
        return estimate_text_tokens(getattr(part, "text", ""), chars_per_token=chars_per_token)
    if kind == "reasoning":
        return estimate_text_tokens(getattr(part, "text", ""), chars_per_token=chars_per_token)
    if kind == "tool_call":
        return (
            6
            + estimate_text_tokens(getattr(part, "tool_name", ""), chars_per_token=chars_per_token)
            + estimate_text_tokens(getattr(part, "tool_args", ""), chars_per_token=chars_per_token)
            + estimate_text_tokens(getattr(part, "tool_call_id", ""), chars_per_token=chars_per_token)
        )
    if kind == "tool_result":
        return (
            6
            + estimate_text_tokens(getattr(part, "tool_name", ""), chars_per_token=chars_per_token)
            + estimate_text_tokens(getattr(part, "tool_call_id", ""), chars_per_token=chars_per_token)
            + estimate_text_tokens(getattr(part, "result", ""), chars_per_token=chars_per_token)
        )
    if kind == "file":
        data = getattr(part, "data", None)
        return media_tokens(str(getattr(part, "media_type", "") or ""), data)
    return estimate_text_tokens(_jsonish(part), chars_per_token=chars_per_token)


def estimate_message_tokens(message: Any, *, chars_per_token: float = 4.0) -> int:
    """Estimate one history dict or ai SDK message."""
    role = ""
    content: Any = ""
    if isinstance(message, dict):
        role = str(message.get("role", ""))
        content = message.get("content", "")
        total = 4 + estimate_text_tokens(role, chars_per_token=chars_per_token)
        if isinstance(content, (list, tuple)):
            total += sum(_part_tokens(part, chars_per_token=chars_per_token) for part in content)
        else:
            total += estimate_text_tokens(content, chars_per_token=chars_per_token)
        # Media parts (`js.media`) go to the model as file parts.
        for part in message.get("media") or []:
            if isinstance(part, dict):
                total += media_tokens(str(part.get("mime", "") or ""), int(part.get("size", 0) or 0))
        blocks = message.get("reasoning_blocks")
        reasoning = message.get("reasoning_content")
        if blocks:
            # Claude's thinking blocks go back whole (text and signature) in
            # place of the reasoning text.
            total += estimate_text_tokens(_jsonish(blocks), chars_per_token=chars_per_token)
        elif reasoning:
            total += estimate_text_tokens(reasoning, chars_per_token=chars_per_token)
        # Signed reasoning replays its provider payload too: a signature, or an
        # OpenAI Responses item's encrypted content, which runs to kilobytes.
        for part in message.get("reasoning_parts") or []:
            if isinstance(part, dict) and part.get("provider_metadata"):
                total += estimate_text_tokens(_jsonish(part["provider_metadata"]), chars_per_token=chars_per_token)
        if role == "tool":
            total += estimate_text_tokens(message.get("tool_call_id", ""), chars_per_token=chars_per_token)
            total += estimate_text_tokens(message.get("name", ""), chars_per_token=chars_per_token)
        for call in message.get("tool_calls", []) or []:
            fn = call.get("function", {}) if isinstance(call, dict) else {}
            total += 8
            total += estimate_text_tokens(call.get("id", ""), chars_per_token=chars_per_token)
            total += estimate_text_tokens(fn.get("name", ""), chars_per_token=chars_per_token)
            total += estimate_text_tokens(fn.get("arguments", ""), chars_per_token=chars_per_token)
        return total

    role = str(getattr(message, "role", ""))
    total = 4 + estimate_text_tokens(role, chars_per_token=chars_per_token)
    blocks = ((getattr(message, "provider_metadata", None) or {}).get("js") or {}).get("reasoning_blocks")
    if blocks:
        total += estimate_text_tokens(_jsonish(blocks), chars_per_token=chars_per_token)
    for part in getattr(message, "parts", None) or []:
        if blocks and getattr(part, "kind", None) == "reasoning":
            continue  # sent as the blocks above
        total += _part_tokens(part, chars_per_token=chars_per_token)
    if not getattr(message, "parts", None):
        total += estimate_text_tokens(_jsonish(message), chars_per_token=chars_per_token)
    return total


def estimate_messages_tokens(messages: list[Any] | tuple[Any, ...], *, chars_per_token: float = 4.0) -> int:
    return sum(estimate_message_tokens(message, chars_per_token=chars_per_token) for message in messages)


def estimate_system_tokens(system: str | None, *, chars_per_token: float = 4.0) -> int:
    if not system:
        return 0
    return 4 + estimate_text_tokens(system, chars_per_token=chars_per_token)


def _tool_debug_payload(tool: Any) -> Any:
    if isinstance(tool, dict):
        return tool
    spec = getattr(tool, "spec", None)
    return {
        "name": getattr(tool, "name", ""),
        "description": getattr(spec, "description", ""),
        "parameters": getattr(spec, "params", {}),
    }


def estimate_tools_tokens(tools: Any, *, chars_per_token: float = 4.0) -> int:
    if not tools:
        return 0
    total = 0
    for tool in tools:
        payload = _tool_debug_payload(tool)
        total += 12 + estimate_text_tokens(_jsonish(payload), chars_per_token=chars_per_token)
    return total


def estimate_request_tokens(
    *,
    system: str = "",
    messages: list[Any] | tuple[Any, ...],
    tools: Any = None,
    chars_per_token: float = 4.0,
) -> TokenEstimate:
    return TokenEstimate(
        system_tokens=estimate_system_tokens(system, chars_per_token=chars_per_token),
        message_tokens=estimate_messages_tokens(messages, chars_per_token=chars_per_token),
        tool_tokens=estimate_tools_tokens(tools, chars_per_token=chars_per_token),
    )


class TokenState:
    """Provider-usage anchored token accounting for one conversation context."""

    def __init__(self, *, chars_per_token: float = 4.0) -> None:
        self.chars_per_token = chars_per_token if chars_per_token > 0 else 4.0
        self._anchor: _UsageAnchor | None = None

    def record_provider_usage(
        self,
        usage: Any,
        *,
        message_count: int,
        messages: list[Any] | tuple[Any, ...] | None = None,
        system: str = "",
        tools: Any = None,
    ) -> None:
        normalized = usage_from_provider(usage)
        if normalized.prompt_tokens <= 0:
            self._anchor = None
            return
        self._anchor = _UsageAnchor(
            usage=normalized,
            message_count=max(0, int(message_count)),
            system_tokens=estimate_system_tokens(system, chars_per_token=self.chars_per_token),
            tool_tokens=estimate_tools_tokens(tools, chars_per_token=self.chars_per_token),
            prefix=tuple(messages[: max(0, int(message_count))]) if messages is not None else None,
        )

    @property
    def anchor(self) -> _UsageAnchor | None:
        """The last provider usage and the request it measured; None before
        any, or after a reply that reported no prompt tokens."""
        return self._anchor

    @property
    def last_usage(self) -> TokenUsage | None:
        return self._anchor.usage if self._anchor is not None else None

    def calibrated_chars_per_token(
        self,
        *,
        messages: list[Any] | tuple[Any, ...],
        system: str = "",
        tools: Any = None,
    ) -> float:
        """chars_per_token corrected against the provider's real count.

        Fullness is measured in provider tokens while tail_tokens and
        min_savings_tokens were measured with the raw 4.0 estimate — two
        currencies for one decision. When an anchor exists we know how far the
        estimator drifts for THIS conversation (mostly a function of how much
        of it is JSON tool traffic) and can correct the ratio so both sides
        agree. Clamped so a bad anchor cannot produce an absurd tail.
        """
        anchor = self._anchor
        if anchor is None or anchor.usage.total_tokens <= 0 or anchor.message_count > len(messages):
            return self.chars_per_token
        if not anchor.measured(messages):
            return self.chars_per_token
        estimated = estimate_request_tokens(
            system=system,
            messages=messages[: anchor.message_count],
            tools=tools,
            chars_per_token=self.chars_per_token,
        ).total_tokens
        if estimated <= 0:
            return self.chars_per_token
        # The anchored prefix includes the reply, so compare it with input + output.
        # An overshoot increases chars/token and shrinks subsequent estimates.
        factor = estimated / anchor.usage.total_tokens
        corrected = self.chars_per_token * factor
        return max(1.0, min(20.0, corrected))

    def reset(self) -> None:
        self._anchor = None

    def current_context_tokens(
        self,
        *,
        system: str = "",
        messages: list[Any] | tuple[Any, ...],
        tools: Any = None,
    ) -> tuple[int, TokenEstimate, bool]:
        estimate = estimate_request_tokens(
            system=system,
            messages=messages,
            tools=tools,
            chars_per_token=self.chars_per_token,
        )
        if self._anchor is None or self._anchor.message_count > len(messages):
            return estimate.total_tokens, estimate, False
        if not self._anchor.measured(messages):
            return estimate.total_tokens, estimate, False

        delta_messages = messages[self._anchor.message_count :]
        delta_tokens = estimate_messages_tokens(delta_messages, chars_per_token=self.chars_per_token)
        current_system = estimate_system_tokens(system, chars_per_token=self.chars_per_token)
        current_tools = estimate_tools_tokens(tools, chars_per_token=self.chars_per_token)
        overhead_delta = (current_system - self._anchor.system_tokens) + (current_tools - self._anchor.tool_tokens)
        current = max(0, self._anchor.usage.total_tokens + delta_tokens + overhead_delta)
        return current, estimate, True

    def budget_status(
        self,
        *,
        system: str = "",
        messages: list[Any] | tuple[Any, ...],
        tools: Any = None,
        context_window: int | None,
        output_reserve_tokens: int = 0,
        buffer_tokens: int = 0,
    ) -> BudgetStatus:
        current, estimate, used_provider = self.current_context_tokens(
            system=system,
            messages=messages,
            tools=tools,
        )
        return budget_status_from_tokens(
            current_context_tokens=current,
            estimate=estimate,
            context_window=context_window,
            output_reserve_tokens=output_reserve_tokens,
            buffer_tokens=buffer_tokens,
            used_provider_usage=used_provider,
        )


def budget_status_from_tokens(
    *,
    current_context_tokens: int,
    estimate: TokenEstimate,
    context_window: int | None,
    output_reserve_tokens: int = 0,
    buffer_tokens: int = 0,
    used_provider_usage: bool = False,
) -> BudgetStatus:
    window = int(context_window) if context_window and context_window > 0 else None
    output = max(0, int(output_reserve_tokens or 0))
    buffer = max(0, int(buffer_tokens or 0))
    effective = None if window is None else max(0, window - output - buffer)
    remaining = None if effective is None else effective - max(0, int(current_context_tokens))
    return BudgetStatus(
        current_context_tokens=max(0, int(current_context_tokens)),
        context_window=window,
        output_reserve_tokens=output,
        buffer_tokens=buffer,
        effective_input_limit=effective,
        tokens_until_compaction=remaining,
        should_compact=remaining is not None and remaining < 0,
        estimate=estimate,
        used_provider_usage=used_provider_usage,
    )
