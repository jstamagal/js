"""The effort setting: one word, sent as typed, translated where js knows the model.

`EFFORT` (`-r`) takes any word. For a model of a family below, a word on the
effort ladder (``off`` is ``none``) is snapped to the nearest stop that family
serves. Any other word goes out as typed on purpose, for the endpoint to
answer: custom chat templates define their own levels.
"""

from __future__ import annotations

import base64
import re
from typing import NamedTuple

from . import settings as _settings

EFFORT_LADDER: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
ANTHROPIC_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Probed 2026-06-30 at the endpoints, MiniMax from its docs: it always thinks
# and refuses effort none. A stop that is not listed is a 400.
_FAMILY_EFFORTS: dict[str, tuple[str, ...]] = {
    "mimo": ("low", "medium", "high"),
    "kimi": ("minimal", "low", "medium", "high"),
    "glm": ("none", "low", "medium", "high", "xhigh", "max"),
    "deepseek": ("low", "medium", "high", "xhigh", "max"),
    "minimax-m3.1-flash": ("low", "medium", "high", "xhigh", "max"),
    "minimax-m4": ("low", "medium", "high", "xhigh", "max"),
}


def rejects_reasoning_replay(model_name: str) -> bool:
    # glm refuses a replayed ``reasoning`` field with a 400 (probed 2026-06-30).
    # Asked by model, as one gateway serves models that take it and that do not.
    return "glm" in model_name.lower()


def supported_efforts(model_name: str) -> tuple[str, ...] | None:
    name = model_name.lower()
    return next((allowed for family, allowed in _FAMILY_EFFORTS.items() if family in name), None)


def snap_effort(effort: str | None, allowed: tuple[str, ...] | None) -> str | None:
    """Ties go to the lower stop, so minimal snaps to none."""
    if allowed is None or effort not in EFFORT_LADDER:
        return effort
    rank = EFFORT_LADDER.index
    return min(allowed, key=lambda stop: (abs(rank(stop) - rank(effort)), rank(stop)))


def ladder_stop(effort: str | None) -> str | None:
    word = (effort or "").strip().lower()
    word = "none" if word == "off" else word
    return word if word in EFFORT_LADDER else None


def translate_effort(effort: str, allowed: tuple[str, ...] | None) -> str:
    return allowed and snap_effort(ladder_stop(effort), allowed) or effort


class AnthropicThinking(NamedTuple):
    """The ``thinking`` and ``output_config.effort`` of an Anthropic Messages request, None to omit one."""

    thinking: dict | None
    effort: str | None


_DISABLED = AnthropicThinking({"type": "disabled"}, None)


def _plan(effort: str, budget: int | None, thinking: dict | None = None, allowed: tuple[str, ...] | None = None,
          off: AnthropicThinking | None = None) -> AnthropicThinking:
    """``off`` is what to send for the effort off, None where that is a word like any other."""
    if off and ladder_stop(effort) == "none":
        return off
    if budget:
        thinking = {"type": "enabled", "budget_tokens": budget}
    return AnthropicThinking(thinking, translate_effort(effort, allowed))


def claude_version(name: str) -> tuple[int, int]:
    # claude-opus-5-6, claude-6, claude-sonnet-6.1-high
    match = re.search(r"claude-(?:[a-z]+-)?(\d+)(?:[-.](\d{1,2}))?(?!\d)", name)
    return (int(match[1]), int(match[2] or 0)) if match else (0, 0)


def anthropic_thinking(model_name: str, effort: str | None, budget: int | None = None,
                       *, settings: dict | None = None) -> AnthropicThinking | None:
    if effort is None:
        return None
    name = model_name.lower()
    always_thinks = "fable" in name or "mythos" in name
    if not always_thinks and "claude" not in name:
        return _plan(effort, budget)
    version = claude_version(name)
    off = _DISABLED
    if always_thinks or version >= (5, 5) and "haiku" not in name:  # they answer disabled with a 400
        off = AnthropicThinking(None, _settings.knob(settings, "ANTHROPIC_REQUIRED_EFFORT"))
    allowed = ("low", "medium", "high", "max") if version == (4, 6) else ANTHROPIC_EFFORTS
    display = _settings.knob(settings, "ANTHROPIC_THINKING_DISPLAY")
    return _plan(effort, budget, {"type": "adaptive", "display": display}, allowed, off)


def minimax_thinking(model_name: str, effort: str | None, budget: int | None = None) -> AnthropicThinking | None:
    """On MiniMax's own endpoint M3 thinks only when asked to; the families above always do."""
    if effort is None:
        return None
    if allowed := supported_efforts(model_name):
        return _plan(effort, budget, {"type": "adaptive"}, allowed)
    if re.search(r"minimax-m3(?![.\d])", model_name.lower()):
        return _plan(effort, budget, {"type": "adaptive"}, off=_DISABLED)
    return _plan(effort, budget)


# Signed reasoning goes back only to the provider and model that wrote it;
# any other gets the record's plain ``reasoning_content``.

def is_narration(signature: object) -> bool:
    """Whether a Claude thinking block is what the model said before a tool
    call. The API sums that up in a block that differs from reasoning only in
    these undocumented bytes of its signature."""
    try:
        return isinstance(signature, str) and b"B\x09narration" in base64.b64decode(signature[:64])
    except ValueError:
        return False


def narrates(metadata: dict | None) -> bool:
    return is_narration(((metadata or {}).get("anthropic") or {}).get("signature"))


def reasoning_origin(provider_id: str | None, model_id: str | None) -> dict:
    return {"provider": provider_id, "model": model_id}


def replays_signed_reasoning(origin: dict | None, provider_id: str | None, model_id: str | None) -> bool:
    return model_id is not None and origin == reasoning_origin(provider_id, model_id)
