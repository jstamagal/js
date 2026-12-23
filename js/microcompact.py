"""Room made without a summary: old tool results cleared in place (microcompaction), to recover from an overflow or to fit a turn's budget."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import (
    compaction_settings,
    history_record,
    media,
    memory as M,
    messages as msgs,
    provider_errors,
)
from .compaction_attempt import CompactionAttempt, attempt
from .config import Config

# How many rounds of recovery a single turn may attempt after the provider
# rejects the request for size. One was never enough: the first compaction
# targets whatever window we *believe* we have, and if that belief is wrong
# the retry lands on the wall again.


MICROCOMPACT_CLEARED_MESSAGE = '[old tool result cleared]'
SKILL_CONTENT_PREFIX = '<skill_content name="'


# Tool results shorter than this are not worth clearing.
_MICROCOMPACT_MIN_CHARS = 400


def _candidates(messages: list[dict], keep_recent: int, min_chars: int) -> list[int]:
    """Indexes of the tool results :func:`microcompact` would clear."""
    indexes = [
        i for i, m in enumerate(messages)
        if isinstance(m, dict)
        and m.get("role") == "tool"
        and isinstance(m.get("content"), str)
        and m["content"] != MICROCOMPACT_CLEARED_MESSAGE
        # A loaded skill's instructions stay: the model is following them.
        and not m["content"].startswith(SKILL_CONTENT_PREFIX)
    ]
    if keep_recent > 0:
        indexes = indexes[:-keep_recent] if keep_recent < len(indexes) else []
    return [i for i in indexes if len(messages[i]["content"]) >= min_chars or messages[i].get(media.MEDIA_KEY)]


# Tool results are the bulk of a long session and the cheapest thing to drop:
# the assistant's own reasoning about them survives in its messages, and the
# file can always be read again. Clearing them needs no model call, so unlike a
# summary it cannot fail at the exact moment the context is too big to send.
def microcompact(
    messages: list[dict],
    *,
    keep_recent: int = 20,
    min_chars: int = _MICROCOMPACT_MIN_CHARS,
) -> tuple[int, int]:
    """Blank the bodies of old tool results in place.

    Leaves the newest ``keep_recent`` tool results untouched (the model is
    usually still working with those) and ignores results already small enough
    that clearing them buys nothing, and keeps every loaded skill's
    ``<skill_content>``; a result carrying media (`js.media`) is
    always worth clearing, and loses its media too. Signed reasoning after the
    first cleared result is dropped (`history_record.drop_signed_reasoning`). Returns
    (results_cleared, chars_reclaimed).
    """
    cleared = 0
    reclaimed = 0
    first: int | None = None
    for i in _candidates(messages, keep_recent, min_chars):
        body = messages[i]["content"]
        cleared_record = {**messages[i], "content": MICROCOMPACT_CLEARED_MESSAGE}
        cleared_record.pop(media.MEDIA_KEY, None)
        messages[i] = cleared_record
        cleared += 1
        reclaimed += max(0, len(body) - len(MICROCOMPACT_CLEARED_MESSAGE))
        first = i if first is None else first
    if first is not None:
        history_record.drop_signed_reasoning(messages, first + 1)
    return cleared, reclaimed


_OPERATION = "tool-result-clearing"


def _clear_and_save(attempt: CompactionAttempt, messages: list[dict], *, keep_recent: int) -> tuple[int, int]:
    before = messages.copy()
    cleared, reclaimed = microcompact(messages, keep_recent=keep_recent)
    if cleared:
        stamp = M.config_stamp(attempt.cfg)
        try:
            M.persist_messages(attempt.cfg.session_file, before, stamp=stamp)
            M.persist_messages(attempt.cfg.session_file, messages, stamp=stamp)
        except BaseException:
            # The session on disk did not take the clearing; neither does the live history.
            messages[:] = before
            raise
    return cleared, reclaimed


def recover_overflow(
    messages: list[dict], round_: int, *, cfg: Config, system: str,
    error: BaseException, emit: Callable[..., Any] | None = None,
) -> tuple[str, int, int]:
    """Record and announce tool-result clearing after a provider overflow.
    Notices go to ``emit``."""
    keep_recent = max(0, compaction_settings.get_nonnegative_int(cfg, "COMPACTION_OVERFLOW_KEEP_TOOL_RESULTS") // round_)
    with attempt(
        cfg, _OPERATION, emit=emit,
        trigger={"phase": "overflow_recovery", "round": round_,
                 "error": f"{type(error).__name__}: {error}",
                 "provider_error": provider_errors.provider_error_fields(error)},
    ) as current:
        current.notice("start", msgs.CLEARING_OVERFLOW_START.words(round_=round_, keep_recent=keep_recent))
        cleared, reclaimed = _clear_and_save(current, messages, keep_recent=keep_recent)
        result = (msgs.CLEARING_OVERFLOW_RESULT.words(cleared=cleared, reclaimed=reclaimed)
                  if cleared else msgs.CLEARING_NO_RESULTS.words())
        current.finish("success" if cleared else "skipped", result)
        return ("cleared", cleared, reclaimed) if cleared else ("summarize", 0, 0)


def clear_for_budget(
    messages: list[dict], *, cfg: Config, system: str, trigger: dict,
    over_budget: Any, emit: Callable[..., Any] | None = None,
) -> tuple[int, int]:
    """Clear old tool-result bodies until ``over_budget(reclaimed_chars)`` is false.

    Starts with ``COMPACTION_KEEP_TOOL_RESULTS`` intact results and halves that
    each round down to one. An explicit zero clears all eligible results.
    Returns (results_cleared, chars_reclaimed). Notices go to ``emit``.
    With nothing to clear even at the last round it returns (0, 0) at once,
    with no record or notice."""
    keep_recent = compaction_settings.get_nonnegative_int(cfg, "COMPACTION_KEEP_TOOL_RESULTS")
    if not _candidates(messages, min(keep_recent, 1), _MICROCOMPACT_MIN_CHARS):
        return 0, 0
    with attempt(cfg, _OPERATION, emit=emit, trigger=trigger) as current:
        current.notice("start", msgs.CLEARING_BUDGET_START.words(value=trigger.get('phase'), keep_recent=keep_recent))
        total = 0
        reclaimed = 0
        while True:
            cleared, chars = _clear_and_save(current, messages, keep_recent=keep_recent)
            total += cleared
            reclaimed += chars
            still_over = over_budget(reclaimed)
            if not still_over or keep_recent <= 1:
                break
            keep_recent = max(1, keep_recent // 2)
        result = (msgs.CLEARING_BUDGET_RESULT.words(total=total, reclaimed=reclaimed)
                  + (msgs.CLEARING_STILL_OVER_BUDGET.words() if still_over else ""))
        current.finish("success" if total else "skipped", result)
        return total, reclaimed


def prefix_worth_summarizing(messages: list[dict], preserve_from: int) -> bool:
    """Whether the prefix contains new history beyond a previous summary and files."""
    for message in messages[:preserve_from]:
        content = message.get("content", "")
        if message.get("role") == "user" and isinstance(content, str) and (
            content.startswith("<compaction-summary>") or content.startswith("<post-compaction-files>")
        ):
            continue
        return True
    return False
