"""Outage diagnostics name only services identified by the failure."""

import asyncio
from types import SimpleNamespace

import ai
import pytest
from turn_driver import recorded_events

from js import memory, messages as msgs, network_display, output


def failure(message, *, status=503, code=None, provider=None, body=None):
    error = ai.ProviderAPIError(message, code=code, body=body)
    error.http_context = type("Context", (), {"status_code": status})()
    if provider:
        error.provider = provider
    return error


@pytest.mark.parametrize("error, diagnosis, service", [
    (failure('{"error":{"code":"server_is_overloaded"}}', status=502,
             provider="codex"), msgs.NET_OUTAGE_OVERLOADED, "OpenAI"),
    (failure("busy", status=529, provider="anthropic"), msgs.NET_OUTAGE_OVERLOADED, "Anthropic"),
    (failure("unavailable", status=503), msgs.NET_OUTAGE_UNAVAILABLE, None),
    (failure("auth_unavailable: no auth available (providers=codex; last upstream error: server_is_overloaded)"),
     msgs.NET_OUTAGE_ACCOUNT_OVERLOAD, "OpenAI"),
    (failure("auth_unavailable: no auth available"), msgs.NET_OUTAGE_ACCOUNT, None),
    (failure("upstream stream closed before first payload", code="empty_stream"),
     msgs.NET_OUTAGE_EMPTY, None),
])
def test_outages_have_plain_diagnosis(error, diagnosis, service):
    text = network_display.describe_failure(error)
    assert text.message is diagnosis
    assert [name for name in ("OpenAI", "Anthropic") if name in text] == ([service] if service else [])
    assert "{" not in text
    assert "auth_unavailable" not in text
    assert "server_is_overloaded" not in text


def test_nested_outage_keeps_provider_evidence():
    outer = RuntimeError("request failed")
    outer.__cause__ = failure("busy", status=529, provider="anthropic")
    assert "Anthropic" in str(network_display.describe_failure(outer))


def test_status_alone_does_not_invent_upstream_identity():
    text = str(network_display.describe_failure(failure("unavailable")))
    assert "OpenAI" not in text
    assert "Anthropic" not in text


def test_proxy_upstream_outranks_transport_provider():
    error = failure("auth_unavailable: providers=anthropic; overloaded_error", provider="openai")
    text = str(network_display.describe_failure(error))
    assert "Anthropic" in text
    assert "OpenAI" not in text


def test_non_outage_error_keeps_existing_detail():
    text = str(network_display.describe_failure(failure("quota exhausted", status=429)))
    assert "429" in text
    assert "quota exhausted" in text


def test_retries_collapse_but_keep_final_action(monkeypatch):
    from js.console import ConsoleSink

    lines = []
    monkeypatch.setattr(network_display, "draw", lambda line, **_: lines.append(line))
    sink = ConsoleSink(SimpleNamespace())
    error = failure("busy", status=529, provider="anthropic")
    for n in range(1, 5):
        sink.emit(output.event("retry_wait", n=n, attempts=4, delay=8, error=error, label=""))
    sink.emit(output.event("retry_gave_up", n=4, error=error, label=""))
    assert len(lines) == 2
    first, last = lines
    assert first.message is msgs.NET_OUTAGE_RETRY
    assert last.message is msgs.NET_OUTAGE_STOP
    assert last.fields["n"] == 4
    assert last.fields["failure"].fields["count"] == 5


def test_retry_sequences_are_task_local_and_reset(monkeypatch):
    from js.console import ConsoleSink

    lines = []
    monkeypatch.setattr(network_display, "draw", lambda line, **_: lines.append(line))
    sink = ConsoleSink(SimpleNamespace())
    error = failure("busy", status=529, provider="anthropic")

    async def sequence():
        for n in (1, 2):
            sink.emit(output.event("retry_wait", n=n, attempts=2, delay=0, error=error, label=""))
            await asyncio.sleep(0)
        sink.emit(output.event("retry_gave_up", n=2, error=error, label=""))

    async def run():
        await asyncio.gather(sequence(), sequence())
        await sequence()

    asyncio.run(run())
    assert len(lines) == 6
    assert sum(line.message is msgs.NET_OUTAGE_RETRY for line in lines) == 3


def test_raw_errors_stay_in_the_session_even_when_screen_collapses(monkeypatch, tmp_path):
    from js.console import ConsoleSink
    from js.runtime import Telemetry

    lines = []
    monkeypatch.setattr(network_display, "draw", lambda line, **_: lines.append(line))
    session = tmp_path / "session.jsonl"
    memory.append_message(session, {"role": "user", "content": "hi"})
    sink = ConsoleSink(Telemetry(session_file=session))
    raw = '{"error":{"code":"server_is_overloaded","message":"busy"}}'
    error = failure(raw, status=502, provider="codex")
    for n in (1, 2):
        sink.emit(output.event("retry_wait", n=n, attempts=2, delay=0, error=error, label=""))
    sink.emit(output.event("retry_gave_up", n=2, error=error, label=""))
    assert [record["error"] for record in recorded_events(session)] == [raw, raw, raw]
    assert all(raw not in line for line in lines)
    assert len(lines) == 2


def test_final_cli_error_has_no_raw_body():
    from js.network_display import error_text

    text = error_text(failure('{"error":{"code":"server_is_overloaded"}}',
                              status=502, provider="codex"))
    assert "OpenAI" in text
    assert text.message is msgs.NET_OUTAGE_ACTION
    assert "{" not in text


def test_success_reports_repeat_count_and_clears_state(monkeypatch):
    from js.console import ConsoleSink

    lines = []
    monkeypatch.setattr(network_display, "draw", lambda line, **_: lines.append(line))
    sink = ConsoleSink(SimpleNamespace())
    error = failure("busy", status=529)
    for n in (1, 2, 3):
        sink.emit(output.event("retry_wait", n=n, attempts=3, delay=0, error=error, label=""))
    sink.emit(output.event("call_stats", label="", elapsed_s=1, finish="stop", tool_calls=0,
                           tokens=1, first_token_s=0, generation_s=1, prompt_tokens=1, cached_tokens=0,
                           ))
    assert len(lines) == 2
    assert "3" in lines[-1]
    sink.emit(output.event("retry_wait", n=2, attempts=3, delay=0, error=error, label=""))
    assert len(lines) == 3
    assert lines[-1].message is msgs.NET_OUTAGE_RETRY
