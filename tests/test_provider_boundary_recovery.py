import asyncio
import json
import re
from dataclasses import replace
from pathlib import Path

import ai
import pytest
from test_lazy_tool_discovery import _cfg, _result

from js import (
    compaction_summary,
    context_window,
    microcompact,
    model_client,
    request_params,
    runtime,
    settings as _settings,
    turn_call,
    turn_dispatch,
)
from js.settings import default_value
from js.toolkit import ToolContext
from js.toolkit.registry import build_default_registry


@pytest.fixture(autouse=True)
def offline_metadata(monkeypatch):
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: 1_000_000)
    monkeypatch.setattr(runtime.model_metadata, "resolve_max_output", lambda *a, **k: 4096)


def _config(tmp_path):
    return replace(_cfg(tmp_path), provider_id="openai", provider_api_key="offline",
                   provider_base_url="http://127.0.0.1:1/v1")


def _overflow():
    return ai.ProviderAPIError(
        "request (97720 tokens) exceeds the available context size (89600 tokens)",
        provider="openai", error_type="exceed_context_size_error",
    )


def _summary_request(text: str) -> tuple[list[str], str]:
    """(user entries in the request's conversation, its previous summary)."""
    conversation = text.split("<conversation>\n", 1)[1].split("\n</conversation>", 1)[0]
    previous = ""
    if "<previous-summary>" in text:
        previous = text.split("<previous-summary>\n", 1)[1].split("\n</previous-summary>", 1)[0]
    return re.findall(r"^\[User\]: (.*)$", conversation, re.MULTILINE), previous


@pytest.mark.parametrize("persistent", [False, True])
def test_summary_partitions_through_real_boundary(monkeypatch, tmp_path, persistent):
    payloads = []
    error = _overflow()

    async def sdk(**kwargs):
        payloads.append(_summary_request(kwargs["messages"][0].parts[0].text))
        if persistent or len(payloads) == 1:
            raise error
        entries, previous = payloads[-1]
        return _result(text=";".join(([previous] if previous else []) + entries))

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    messages = [{"role": "user", "content": f"entry {i}"} for i in range(32)]
    entries = [m["content"] for m in messages]
    call = compaction_summary.summarize(_config(tmp_path), "offline-test", messages, "", "")
    if persistent:
        with pytest.raises(ai.ProviderAPIError) as caught:
            asyncio.run(call)
        assert caught.value is error
        assert [len(p[0]) for p in payloads] == [32, 16, 8, 4]
    else:
        summary = asyncio.run(call)
        older = ";".join(entries[:16])
        assert payloads == [(entries, ""), (entries[:16], ""), (entries[16:], older)]
        assert summary == ";".join(entries)


@pytest.mark.parametrize("kind", ["overflow", "429", "503", "fatal"])
@pytest.mark.parametrize("persistent", [False, True])
def test_runtime_recovers_through_real_boundary(monkeypatch, tmp_path, kind, persistent):
    error = _overflow() if kind == "overflow" else ai.ProviderStatusError(
        f"HTTP {kind}", provider="openai", code=kind, is_retryable=kind != "fatal",
    )
    attempts = []

    async def sdk(**kwargs):
        attempts.append(kwargs)
        if persistent or len(attempts) == 1:
            raise error
        return _result(text="recovered")

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    monkeypatch.setattr(turn_call, "_backoff", lambda *_: 0)
    messages = []
    for i in range(81):
        messages.extend([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{i}", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": f"c{i}", "name": "read", "content": "x" * 1000},
        ])
    messages.append({"role": "user", "content": "continue"})
    call = runtime.run_turn_async(
        _config(tmp_path), "system", messages, runtime.Telemetry(None),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
    )
    if persistent or kind == "fatal":
        with pytest.raises(ai.ProviderAPIError) as caught:
            asyncio.run(call)
        assert caught.value is error
    else:
        asyncio.run(call)
        assert messages[-1]["content"] == "recovered"
    if kind != "overflow":
        budget = _settings.default_value("RETRY_COUNT_MAX")
        assert len(attempts) == (1 if kind == "fatal" else budget + 1 if persistent else 2)
        assert all(m["content"] == "x" * 1000 for m in messages if m["role"] == "tool")
    else:
        assert len(attempts) <= default_value("COMPACTION_OVERFLOW_ROUNDS_MAX") + 1
        assert any(m["content"] == microcompact.MICROCOMPACT_CLEARED_MESSAGE for m in messages)


def test_summary_does_not_peel_non_overflow(monkeypatch, tmp_path):
    error = ai.ProviderAPIError("invalid request", provider="openai")
    attempts = []

    async def sdk(**kwargs):
        attempts.append(kwargs)
        raise error

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    with pytest.raises(ai.ProviderAPIError) as caught:
        asyncio.run(compaction_summary.summarize(_config(tmp_path), "offline-test",
                                        [{"role": "user", "content": "x"}] * 12, "", ""))
    assert caught.value is error
    assert len(attempts) == 1

