"""The turn's context budget: the conversation the model is sent, and how a
turn brings it under the window before and after the provider refuses it."""

from __future__ import annotations

import asyncio
import io
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import ai
import pytest
from turn_driver import config, reply

from js import (
    compaction,
    compaction_settings,
    context_budget,
    context_window,
    messages as msgs,
    microcompact,
    model_client,
    model_metadata,
    runtime,
)
from js.toolkit import ToolContext
from js.toolkit.core import TurnStatus
from js.toolkit.registry import build_default_registry
from js.turn_budget import TurnBudget, TurnConvo


@pytest.fixture(autouse=True)
def offline_metadata(monkeypatch):
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    monkeypatch.setattr(model_metadata, "resolve_max_output", lambda *a, **k: 4096)


def _overflow():
    return ai.ProviderAPIError(
        "request (97720 tokens) exceeds the available context size (89600 tokens)",
        provider="openai", error_type="exceed_context_size_error",
    )


def _tool_history(n: int) -> list[dict]:
    messages: list[dict] = []
    for index in range(n):
        messages.extend([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{index}", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": f"c{index}", "name": "read", "content": "x" * 1000},
        ])
    messages.append({"role": "user", "content": "continue"})
    return messages


def test_overflow_cleared_resends_the_rebuilt_conversation_from_the_top(monkeypatch, tmp_path):
    cfg = replace(config(tmp_path), provider_id="openai", provider_api_key="offline",
                  provider_base_url="http://127.0.0.1:1/v1")
    calls = []

    def stream(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise _overflow()
        return reply(text="ok")

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    messages = _tool_history(22)
    asyncio.run(runtime.run_turn_async(
        cfg, "SYSTEM", messages, runtime.Telemetry(None, trace_sink=io.StringIO()),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
    ))
    assert len(calls) == 2
    assert microcompact.MICROCOMPACT_CLEARED_MESSAGE not in str(calls[0]["messages"])
    assert microcompact.MICROCOMPACT_CLEARED_MESSAGE in str(calls[1]["messages"])
    assert calls[1]["trace_request_from"] == 0
    assert calls[1]["trace_request_schemas"] is True
    assert messages[-1]["content"] == "ok"


# --------------------------------------------------------------------------
# TurnConvo
# --------------------------------------------------------------------------

def _convo(messages):
    return TurnConvo("SYSTEM", messages, provider_id=None, model="offline-test")


def test_the_convo_is_the_sdk_form_of_the_history():
    convo = _convo([{"role": "user", "content": "hi"}])
    assert [m.role for m in convo.ai] == ["system", "user"]
    assert (convo.sent, convo.schemas) == (0, True)


def test_a_rebuild_replaces_the_list_and_restarts_the_trace():
    messages = [{"role": "user", "content": "hi"}]
    convo = _convo(messages)
    before = convo.ai
    convo.traced()
    assert (convo.sent, convo.schemas) == (2, False)
    messages.append({"role": "assistant", "content": "hello"})
    convo.rebuild()
    assert [m.role for m in before] == ["system", "user"]
    assert [m.role for m in convo.ai] == ["system", "user", "assistant"]
    assert (convo.sent, convo.schemas) == (0, True)


def test_appended_records_extend_the_history_and_the_convo_without_a_system_message():
    messages = [{"role": "user", "content": "hi"}]
    convo = _convo(messages)
    convo.traced()
    nudge = {"role": "user", "content": "go on"}
    convo.append(nudge)
    assert messages[-1] is nudge
    assert [m.role for m in convo.ai] == ["system", "user", "user"]
    assert (convo.sent, convo.schemas) == (2, False)


# --------------------------------------------------------------------------
# TurnBudget
# --------------------------------------------------------------------------

class _Setup:
    """A TurnBudget over ``messages`` with a known window, and what it did."""

    def __init__(self, tmp_path, messages, *, window=8000, warm=False, compact=None):
        settings = {**(compact or {})}
        self.cfg = config(tmp_path, settings)
        self.messages = messages
        self.convo = TurnConvo("SYSTEM", messages, provider_id=None, model="offline-test")
        self.tokens = context_budget.TokenState(chars_per_token=4.0)
        self.context = ToolContext(cwd=tmp_path)
        if warm:
            self.context.last_request_at = time.time()
        self.context.cache_read_baseline = 1234
        self.events: list[tuple[str, dict]] = []
        self.budget = TurnBudget(
            self.cfg, self.convo, self.tokens, self.context,
            telemetry=SimpleNamespace(event=lambda kind, **fields: self.events.append((kind, fields))),
            turn_status=TurnStatus(), emit=lambda *a, **k: None,
            resolve_window=lambda: window,
        )

    def kinds(self):
        return [kind for kind, _ in self.events]

    def fit(self, **kwargs):
        return asyncio.run(self.budget.fit(specs=[], **kwargs))


def _summaries(monkeypatch, *, fail=False):
    """Replace the summary model: each call replaces the summarized span with
    one short summary message."""
    calls = []

    async def compact_now(cfg, system, messages, **kwargs):
        calls.append(kwargs)
        if fail:
            raise RuntimeError("summary model down")
        start = kwargs["preserve_from"]
        if start is None:
            start = compaction.tail_start(messages, kwargs["tail_tokens"], context_budget.TokenState())
        messages[:start] = [{"role": "user", "content": "<compaction-summary>\nshort\n</compaction-summary>"}]
        return msgs.COMPACTED.said(keep_from=start, total=len(messages), model="fixture")

    monkeypatch.setattr(compaction, "compact_now", compact_now)
    return calls


def _prefix_then_turn(n_prefix: int, n_turn: int) -> list[dict]:
    """Earlier turns with ``n_prefix`` tool results, then the current user
    message and ``n_turn`` tool results of this turn."""
    earlier = [{"role": "user", "content": "earlier task"}, *_tool_history(n_prefix)[:-1]]
    current = _tool_history(n_turn)
    current = [current[-1], *current[:-1]]
    for index, message in enumerate(current):
        if message.get("role") == "assistant":
            message["tool_calls"][0]["id"] = f"t{index}"
        elif message.get("role") == "tool":
            message["tool_call_id"] = f"t{index - 1}"
    return earlier + current


def test_a_request_under_budget_is_left_alone(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch)
    setup = _Setup(tmp_path, _tool_history(2), window=1_000_000)
    before = setup.convo.ai
    assert setup.fit(phase="preflight") is False
    assert setup.kinds() == ["context_budget"]
    assert setup.context.context_tokens > 0
    assert setup.convo.ai is before
    assert calls == []


def test_auto_off_skips_the_check_unless_forced(tmp_path, monkeypatch):
    _summaries(monkeypatch)
    setup = _Setup(tmp_path, _tool_history(22), compact={"COMPACTION_AUTO": False})
    assert setup.fit(phase="preflight") is False
    assert setup.events == []


def test_a_cold_cache_clears_old_tool_results_first(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch)
    setup = _Setup(tmp_path, _prefix_then_turn(0, 22))
    before = setup.convo.ai
    assert setup.fit(phase="preflight") is True
    assert "context_results_cleared" in setup.kinds()
    assert calls == []
    assert setup.convo.ai is not before
    assert microcompact.MICROCOMPACT_CLEARED_MESSAGE in str(setup.convo.ai)
    assert setup.context.compacted_during_turn is True
    assert setup.context.cache_read_baseline is None


def test_a_warm_cache_summarizes_earlier_turns_before_clearing(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch)
    messages = _prefix_then_turn(22, 1)
    opening = next(i for i, m in enumerate(messages) if m["content"] == "continue")
    setup = _Setup(tmp_path, messages, warm=True)
    assert setup.fit(phase="preflight") is True
    assert setup.kinds()[:2] == ["context_budget", "context_clearing_deferred"]
    assert "context_results_cleared" not in setup.kinds()
    assert [call["preserve_from"] for call in calls] == [opening]
    assert "<compaction-summary>" in str(setup.convo.ai)


def test_a_turn_over_budget_on_its_own_summarizes_itself_keeping_a_tail(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch)
    # The opening message alone fills the window, so clearing cannot help.
    setup = _Setup(tmp_path, [{"role": "user", "content": "go " * 40000}, *_tool_history(6)[:-1]], warm=True)
    assert setup.fit(phase="midturn") is True
    kinds = setup.kinds()
    assert kinds.index("context_clearing_deferred") < kinds.index("context_results_cleared")
    assert len(calls) == 1
    assert calls[0]["preserve_from"] is None
    assert 0 < calls[0]["tail_tokens"] <= compaction_settings.get_int(setup.cfg, "COMPACTION_KEEP_RECENT_TOKENS")


def test_a_turn_shorter_than_the_kept_tail_still_summarizes_half_of_itself(tmp_path, monkeypatch):
    # One short prompt, then large tool-call arguments (a file written whole):
    # over budget, yet shorter than COMPACTION_KEEP_RECENT_TOKENS, so a full
    # tail would leave only the prompt to summarize.
    calls = _summaries(monkeypatch)
    turn = [{"role": "user", "content": "write the file"}]
    for index in range(10):
        turn += [{"role": "assistant", "content": "", "tool_calls": [{"id": f"w{index}", "type": "function",
                  "function": {"name": "write", "arguments": "y" * 4000}}]},
                 {"role": "tool", "tool_call_id": f"w{index}", "name": "write", "content": "ok"}]
    setup = _Setup(tmp_path, turn, warm=True)
    keep = compaction_settings.get_int(setup.cfg, "COMPACTION_KEEP_RECENT_TOKENS")
    history_tokens = len(json.dumps(turn)) // 4
    assert history_tokens < keep
    before = len(turn)
    setup.fit(phase="midturn")
    assert calls and calls[-1]["tail_tokens"] <= history_tokens // 2
    assert before - len(setup.messages) >= before // 3


def test_a_failed_summary_is_not_retried_in_the_same_check(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch, fail=True)
    setup = _Setup(tmp_path, _prefix_then_turn(22, 1), warm=True)
    setup.fit(phase="preflight")
    assert len(calls) == 1
    assert "context_compaction_failed" in setup.kinds()
    assert setup.context.summary_failures == 1


def test_overflow_recovery_clears_and_rebuilds_the_convo(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch)
    setup = _Setup(tmp_path, _tool_history(22), window=1_000_000)
    setup.convo.traced()
    changed = asyncio.run(setup.budget.recover_overflow(_overflow(), overflow_round=1, specs=[]))
    assert changed is True
    assert calls == []
    assert microcompact.MICROCOMPACT_CLEARED_MESSAGE in str(setup.convo.ai)
    assert (setup.convo.sent, setup.convo.schemas) == (0, True)
    assert setup.context.compacted_during_turn is True
    assert setup.context.cache_read_baseline is None


def test_overflow_recovery_with_nothing_to_clear_summarizes(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch)
    setup = _Setup(tmp_path, [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "x" * 4000},
                              {"role": "user", "content": "continue"}], window=1_000_000)
    changed = asyncio.run(setup.budget.recover_overflow(_overflow(), overflow_round=1, specs=[]))
    assert changed is True
    assert [call["preserve_from"] for call in calls] == [2]


