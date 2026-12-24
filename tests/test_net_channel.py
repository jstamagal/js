"""The network channel: connection lines, failures, and the wait for the
first byte.

The streaming tests run a real OpenAI-compatible SSE server on 127.0.0.1 and
drive `stream_model_async` through the actual SDK and transport.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
import socket

import ai
import httpx2
import pytest
from test_status_bar import _cfg
from turn_driver import reply

from js import (
    messages as msgs,
    model_client,
    network_display,
    output,
    retry,
    runtime,
    settings,
    stream_transport,
)
from js.model_client import ModelStreamResult
from js.toolkit.core import ToolContext, TurnStatus


@pytest.fixture
def sink():
    lines: list[str] = []
    network_display.install_sink(lines.append)
    try:
        yield lines
    finally:
        network_display.install_sink(None)


def _plain(line: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", line)


def _says_connected(line: str, entry: msgs.Message, **fields) -> bool:
    """Whether ``line`` is ``entry``, whatever the milliseconds it measured."""
    said = re.escape(entry.words(ms="MS", **fields)).replace("MS", r"\d+")
    return re.search(said, _plain(line)) is not None


def _sse_body() -> bytes:
    chunks = [
        {"id": "t", "object": "chat.completion.chunk", "created": 1, "model": "t",
         "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"}, "finish_reason": None}]},
        {"id": "t", "object": "chat.completion.chunk", "created": 1, "model": "t",
         "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    body = b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks)
    return body + b"data: [DONE]\n\n"


async def _serve_sse(reader, writer):
    head = await reader.readuntil(b"\r\n\r\n")
    length = next(int(line.split(b":", 1)[1]) for line in head.split(b"\r\n")
                  if line.lower().startswith(b"content-length:"))
    await reader.readexactly(length)
    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
                 b"Transfer-Encoding: chunked\r\n\r\n")
    # The prefill: silence, then keep-alive comments before the first token.
    await asyncio.sleep(0.05)
    for _ in range(3):
        piece = b": keep-alive " + b"x" * 200 + b"\n\n"
        writer.write(f"{len(piece):x}\r\n".encode() + piece + b"\r\n")
        await writer.drain()
        await asyncio.sleep(0.02)
    body = _sse_body()
    writer.write(f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
    await writer.drain()
    writer.close()


def _stream_once(status: TurnStatus, events: list):
    async def drive():
        server = await asyncio.start_server(_serve_sse, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            with stream_transport.net_role(status=status):
                def on_text(chunk):
                    events.append(("text", chunk, status.waiting_since))

                return await asyncio.wait_for(model_client.stream_model_async(
                    model_id="t", provider_id="openai",
                    provider_base_url=f"http://127.0.0.1:{port}/v1", provider_api_key="k",
                    messages=[ai.user_message("hi")], tools=None, max_output_tokens=16,
                    reasoning_effort=None, on_text=on_text,
                ), 10)
        finally:
            server.close()
            await server.wait_closed()

    return asyncio.run(drive())


class _RecordingStatus(TurnStatus):
    def first_byte_wait(self, since: float) -> None:
        super().first_byte_wait(since)
        self.__dict__.setdefault("history", []).append("wait")

    def first_byte_done(self) -> None:
        super().first_byte_done()
        self.__dict__.setdefault("history", []).append("done")


def test_debugging_prints_connecting_then_connected_before_any_token(sink):
    lines = sink
    settings.bind_screen_settings({"DEBUG": True})
    events: list = []
    status = _RecordingStatus()
    real_emit = lines.append
    network_display.install_sink(lambda line: (real_emit(line), events.append(("net", line))))

    result = _stream_once(status, events)

    assert result.text == "OK"
    first_text = next(n for n, event in enumerate(events) if event[0] == "text")
    connecting, *then = [event[1] for event in events[:first_text]]
    assert "127.0.0.1" in _plain(connecting)
    assert any(_says_connected(line, msgs.NET_CONNECTED, host="127.0.0.1") for line in then), events


def test_the_status_waits_for_the_first_byte_once_per_request():
    events: list = []
    status = _RecordingStatus()

    _stream_once(status, events)

    assert status.__dict__["history"] == ["wait", "done"]
    first_text = next(e for e in events if e[0] == "text")
    assert first_text[2] == 0           # the wait was over when the token landed
    assert status.waiting_since == 0


def test_the_calm_look_prints_no_connection_lines(sink):
    lines = sink
    settings.bind_screen_settings({"DEBUG": False})

    _stream_once(TurnStatus(), [])

    assert lines == []


def _dns_failure() -> Exception:
    try:
        try:
            raise socket.gaierror(-2, "Name or service not known")
        except socket.gaierror as exc:
            request = httpx2.Request("POST", "https://nowhere.invalid/v1/chat/completions")
            raise httpx2.ConnectError(str(exc), request=request) from exc
    except httpx2.ConnectError as exc:
        err = ai.ProviderAPIError("Connection error.", is_retryable=True)
        err.__cause__ = exc
        return err


def _fail_stream(monkeypatch, exc: Exception) -> None:
    class _FakeProvider:
        base_url = "https://nowhere.invalid/v1"

        async def aclose(self) -> None:
            pass

    class _FakeModel:
        provider = _FakeProvider()

    async def fake_stream_async(**_kwargs) -> ModelStreamResult:
        raise exc

    monkeypatch.setattr(model_client, "resolve_model", lambda *a, **k: _FakeModel())
    monkeypatch.setattr(model_client, "_stream_async", fake_stream_async)
    with pytest.raises(type(exc)):
        model_client.stream_model(
            model_id="m", provider_id="openai", provider_base_url=None,
            provider_api_key="k", messages=[ai.user_message("hi")], tools=None,
            max_output_tokens=16, reasoning_effort=None, on_text=lambda _c: None,
        )


def test_dns_failure_prints_one_line(monkeypatch, sink):
    lines = sink

    _fail_stream(monkeypatch, _dns_failure())

    assert len(lines) == 1
    assert "nowhere.invalid" in _plain(lines[0])


def test_no_sink_no_channel(monkeypatch):
    network_display.install_sink(None)
    assert stream_transport.begin_call("https://x/v1", "m") is None
    _fail_stream(monkeypatch, _dns_failure())


def test_http_status_failure_names_the_status():
    err = ai.ProviderAPIError("Error code: 429", code="insufficient_quota")
    err.http_context = type("Ctx", (), {"status_code": 429})()
    text = _plain(stream_transport.describe_failure(err))
    assert "429" in text and "insufficient_quota" in text


def test_requests_print_nothing_while_debugging_is_off(sink):
    settings.bind_screen_settings({"DEBUG": False})
    with stream_transport.net_role("Subagent 2"):
        stream_transport.begin_call("https://api.deepseek.com", "deepseek/deepseek-v4-pro")
    stream_transport.begin_call("https://api.deepseek.com", "deepseek/deepseek-v4-pro")

    assert sink == []


def test_roles_label_subagent_and_compaction_lines(sink):
    lines = sink
    settings.bind_screen_settings({"DEBUG": True})
    with stream_transport.net_role("Subagent 2", agent="summarizer"):
        call = stream_transport.begin_call("https://api.deepseek.com", "deepseek/deepseek-v4-flash")
    with stream_transport.net_role(msgs.COMPACTING_ROLE.words()):
        stream_transport.begin_call("https://api.deepseek.com", "deepseek/deepseek-v4-flash")
    call.connected()

    plain = [_plain(line) for line in lines]
    assert "Subagent 2" in plain[0] and "summarizer" in plain[0] and "api.deepseek.com" in plain[0]
    assert "deepseek/deepseek-v4-flash" in plain[1] and "api.deepseek.com" in plain[1]
    assert _says_connected(plain[2], msgs.NET_ROLE_CONNECTED, role="Subagent 2", host="api.deepseek.com")


def _naming(lines: list[str], host: str) -> list[str]:
    """The lines about `host`: a turn may also refresh the models.dev catalog."""
    return [_plain(line) for line in lines if host in _plain(line)]


def _turn(tmp_path, context: ToolContext, *, cfg=None) -> None:
    asyncio.run(runtime.run_turn_async(
        cfg or _cfg(tmp_path), "sys", [{"role": "user", "content": "go"}],
        runtime.Telemetry(), tool_context=context, suppress_output=True,
    ))


def _flaky_model(monkeypatch, failures: list[Exception]) -> list[int]:
    """`_stream_async` raises each of `failures` in turn, then answers."""
    calls: list[int] = []

    class _FakeProvider:
        base_url = "https://nowhere.invalid/v1"

        async def aclose(self) -> None:
            pass

    class _FakeModel:
        provider = _FakeProvider()

    async def fake_stream_async(*, on_text, **_kwargs) -> ModelStreamResult:
        calls.append(1)
        if failures:
            raise failures.pop(0)
        on_text("OK")
        return reply(text="OK")

    monkeypatch.setattr(model_client, "resolve_model", lambda *a, **k: _FakeModel())
    monkeypatch.setattr(model_client, "_stream_async", fake_stream_async)
    monkeypatch.setattr(retry, "backoff", lambda *_: 0)
    return calls


def _retrying(tmp_path, attempts: int):
    """A config whose retry budget runs out before five failures do."""
    return dataclasses.replace(_cfg(tmp_path), settings={"RETRY_COUNT_MAX": attempts})


def test_turn_that_gives_up_on_dns_prints_every_attempt(monkeypatch, sink, tmp_path):
    lines = sink
    calls = _flaky_model(monkeypatch, [_dns_failure() for _ in range(5)])

    with pytest.raises(ai.ProviderAPIError):
        _turn(tmp_path, ToolContext(cwd=tmp_path), cfg=_retrying(tmp_path, 2))

    assert len(calls) > 1                       # the runtime retried
    # One line per retry, then the give-up line naming the last failure.
    assert len(_naming(lines, "nowhere.invalid")) == len(calls)
    gave_up = msgs.RETRY_GAVE_UP.words(n=2, failure=stream_transport.describe_failure(_dns_failure()))
    assert any(gave_up in _plain(line) for line in lines)


def test_turn_retries_show_while_debugging_and_end_with_the_failure(monkeypatch, sink, tmp_path):
    lines = sink
    settings.bind_screen_settings({"DEBUG": True})
    calls = _flaky_model(monkeypatch, [_dns_failure() for _ in range(5)])

    with pytest.raises(ai.ProviderAPIError):
        _turn(tmp_path, ToolContext(cwd=tmp_path), cfg=_retrying(tmp_path, 2))

    # Each call says it connects; each failure after it names the host too: one
    # per retry, then the give-up line naming the last.
    about_host = _naming(lines, "nowhere.invalid")
    said = msgs.NET_CONNECTING.words(url="https://nowhere.invalid/v1")
    connecting = [line for line in about_host if said in line]
    failures = [line for line in about_host if line not in connecting]
    assert len(connecting) == len(calls)
    assert len(failures) == len(calls)


@pytest.mark.parametrize("debug", [True, False])
def test_a_turn_off_the_screen_names_its_requests_on_stderr_only_while_debugging(monkeypatch, tmp_path, capsys, debug):
    _flaky_model(monkeypatch, [])
    cfg = _retrying(tmp_path, 0)
    _turn(tmp_path, ToolContext(cwd=tmp_path), cfg=dataclasses.replace(cfg, settings={**cfg.settings, "DEBUG": debug}))
    assert ("https://nowhere.invalid" in capsys.readouterr().err) is debug


def test_a_failure_that_ends_the_turn_is_left_to_its_caller_to_say(monkeypatch, sink, tmp_path):
    refused = ai.ProviderStatusError("no such model", provider="openai", code="400", is_retryable=False)
    calls = _flaky_model(monkeypatch, [refused])

    with pytest.raises(type(refused)):
        _turn(tmp_path, ToolContext(cwd=tmp_path), cfg=_retrying(tmp_path, 2))

    assert len(calls) == 1 and sink == []


def test_turn_that_recovers_by_retry_prints_the_retry(monkeypatch, sink, tmp_path):
    lines = sink
    calls = _flaky_model(monkeypatch, [_dns_failure()])

    _turn(tmp_path, ToolContext(cwd=tmp_path))

    assert len(calls) == 2
    assert len(_naming(lines, "nowhere.invalid")) == 1


def test_a_multi_line_provider_error_is_one_capped_banner_line():
    # The fallback and connect branches printed str(exc) whole.
    body = '{\n  "error": {\n    "message": "boom",\n    "type": "server_error"\n  }\n}'
    text = _plain(stream_transport.describe_failure(RuntimeError(body)))
    assert len(text.splitlines()) == 1 and '"message": "boom"' in text
    long = _plain(stream_transport.describe_failure(RuntimeError("x" * 5000)))
    assert "xxx" in long and len(long) < 5000


def test_a_multi_line_connect_error_is_one_line():
    import httpx2

    text = _plain(stream_transport.describe_failure(httpx2.ConnectError("refused\nsecond line")))
    assert len(text.splitlines()) == 1 and "refused" in text and "second line" in text


def test_the_main_turn_counts_its_first_byte_wait_a_subagent_does_not():
    def waited(label: str) -> list[str]:
        events: list = []

        class _Sink:
            def emit(self, event):
                events.append(event.name)

        async def wait():
            with stream_transport.net_role(label):
                waiting = stream_transport.FirstByteWait()
                waiting.start()
                await asyncio.sleep(1.2)
                waiting.end()

        with output.using_sink(_Sink()):
            asyncio.run(wait())
        return events

    *ticks, last = waited("")
    assert set(ticks) == {"first_byte_tick"} and last == "first_byte_done"
    assert waited("Subagent 1") == []
