"""--leg: the largest prompt a request of this run may have, whoever sends it.

Each request is counted before it goes out (`hold`). The count is an upper
bound: what the provider said of the longest earlier request this one goes on
from, and for the rest as many tokens as such text can take. One over the limit
is not sent, and fails as a request that a provider finds too long, so a turn
compacts its chat and a summary is made in parts.
"""

from __future__ import annotations

import json
import math
import re
from collections import deque
from collections.abc import Iterable, Sequence
from typing import Any

import ai

from . import messages as msgs
from .context_budget import media_tokens
from .text_bytes import byte_size
from .usage_display import format_tokens

# A token of the densest text is a syllable with what ends its word, a run of
# spaces, or one other character; outside ASCII each byte, and the space before
# it, since a tokenizer may have no words of a script at all. It has Russian
# ones: a letter is one. Prose and code take about half as many.
_DENSE = re.compile(
    r"[b-df-hj-np-tv-xz]{0,2}[aeiouy](?:[b-df-hj-np-tv-xz]{1,2}(?![a-z]))?| {2,}| (?=[^\x00-\x7fА-я])|[^ А-я]")
# The newest Claude tokenizer takes up to 1.3 times as many as others do.
_CLAUDE = 1.3
# What the largest image costs on any model, and what a provider adds of its own.
_IMAGE, _FRAME = 4784, 1000

# The last requests a provider counted: where they went, messages, tools, tokens.
_counted: deque[tuple[Any, list, list, int]] = deque(maxlen=64)


class PromptOverLimitError(ai.ProviderAPIError, msgs.AskedWrong):
    """A request js did not send: its prompt can be over --leg."""

    def __init__(self, tokens: int, limit: int) -> None:
        super().__init__(msgs.PROMPT_OVER_LIMIT.said(tokens=format_tokens(tokens), limit=format_tokens(limit)),
                         code="context_length_exceeded", is_retryable=False)


def _text_tokens(text: str, factor: float) -> int:
    return min(byte_size(text), math.ceil(factor * (len(_DENSE.findall(text)) + byte_size(text) - len(text))))


def _tokens(messages: Sequence[Any], tools: Sequence[Any], factor: float) -> int:
    total = 0
    for part in (part for message in messages for part in message.parts):
        if part.kind != "file":
            total += _text_tokens(part.model_dump_json(), factor)
        elif part.media_type.startswith("image/"):
            total += _IMAGE
        elif part.media_type == "application/pdf":
            # A page is its text and an image of it.
            total += 4 * max(media_tokens(part.media_type, part.data), media_tokens(part.media_type, len(part.data)))
        else:
            # A second of sound or film is 1 kB at the least, and 32 tokens or 10 kB and 260.
            total += len(part.data) // 16
    return total + sum(_text_tokens(tool.model_dump_json(), factor) for tool in tools)


def results_bytes(limit: int, texts: Iterable[str]) -> int:
    """How many bytes of ``texts``, the results of one step, half of ``limit``
    has room for: a compaction cannot shorten what the agent has not read."""
    return int(limit / 2 / max((_text_tokens(json.dumps(text, ensure_ascii=False), _CLAUDE) / byte_size(text)
                                for text in texts if text), default=1))


def hold(limit: int, route: Any, model_id: str, messages: Sequence[Any], tools: Sequence[Any] | None) -> None:
    """Raise `PromptOverLimitError` when a prompt of ``messages`` and ``tools``
    can be over ``limit``."""
    tools, factor = tools or [], _CLAUDE if "claude" in model_id.lower() else 1
    known, start = 0, 0
    for where, sent, offered, tokens in _counted:
        if where == (route, model_id) and start < len(sent) <= len(messages) and offered == tools and all(
                old is new or old == new for old, new in zip(sent, messages, strict=False)):
            known, start = tokens, len(sent)
    size = known + _tokens(messages[start:], () if start else tools, factor) + (0 if start else _FRAME)
    if size > limit:
        raise PromptOverLimitError(size, limit)


def counted(route: Any, model_id: str, messages: Sequence[Any], tools: Sequence[Any] | None, tokens: int) -> None:
    """Keep that the provider counted ``tokens`` in the prompt of a request."""
    if tokens:
        _counted.append(((route, model_id), list(messages), list(tools or ()), tokens))
