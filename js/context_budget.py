"""Canonical context-window accounting for js provider requests.

This module is intentionally independent of the runtime loop.  It knows how to
estimate model-visible request pieces and anchor estimates to the last provider
usage report, and so answers the one question every budget decision asks: how
many tokens does this context hold? The compaction triggers, the kept tail, a
summary's savings and an attachment's room all count with it.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from .reasoning import narrates

# A token is six characters of a word or one punctuation or symbol character;
# of a word with any letter outside ASCII, two characters.
_TOKENISH_RE = re.compile(r"\w{1,6}|[^\w\s]")
_WORD_RE = re.compile(r"\w+")
_NOT_ASCII = re.compile(r"[^\x00-\x7f]")
# Each ASCII character as `_lexical` counts it: in a word, white space, or a token of its own.
_KINDS = "".join("a" if chr(c).isalnum() or c == 95 else " " if chr(c).isspace() else "." for c in range(128)).ljust(256).encode()


@dataclass(frozen=True)
class TokenUsage:
    """Normalized counts; the cache fields are breakdowns of input_tokens, and
    reasoning_tokens is one of output_tokens. ``long_writes`` are the cache
    writes kept for hours, each as (tokens, times the input price)."""

    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    long_writes: tuple[int, float] = (0, 0.0)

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


def _part(raw: Any, *names: str) -> dict:
    """The first of the objects ``names`` in ``raw``; {} for none."""
    found = (raw.get(name) for name in names) if isinstance(raw, dict) else ()
    return next((part for part in found if isinstance(part, dict)), {})


def usage_from_provider(usage: Any) -> TokenUsage:
    """The SDK's usage as js counts it, whichever provider sent it."""
    prompt, read, write, output, reasoning = (_as_nonnegative_int(getattr(usage, name, None)) for name in (
        "input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "reasoning_tokens"))
    long_writes = getattr(usage, "long_writes", TokenUsage.long_writes)
    raw = getattr(usage, "raw", None)
    if isinstance(raw, dict):
        if "cache_creation_input_tokens" in raw:
            # Anthropic's SDK input includes cache reads but excludes cache writes.
            prompt += write
            # An hour's write costs twice the input (platform.claude.com, pricing).
            long_writes = _as_nonnegative_int(_part(raw, "cache_creation").get("ephemeral_1h_input_tokens")), 2.0
        else:
            # The SDK leaves OpenAI's cache writes in its raw payload.
            details = _part(raw, "input_tokens_details", "prompt_tokens_details")
            write = write or _as_nonnegative_int(details.get("cache_write_tokens"))
            # 12 hours cost 2.5 times the input (developers.openai.com, pricing).
            long_writes = _as_nonnegative_int(_part(details, "cache_write_tokens_details").get("ttl_12h_tokens")), 2.5
        # xAI's chat completions count the reasoning beside the output, and only the total has both.
        if reasoning and (reasoning > output or raw.get("total_tokens") == prompt + output + reasoning):
            output += reasoning
    if read + write > prompt:
        # A server that counts the cached part beside the rest.
        prompt += read + write
    return TokenUsage(prompt, read, write, output, reasoning, long_writes)


def estimate_text_tokens(text: Any, *, chars_per_token: float = 4.0) -> int:
    """A conservative no-dependency estimator.

    Character/4 alone undercounts punctuation-heavy JSON and short identifiers.
    This combines that floor with a simple lexical pass and takes the larger
    value, while remaining deterministic and offline.
    """
    return _tokens(text, chars_per_token if chars_per_token > 0 else 4.0)


# Each model call estimates its whole history again, twice, and every agent
# running does so for its own: what was counted is kept, by a hash of the text
# and the ratio, so an entry holds no reference to the text. The oldest entry
# goes first once `_ESTIMATED_MAX` are kept; a history with more texts than
# that is counted whole for every call.
_ESTIMATED: dict[int, int] = {}
_ESTIMATED_MAX = 65536
_ESTIMATED_LOCK = threading.Lock()


def _tokens(text: Any, ratio: float) -> int:
    if type(text) is not str:
        text = "" if text is None else str(text)
    size = len(text)
    if text.isidentifier() and text.isascii():
        # One word (a role, a call's id, a tool's name): quicker counted than looked up.
        return math.ceil(size / (ratio if ratio < 6 else 6))
    if not size:
        return 0
    key = hash((text, ratio))
    found = _ESTIMATED.get(key)
    if found is None:
        found = _count_str(text, ratio)
        with _ESTIMATED_LOCK:
            if len(_ESTIMATED) >= _ESTIMATED_MAX:
                del _ESTIMATED[next(iter(_ESTIMATED))]
            _ESTIMATED[key] = found
    return found


@functools.lru_cache(maxsize=256)
def _name_tokens(name: Any, ratio: float) -> int:
    """`_tokens` of a role or a tool's name, of which a chat has a few."""
    return _tokens(name, ratio)


def _count_str(s: str, ratio: float) -> int:
    return max(1, math.ceil(len(s) / ratio), _lexical(s))


def _lexical(s: str) -> int:
    """The words of ``s``, a token for each six characters (two in a word that
    is not ASCII), and its punctuation."""
    ascii_, rest = s, ""
    for strange in set(_NOT_ASCII.findall(s)):
        if strange.isalnum():
            lines = s.split("\n")
            ascii_ = "\n".join([line for line in lines if line.isascii()])
            rest = "\n".join([line for line in lines if not line.isascii()])
            break
        ascii_ = ascii_.replace(strange, " " if strange.isspace() else ".")
    # The same count as below a thirtieth of the work of the regexes: six
    # letters are one mark, and so is what is left of a word.
    kinds = b" " + ascii_.encode().translate(_KINDS).replace(b"aaaaaa", b".")
    return sum(map(kinds.count, (b".", b" a", b".a"))) + len(_TOKENISH_RE.findall(rest)) + sum(
        math.ceil(len(word) / 2) - math.ceil(len(word) / 6) for word in _WORD_RE.findall(rest) if not word.isascii())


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


def _part_tokens(part: Any, ratio: float) -> int:
    if getattr(part, "kind", None) == "file":
        return media_tokens(str(part.media_type), part.data)
    return _tokens(part if isinstance(part, str) else _jsonish(part), ratio)


def estimate_message_tokens(message: dict, *, chars_per_token: float = 4.0) -> int:
    """Estimate one history message."""
    ratio = chars_per_token if chars_per_token > 0 else 4.0
    get = message.get
    role = str(get("role", ""))
    content = get("content", "")
    total = 4 + _name_tokens(role, ratio)
    if isinstance(content, (list, tuple)):
        total += sum(_part_tokens(part, ratio) for part in content)
    else:
        total += _tokens(content, ratio)
    # Media parts (`js.media`) go to the model as file parts.
    for part in get("media") or ():
        if isinstance(part, dict):
            total += media_tokens(str(part.get("mime", "") or ""), int(part.get("size", 0) or 0))
    if role == "tool":
        return total + _tokens(get("tool_call_id", ""), ratio) + _name_tokens(str(get("name") or ""), ratio)
    if role != "assistant":
        return total
    if blocks := get("reasoning_blocks"):
        # Claude's thinking blocks go back whole (text and signature) in
        # place of the reasoning text.
        total += _tokens(_jsonish(blocks), ratio)
    elif reasoning := get("reasoning_content"):
        total += _tokens(reasoning, ratio)
    # Signed reasoning replays its provider payload too: a signature, or an
    # OpenAI Responses item's encrypted content, which runs to kilobytes.
    for part in get("reasoning_parts") or ():
        if isinstance(part, dict) and part.get("provider_metadata"):
            total += _tokens(_jsonish(part["provider_metadata"]), ratio)
            if narrates(part["provider_metadata"]):
                total += _tokens(part.get("text", ""), ratio)
    for call in get("tool_calls") or ():
        fn = call.get("function", {}) if isinstance(call, dict) else {}
        total += (8 + _tokens(call.get("id", ""), ratio) + _name_tokens(str(fn.get("name") or ""), ratio)
                  + _tokens(fn.get("arguments", ""), ratio))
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
        # What `counting` keeps: a message and its tokens, by the message's id.
        self._counted: dict[int, tuple[dict, int]] | None = None
        # The tool list a chat sends call after call, the ratio, and its tokens.
        self._listed: tuple[list[dict] | None, float, int] = None, 0.0, 0

    @contextlib.contextmanager
    def counting(self) -> Iterator[None]:
        """Count each message object once within the block. Only for one in
        which no message is changed in place."""
        if self._counted is not None:
            yield
            return
        self._counted = {}
        try:
            yield
        finally:
            self._counted = None

    def _overhead(self, system: str, tools: list[dict] | None) -> int:
        listed, ratio, tokens = self._listed
        if tools is not listed or ratio != self.chars_per_token:
            tokens = estimate_tools_tokens(tools, chars_per_token=self.chars_per_token)
            self._listed = tools, self.chars_per_token, tokens
        return estimate_system_tokens(system, chars_per_token=self.chars_per_token) + tokens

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

    def reset(self) -> None:
        self._anchor = None

    def estimate(self, messages: list[dict]) -> int:
        """What ``messages`` cost, without the provider's count."""
        counted = self._counted
        if counted is None:
            return estimate_messages_tokens(messages, chars_per_token=self.chars_per_token)
        total = 0
        for message in messages:
            if (found := counted.get(id(message))) is None:
                found = counted[id(message)] = message, estimate_message_tokens(message, chars_per_token=self.chars_per_token)
            total += found[1]
        return total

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
