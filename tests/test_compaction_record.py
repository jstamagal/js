from __future__ import annotations

import asyncio
import io
import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_cli_prompt_mode import _auto_compact, _auto_state
from turn_driver import config, recorded_events, reply

from js import (
    compaction,
    compaction_summary,
    context_window,
    endpoint_uri,
    memory,
    messages as msgs,
    model_client,
    runtime,
)


def _cfg(tmp_path, **settings):
    return config(tmp_path, {"COMPACTION_KEEP_RECENT_TOKENS": 1, "COMPACTION_MIN_SAVINGS_TOKENS": 1, **settings})


def _history():
    return [{"role": "user", "content": "old content " * 100}, {"role": "user", "content": "new content"}]


def _saved(cfg):
    messages = _history()
    memory.persist_messages(cfg.session_file, messages)
    return messages


@pytest.mark.parametrize(("failure", "stage"), [
    (None, "success"), (RuntimeError("summary failed"), "failure"), (asyncio.CancelledError(), "cancelled")])
def test_each_attempt_is_recorded_once_with_its_outcome(monkeypatch, tmp_path, capsys, failure, stage):
    cfg = _cfg(tmp_path)
    messages = _saved(cfg)

    async def summarize(cfg, model, *a, **kw):
        started = msgs.COMPACTION_START.words(compact_model=model, value="manual", original_len=2)
        assert started in capsys.readouterr().err
        if failure is not None:
            raise failure
        return "summary"

    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    attempt = compaction.compact_now(cfg, "SYSTEM", messages, forced=True, emit=compaction.printing())
    if failure is None:
        asyncio.run(attempt)
    else:
        with pytest.raises(type(failure)):
            asyncio.run(attempt)
        assert messages == _history()

    [record] = recorded_events(cfg.session_file)
    assert (record["kind"], record["stage"], record["messages"]) == ("compaction", stage, 2)
    assert record["id"] in capsys.readouterr().err
    # Replay has the conversation only.
    assert [m["role"] for m in memory.load_replay_messages(cfg.session_file)] == [m["role"] for m in messages]
    if failure is None:
        marks = [json.loads(line) for line in cfg.session_file.read_text().splitlines()]
        payload = json.loads(next(r["marker"] for r in marks if r.get("marker", "").startswith("compaction:")).split(":", 1)[1])
        assert payload["trigger"]["attempt_id"] == record["id"]
    else:
        assert record["detail"].startswith(type(failure).__name__)


