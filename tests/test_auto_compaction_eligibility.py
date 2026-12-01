"""Automatic compaction acts only when a rewrite is possible, and reports
context fullness against the model's window."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_config_compaction_layers import _compact_test_cfg
from test_turn_budget import _Setup

from js import compaction, compaction_settings, media, messages as msgs, microcompact
from js.toolkit import ToolContext


def cfg_for(tmp_path, **settings):
    return replace(_compact_test_cfg(tmp_path, {
        "CONTEXT_SIZE": 20000, "COMPACTION_KEEP_RECENT_TOKENS": 100,
        "COMPACTION_HEADROOM_TOKENS": 10000, "COMPACTION_MIN_SAVINGS_TOKENS": 1,
        **settings,
    }), max_output_tokens=0)


def _context(tmp_path, prompt_tokens):
    context = ToolContext(cwd=tmp_path)
    context.last_prompt_tokens = prompt_tokens
    return context


def _auto(cfg, state, context, messages):
    return asyncio.run(compaction.maybe_auto_compact_async(cfg, state, context, "", messages, lambda: 20000))


def test_between_turn_no_prefix_is_silent_and_rearms_on_new_prefix(tmp_path, monkeypatch):
    cfg = cfg_for(tmp_path)
    context = _context(tmp_path, 16000)
    state = compaction.AutoCompactState()
    calls = AsyncMock(return_value="attempted")
    monkeypatch.setattr(compaction, "compact_now", calls)
    messages = [{"role": "user", "content": "short"}]
    for _ in range(3):
        outcome = _auto(cfg, state, context, messages)
        assert outcome.result is None
        assert outcome.notices == []
        messages.append({"role": "assistant", "content": "tiny"})
    assert calls.await_count == 0
    assert not state.paused
    messages.insert(0, {"role": "user", "content": "old " * 1000})
    _auto(cfg, state, context, messages)
    assert calls.await_count == 1


def test_low_context_ineligible_history_resets_pause(tmp_path, monkeypatch):
    cfg = cfg_for(tmp_path)
    context = _context(tmp_path, 10)
    state = compaction.AutoCompactState(paused=True, consecutive=3, notified=True)
    calls = AsyncMock(return_value="attempted")
    monkeypatch.setattr(compaction, "compact_now", calls)
    messages = [{"role": "user", "content": "short"}]
    _auto(cfg, state, context, messages)
    assert (state.paused, state.consecutive, state.notified) == (False, 0, False)
    messages.insert(0, {"role": "user", "content": "old " * 1000})
    context.last_prompt_tokens = 16000
    _auto(cfg, state, context, messages)
    assert calls.await_count == 1


def test_empty_context_resets_armed_and_pause_state(tmp_path):
    cfg = cfg_for(tmp_path)
    context = _context(tmp_path, 0)
    state = compaction.AutoCompactState(paused=True, consecutive=3, notified=True)
    assert _auto(cfg, state, context, []).notices == []
    assert (state.paused, state.consecutive, state.notified) == (False, 0, False)


def test_armed_fullness_uses_raw_window_while_trigger_uses_input_budget(tmp_path, monkeypatch):
    # 16000 of a 20000 window is 80% full; against the 10000-token input
    # budget it is past the force threshold.
    cfg = cfg_for(tmp_path)
    context = _context(tmp_path, 16000)
    calls = AsyncMock(return_value="attempted")
    monkeypatch.setattr(compaction, "compact_now", calls)
    messages = [{"role": "user", "content": "old " * 1000}, {"role": "user", "content": "new"}]
    outcome = _auto(cfg, compaction.AutoCompactState(), context, messages)
    notice = next(n for n in outcome.notices if "fullness" in n.fields)
    assert notice.fields["fullness"] == pytest.approx(0.8)
    assert outcome.forced
    assert calls.await_count == 1


@pytest.mark.parametrize("prompt_tokens, attempted, notice", [
    (6000, 0, msgs.AUTO_COMPACT_ARMED),  # past the warning, below the trigger
    (8500, 1, msgs.AUTO_COMPACT_DUE),  # past the trigger, and the compaction fails
])
def test_the_fullness_notice_says_whether_compaction_is_due(tmp_path, monkeypatch, prompt_tokens, attempted, notice):
    # Against the 10000-token input budget: warn at 50%, start at 80%.
    cfg = cfg_for(tmp_path, COMPACTION_WARN_AT=0.5, COMPACTION_START_AT=0.8, COMPACTION_FORCE_AT=0.95)
    calls = AsyncMock(side_effect=RuntimeError("no summary"))
    monkeypatch.setattr(compaction, "compact_now", calls)
    messages = [{"role": "user", "content": "old " * 1000}, {"role": "user", "content": "new"}]
    outcome = _auto(cfg, compaction.AutoCompactState(), _context(tmp_path, prompt_tokens), messages)
    fullness = [said.message for said in outcome.notices
                if said.message in (msgs.AUTO_COMPACT_ARMED, msgs.AUTO_COMPACT_DUE)]
    assert fullness == [notice]
    assert calls.await_count == attempted
    assert not outcome.compacted


def test_successful_compaction_only_reports_the_pause(tmp_path, monkeypatch):
    cfg = cfg_for(tmp_path, COMPACTION_CONSECUTIVE_MAX=1)
    context = _context(tmp_path, 16000)
    monkeypatch.setattr(compaction, "compact_now", AsyncMock(
        return_value=msgs.COMPACTED.said(keep_from=1, total=2, model="fixture"),
    ))
    state = compaction.AutoCompactState()
    messages = [{"role": "user", "content": "old " * 1000}, {"role": "user", "content": "new"}]
    outcome = _auto(cfg, state, context, messages)
    assert outcome.compacted
    assert [notice.message for notice in outcome.notices] == [msgs.AUTO_COMPACT_PAUSED]
    assert not state.notified


def test_a_forced_summary_also_needs_the_minimum_savings(tmp_path):
    cfg = cfg_for(tmp_path, COMPACTION_KEEP_RECENT_TOKENS=1, COMPACTION_MIN_SAVINGS_TOKENS=100000)
    messages = [{"role": "user", "content": "old " * 1000}, {"role": "user", "content": "new"}]
    regular = compaction._summary_selection(cfg, "", messages)
    forced = compaction._summary_selection(cfg, "", messages, forced=True)
    assert regular.keep_from == forced.keep_from > 0
    assert regular.skipped is not None
    assert forced.skipped is not None


@pytest.mark.parametrize("phase", ["between-turn", "preflight", "midturn"])
def test_automatic_skip_has_no_flight_but_manual_and_recovery_report(tmp_path, phase):
    cfg = cfg_for(tmp_path)
    messages = [{"role": "user", "content": "short"}]
    emitted = []
    result = asyncio.run(compaction.compact_now(cfg, "", messages, forced=True, trigger={"phase": phase},
                                                log_dir=tmp_path / "auto",
                                                emit=lambda *a, **kw: emitted.append((a, kw))))
    assert not compaction.compacted(result)
    assert emitted == []
    assert not (tmp_path / "auto").exists()
    for reported in ({"phase": "manual"}, {"phase": "overflow_recovery"}, {"phase": phase, "forced_recovery": True}):
        directory = tmp_path / f"{reported['phase']}-{len(reported)}"
        result = asyncio.run(compaction.compact_now(cfg, "", messages, forced=True, trigger=reported,
                                                    log_dir=directory,
                                                    emit=lambda *a, **kw: emitted.append((a, kw))))
        assert not compaction.compacted(result)
        assert directory.exists()
    assert emitted


def test_in_turn_short_history_publishes_no_flight(tmp_path):
    setup = _Setup(tmp_path, [{"role": "user", "content": "short"}], window=20000)
    setup.tokens.record_provider_usage(SimpleNamespace(input_tokens=16000, output_tokens=0), message_count=1)
    assert not setup.fit(phase="preflight")
    assert not list((tmp_path / "flights").glob("*.jsonl"))
    assert setup.context.summary_failures == 0


@pytest.mark.parametrize("keep_recent,contents,has_media,expect_clear", [
    (20, [], False, False),
    (20, ["x" * 1000], False, False),
    (0, ["x" * 1000], False, True),
    (20, ["x" * 1000, "newest"], False, True),
    (20, ["tiny", "newest"], True, True),
    (20, ["tiny", "newest"], False, False),
    (0, [microcompact.MICROCOMPACT_CLEARED_MESSAGE], False, False),
])
def test_budget_clearing_publishes_only_when_something_can_clear(tmp_path, keep_recent, contents,
                                                                 has_media, expect_clear):
    cfg = cfg_for(tmp_path, COMPACTION_KEEP_TOOL_RESULTS=keep_recent)
    messages = [{"role": "tool", "content": content} for content in contents]
    if has_media:
        messages[0][media.MEDIA_KEY] = [{"mime": "image/png", "size": 10}]
    emitted = []
    cleared, _ = microcompact.clear_for_budget(
        messages, cfg=cfg, system="", trigger={"phase": "preflight"}, flight_data={},
        over_budget=lambda _: True, log_dir=tmp_path / "flights",
        emit=lambda *a, **kw: emitted.append((a, kw)))
    assert bool(cleared) is expect_clear
    assert bool(emitted) is expect_clear
    assert (tmp_path / "flights").exists() is expect_clear


@pytest.mark.parametrize(("window", "share", "expected"), [
    (65536, "0.125", 8192), (32768, "0.125", 4096), (200000, "0.125", 16384), (65536, "0", 16384), (None, "0.125", 16384),
])
def test_the_kept_tail_is_held_to_a_share_of_the_window(tmp_path, window, share, expected):
    cfg = cfg_for(tmp_path, COMPACTION_KEEP_RECENT_TOKENS=16384, COMPACTION_KEEP_RECENT_SHARE=share)
    assert compaction_settings.keep_recent_tokens(cfg, window) == expected