@pytest.mark.parametrize("window", [750000, 1000000])
def test_runtime_banner_and_budget_share_configured_window(monkeypatch, tmp_path, capsys, window):
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: None)
    cfg = replace(_config(tmp_path), trace=True, settings={"CONTEXT_SIZE": window})
    events = []

    class Capture:
        trace_sink = None
        transcript_log = None
        def event(self, kind, **fields):
            events.append((kind, fields))

    async def sdk(**kwargs):
        return _result(text="ok")

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    asyncio.run(runtime.run_turn_async(
        cfg, "system", [{"role": "user", "content": "hello"}], Capture(),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path),
    ))
    budgets = [fields for kind, fields in events if kind == "context_budget"]
    assert budgets and all(fields["context_window"] == window for fields in budgets)
    # This is the diagnostic value users rely on to verify /set took effect.
    assert str(window) in capsys.readouterr().out


def test_run_line_names_the_base_url_a_model_with_no_provider_goes_to(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: None)
    cfg = replace(_config(tmp_path), trace=True, provider_id=None, provider_base_url="http://local.test:8080/v1")

    async def sdk(**kwargs):
        assert kwargs["model"].provider.base_url == "http://local.test:8080/v1"
        return _result(text="ok")

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    asyncio.run(runtime.run_turn_async(
        cfg, "system", [{"role": "user", "content": "hello"}], runtime.Telemetry(None),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path),
    ))
    run_line = capsys.readouterr().out
    assert "base=http://local.test:8080/v1" in run_line
    assert "ai-gateway" not in run_line


def test_run_line_shows_the_connect_and_first_byte_timeouts(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: None)
    cfg = replace(_config(tmp_path), trace=True, settings={"CONNECT_TIMEOUT": 41, "FIRST_BYTE_TIMEOUT": 613})

    async def sdk(**kwargs):
        return _result(text="ok")

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    asyncio.run(runtime.run_turn_async(
        cfg, "system", [{"role": "user", "content": "hello"}], runtime.Telemetry(None),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path),
    ))
    run_line = capsys.readouterr().out
    assert "41" in run_line and "613" in run_line


def test_in_turn_compaction_announces_and_records_trigger(monkeypatch, tmp_path, capsys):
    cfg = replace(_config(tmp_path), max_output_tokens=500,
                  settings={"CONTEXT_SIZE": 10000, "COMPACTION_KEEP_RECENT_TOKENS": 100, "COMPACTION_HEADROOM_TOKENS": 100, "COMPACTION_REPLY_RESERVE_TOKENS": 500})
    messages = [{"role": "user", "content": "old " * 15000},
                {"role": "assistant", "content": "prior answer"},
                {"role": "user", "content": "continue"}]

    async def sdk(**kwargs):
        return _result(text="ok")

    async def summarize(*args, **kwargs):
        return "Earlier work summary"

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    asyncio.run(runtime.run_turn_async(
        cfg, "system", messages, runtime.Telemetry(None),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
    ))
    records = [json.loads(line) for line in cfg.session_file.read_text().splitlines()]
    markers = [json.loads(r["marker"].split(":", 1)[1]) for r in records
               if r.get("marker", "").startswith("compaction:")]
    assert len(markers) == 1
    trigger = markers[0]["trigger"]
    assert trigger["context_window"] == 10000
    assert trigger["context_tokens"] > trigger["effective_input_limit"]
    assert trigger["attempt_id"][:12] in capsys.readouterr().err
    flight = [json.loads(line) for line in Path(trigger["flight_path"]).read_text().splitlines()]
    assert flight[0]["details"]["budget"]["context_window"] == 10000
    assert any(record["event"] == "success" for record in flight)


def test_large_output_cap_keeps_small_conversation_intact(monkeypatch, tmp_path):
    cfg = replace(_config(tmp_path), max_output_tokens=128000,
                  settings={"CONTEXT_SIZE": 128000})
    messages = [{"role": "user", "content": "old " * 1000},
                {"role": "assistant", "content": "answer"},
                {"role": "user", "content": "continue"}]
    summaries = []

    async def sdk(**kwargs):
        return _result(text="ok")

    async def summarize(*args, **kwargs):
        summaries.append(args)
        return "summary"

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    asyncio.run(runtime.run_turn_async(
        cfg, "system", messages, runtime.Telemetry(None),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
    ))
    assert summaries == []
    assert messages[0]["content"] == "old " * 1000
    assert messages[-1]["content"] == "ok"