def test_a_refused_summary_reply_is_recorded(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    messages = _saved(cfg)

    async def stream(**kwargs):
        return replace(reply(text="half a summ"), finish_reason="length", incomplete_reason="max_output_tokens")

    monkeypatch.setattr(model_client, "stream_model_async", stream)
    with pytest.raises(Exception):
        asyncio.run(compaction.compact_now(cfg, "system", messages, forced=True))
    [record] = recorded_events(cfg.session_file)
    assert record["stage"] == "failure"
    assert (record["reply"], record["incomplete_reason"]) == ("half a summ", "max_output_tokens")


def test_a_record_that_cannot_be_written_does_not_stop_the_compaction(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    messages = _saved(cfg)

    async def summarize(*a, **kw):
        return "summary"

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    append = memory._append
    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    monkeypatch.setattr(memory, "_append", lambda file, records, **kw: (
        full() if records[0].get("marker", "").startswith("event:") else append(file, records, **kw)))
    asyncio.run(compaction.compact_now(cfg, "system", messages, forced=True))
    assert "summary" in str(messages[0]["content"])


def test_a_history_that_cannot_be_written_stops_the_compaction(monkeypatch, tmp_path):
    cfg = _cfg(tmp_path)
    messages = _saved(cfg)

    async def summarize(*a, **kw):
        return "summary"

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    monkeypatch.setattr(compaction.M, "persist_messages", full)
    with pytest.raises(OSError):
        asyncio.run(compaction.compact_now(cfg, "system", messages, forced=True))
    assert messages == _history()


def test_an_event_of_a_run_that_saves_no_chat_is_written_nowhere(tmp_path):
    memory.append_event(Path(os.devnull), "fatal_error", error="x")
    memory.append_event(tmp_path / "none" / "session.jsonl", "fatal_error", error="x")
    assert not (tmp_path / "none").exists()


@pytest.mark.parametrize("url", [
    "https://user:sentinel-one@box:8080/v1?api_key=sentinel-two&model=useful#section",
    "https://user:sentinel-one'sentinel-two@box:8080/v1?model=useful",
    "HTTPS://user:sentinel-one@box:8080/v1?%41PI_KEY=sentinel-two&api_key=sentinel-three&model=useful",
])
def test_recorded_urls_mask_credentials_and_keep_the_route(tmp_path, url):
    session = tmp_path / "session.jsonl"
    memory.append_message(session, {"role": "user", "content": "hi"})
    memory.append_event(session, "provider_retry", error=f"GET '{url}' failed", nested={"url": url})
    raw = session.read_text()
    assert "sentinel" not in raw
    assert "box:8080/v1" in raw and "model=useful" in raw


@pytest.mark.parametrize("name", ["key", "api-key", "apikey", "access_token", "refresh-token", "password",
                                  "client_secret", "authorization", "signature"])
def test_sensitive_query_names_are_masked(name):
    masked = endpoint_uri.mask_credentials(f"http://box/v1?{name}=sentinel&sort_key=name")
    assert "sentinel" not in masked and "sort_key=name" in masked


def test_harmless_and_malformed_urls():
    harmless = "HTTPS://box:8080/v1?sort_key=x&model=hello%20world&flag#section"
    assert endpoint_uri.mask_credentials(harmless) == harmless
    assert "sentinel" not in endpoint_uri.mask_credentials("https://user:sentinel@[bad/v1?key=sentinel")


def test_telemetry_writes_every_event_to_the_debug_file():
    sink = io.StringIO()
    telemetry = runtime.Telemetry(None, trace_sink=sink)
    telemetry.event("context_budget", context_tokens=123, context_window=1000000)
    record = json.loads(sink.getvalue().removeprefix("FLIGHT "))
    assert record["kind"] == "context_budget"
    assert record["context_tokens"] == 123


def test_between_turn_uses_changed_live_window(monkeypatch, tmp_path):
    cfg = config(tmp_path, {"CONTEXT_SIZE": 1000000})
    state = _auto_state(cfg)
    state.settings = {"CONTEXT_SIZE": 128000}
    captured = []
    monkeypatch.setattr(compaction, "maybe_auto_compact_async", AsyncMock(side_effect=lambda active, *args, **kwargs: captured.append(active) or compaction.AutoCompactOutcome()))
    _auto_compact(cfg, state)
    assert captured[0].settings["CONTEXT_SIZE"] == 128000
    state.settings["CONTEXT_SIZE"] = 1000000
    _auto_compact(cfg, state)
    assert captured[-1].settings["CONTEXT_SIZE"] == 1000000


def test_same_repl_set_override_updates_anchor_then_request_budget(monkeypatch, tmp_path, capsys):
    from dataclasses import replace

    from repl_driver import output_of, run_async, within
    from turn_driver import reply

    from js import settings, supervisor

    monkeypatch.chdir(tmp_path)
    debug_file = tmp_path / "trace.log"
    cfg = config(tmp_path, {})
    cfg = replace(cfg, max_output_tokens=128, provider_id="openai",
                  provider_api_key="offline", provider_base_url="http://127.0.0.1:1/v1")
    cfg.prompts_dir.mkdir(parents=True)
    (cfg.prompts_dir / "agent.yaml").write_text("tools: []\n", encoding="utf-8")
    (cfg.prompts_dir / "01-prompt.md").write_text("SYSTEM\n", encoding="utf-8")
    live = settings.seed_defaults()
    live["CONTEXT_SIZE"] = 128000
    live["DEBUG"] = True    # the run line shows the window
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *args: None)
    answered = asyncio.Event()

    async def sdk(**kwargs):
        answered.set()
        return reply(text="ok")

    monkeypatch.setattr(runtime.model_client, "_stream_async", sdk)
    immediate: list[str] = []

    async def conversation(enter):
        await enter("first")
        await within(answered.wait(), "the first turn's model call")
        if running := [job.task for job in supervisor.get_current().jobs("turn")]:
            await within(asyncio.wait(running), "the first turn to end")
        immediate.append(await output_of(enter, capsys, "/set CONTEXT_SIZE 1000000"))
        await enter("second")

    run_async(monkeypatch, cfg, conversation, live_settings=live, trace_to=debug_file)

    records = [json.loads(line.removeprefix("FLIGHT ")) for line in debug_file.read_text(encoding="utf-8").splitlines()
               if line.startswith("FLIGHT ")]
    windows = [record["context_window"] for record in records if record["kind"] == "context_budget"]
    assert windows == [128000, 1000000]
    assert "1000000" in immediate[0]
    assert "1000000" in capsys.readouterr().out
