"""Canonical context-window accounting for js provider requests.

This module is intentionally independent of the runtime loop.  It knows how to
estimate model-visible request pieces and anchor estimates to the last provider
usage report, and so answers the one question every budget decision asks: how
many tokens does this context hold? The compaction triggers, the kept tail, a
summary's savings and an attachment's room all count with it.
"""

from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import dataclass
from typing import Any

from .reasoning import narrates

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
class _UsageAnchor:
    """What the provider counted for the last request and its reply."""

    usage: TokenUsage
    # The messages the usage measured, as the objects the history held then.
    messages: list[dict]
    # What the estimator makes of that request's system prompt and tools.
    overhead_tokens: int

    def measured(self, messages: list[dict]) -> bool:
        """Whether ``messages`` still starts with the messages this usage
        measured."""
        return messages[: len(self.messages)] == self.messages


def _as_nonnegative_int(value: Any) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def usage_from_provider(usage: Any) -> TokenUsage:
    """The SDK's usage as js counts it."""
    if usage is None:
        return TokenUsage()
    input_tokens = _as_nonnegative_int(getattr(usage, "input_tokens", None))
    cache_write_tokens = _as_nonnegative_int(getattr(usage, "cache_write_tokens", None))
    raw = getattr(usage, "raw", None)
    # Anthropic's SDK input includes cache reads but excludes cache writes.
    if isinstance(raw, dict) and "cache_creation_input_tokens" in raw:
        input_tokens += cache_write_tokens
    return TokenUsage(
        input_tokens=input_tokens,
        cache_read_tokens=_as_nonnegative_int(getattr(usage, "cache_read_tokens", None)),
        cache_write_tokens=cache_write_tokens,
        output_tokens=_as_nonnegative_int(getattr(usage, "output_tokens", None)),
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
    if getattr(part, "kind", None) == "file":
        return media_tokens(str(part.media_type), part.data)
    return estimate_text_tokens(part if isinstance(part, str) else _jsonish(part), chars_per_token=chars_per_token)


def estimate_message_tokens(message: dict, *, chars_per_token: float = 4.0) -> int:
    """Estimate one history message."""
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
            if narrates(part["provider_metadata"]):
                total += estimate_text_tokens(part.get("text", ""), chars_per_token=chars_per_token)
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


def estimate_messages_tokens(messages: list[dict], *, chars_per_token: float = 4.0) -> int:
    return sum(estimate_message_tokens(message, chars_per_token=chars_per_token) for message in messages)


def estimate_system_tokens(system: str | None, *, chars_per_token: float = 4.0) -> int:
    if not system:
        return 0
    return 4 + estimate_text_tokens(system, chars_per_token=chars_per_token)


def estimate_tools_tokens(specs: list[dict] | None, *, chars_per_token: float = 4.0) -> int:
    """Estimate the tool list a request carries, from its OpenAI-shaped specs."""
    return sum(12 + estimate_text_tokens(_jsonish(spec["function"]), chars_per_token=chars_per_token)
               for spec in specs or ())


class TokenState:
    """Provider-usage anchored token accounting for one conversation context."""

    def __init__(self, *, chars_per_token: float = 4.0) -> None:
        self.chars_per_token = chars_per_token if chars_per_token > 0 else 4.0
        self._anchor: _UsageAnchor | None = None

    def _overhead(self, system: str, tools: list[dict] | None) -> int:
        return (estimate_system_tokens(system, chars_per_token=self.chars_per_token)
                + estimate_tools_tokens(tools, chars_per_token=self.chars_per_token))

    def record_provider_usage(self, usage: Any, *, messages: list[dict], system: str = "",
                              tools: list[dict] | None = None) -> int:
        """Take the provider's count of the request that sent ``system``,
        ``tools`` and ``messages`` up to its reply, the last of them. Returns
        the tokens all of it holds: that count, or the estimate when the
        provider gave none."""
        normalized = usage_from_provider(usage)
        overhead = self._overhead(system, tools)
        if normalized.prompt_tokens <= 0:
            self._anchor = None
            return overhead + self.estimate(messages)
        self._anchor = _UsageAnchor(usage=normalized, messages=list(messages), overhead_tokens=overhead)
        return normalized.total_tokens

    @property
    def anchor(self) -> _UsageAnchor | None:
        """The last provider usage and the request it measured; None before
        any, or after a reply that reported no prompt tokens."""
        return self._anchor

    @property
    def last_usage(self) -> TokenUsage | None:
        return self._anchor.usage if self._anchor is not None else None

    def reset(self) -> None:
        self._anchor = None

    def estimate(self, messages: list[dict]) -> int:
        """What ``messages`` cost, without the provider's count."""
        return estimate_messages_tokens(messages, chars_per_token=self.chars_per_token)

    def current_context_tokens(self, *, system: str = "", messages: list[dict],
                               tools: list[dict] | None = None) -> tuple[int, bool]:
        """The tokens the next request holds, and whether that is counted on
        from the provider's own figure for the last one; the whole history is
        estimated only when it is not."""
        overhead = self._overhead(system, tools)
        anchor = self._anchor
        if anchor is None or not anchor.measured(messages):
            return overhead + self.estimate(messages), False
        added = self.estimate(messages[len(anchor.messages):])
        return max(0, anchor.usage.total_tokens + added + overhead - anchor.overhead_tokens), True
