"""The conversation a turn sends the model, and the context budget it is held to.

`TurnConvo` is the turn's SDK message list, built from the history, and the
trace cursor over it: the request trace dumps the system prompt and tool
schemas once, then only the messages not yet sent.

`TurnBudget` brings the next request under the context window: before a
model call (`fit`), and after the provider refused a request as too long or
showed that it cut the input (`recover_overflow`). Every rewrite of the
history rebuilds the convo, drops the provider usage anchor and marks the
prompt cache as broken.
"""

from __future__ import annotations

import asyncio
import functools
import operator
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from ai.types.messages import ToolCallPart, ToolResultPart

from . import (
    compaction,
    compaction_settings,
    context_window,
    history_record,
    loading,
    memory as M,
    messages as msgs,
    microcompact,
    network_display,
    output,
    snippets,
    stream_transport,
)


def last_user_message_index(messages: list[dict]) -> int | None:
    """Index of the message that opened the current turn. A steered message or
    a resume nudge joined a turn already running, so it does not open one."""
    return next((idx for idx in reversed(range(len(messages))) if history_record.opens_turn(messages[idx])), None)


def _render_history(system: str, records: list[dict], *, provider_id: str | None, model: str, vision: bool,
                    tool_aliases: Mapping[str, str]) -> list[Any]:
    messages = history_record.history_to_ai_messages(system, records, provider_id=provider_id, model_id=model, vision=vision)
    return [_public_tool_names(message, tool_aliases) for message in messages] if tool_aliases else messages


def _public_tool_names(message: Any, tool_aliases: Mapping[str, str]) -> Any:
    if message.role not in {"assistant", "tool"}:
        return message
    parts = []
    changed = False
    for part in message.parts:
        if isinstance(part, (ToolCallPart, ToolResultPart)):
            public = tool_aliases.get(part.tool_name, part.tool_name)
            if public != part.tool_name:
                part = part.model_copy(update={"tool_name": public})
                changed = True
        parts.append(part)
    return message.model_copy(update={"parts": parts}) if changed else message


class TurnConvo:
    """``ai`` is the SDK form of ``messages`` for one turn, built when it is
    first asked for. A rewrite of the history replaces ``ai`` with a new list,
    so a request trace holding the old list keeps what was sent before the
    rewrite. ``before`` is the convo of the chat's turn before: a history that
    only adds to its records goes on with its ``ai``."""

    def __init__(self, system: str, messages: list[dict], *, provider_id: str | None, model: str,
                 vision: bool = False, tool_aliases: Mapping[str, str] | None = None,
                 before: TurnConvo | None = None):
        self.system = system
        self.messages = messages
        self.vision = vision
        self._render = functools.partial(_render_history, provider_id=provider_id, model=model,
                                         tool_aliases=tool_aliases or {})
        self.rebuild()
        self._before = before

    def rebuild(self) -> None:
        """Have ``ai`` built again from the history, and trace the next
        request from its first message with the tool schemas."""
        self._ai: history_record.SentMessages | None = None
        # The records ``ai`` was built from.
        self._built: list[dict] = []
        self._before: TurnConvo | None = None
        self.sent = 0
        self.schemas = True

    @property
    def ai(self) -> history_record.SentMessages:
        if self._ai is None:
            before, self._before = self._before, None
            if before is None or not self._go_on(before):
                with loading.growing():
                    self._ai = history_record.SentMessages(self._render(self.system, self.messages, vision=self.vision))
                self._built = list(self.messages)
        return self._ai

    def _go_on(self, before: TurnConvo) -> bool:
        """Take over the ``ai`` of ``before`` and add what the history gained;
        False when it would not be what this convo builds."""
        built, added = before._built, self.messages[len(before._built):]
        if (before._ai is None or len(built) > len(self.messages) or any(map(operator.is_not, built, self.messages))
                # The media of a batch follow all of its results.
                or (added and added[0].get("role") == "tool")
                or (self.system, self.vision, self._render.keywords) != (before.system, before.vision, before._render.keywords)):
            return False
        self._ai, self._built = before._ai, built
        self._ai.extend(self.render(added))
        built += added
        return True

    async def build(self) -> None:
        """Build ``ai``, that of a long chat beside the loop: 500 messages
        take 2 ms on a desktop, 6,000 take 100."""
        if self._ai is None and len(self.messages) > 500:
            await asyncio.to_thread(getattr, self, "ai")

    def drop_vision(self) -> None:
        """Send no more media this turn: the endpoint refused it."""
        self.vision = False
        self.rebuild()

    def append(self, *records: dict) -> None:
        """Append ``records`` to the history, and the messages
        `history_record.history_to_ai_messages` builds from them to ``ai``.
        A batch of tool records goes in one call, so their media follow all of
        the batch's tool messages."""
        if self._ai is not None:
            self._ai.extend(self.render(list(records)))
            self._built += records
        self.messages.extend(records)

    @property
    def render(self) -> Callable[[list[dict]], list[Any]]:
        """What makes the SDK messages records add after this convo's system
        prompt, as `append` would. It holds nothing of the convo: the last
        request keeps it until the next one."""
        return functools.partial(self._render, "", vision=self.vision)

    def traced(self) -> None:
        """The request trace has now shown every message and the schemas."""
        self.sent = len(self.ai)
        self.schemas = False