def test_overflow_clearing_is_visible_with_stdout_redirected(monkeypatch, tmp_path, capsys):
    import contextlib
    import io

    cfg = _config(tmp_path)
    cfg.settings["COMPACTION_LOG_DIR"] = str(tmp_path / "flights")
    messages = []
    for index in range(22):
        messages.extend([
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": f"c{index}", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": f"c{index}", "name": "read", "content": "x" * 1000},
        ])
    messages.append({"role": "user", "content": "continue"})
    calls = []

    async def sdk(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            raise _overflow()
        return _result(text="ok")

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    with contextlib.redirect_stdout(io.StringIO()):
        asyncio.run(runtime.run_turn_async(
            cfg, "SYSTEM", messages, runtime.Telemetry(None),
            tool_registry=build_default_registry().select([]),
            tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
        ))
    paths = list((tmp_path / "flights").glob("*.jsonl"))
    assert len(paths) == 1
    records = [json.loads(line) for line in paths[0].read_text().splitlines()]
    start = records[0]
    assert start["operation"] == "tool-result-clearing"
    assert start["trigger"]["round"] == 1
    assert "97720" in start["trigger"]["error"]
    before = next(r for r in records if r["event"] == "before")
    after = next(r for r in records if r["event"] == "after")
    changes = next(r for r in records if r["event"] == "cleared_results")
    assert changes["cleared"] == 2
    assert [r["tool_call_id"] for r in changes["results"]] == ["c0", "c1"]
    assert before["messages"][1]["content"] == "x" * 1000
    assert after["messages"][1]["content"] == microcompact.MICROCOMPACT_CLEARED_MESSAGE
    assert records[-1]["event"] == "success"
    visible = capsys.readouterr().err
    notices = [line for line in visible.splitlines() if start["id"][:12] in line]
    assert len(notices) == 2
    assert str(paths[0]) in visible
    assert messages[-1]["content"] == "ok"


def test_cached_agent_loop_keeps_context_without_repeated_summaries(monkeypatch, tmp_path):
    from ai.types.usage import Usage

    cfg = replace(_config(tmp_path), max_output_tokens=None,
                  settings={"CONTEXT_SIZE_UNKNOWN": 128000})
    monkeypatch.setattr(context_window, "resolve_context_window", lambda *a, **k: None)
    monkeypatch.setattr(runtime.model_metadata, "resolve_max_output", lambda *a, **k: None)
    calls = []
    summaries = []

    async def response(**kwargs):
        calls.append(kwargs)
        index = len(calls)
        result = (_result((f"c{index}", "tool_discovery", "{}"), text="continue")
                  if index <= 11 else _result(text="finished"))
        return replace(result, usage=Usage(input_tokens=64000, cache_read_tokens=63000, output_tokens=500))

    async def dispatch(tool_calls, telemetry, cap_bytes, trace, error_tracker, registry, context, loop, progress):
        for pc in tool_calls:
            progress.record(pc, {}, "saved tool output")

    async def summarize(*args, **kwargs):
        summaries.append(args)
        return "summary"

    monkeypatch.setattr(model_client, "stream_model_async", response)
    monkeypatch.setattr(turn_dispatch, "dispatch_batch", dispatch)
    monkeypatch.setattr(compaction_summary, "summarize", summarize)
    messages = [{"role": "user", "content": "previous summary"},
                {"role": "user", "content": "active task " + "material " * 10000}]
    asyncio.run(runtime.run_turn_async(
        cfg, "SYSTEM", messages, runtime.Telemetry(None),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path), suppress_output=True,
    ))
    assert len(calls) == 12
    assert summaries == []
    assert messages[1]["content"].startswith("active task")
    assert sum(m["role"] == "tool" for m in messages) == 11
    assert messages[-1]["content"] == "finished"


@pytest.mark.parametrize(("provider_id", "model", "effort", "shown"), [
    ("openai", "some-model", "off", "effort=off"),
    ("openai", "some-model", "spoon", "effort=spoon"),
    ("anthropic", "claude-opus-5-5", "off", "effort=low"),
    ("anthropic", "claude-opus-4-8", "off", "thinking=disabled"),
    ("deepseek", "deepseek-chat", "high", "DEEPSEEK_REASONING_TOKENS_MAX=32000"),
])
def test_run_line_shows_the_effort_the_request_carries(monkeypatch, tmp_path, capsys,
                                                       provider_id, model, effort, shown):
    cfg = replace(_config(tmp_path), trace=True, provider_id=provider_id, model=model, reasoning_effort=effort)
    sent = []

    async def sdk(**kwargs):
        sent.append(request_params.wire_fields(kwargs["params"]))
        return _result(text="ok")

    monkeypatch.setattr(model_client, "_stream_async", sdk)
    asyncio.run(runtime.run_turn_async(
        cfg, "system", [{"role": "user", "content": "hello"}], runtime.Telemetry(None),
        tool_registry=build_default_registry().select([]),
        tool_context=ToolContext(cwd=tmp_path),
    ))
    run_line = capsys.readouterr().out
    assert shown in run_line
    name, _, value = shown.partition("=")
    assert str(sent[0][name]) == value
