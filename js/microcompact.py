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

MICROCOMPACT_CLEARED_MESSAGE = M.RESULT_CLEARED
SKILL_CONTENT_PREFIX = '<skill_content name="'


# Tool results shorter than this are not worth clearing.
_MICROCOMPACT_MIN_CHARS = 400


def _results(messages: list[dict]) -> list[int]:
    """Indexes of the tool results `microcompact` counts, the ones to keep among them."""
    return [
        i for i, m in enumerate(messages)
        if m.get("role") == "tool" and isinstance(content := m.get("content"), str)
        and content != MICROCOMPACT_CLEARED_MESSAGE
        # A loaded skill's instructions stay: the model is following them.
        and not content.startswith(SKILL_CONTENT_PREFIX)
    ]


def _clearable(messages: list[dict], results: list[int], keep_recent: int, min_chars: int) -> list[int]:
    """Those of ``results`` `microcompact` would clear."""
    return [i for i in results[:max(0, len(results) - keep_recent)]
            if len(messages[i]["content"]) >= min_chars or messages[i].get(media.MEDIA_KEY)]


# Tool results are the bulk of a long session and the cheapest thing to drop:
# the assistant's own reasoning about them survives in its messages, and the
# file can always be read again. Clearing them needs no model call, so unlike a
# summary it cannot fail at the exact moment the context is too big to send.
def microcompact(
    messages: list[dict],
    *,
    keep_recent: int = 20,
    min_chars: int = _MICROCOMPACT_MIN_CHARS,
    results: list[int] | None = None,
) -> tuple[int, int]:
    """Blank the bodies of old tool results in place.

    Leaves the newest ``keep_recent`` tool results untouched (the model is
    usually still working with those) and ignores results already small enough
    that clearing them buys nothing, and keeps every loaded skill's
    ``<skill_content>``; a result carrying media (`js.media`) is
    always worth clearing, and loses its media too. Signed reasoning after the
    first cleared result is dropped (`history_record.drop_signed_reasoning`).
    ``results`` are the `_results` of ``messages`` when they are known. Returns
    (results_cleared, chars_reclaimed).
    """
    indexes = _clearable(messages, _results(messages) if results is None else results, keep_recent, min_chars)
    reclaimed = 0
    for i in indexes:
        reclaimed += max(0, len(messages[i]["content"]) - len(MICROCOMPACT_CLEARED_MESSAGE))
        messages[i] = {**messages[i], "content": MICROCOMPACT_CLEARED_MESSAGE}
        messages[i].pop(media.MEDIA_KEY, None)
    if indexes:
        history_record.drop_signed_reasoning(messages, indexes[0] + 1)
    return len(indexes), reclaimed


_OPERATION = "tool-result-clearing"


def _clear_and_save(attempt: CompactionAttempt, messages: list[dict], results: list[int], keep_recent: int,
                    again: Callable[[], bool] = lambda: False) -> tuple[int, int, bool]:
    """Clear old ``results`` (`_results`), with half as many kept intact each time for as
    long as ``again()`` says so and more than one is, and save what each round
    left; once ``again()`` still says so at the end, only what there was: a
    summary comes next, and none of what it replaces is written for it.
    Returns (results_cleared, chars_reclaimed, the last ``again()``)."""
    file, stamp = attempt.cfg.session_file, M.config_stamp(attempt.cfg)
    # Clearing changes no call and no id, so a whole history stays one. Of
    # another, a save reads back more than it wrote (a result for each call
    # without one), which the next round has to start from.
    whole = M.whole(messages, M.known_whole(messages))
    first, earlier = messages.copy(), []
    total = reclaimed = 0
    try:
        while True:
            before = messages.copy()
            cleared, chars = microcompact(messages, keep_recent=keep_recent, results=results)
            results = results[max(0, len(results) - keep_recent):]
            if cleared and whole:
                earlier.append(before)
            elif cleared:
                M.persist_messages(file, before, stamp=stamp)
                M.persist_messages(file, messages, stamp=stamp)
            total += cleared
            reclaimed += chars
            if not (more := again()) or keep_recent <= 1:
                break
            keep_recent = max(1, keep_recent // 2)
        if earlier and more:
            M.persist_messages(file, first, stamp=stamp)
        elif earlier:
            M.persist_messages(file, messages, stamp=stamp, earlier=earlier)
    except BaseException:
        # The session on disk did not take the clearing; neither does the live history.
        messages[:] = first
        raise
    return total, reclaimed, more


def recover_overflow(
    messages: list[dict], round_: int, *, cfg: Config,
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
        cleared, reclaimed, _ = _clear_and_save(current, messages, _results(messages), keep_recent)
        result = (msgs.CLEARING_OVERFLOW_RESULT.words(cleared=cleared, reclaimed=reclaimed)
                  if cleared else msgs.CLEARING_NO_RESULTS.words())
        current.finish("success" if cleared else "skipped", result)
        return ("cleared", cleared, reclaimed) if cleared else ("summarize", 0, 0)


def clear_for_budget(
    messages: list[dict], *, cfg: Config, trigger: dict,
    over_budget: Callable[[], bool], emit: Callable[..., Any] | None = None,
) -> tuple[int, int]:
    """Clear old tool-result bodies until ``over_budget()`` is false.

    Starts with ``COMPACTION_KEEP_TOOL_RESULTS`` intact results and halves that
    each round down to one. An explicit zero clears all eligible results.
    Returns (results_cleared, chars_reclaimed). Notices go to ``emit``.
    With nothing to clear even at the last round it returns (0, 0) at once,
    with no record or notice."""
    keep_recent = compaction_settings.get_nonnegative_int(cfg, "COMPACTION_KEEP_TOOL_RESULTS")
    results = _results(messages)
    if not _clearable(messages, results, min(keep_recent, 1), _MICROCOMPACT_MIN_CHARS):
        return 0, 0
    with attempt(cfg, _OPERATION, emit=emit, trigger=trigger) as current:
        current.notice("start", msgs.CLEARING_BUDGET_START.words(value=trigger.get('phase'), keep_recent=keep_recent))
        total, reclaimed, still_over = _clear_and_save(current, messages, results, keep_recent, over_budget)
        result = (msgs.CLEARING_BUDGET_RESULT.words(total=total, reclaimed=reclaimed)
                  + (msgs.CLEARING_STILL_OVER_BUDGET.words() if still_over else ""))
        current.finish("success" if total else "skipped", result)
        return total, reclaimed


def prefix_worth_summarizing(messages: list[dict], preserve_from: int) -> bool:
    """Whether the prefix contains new history beyond a previous summary and files."""
    return any(
        message.get("role") != "user" or not isinstance(message.get("content"), str)
        or not message["content"].startswith(("<compaction-summary>", "<post-compaction-files>"))
        for message in messages[:preserve_from])
