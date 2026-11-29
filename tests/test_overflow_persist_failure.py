"""Required session failures during overflow clearing restore the live history."""

import asyncio
import errno
import json
import os
from copy import deepcopy

import pytest
from test_lazy_tool_discovery import _cfg
from test_turn_budget import _overflow, _Setup, _tool_history

from js import compaction_summary, microcompact, model_client, runtime
from js.toolkit import ToolContext
from js.toolkit.registry import build_default_registry


def signed_history():
    messages = _tool_history(30)
    messages[2]["reasoning_blocks"] = [{"type": "thinking", "thinking": "thought", "signature": "signed"}]
    return messages


@pytest.mark.parametrize("fail_at", [1, 2])
def test_direct_recovery_restores_original_objects_when_required_persist_fails(tmp_path, monkeypatch, fail_at):
    setup = _Setup(tmp_path, signed_history())
    before = list(setup.messages)
    expected = deepcopy(before)
    real_persist = microcompact.M.persist_messages
    real_persist(setup.cfg.session_file, setup.messages)
    disk_before = setup.cfg.session_file.read_bytes()
    calls = []

    def persist(path, messages, **kwargs):
        calls.append(True)
        if len(calls) == fail_at:
            raise OSError(errno.ENOSPC, "full session disk")
        return real_persist(path, messages, **kwargs)

    monkeypatch.setattr(microcompact.M, "persist_messages", persist)
    with pytest.raises(OSError, match="full session disk"):
        microcompact.recover_overflow(setup.messages, 1, cfg=setup.cfg, system="SYSTEM",
                                   error=_overflow(), flight_data={}, log_dir=tmp_path / "flights")
    assert setup.messages == expected
    assert all(actual is original for actual, original in zip(setup.messages, before, strict=True))
    assert setup.cfg.session_file.read_bytes() == disk_before


@pytest.mark.parametrize("fail_at", [1, 2])
def test_turn_recovery_does_not_rebuild_or_summarize_after_required_persist_failure(tmp_path, monkeypatch, fail_at):
    setup = _Setup(tmp_path, signed_history())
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
    changed = asyncio.run(setup.budget.recover_overflow(_overflow(), overflow_round=1, tools=[], specs=[]))
    assert changed is False
    assert setup.messages == before
    assert setup.convo.ai is ai_before
    assert (setup.convo.sent, setup.convo.schemas) == trace_before
    assert not getattr(setup.context, "compacted_during_turn", False)
    assert "context_clear_failed" in setup.kinds()
    assert "context_results_cleared" not in setup.kinds()


def test_model_turn_retains_original_provider_error_when_required_recovery_write_fails(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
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


@pytest.mark.parametrize("completed_rows", [1, 3])
def test_disk_full_mid_rewrite_preserves_replay_and_allows_retry(tmp_path, monkeypatch, completed_rows):
    from js import memory

    setup = _Setup(tmp_path, signed_history())
    path = setup.cfg.session_file
    memory.persist_messages(path, setup.messages)
    original = path.read_bytes()
    replay = memory.load_replay_messages(path)
    real_fsync = os.fsync
    synced = 0
    full = path.stat()

    def fail_journal_sync(fd):
        nonlocal synced
        if os.path.samestat(os.fstat(fd), full):
            synced += 1
            if synced == completed_rows:
                tail = path.read_bytes()[len(original):].splitlines()
                assert json.loads(tail[0])["marker"].startswith("rollback_to:")
                assert len(tail) == completed_rows
                raise OSError(errno.ENOSPC, "disk full during rewrite")
        return real_fsync(fd)

    def recover():
        microcompact.recover_overflow(setup.messages, 1, cfg=setup.cfg, system="SYSTEM",
                                      error=_overflow(), flight_data={}, log_dir=tmp_path / "flights")

    with monkeypatch.context() as faults:
        faults.setattr(os, "fsync", fail_journal_sync)
        with pytest.raises(OSError, match="disk full during rewrite"):
            recover()
    assert setup.messages == replay
    assert path.read_bytes() == original
    assert memory.load_replay_messages(path) == replay
    recover()
    assert memory.load_replay_messages(path) == setup.messages
    assert setup.messages != replay
    first_retry = json.loads(path.read_bytes()[len(original):].splitlines()[0])
    assert first_retry["parent"] == json.loads(original.splitlines()[-1])["id"]
