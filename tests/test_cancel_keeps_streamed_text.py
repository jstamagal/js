"""Text already streamed to the screen must land in history when the turn is
cancelled mid-stream. Otherwise the terminal shows an answer the model cannot
see, and the REPL's "produced nothing" branch drops the user's prompt with it."""

from __future__ import annotations

import asyncio
import json

import pytest
import turn_driver
from test_runtime_cluster_fixes import _cfg, _Recorder

from js import conversation, owning_loop, runtime


def _cancel_midstream(tmp_path, monkeypatch, stream):
    messages = [{"role": "user", "content": "name 20 gorilla facts"}]
    monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)

    async def drive():
        task = asyncio.get_running_loop().create_task(
            runtime.run_turn_async(
                _cfg(tmp_path), "SYS", messages,
                runtime.Telemetry(),
                suppress_output=True, event_hooks=_Recorder(),
            )
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(drive())
    return messages


def test_cancel_midstream_keeps_streamed_text(tmp_path, monkeypatch):
    async def slow_stream(**kwargs):
        on_text = kwargs.get("on_text")
        if on_text:
            on_text("1. gorillas catch human colds")
        await asyncio.sleep(30)

    messages = _cancel_midstream(tmp_path, monkeypatch, slow_stream)

    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[1]["content"] == "1. gorillas catch human colds"
    assert messages[1]["incomplete_reason"] == "cancelled"


def test_cancel_before_any_text_appends_nothing(tmp_path, monkeypatch):
    async def silent_stream(**kwargs):
        await asyncio.sleep(30)

    messages = _cancel_midstream(tmp_path, monkeypatch, silent_stream)

    assert [m["role"] for m in messages] == ["user"]


def test_a_cancel_while_a_whole_reply_waits_its_turn_charges_and_keeps_it(tmp_path, monkeypatch):
    cfg = turn_driver.config(tmp_path)

    async def drive():
        line = asyncio.Lock()
        monkeypatch.setitem(owning_loop._in_line, asyncio.get_running_loop(), line)
        arrived = asyncio.Event()

        async def stream(**kwargs):
            kwargs["on_text"]("the whole answer")
            await line.acquire()    # another subagent's step is running
            arrived.set()
            return turn_driver.reply(text="the whole answer")

        monkeypatch.setattr(runtime.model_client, "stream_model_async", stream)
        chat = conversation.Conversation(cfg, "SYS", telemetry=runtime.Telemetry(cfg.session_file))
        turn = asyncio.create_task(chat.turn({"role": "user", "content": "go"}, suppress_output=True))
        await arrived.wait()
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn

    asyncio.run(drive())
    records = [json.loads(line) for line in cfg.session_file.read_text(encoding="utf-8").splitlines()]
    assert [r["call"]["input_tokens"] for r in records if r["kind"] == "usage"] == [100]
    reply = [r["message"] for r in records if r["kind"] == "message"][-1]
    assert reply["content"] == "the whole answer" and "incomplete_reason" not in reply