@dataclass
class _Check:
    """One budget check: the request it measured, and what it did about it."""

    phase: str
    force: bool
    trigger: dict
    # How far a request with this history is over the input limit.
    excess: int
    history: list[dict]
    changed: bool = False
    summary_failed: bool = False


class TurnBudget:
    """``cfg`` is the turn's Config with its model and provider in place: the
    compaction settings and the summary model come from it. ``resolve_window``
    returns the model's known context window, or None."""

    def __init__(self, cfg: Any, convo: TurnConvo, token_state: Any, context: Any, *,
                 telemetry: Any, turn_status: Any, emit: Callable[..., Any],
                 resolve_window: Callable[[], int | None]):
        self._cfg = cfg
        self._convo = convo
        self._tokens = token_state
        self._context = context
        self._telemetry = telemetry
        self._status = turn_status
        self._emit = emit
        self._resolve_window = resolve_window

    def _warn(self, message: msgs.Message, **fields: Any) -> None:
        """``message`` as a stderr notice to the telemetry's output sink."""
        output.sink_of(self._telemetry).emit(output.event(
            "notice", message=message, fields=fields, stderr=True, flush=True))

    def context_window(self) -> int:
        """The window the budget holds requests to; 0 when none is known."""
        return context_window.configured_context_window(self._cfg, self._resolve_window)

    def provider_window(self) -> int | None:
        """The window the provider holds its input to, or None. A CONTEXT_SIZE
        above the catalog's says the real window is larger than the catalog
        knows."""
        return max(
            self._resolve_window() or 0,
            compaction_settings.get_int(self._cfg, "CONTEXT_SIZE") or 0,
        ) or None

    async def fit(self, *, phase: str, specs: list[dict], force: bool = False,
                  overflow_round: int = 0) -> bool:
        """Bring the next request under budget. Escalates in three steps, each
        costlier than the last and each stopping as soon as the budget is met:
        clear old tool-result bodies, summarize the history before the current
        user message, then summarize the current turn itself keeping only its
        tail. ``force`` is a provider rejection: compact whatever the budget
        believes, keeping half as much tail for each ``overflow_round``.
        Returns True when the history changed."""
        with self._tokens.counting():
            return await self._fit(phase, specs, force, overflow_round)

    async def _fit(self, phase: str, specs: list[dict], force: bool, overflow_round: int) -> bool:
        cfg, context = self._cfg, self._context
        system, messages = self._convo.system, self._convo.messages
        if not force and not compaction_settings.get_bool(cfg, "COMPACTION_AUTO"):
            return False
        window = self.context_window()
        if window <= 0 and not force:
            return False
        limit = context_window.effective_context_window(cfg, window) if window > 0 else None
        current, used_provider_usage = self._tokens.current_context_tokens(
            system=system, messages=messages, tools=specs)
        remaining = None if limit is None else limit - current
        context.context_tokens = current
        context.tokens_until_compaction = remaining
        self._telemetry.event(
            "context_budget",
            phase=phase,
            context_tokens=current,
            context_window=window or None,
            effective_input_limit=limit,
            tokens_until_compaction=remaining,
            used_provider_usage=used_provider_usage,
        )
        if not force and (remaining is None or remaining >= 0):
            return False
        check = _Check(
            phase=phase, force=force,
            trigger={"phase": phase, "context_tokens": current,
                     "context_window": window,
                     "effective_input_limit": limit,
                     "forced_recovery": force},
            excess=-(remaining or 0), history=list(messages),
        )

        # 1. Old tool-result bodies are the bulk of a long turn and cost no
        #    model call to drop. Rewriting them mid-history busts the prompt
        #    cache, so while the cache is warm a summary of the earlier turns
        #    goes first and clearing waits for step 3. A cold cache, or a
        #    provider that already refused the request (force), clears first.
        clearing_deferred = not (force or compaction.cache_expired(cfg, context))
        if clearing_deferred:
            self._telemetry.event("context_clearing_deferred", phase=phase,
                                  cache_age_s=time.time() - context.last_request_at)
        elif self._clear(check):
            return True
        # 2. Summarize everything before the current user message, which stays
        #    verbatim along with the turn's work so far.
        preserve_from = last_user_message_index(messages)
        if (preserve_from is not None and preserve_from > 0
                and microcompact.prefix_worth_summarizing(messages, preserve_from)
                and await self._summarize(check, preserve_from, f"{phase} context budget")
                and (force or not self._over_budget(check))):
            return True
        # 3. Clearing deferred in step 1 runs now whatever the cache: a summary
        #    of the current turn rewrites the whole history too, and when
        #    summaries are paused or failing it is the only step left.
        if clearing_deferred and self._clear(check):
            return True
        # 4. The current turn alone is over budget: summarize it too, keeping
        #    at most half of the history as its tail so the summary always has
        #    something to replace. A provider rejection (force) says the request
        #    did not fit no matter what the budget believed, so keep half as
        #    much tail each round. A summary that already failed in this check
        #    is not retried here.
        if check.summary_failed:
            return check.changed
        tail_tokens = compaction_settings.keep_recent_tokens(cfg, window)
        history_tokens = self._tokens.estimate(messages)
        if force:
            tail_tokens = min(tail_tokens, history_tokens) // 2 ** overflow_round
        else:
            tail_tokens = min(tail_tokens, history_tokens // 2)
        keep_from = compaction.tail_start(messages, tail_tokens, self._tokens)
        if keep_from > 0 and microcompact.prefix_worth_summarizing(messages, keep_from):
            await self._summarize(check, None, f"{phase} context budget: current turn over budget",
                                  tail_tokens=tail_tokens)
        elif not check.changed:
            self._telemetry.event("context_compaction_skipped", phase=phase, reason="tail_fills_budget")
        return check.changed

    async def recover_overflow(self, error: BaseException, *, overflow_round: int, specs: list[dict]) -> bool:
        """Shed history after the provider said, or showed, that the request
        overflowed: clear old tool results, else summarize. ``specs`` are the
        specs the request sends. True when the history changed and the request is worth
        sending again. A clearing the session file cannot take leaves the
        history as it was and returns False, so the turn fails with the
        provider's error."""
        try:
            action, _cleared, _reclaimed = microcompact.recover_overflow(
                self._convo.messages, overflow_round, cfg=self._cfg, error=error,
                emit=compaction.printing(warn=self._warn),
            )
        except OSError as exc:
            self._warn(msgs.COMPACTION_FAILED, error=network_display.error_text(exc))
            self._telemetry.event("context_clear_failed", phase="overflow_recovery",
                                  error=f"{type(exc).__name__}: {exc}")
            return False
        if action == "cleared":
            self._rewritten()
            return True
        return await self.fit(phase="overflow_recovery", specs=specs, force=True,
                              overflow_round=overflow_round)

    def _rewritten(self) -> None:
        self._tokens.reset()
        self._convo.rebuild()
        self._context.compacted_during_turn = True
        compaction.history_rewritten(self._context)

    def _over_budget(self, check: _Check) -> bool:
        """Whether the history as it is now is still over the input limit;
        ``check`` then holds what it is over and that history."""
        before, now = check.history, self._convo.messages
        if len(before) == len(now):
            changed = M.replaced(before, now)
            before, now = [old for old, _ in changed], [new for _, new in changed]
        check.excess -= self._tokens.estimate(before) - self._tokens.estimate(now)
        check.history = list(self._convo.messages)
        return check.excess > 0

    def _clear(self, check: _Check) -> bool:
        """Clear old tool-result bodies; True when that brought the request
        under budget. A failure (the clearing record or the history write hits
        a full or read-only disk) is a skipped step like a failed summary, not
        a dead turn: the history is put back as it was, a warning shows, and
        the next step runs."""
        messages = self._convo.messages
        before = list(messages)
        try:
            cleared, _chars = microcompact.clear_for_budget(
                messages, cfg=self._cfg, trigger=check.trigger,
                over_budget=lambda: self._over_budget(check), emit=compaction.printing(warn=self._warn),
            )
        except snippets.SnippetError:
            raise
        except Exception as exc:  # noqa: BLE001 - an optional step never kills the turn
            messages[:] = before  # microcompact edits in place; keep memory and disk alike
            self._warn(msgs.COMPACTION_FAILED, error=network_display.error_text(exc))
            self._telemetry.event("context_clear_failed", phase=check.phase,
                                  error=f"{type(exc).__name__}: {exc}")
            return False
        if not cleared:
            return False
        check.changed = True
        self._rewritten()
        self._telemetry.event("context_results_cleared", phase=check.phase, cleared=cleared)
        return not (check.force or self._over_budget(check))

    async def _summarize(self, check: _Check, preserve_from: int | None, focus: str, *,
                         tail_tokens: int | None = None) -> bool:
        cfg, context, messages = self._cfg, self._context, self._convo.messages
        if compaction.auto_paused(cfg, context):
            self._telemetry.event("context_compaction_skipped", phase=check.phase,
                                  reason="paused_after_failures")
            return False
        self._status.compacting = True
        try:
            with stream_transport.net_role(msgs.COMPACTING_ROLE.words()):
                result = await compaction.compact_now(
                    cfg, self._convo.system, messages, focus=focus, forced=True,
                    preserve_from=preserve_from, trigger=check.trigger,
                    tail_tokens=tail_tokens, context=context, emit=compaction.printing(self._emit, warn=self._warn),
                )
        except snippets.SnippetError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._warn(msgs.COMPACTION_FAILED, error=network_display.error_text(exc))
            self._telemetry.event("context_compaction_failed", phase=check.phase,
                                  error=f"{type(exc).__name__}: {exc}")
            if (paused := compaction.record_auto_failure(cfg, context)) is not None:
                self._warn(paused.message, **paused.fields)
            check.summary_failed = True
            return False
        finally:
            self._status.compacting = False
        if not compaction.compacted(result):
            self._telemetry.event("context_compaction_skipped", phase=check.phase, reason=result)
            return False
        check.changed = True
        self._rewritten()
        self._telemetry.event("context_compacted", phase=check.phase, result=result)
        return True