def test_a_failed_clear_is_a_skipped_step_not_a_dead_turn(tmp_path, monkeypatch):
    """Disk full / read-only while clearing used to raise out of fit() and kill
    the turn. Now: history restored,
    warning, and the turn goes on."""
    _summaries(monkeypatch)
    setup = _Setup(tmp_path, _prefix_then_turn(0, 22))
    real_clear = microcompact.microcompact

    def clear_then_fail(messages, **kwargs):
        real_clear(messages, **kwargs)  # edits in place, as the real one does
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(microcompact, "microcompact", clear_then_fail)
    setup.fit(phase="preflight")  # must not raise
    assert "context_clear_failed" in setup.kinds()
    # The half-done clear was undone: no tool result carries the cleared
    # marker, whatever later steps did to the rest of the history.
    assert microcompact.MICROCOMPACT_CLEARED_MESSAGE not in str(setup.messages)


def test_the_turn_compacts_past_the_window_less_the_reply_and_the_headroom(tmp_path, monkeypatch):
    calls = _summaries(monkeypatch)
    compact = {"COMPACTION_REPLY_RESERVE_TOKENS": 2000, "COMPACTION_HEADROOM_TOKENS": 1000}
    for held, compacts in ((17_000, False), (17_001, True)):
        setup = _Setup(tmp_path, [{"role": "user", "content": "earlier " * 500}, {"role": "user", "content": "now"}],
                       window=20_000, compact=compact)
        setup.tokens.record_provider_usage(SimpleNamespace(input_tokens=held, output_tokens=0),
                                           messages=setup.messages, system="SYSTEM")
        assert setup.fit(phase="preflight") is compacts
        assert setup.context.tokens_until_compaction == 17_000 - held
    assert len(calls) == 1


