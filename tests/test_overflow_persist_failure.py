"""Required session failures during overflow clearing restore the live history."""

import asyncio
import errno
from copy import deepcopy

import pytest
from test_turn_budget import _overflow, _Setup, _tool_history
from turn_driver import config

from js import compaction_summary, memory, microcompact, model_client, runtime
from js.toolkit import ToolContext
from js.toolkit.registry import build_default_registry


def signed_history(saves=1):
    """A history whose clearing is saved in one write or, one of its calls
    being without a result, in two ``saves``."""
    messages = _tool_history(30)
    messages[2]["reasoning_blocks"] = [{"type": "thinking", "thinking": "thought", "signature": "signed"}]
    if saves == 2:
        messages.remove(next(message for message in reversed(messages) if message["role"] == "tool"))
    return messages


@pytest.mark.parametrize("fail_at", [1, 2])
def test_direct_recovery_restores_original_objects_when_required_persist_fails(tmp_path, monkeypatch, fail_at):
    setup = _Setup(tmp_path, signed_history(saves=fail_at))
    before = list(setup.messages)
    expected = deepcopy(before)
    real_persist = microcompact.M.persist_messages
    real_persist(setup.cfg.session_file, setup.messages)
    saved_before = memory.load_replay_messages(setup.cfg.session_file)
    calls = []

    def persist(path, messages, **kwargs):
        calls.append(True)
        if len(calls) == fail_at:
            raise OSError(errno.ENOSPC, "full session disk")
        return real_persist(path, messages, **kwargs)

    monkeypatch.setattr(microcompact.M, "persist_messages", persist)
    with pytest.raises(OSError, match="full session disk"):
        microcompact.recover_overflow(setup.messages, 1, cfg=setup.cfg,
                                   error=_overflow())
    assert setup.messages == expected
    assert all(actual is original for actual, original in zip(setup.messages, before, strict=True))
    assert memory.load_replay_messages(setup.cfg.session_file) == saved_before


@pytest.mark.parametrize("fail_at", [1, 2])
def test_turn_recovery_does_not_rebuild_or_summarize_after_required_persist_failure(tmp_path, monkeypatch, fail_at):
    setup = _Setup(tmp_path, signed_history(saves=fail_at))
    before = list(setup.messages)
    ai_before = setup.convo.ai
    setup.convo.traced()
    trace_before = setup.convo.sent, setup.convo.schemas
    calls = []

    def persist(*args, **kwargs):
        calls.append(True)
        if len(calls) == fail_at:
            raise OSError(errno.ENOSPC, "full session disk")

    async def unexpected_summary(*args, **kwargs):
        pytest.fail("storage failure must not cause another summary attempt")

    monkeypatch.setattr(microcompact.M, "persist_messages", persist)
    monkeypatch.setattr(compaction_summary, "summarize", unexpected_summary)
    changed = asyncio.run(setup.budget.recover_overflow(_overflow(), overflow_round=1, specs=[]))
    assert changed is False
    assert setup.messages == before
    assert setup.convo.ai is ai_before
    assert (setup.convo.sent, setup.convo.schemas) == trace_before
    assert not getattr(setup.context, "compacted_during_turn", False)
    assert "context_clear_failed" in setup.kinds()
    assert "context_results_cleared" not in setup.kinds()


def test_model_turn_retains_original_provider_error_when_required_recovery_write_fails(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    error = _overflow()
    attempts = []
    messages = signed_history()
    before = deepcopy(messages)

    async def stream(**kwargs):
        attempts.append(True)
        raise error

    def persist(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full session disk")

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    monkeypatch.setattr(microcompact.M, "persist_messages", persist)
    with pytest.raises(type(error)) as caught:
        asyncio.run(runtime.run_turn_async(cfg, "SYSTEM", messages, runtime.Telemetry(None),
            tool_registry=build_default_registry().select([]), tool_context=ToolContext(cwd=tmp_path),
            suppress_output=True))
    assert caught.value is error
    assert attempts == [True]
    assert messages == before