def test_a_json_heavy_result_weighs_the_same_in_the_trigger_the_tail_and_the_savings(tmp_path):
    """js-ocuo: the trigger counted a JSON tool result at twice what the kept
    tail and the savings counted it at, so a tail said to hold N tokens held
    two N by the trigger's count and the next check compacted again."""
    body = json.dumps([{"id": i, "ok": True, "tags": ["a", "b"]} for i in range(400)])
    messages = [{"role": "user", "content": "go"}]
    for index in range(6):
        messages += [{"role": "assistant", "content": "", "tool_calls": [
                         {"id": f"c{index}", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
                     {"role": "tool", "tool_call_id": f"c{index}", "name": "read", "content": body}]
    tokens = context_budget.TokenState()
    counted = tokens.current_context_tokens(messages=messages)[0]
    one_result = tokens.current_context_tokens(messages=messages[-2:])[0]
    assert one_result > len(json.dumps(messages[-2:])) / 4 * 1.5  # the two counts differ here

    for results in (1, 2, 3):
        kept = tokens.current_context_tokens(messages=messages[-2 * results:])[0]
        assert kept <= results * one_result
        for least in (counted - kept, counted - kept + 1):
            cfg = config(tmp_path, {"COMPACTION_MIN_SAVINGS_TOKENS": least})
            selection = compaction._summary_selection(cfg, messages, tokens, tail_tokens=results * one_result)
            assert selection.keep_from == len(messages) - 2 * results
            assert (selection.skipped is None) == (least <= counted - kept)
